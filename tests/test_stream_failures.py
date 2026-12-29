"""Offline tests for interrupted model streams, slow speech clients and client setup."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.api import chat, groups
from src.llm import openai_compat
from src.utils.websocket_protocol import websocket_protocol

ERROR = "[LLM Error: connection closed]"


class FakeModel:
    def __init__(self, *replies):
        self.replies = list(replies)

    async def stream_chat(self, messages, **kwargs):
        for token in self.replies.pop(0):
            yield token


class FakeStore:
    def __init__(self):
        self.rows = []

    def append(self, role, content, sender="", **kwargs):
        self.rows.append((role, content, sender))
        return len(self.rows)

    def get_recent(self, count):
        return []

    get_recent_ai_messages = get_recent


async def frames(response):
    result = []
    async for chunk in response.body_iterator:
        result += [json.loads(line[6:]) for line in chunk.splitlines() if line.startswith("data: ")]
    return result


class InterruptedReplyTests(unittest.IsolatedAsyncioTestCase):
    def app(self, **state):
        config = SimpleNamespace(user_name="Alex", get_active_llm_preset=lambda: {
            "model": "fake", "base_url": "http://127.0.0.1:1/v1"})
        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(config=config, **state)))

    async def test_event_subscription_lives_only_while_stream_is_open(self):
        from src.api import events
        from src.core.broadcast import BroadcastManager
        bus = BroadcastManager()
        request = self.app()
        async def connected():
            return False
        request.is_disconnected = connected
        with patch.object(events, "broadcast", bus), patch.object(events, "_log_debug"):
            for steps in (0, 1, 2):
                stream = (await events.message_events("leaf", request)).body_iterator
                self.assertEqual(bus.subscriber_count("leaf"), 0)
                if steps:
                    await anext(stream)
                    self.assertEqual(bus.subscriber_count("leaf"), 1)
                if steps == 2:
                    await bus.push("leaf", {"type": "update"})
                    self.assertIn("update", await anext(stream))
                await stream.aclose()
                self.assertEqual(bus.subscriber_count("leaf"), 0)

    async def test_deferred_group_callbacks_use_each_speakers_own_session(self):
        store = FakeStore()
        names = ["pine", "elm", "fir"]
        members = [dict(profile_id=k, name=k) for k in names]
        sessions = {k: SimpleNamespace(id=k, profile_id=k, save_runtime_state=Mock()) for k in names}
        manager = SimpleNamespace(get_group=lambda _: dict(participants=members, orchestrator="fixed"),
                                  get_conversation_store=lambda _: store)
        calls = []
        async def apply(session, recent, app):
            calls.append(session.id)
        request = self.app(group_manager=manager, session_manager=SimpleNamespace(get_by_id=sessions.get),
                           affinity_engine=SimpleNamespace(increment_interaction=Mock(), maybe_llm_adjust=apply),
                           emotion_engine=SimpleNamespace(apply_message_cost=Mock(), maybe_classify=apply))
        callbacks = []
        async def defer(fn, name):
            callbacks.append(fn)
        with patch.object(groups, "get_provider", return_value=FakeModel(*[[n] for n in names])), \
                patch.object(groups, "build_messages", return_value=[]), \
                patch.object(groups, "get_effective_max_history_turns", return_value=5), \
                patch.object(groups, "_participant_display_name", side_effect=lambda p: p["name"]), \
                patch.object(groups, "_fire_task", defer), patch.object(chat, "_fire_memory_tasks"), \
                patch("src.config.effective_config.get_effective_engine_config", return_value={}):
            await frames(await groups.group_chat("g", request, groups.GroupChatRequest(message="Hello")))
            await asyncio.sleep(0)
        for fn in reversed(callbacks):
            await fn()
        await callbacks[0]()
        self.assertEqual(calls, ["fir", "fir", "elm", "elm", "pine", "pine", "pine"])

    async def test_group_discards_only_the_interrupted_reply(self):
        store = FakeStore()
        members = [{"profile_id": name, "name": name} for name in ("ash", "birch")]
        session = SimpleNamespace(last_user_message_time=0, save_runtime_state=Mock())
        manager = SimpleNamespace(
            get_group=lambda _: {"participants": members, "orchestrator": "fixed"},
            get_conversation_store=lambda _: store)
        request = self.app(group_manager=manager, session_manager=SimpleNamespace(get_by_id=lambda _: session))
        model = FakeModel(["The ladder is", ERROR], ["The ladder is in the shed."])
        with patch.object(groups, "get_provider", return_value=model), \
                patch.object(groups, "build_messages", return_value=[]), \
                patch.object(groups, "get_effective_max_history_turns", return_value=5), \
                patch.object(groups, "_participant_display_name", side_effect=lambda p: p["name"]), \
                patch.object(groups, "log_error"), patch.object(chat, "_fire_memory_tasks"):
            response = await groups.group_chat("g", request, groups.GroupChatRequest(message="Where is it?"))
            events = await frames(response)
        self.assertNotIn("LLM Error", json.dumps([events, store.rows]))
        self.assertEqual([("user", "Where is it?", "Alex"),
                          ("assistant", "The ladder is in the shed.", "birch")], store.rows)
        self.assertEqual(["ash"], [event["sender"] for event in events if event.get("error")])

    async def test_system_trigger_discards_the_interrupted_reply(self):
        store = FakeStore()
        session = SimpleNamespace(id="ash", profile_id="ash", display_name="Ash", conversation_store=store)
        request = self.app(session_manager=SimpleNamespace(get_by_id=lambda _: session))
        with patch.object(chat, "get_provider", return_value=FakeModel(["Time to", ERROR])), \
                patch.object(chat, "build_messages", return_value=[]), \
                patch.object(chat, "get_effective_max_history_turns", return_value=5), \
                patch("src.api.memory.get_or_create_manager"), patch.object(chat, "log_error"):
            response = await chat.system_trigger_endpoint(
                "ash", chat.SystemTriggerRequest(message="Timer finished"), request)
            events = await frames(response)
        self.assertNotIn("LLM Error", json.dumps([events, store.rows]))
        self.assertEqual([], store.rows)
        self.assertTrue(events[-1]["error"])


class SlowSpeechClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_writer_waits_for_the_paused_connection(self):
        protocol_class = websocket_protocol()
        if protocol_class == "auto":
            self.skipTest("uvicorn has no websockets implementation")
        protocol = protocol_class.__new__(protocol_class)
        protocol._shikigami_drain_lock = asyncio.Lock()
        protocol.loop = asyncio.get_running_loop()
        protocol.reader = protocol.transport = None
        protocol.connection_lost_waiter = protocol.loop.create_future()
        protocol._paused, protocol._drain_waiter = True, None
        writers = [asyncio.create_task(protocol.drain()) for _ in range(3)]
        await asyncio.sleep(0)
        writers[0].cancel()  # an interrupted utterance must not block the others
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertFalse(any(task.done() for task in writers[1:]))
        protocol._paused = False
        protocol._drain_waiter.set_result(None)
        await asyncio.wait_for(asyncio.gather(*writers[1:]), 1)
        self.assertTrue(writers[0].cancelled())


class ClientSetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_certificates_load_once_and_clients_stay_separate(self):
        openai_compat._ssl_context.cache_clear()
        self.addCleanup(openai_compat._ssl_context.cache_clear)
        original = openai_compat.httpx.create_ssl_context
        with patch.object(openai_compat.httpx, "create_ssl_context", side_effect=original) as create:
            first, second = (openai_compat.OpenAICompatProvider(
                api_key=key, base_url="http://127.0.0.1:1/v1", model="fake") for key in ("one", "two"))
        self.assertEqual(1, create.call_count)
        self.assertIsNot(first.client._client, second.client._client)
        self.assertEqual(("one", "two"), (first.client.api_key, second.client.api_key))
        await first.client.close()
        await second.client.close()


if __name__ == "__main__":
    unittest.main()
