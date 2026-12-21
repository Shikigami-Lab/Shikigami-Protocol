"""Offline R07 acceptance with real SQLite and synthetic stream events."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException

from src.api import chat, groups
from src.core.group_manager import GroupManager
from src.core.session import Session, retire_sessions
from src.memory.conversation_store import ConversationStore
from src.memory.v3.turns import TurnConflict, TurnLedger


async def frames(response):
    return [json.loads(chunk[6:]) async for chunk in response.body_iterator]


class TurnTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = ConversationStore(temp.name, max_turns=0)
        self.addCleanup(self.store.close)
        session = SimpleNamespace(id="p1", profile_id="p1", display_name="P1",
                                  conversation_store=self.store, save_runtime_state=Mock())
        self.state = SimpleNamespace(
            config=SimpleNamespace(get_active_llm_preset=lambda: {"model": "fake"}),
            session_manager=SimpleNamespace(get_by_id=lambda _: session))
        self.request = SimpleNamespace(app=SimpleNamespace(state=self.state))
        self.calls = 0

        async def stream(*args, **kwargs):
            self.calls += 1
            yield "output"

        for module in (chat, groups):
            for attr, value in (
                ("get_provider", SimpleNamespace(stream_chat=stream)),
                ("build_messages", [{"role": "user", "content": "input"}]),
                ("get_effective_max_history_turns", 5), ("preset_config_missing", []),
                ("log_chat_request", None), ("log_llm_call", None), ("log_llm_response", None),
            ):
                self.enterContext(patch.object(module, attr, return_value=value))
        for name in ("_fire_memory_tasks", "_fire_portrait_burst_check", "_fire_persona_evolution_check"):
            self.enterContext(patch.object(chat, name))
        self.enterContext(patch("src.api.memory.get_or_create_manager"))
        self.enterContext(patch("src.core.broadcast.broadcast.push"))
        self.enterContext(patch("src.utils.debug_logger.log_build_timings"))
        self.enterContext(patch.object(chat, "log_error"))

    def send(self, key, message="input", **extra):
        return chat.chat_endpoint(self.request, chat.ChatRequest(
            session_id="p1", message=message, request_id=key, **extra))

    async def test_disconnect_and_retry(self):
        response = await self.send("key")
        first = json.loads((await anext(response.body_iterator))[6:])
        await response.body_iterator.aclose()
        replay = await frames(await self.send("key"))
        self.assertEqual(1, self.store.count_all())
        self.assertEqual(first["turn_id"], replay[0]["turn_id"])
        self.assertEqual("cancelled", replay[0]["turn_status"])
        self.assertEqual(0, self.calls)
        with self.assertRaises(HTTPException) as conflict:
            await self.send("key", "changed")
        self.assertEqual(409, conflict.exception.status_code)
        ledger = TurnLedger(self.store)
        self.assertEqual(1, ledger.count(ledger.instance, "single"))

    def test_existing_engine_and_reopen_share_identity(self):
        path = Path(self.store.storage_root) / "memory_control.sqlite3"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        with db:
            db.execute("CREATE TABLE engine_pointer(profile_instance TEXT)")
            db.execute("INSERT INTO engine_pointer VALUES('instance-1')")
        before = path.read_bytes()
        self.assertEqual("instance-1", TurnLedger(self.store).instance)
        reopened = ConversationStore(self.store.storage_root)
        self.addCleanup(reopened.close)
        self.assertEqual("instance-1", TurnLedger(reopened).instance)
        self.assertEqual(before, path.read_bytes())

    async def test_end_boundary_regeneration_replay_and_new_same_text(self):
        ledger = TurnLedger(self.store)
        scope = ledger.instance, "single"
        self.assertFalse((Path(self.store.storage_root) / "memory_control.sqlite3").exists())
        self.store.append("user", "input")  # Unkeyed historical record.
        self.store.append("assistant", "notice")
        for n in range(59):
            attempt = ledger.accept("single", [ledger.instance], str(n), {"message": "input"})
            self.store.append("user", "input", turn=attempt)
            attempt.finish("failed")
        response = await self.send("next")
        first = json.loads((await anext(response.body_iterator))[6:])
        replay = await frames(await self.send("next", client_id="other"))
        self.assertEqual("generating", replay[0]["turn_status"])
        self.assertEqual(first["turn_id"], replay[0]["turn_id"])
        self.assertEqual(59, ledger.count(*scope))
        self.assertIsNone(ledger.seal_batch(*scope))
        rest = await frames(response)
        self.assertEqual(60, ledger.count(*scope))
        upper = ledger.seal_batch(*scope)
        self.assertIsNotNone(upper)
        duplicate = await frames(await self.send("next", replay_only=True))
        self.assertEqual("completed", duplicate[0]["turn_status"])
        regen = await frames(await self.send("regen", regenerate_turn_id=first["turn_id"]))
        self.assertEqual(first["message_id"], regen[0]["message_id"])
        self.assertEqual(first["turn_id"], regen[0]["turn_id"])
        self.assertEqual(2, self.calls)
        ledger = TurnLedger(self.store)
        self.assertEqual(upper, ledger.seal_batch(*scope))
        self.assertEqual(60, ledger.count(*scope))
        self.assertEqual(0, ledger.count(*scope, after=upper))
        self.assertEqual(1, self.store._conn.execute("SELECT COUNT(*) FROM v3_batches").fetchone()[0])
        page = ledger.ended(*scope, through=upper)
        self.assertEqual(60, len(page))
        self.assertEqual([rest[-1]["message_id"], regen[-1]["message_id"]],
                         [a["replies"][0]["message_id"] for a in page[-1]["attempts"]])
        newer = await frames(await self.send("more"))
        self.assertNotEqual(first["turn_id"], newer[0]["turn_id"])
        self.assertEqual(1, ledger.count(*scope, after=upper))
        with self.assertRaises(HTTPException):
            await self.send("stale", regenerate_turn_id=first["turn_id"])
        self.assertEqual(60, len(ledger.ended(*scope, through=upper)))

    async def test_failed_unsent_and_conflicting_options(self):
        ledger = TurnLedger(self.store)
        scope = ledger.instance, "single"
        with self.assertRaises(HTTPException):
            await self.send("unknown", replay_only=True)
        with patch.object(chat, "preset_config_missing", return_value=["model"]):
            self.assertIn("error", (await frames(await self.send("missing")))[0])
        self.assertEqual(0, ledger.count(*scope))
        with patch.object(chat, "get_provider", side_effect=ValueError("synthetic")):
            self.assertIn("error", (await frames(await self.send("fault")))[-1])
        self.assertEqual("failed", ledger.ended(*scope)[0]["attempts"][0]["status"])
        with self.assertRaises(HTTPException) as err:
            await self.send("fault", conversation_only=True)
        self.assertEqual(409, err.exception.status_code)
        self.assertEqual(1, ledger.count(*scope))

    async def test_transport_breaks_during_asgi_send(self):
        from starlette.requests import ClientDisconnect

        async def send(event):
            if event["type"] == "http.response.body":
                raise BrokenPipeError()

        response = await self.send("transport")
        with self.assertRaises(ClientDisconnect):
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, None, send)
        replay, = await frames(await self.send("transport", replay_only=True))
        self.assertEqual("cancelled", replay["turn_status"])
        self.assertEqual(1, self.store.count_all())
        self.assertEqual(0, self.calls)

    async def test_cancelled_tool_chat_cannot_rerun_on_replay(self):
        async def stream(run):
            yield {"agent_event": {"run_id": run.id, "type": "started"}}

        runtime = self.state.agent_runtime = Mock(projects=None)
        runtime._mutations = {}
        runtime.user_task_exists.return_value = False
        runtime.tools_allowed.return_value = True
        runtime.prepare.return_value = SimpleNamespace(id="worker", terminal=True, cancel_requested=True)
        runtime.stream = stream
        runtime.store.get_run.return_value = {"state": "cancelled"}
        self.enterContext(patch("src.api.agent.same_origin"))
        result = await frames(await self.send("tool", continue_run_id="prior"))
        self.assertTrue(result[-1]["cancelled"])
        replay, = await frames(await self.send("tool", continue_run_id="prior"))
        self.assertEqual(result[0]["turn_id"], replay["turn_id"])
        self.assertEqual("cancelled", replay["turn_status"])
        runtime.prepare.assert_called_once()
        ledger = TurnLedger(self.store)
        row, = ledger.ended(ledger.instance, "single")
        self.assertEqual("worker", row["agent_run_id"])
        self.assertEqual([], row["attempts"][0]["replies"])

    def test_late_finish_never_initializes_or_closes_replacement(self):
        ledger = TurnLedger(self.store)
        old = ledger.accept("single", [ledger.instance], "first", {"message": "input"})
        self.store.append("user", "input", turn=old)
        path = Path(self.store._db_path)
        self.store.close()
        path.rename(path.with_suffix(".retired"))
        old.finish("cancelled")
        self.assertFalse(path.exists())
        fresh = ConversationStore(self.store.storage_root)
        self.addCleanup(fresh.close)
        old.finish("failed")
        self.assertIsNone(fresh._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='v3_identity'").fetchone())
        current = TurnLedger(fresh)
        self.assertNotEqual(current.instance, ledger.instance)
        next_attempt = current.accept("single", [current.instance], "first", {"message": "input"})
        self.assertEqual(old.id, next_attempt.id)
        fresh.append("user", "input", turn=next_attempt)
        old.finish("completed")
        self.assertEqual(0, current.count(current.instance, "single"))
        with self.assertRaises(TurnConflict):
            self.store.append("assistant", "late", turn=old, final_status="completed")
        self.assertEqual(1, fresh.count_all())
        next_attempt.finish("failed")
        self.assertEqual(1, current.count(current.instance, "single"))

    def test_process_exit_recovery_and_link_rollback(self):
        code = """
from src.memory.conversation_store import ConversationStore
from src.memory.v3.turns import TurnLedger
import sys
s = ConversationStore(sys.argv[1])
l = TurnLedger(s)
a = l.accept("single", [l.instance], "orphan", {"message":"input"})
s.append("user", "input", turn=a)
s.close()
"""
        subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code, self.store.storage_root],
                       check=True, timeout=20)
        ledger = TurnLedger(self.store)
        scope = ledger.instance, "single"
        self.assertEqual("interrupted", ledger.ended(*scope)[0]["attempts"][0]["status"])
        replay = ledger.accept("single", [ledger.instance], "orphan", {"message": "input"})
        self.assertTrue(replay.replay)
        with self.assertRaises(TurnConflict):
            self.store.append("assistant", "late", turn=replay)
        self.assertEqual(1, self.store.count_all())
        self.assertEqual(1, ledger.count(*scope))

    def test_concurrent_claims_completion_order_and_tool_links(self):
        from concurrent.futures import ThreadPoolExecutor
        ledger = TurnLedger(self.store)
        scope = ledger.instance, "single"

        def claim(key):
            return ledger.accept("single", [ledger.instance], key, {"message": "input"})

        with ThreadPoolExecutor(4) as pool:
            attempts = list(pool.map(claim, ["same"] * 4))
        self.assertEqual(1, len({a.turn_id for a in attempts}))
        original, = [a for a in attempts if not a.replay]
        uid = self.store.append("user", "input", turn=original)
        self.store.bind_user_task(uid, "job")
        other = claim("second")
        self.store.append("user", "input", turn=other)
        other.finish("failed")
        cursor = ledger.ended(*scope)[0]["seq"]
        self.store.append("assistant", "partial", turn=original, agent_run_id="job",
                          generation_status="cancelled", final_status="cancelled")
        late, = ledger.ended(*scope, after=cursor)
        self.assertEqual("job", late["agent_run_id"])
        self.assertEqual("job", late["attempts"][0]["replies"][0]["agent_run_id"])
        self.assertEqual(2, ledger.count(*scope))
        self.store.delete_by_id(uid)
        self.assertEqual(1, ledger.count(*scope))
        self.assertEqual([], ledger.ended(*scope, after=cursor))

    def group_fixture(self):
        root = Path(self.store.storage_root)
        manager = self.state.group_manager = GroupManager(storage_root=root)
        members = [{"profile_id": pid, "name": pid} for pid in ("p1", "p2")]
        gid = manager.create_group("fixture", members, orchestrator="fixed", max_replies_per_turn=1)["group_id"]
        group = manager.get_conversation_store(gid)
        self.addCleanup(group.close)
        sessions = {}
        for member in members:
            pid = member["profile_id"]
            sessions[pid] = Session(pid, pid, pid, str(root / "profiles" / pid))
            self.addCleanup(sessions[pid].shutdown)
        self.state.session_manager.get_by_id = sessions.get

        def send():
            return groups.group_chat(gid, self.request, groups.GroupChatRequest(
                message="input", request_id="pending"))

        return gid, group, sessions, send

    async def test_group_chunks_do_not_reopen_policy_or_parse_members_per_token(self):
        from src.memory.source_policy import SourcePolicy
        _, _, _, send = self.group_fixture()
        manager = self.state.group_manager
        async def stream(*args):
            for _ in range(48):
                yield "ok"
        groups.get_provider.return_value = SimpleNamespace(stream_chat=stream)
        with patch.object(manager, "get_group", wraps=manager.get_group) as loads, \
                patch.object(SourcePolicy, "version", autospec=True, side_effect=SourcePolicy.version) as queries:
            emitted = await frames(await send())
        self.assertEqual(sum(x.get('token') == 'ok' for x in emitted), 48)
        self.assertLess(loads.call_count, 24)
        self.assertLess(queries.call_count, 24)

    async def test_group_leave_during_generation_replays_cancelled(self):
        gid, group, _, send = self.group_fixture()
        manager = self.state.group_manager

        async def stream(messages):
            self.calls += 1
            manager.update_group(gid, {"participants": manager.get_group(gid)["participants"][1:]})
            yield "stale"

        groups.get_provider.return_value = SimpleNamespace(stream_chat=stream)
        events = await frames(await send())
        replay, = await frames(await send())
        self.assertEqual("cancelled", replay["turn_status"])
        self.assertTrue(events[-1]["cancelled"])
        self.assertEqual(events[0]["turn_id"], replay["turn_id"])
        self.assertNotIn("stale", str(events))
        self.assertEqual(["input"], [row.content for row in group.get_all()])
        self.assertEqual(1, self.calls)
        chat._fire_memory_tasks.assert_not_called()

    async def test_group_recreated_before_stream_cannot_receive_old_writes(self):
        _, group, sessions, send = self.group_fixture()
        self.state.cadence_tracker = Mock()
        response = await send()
        old = sessions["p1"]
        folder = Path(old.storage_root)
        retire_sessions(folder)
        old.shutdown()
        folder.rename(folder.with_name("retired"))
        replacement = sessions["p1"] = Session("p1", "p1", "p1", str(folder), last_user_message_time=123.0)
        self.addCleanup(replacement.shutdown)
        self.assertNotEqual(old.runtime_instance, replacement.runtime_instance)
        events = await frames(response)
        self.assertFalse((folder / "runtime_state.json").exists())
        self.assertEqual(123.0, replacement.last_user_message_time)
        self.state.cadence_tracker.record.assert_not_called()
        self.assertEqual(0, group.count_all())
        self.assertEqual(0, self.calls)
        groups.build_messages.assert_not_called()
        self.assertTrue(events[-1]["cancelled"])
        replay, = await frames(await send())
        self.assertEqual("cancelled", replay["turn_status"])

    async def test_group_multiple_speakers_and_member_instances(self):
        sessions = {}
        for pid in ("p1", "p2", "p3"):
            store = ConversationStore(str(Path(self.store.storage_root) / pid))
            self.addCleanup(store.close)
            sessions[pid] = SimpleNamespace(profile_id=pid, conversation_store=store,
                                            save_runtime_state=Mock())
        ids = [TurnLedger(s.conversation_store).instance for s in sessions.values()]
        self.state.session_manager.get_by_id = sessions.get
        members = [{"profile_id": pid, "name": pid, "muted": pid == "p3"} for pid in sessions]
        self.state.group_manager = SimpleNamespace(
            get_group=lambda _: {"participants": members, "orchestrator": "fixed", "max_replies_per_turn": 3},
            get_conversation_store=lambda _: self.store)

        def send(key="group-key", text="input", **kwargs):
            return groups.group_chat("g", self.request, groups.GroupChatRequest(
                message=text, request_id=key, **kwargs))

        ledger = TurnLedger(self.store)
        self.state.agent_runtime = Mock()
        first = await frames(await send())
        duplicate = await frames(await send())
        self.assertFalse(self.state.agent_runtime.mock_calls)
        for call in groups.build_messages.call_args_list:
            self.assertIn("No tools are enabled", call.kwargs["extra_system"])
            extras = call.kwargs.get("extra_context") or {}
            self.assertFalse(extras.get("include_tool_capability"))
            self.assertFalse(extras.get("include_workspace_catalog"))
        self.assertEqual(first[0]["turn_id"], duplicate[0]["turn_id"])
        self.assertEqual([1, 1, 0], [ledger.count(i, "group:g") for i in ids])
        self.assertEqual(3, self.calls)
        row, = ledger.ended(ids[1], "group:g")
        self.assertEqual(["p1", "p2", "p1"], [r["speaker"] for r in row["attempts"][0]["replies"]])
        with self.assertRaises(HTTPException) as conflict:
            await send(text="other")
        self.assertEqual(409, conflict.exception.status_code)
        await frames(await send("regen", regenerate_turn_id=first[0]["turn_id"]))
        self.assertEqual(1, ledger.count(ids[0], "group:g"))
        response = await send("interrupted")
        await anext(response.body_iterator)
        self.assertEqual(1, ledger.count(ids[1], "group:g"))
        await response.body_iterator.aclose()
        self.assertEqual(2, ledger.count(ids[1], "group:g"))
        self.assertEqual("cancelled", (await frames(await send("interrupted")))[0]["turn_status"])
