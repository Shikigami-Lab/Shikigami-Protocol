"""Synthetic, closed-turn day jobs on the actual generation and source stores."""
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from src.core import daily_memory_job as clock
from src.core.session import Session
from src.memory.engine import EngineRegistry
from src.memory.memory_manager import MemoryManager
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import diary, host, specialist
from src.memory.v3.budget import BudgetDenied, BudgetLedger, Limits, Rates
from src.memory.v3.turns import TurnLedger


def at(day, hour=1, minute=0):
    return datetime(2092, 2, day, hour, minute, tzinfo=timezone.utc).timestamp()


class DiaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "profiles" / "fixture"
        self.session = Session("fixture", "fixture", "Fixture", str(root))
        self.addCleanup(self.session.shutdown)
        self.chat = self.session.conversation_store
        self.turns = TurnLedger(self.chat)
        registry = EngineRegistry(root, "fixture")
        registry.activate(registry.ensure(), "v3", "a" * 32)
        cfg = dict(enabled=True, vector_enabled=False, timezone="UTC", day_summary_enabled=True,
                   v3_diary_enabled=True, v3_auto_enabled=False, daily_run_at_minute=5)
        with patch("time.time", return_value=at(1)):
            self.m = MemoryManager("fixture", str(root), cfg)
        self.addCleanup(self.m.shutdown)
        self.policy = SourcePolicy.for_session(self.session)
        self.card = dict(profile_id="fixture", base_prompt="Describe shapes.", memory_config=cfg.copy())
        self.app = NS(state=NS(memory_managers={"fixture": self.m}, config=NS(),
                               session_manager=NS(list_sessions=lambda: [self.session])))
        self.enterContext(patch.object(host, "_profile", return_value=self.card))
        self.fake = AsyncMock(return_value='I saw Blue circle.')
        self.generate = specialist.generate
        self.enterContext(patch.object(specialist, "generate", self.fake))
        self.ledger, self.transport = object(), object()
        diary.sync_settings(self.m, now=at(1))

    def turn(self, text, stamp, reply=None):
        t = self.turns.accept("single", [self.turns.instance], str(self.chat.memory_tail_id()), {"text": text})
        with patch("time.time", return_value=stamp):
            mid = self.chat.append("user", text, turn=t)
        if reply:
            with patch("time.time", return_value=reply):
                self.chat.append("assistant", "After midnight", turn=t, speaker="fixture", final_status="completed")
        else:
            t.finish("completed")
        return mid

    async def tick(self, now=at(3)):
        return (await diary.process(self.app, self.session, self.m, now=now,
                                    ledger=self.ledger, transport=self.transport))["status"]

    async def test_clock_cross_midnight_downtime_empty_and_old_draft(self):
        self.turn("Before opening", at(1, 0))
        self.turn("Circle", at(1, 23), at(2, 0, 1))
        self.m.day_store.add_summary("2092-02-03", "Unsplit original")
        self.turn("Already covered", at(3))
        self.assertEqual(await self.tick(at(2, 0, 4)), "idle")
        self.assertEqual(await self.tick(at(2, 0, 5)), "completed")
        self.assertEqual(await self.tick(at(5)), "completed")
        self.assertEqual(await self.tick(at(5)), "idle")
        self.assertEqual(self.fake.await_count, 2)
        first, second = [c.kwargs["prompt"] for c in self.fake.await_args_list]
        self.assertIn("Circle", first)
        self.assertNotIn("Before opening", first)
        self.assertNotIn("After midnight", first)
        self.assertIn("After midnight", second)
        self.assertNotIn("Circle", second)
        self.assertEqual(diary.get_day(self.m, "2092-02-01")["diary"], "I saw Blue circle.")
        self.assertEqual(self.m.day_store.get_all()[0]["summary"], "Unsplit original")
        self.assertEqual(self.m.status()["summary_count"],3)
        self.assertEqual(diary.list_days(self.m, 1, 1)["items"][0]["date"], "2092-02-01")
        self.assertIsNone(diary.get_day(self.m, "2092-02-04"))
        with self.assertRaises(ValueError):
            diary.get_day(self.m, "20920204")

    async def test_disable_enable_between_ticks(self):
        self.turn("Before pause", at(1, 2))
        diary.sync_settings(self.m, settings={"enabled": False}, now=at(1, 3))
        self.turn("In pause", at(1, 4))
        self.m._cfg["day_summary_enabled"] = True
        diary.sync_settings(self.m, now=at(1, 5))
        self.turn("New shape", at(1, 6))
        diary.sync_settings(self.m, now=at(2))
        self.fake.return_value = 'I liked the pattern.'
        self.assertEqual(await self.tick(), "completed")
        raw = self.fake.await_args.kwargs["prompt"]
        self.assertNotIn("pause", raw)
        self.assertIn("New shape", raw)
        row = diary.get_day(self.m, "2092-02-01")
        self.assertEqual((row["summary"], row["diary"]), ("", "I liked the pattern."))
        self.m._cfg.update(day_summary_enabled=True, v3_diary_enabled=False)
        diary.sync_settings(self.m, now=at(3))
        self.turn("Triangle", at(3, 2))
        self.fake.return_value = 'I saw Triangle.'
        self.assertEqual(await self.tick(at(4)), "completed")
        self.assertEqual(diary.get_day(self.m, "2092-02-03")["diary"], "I saw Triangle.")

    async def test_templates_redaction_read_and_withdrawal(self):
        self.card["memory_config"]["v3_prompts"] = {"day": "Card rule", "diary": " "}
        self.app.state.config.memory = {"task_prompts": {"day_summary_prompt": "Global rule"}}
        text = "Circle hidden"
        mid = self.turn(text, at(2))
        self.policy.restrict("single", mid, "no_record", content=text, start=7, end=len(text))
        self.fake.return_value = 'I saw Blue circle.'
        self.assertEqual(await self.tick(), "completed")
        args = self.fake.await_args.kwargs
        self.assertIs(args["ledger"], self.ledger)
        self.assertIs(args["transport"], self.transport)
        self.assertEqual(args["purpose"], "diary")
        self.assertNotIn("Card rule", args["system"])
        self.assertIn("Global rule", args["system"])
        self.assertNotIn("hidden", args["prompt"])
        day = "2092-02-02"
        self.assertEqual(diary.get_day(self.m, day)["sources"][0]["id"], mid)
        from src.agent import diary_tools
        read = diary_tools.Read(entry_id=day)
        result = await diary_tools.read(self.app, self.session, read)
        self.assertIn("Blue circle", result["text"])
        self.assertIn("I saw Blue circle.", result["text"])
        self.policy.restrict("single", mid, "no_record")
        self.assertFalse((await diary_tools.read(self.app, self.session, read))["ok"])
        self.assertFalse(diary.prompt_rows(self.m))
        self.assertEqual(diary.get_day(self.m, day), dict(date=day, status="withdrawn",
                                                         summary="", diary=None, sources=[]))

    async def test_concurrent_tick_revoke_during_generation(self):
        mid = self.turn("Pentagon", at(2))
        async def generate(*args, valid, **kwargs):
            self.assertTrue(valid())
            self.assertEqual(await self.tick(), "running")
            self.policy.restrict("single", mid, "no_record")
            self.assertFalse(valid())
            return 'I saw Pentagon.'
        self.fake.side_effect = generate
        self.assertEqual(await self.tick(), "conflict")
        self.fake.assert_awaited_once()
        self.assertFalse(diary.prompt_rows(self.m))

    async def test_long_message_resume_without_resending_paid_page(self):
        self.m._cfg["v3_page_chars"] = 10
        self.turn("ABCDEFGHIJ0123456789", at(2))
        self.fake.side_effect = ['I saw Letters.', BudgetDenied(),
                                 'I saw Digits.']
        self.assertEqual(await self.tick(), "paused_budget")
        self.assertEqual(diary.get_day(self.m, "2092-02-02")["status"], "paused_budget")
        self.assertFalse(diary.prompt_rows(self.m))
        self.assertEqual(await self.tick(at(4)), "completed")
        calls = [c.kwargs for c in self.fake.await_args_list]
        self.assertEqual(len({k["job_id"] for k in calls}), 1)
        self.assertIn("ABCDEFGHIJ", calls[0]["prompt"])
        self.assertNotIn("ABCDEFGHIJ", calls[2]["prompt"])
        self.assertIn("0123456789", calls[2]["prompt"])
        self.assertEqual(diary.prompt_rows(self.m)[0]["diary"], "I saw Letters.\nI saw Digits.")

    async def test_malformed_output_does_not_spin(self):
        self.turn("Squares", at(2))
        self.fake.return_value = '  '
        self.assertEqual(await self.tick(), "failed")
        self.assertEqual(await self.tick(), "idle")
        self.fake.assert_awaited_once()
        self.assertEqual(diary.list_days(self.m)["items"][0]["status"], "failed")

    async def test_startup_does_not_let_daily_marker_hide_pending_day(self):
        with patch.object(clock, "_load_last_daily_run", return_value=clock.date.today().isoformat()), \
             patch.object(clock, "run_fact_index_maintenance", AsyncMock()), \
             patch.object(diary, "process", AsyncMock(return_value={"status":"idle"})) as run:
            await clock._catch_up_missed_runs(self.app)
            run.assert_awaited_once()

    async def test_actual_budget_transport_and_distinct_memory_model(self):
        self.m._cfg.update(extraction_llm_preset="memory", v3_page_chars=5, v3_max_requests=2)
        self.app.state.config = NS(
            get_active_llm_preset=lambda: {"model": "other"},
            get_llm_preset=lambda k: dict(model=k, type="openai_compat",
                                          base_url="https://fixture.invalid/v1", api_key="fixture"))
        self.app.state.memory_rate_policy = lambda **kw: (Rates(2, 3), 4096)
        billing_day = "2092-02-03"
        self.ledger = BudgetLedger(Path(self.session.storage_root)/"ledger.db", Limits(profile_calls=1),
                                   namespace="fixture:", day=lambda: billing_day)
        self.turn("ABCDEFGHIJKLMNOP", at(2))
        sent = []

        def response(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={
                "id": request.headers["x-attempt-id"], "model": "memory",
                "choices": [{"message": {"content": 'I saw Glyphs.'}}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40}})

        self.transport = httpx.MockTransport(response)
        with patch.object(specialist, "generate", self.generate):
            self.assertEqual(await self.tick(), "paused_budget")
            self.assertEqual(await self.tick(), "paused_budget")
        self.assertEqual([r["model"] for r in sent], ["memory"])
        row, = self.ledger.rows()
        self.assertEqual((row["purpose"], row["cost"], row["state"]), ("diary", 90, "settled"))
        with patch.object(specialist, "generate", self.generate):
            billing_day = "2092-02-04"
            self.assertEqual(await self.tick(at(4)), "paused_budget")
            self.assertEqual(len(sent), 2)
            billing_day = "2092-02-05"
            self.assertEqual(await self.tick(at(5)), "paused_budget")
            self.assertEqual(len(sent), 2)
            # A different source day has its own task and shares the billing day.
            self.turn("Hex", at(4))
            self.assertEqual(await self.tick(at(5)), "completed")
            self.assertEqual(len(sent), 3)
            self.assertEqual([r["job_id"] for r in self.ledger.rows()],
                             ["fixture:diary:2092-02-02"]*2 + ["fixture:diary:2092-02-04"])

    async def test_daily_amount_blocks_even_first_send(self):
        self.turn("Hex", at(2))
        self.app.state.config = NS(get_active_llm_preset=lambda: dict(
            model="meter", type="openai_compat", base_url="https://meter.invalid/v1", api_key="fixture"))
        self.app.state.memory_rate_policy = lambda **kw: (Rates(2, 3), 4096)
        self.ledger = BudgetLedger(Path(self.session.storage_root)/"ledger.db", Limits(profile_cost=1))
        sent = []
        self.transport = httpx.MockTransport(sent.append)
        with patch.object(specialist, "generate", self.generate):
            self.assertEqual(await self.tick(), "paused_budget")
        self.assertFalse(sent)
        self.assertFalse(self.ledger.rows())

    async def test_disable_during_dispatch_rejects_response(self):
        self.turn("Hexagon", at(2))
        async def deliver(*args, **kwargs):
            self.m._cfg["day_summary_enabled"] = False
            return 'I saw Hexagon.'
        self.fake.side_effect = deliver
        self.assertEqual(await self.tick(), "conflict")
        self.assertFalse(diary.prompt_rows(self.m))

    async def test_daily_source_policy_after_reopen_in_new_epoch(self):
        self.turn("Previous epoch", at(1, 2))
        registry = self.m.engine_registry
        before = self.m.engine_version
        back = registry.activate(before, "v2", "legacy")
        registry.activate(back, "v3", before.generation)
        with patch("time.time", return_value=at(2)):
            self.m = MemoryManager("fixture", self.session.storage_root, self.m._cfg)
        self.addCleanup(self.m.shutdown)
        self.app.state.memory_managers["fixture"] = self.m
        diary.sync_settings(self.m, now=at(2))
        self.turn("Current epoch", at(2, 2))
        self.assertEqual(await self.tick(), "completed")
        self.assertIn("Current epoch", self.fake.await_args.kwargs["prompt"])
        self.assertNotIn("Previous epoch", self.fake.await_args.kwargs["prompt"])

    async def test_unfinished_turn_and_empty_days_never_request(self):
        t = self.turns.accept("single", [self.turns.instance], "incomplete", {})
        with patch("time.time", return_value=at(2)):
            self.chat.append("user", "Incomplete turn", turn=t)
            self.chat.append("user", "Untracked line")
        self.assertEqual(await self.tick(), "idle")
        self.fake.assert_not_awaited()

    async def test_partial_page_revocation_before_resume(self):
        self.m._cfg.update(v3_max_requests=1, v3_page_chars=4)
        mid = self.turn("ABCDEFGH", at(2))
        self.assertEqual(await self.tick(), "paused_budget")
        self.policy.restrict("single", mid, "no_record")
        self.assertEqual(diary.get_day(self.m, "2092-02-02")["status"], "withdrawn")
        self.assertEqual(await self.tick(), "idle")
        self.m._cfg["v3_max_requests"] = 4
        self.assertEqual(await self.tick(at(4)), "idle")
        self.assertFalse(diary.prompt_rows(self.m))
        self.fake.assert_awaited_once()

    async def test_revoked_paid_page_cannot_be_rebuilt_from_remaining_source(self):
        self.m._cfg.update(v3_max_requests=1, v3_page_chars=4)
        mid = self.turn("ABCD", at(2))
        self.turn("EFGH", at(2, 2))
        self.assertEqual(await self.tick(), "paused_budget")
        self.policy.restrict("single", mid, "no_record")
        self.card["style_constraint"] = "Use concise labels."
        self.m._cfg["v3_max_requests"] = 4
        self.assertEqual(await self.tick(at(4)), "conflict")
        self.assertEqual(await self.tick(at(5)), "idle")
        self.assertEqual(diary.get_day(self.m, "2092-02-02")["status"], "withdrawn")
        self.fake.assert_awaited_once()

    async def test_task_limit_survives_ticks_rebuild_and_day_change(self):
        self.m._cfg.update(v3_max_requests=1, v3_page_chars=4)
        self.turn("ABCDEFGH", at(2))
        self.assertEqual(await self.tick(), "paused_budget")
        self.assertEqual(await self.tick(), "paused_budget")
        self.m = MemoryManager("fixture", self.session.storage_root, self.m._cfg)
        self.addCleanup(self.m.shutdown)
        self.app.state.memory_managers["fixture"] = self.m
        self.assertEqual(await self.tick(at(4)), "paused_budget")
        self.fake.assert_awaited_once()
        self.m._cfg["v3_max_requests"] = 2
        self.assertEqual(await self.tick(at(4)), "completed")
        self.assertNotIn("ABCD", self.fake.await_args.kwargs["prompt"])
        self.assertIn("EFGH", self.fake.await_args.kwargs["prompt"])

    async def test_rebuild_on_style_change_charges_old_page_and_discards_old_draft(self):
        self.m._cfg.update(v3_max_requests=1, v3_page_chars=4)
        self.turn("ABCDEFGH", at(2))
        self.fake.side_effect = ['I saw Old.', 'I saw New.',
                                 'I saw End.']
        self.assertEqual(await self.tick(), "paused_budget")
        self.card["style_constraint"] = "Use short sentences."
        self.m._cfg["v3_max_requests"] = 2
        self.assertEqual(await self.tick(), "paused_budget")
        self.assertEqual(self.fake.await_count, 2)
        self.assertIn("ABCD", self.fake.await_args.kwargs["prompt"])
        self.assertIn("Use short sentences.", self.fake.await_args.kwargs["system"])
        self.m._cfg["v3_max_requests"] = 3
        self.assertEqual(await self.tick(), "completed")
        self.assertEqual(diary.prompt_rows(self.m)[0]["diary"], "I saw New.\nI saw End.")

    async def test_unrelated_fact_added_during_generation(self):
        from src.memory.long_term_store import LongTermFact
        from src.memory.v3.store import save_facts
        self.turn("Arc", at(2))
        async def generate(*args, **kwargs):
            with self.m.facts.transaction() as db:
                save_facts(db, [LongTermFact("Separate material", is_manual=True, source="manual")])
            return 'I saw Arc.'
        self.fake.side_effect = generate
        self.assertEqual(await self.tick(), "completed")
        self.assertEqual(diary.get_day(self.m, "2092-02-02")["diary"], "I saw Arc.")

    async def test_macro_clock_upgrade_preserves_completed_entry(self):
        self.turn("Arc", at(2))
        self.assertEqual(await self.tick(), "completed")
        before = diary.get_day(self.m, "2092-02-02")
        with self.m.facts.transaction() as db:
            db.execute("ALTER TABLE v3_days DROP COLUMN macro_at")
        self.assertEqual(await self.tick(at(4)), "idle")
        self.assertEqual(diary.get_day(self.m, "2092-02-02"), before)
        self.fake.assert_awaited_once()

    async def test_macro_clock_crosses_minute_during_dispatch(self):
        self.turn("Arc", at(2))
        self.card["base_prompt"] = "Clock {{time}}"
        self.app.state.config.memory = {"task_prompts": {"day_summary_prompt": "Write at {{time}}"}}
        with patch("src.prompt.macros.datetime") as clock_mock:
            clock_mock.now.return_value = datetime(2092, 2, 3, 1, 59)

            async def generate(*args, **kwargs):
                clock_mock.now.return_value = datetime(2092, 2, 3, 2, 0)
                return "I drew an arc."

            self.fake.side_effect = generate
            self.assertEqual(await self.tick(at(3, 1, 59)), "completed")
        self.fake.assert_awaited_once()
        system = self.fake.await_args.kwargs["system"]
        self.assertIn("Clock 01:59", system)
        self.assertIn("Write at 01:59", system)
        self.assertEqual(diary.get_day(self.m, "2092-02-02")["diary"], "I drew an arc.")

    async def test_macro_clock_survives_page_resume(self):
        self.turn("ABCDEFGH", at(2))
        self.card["base_prompt"] = "Clock {{date}} {{time}}"
        self.m._cfg.update(v3_page_chars=4, v3_max_requests=1)
        with patch("src.prompt.macros.datetime") as clock_mock:
            clock_mock.now.return_value = datetime(2092, 2, 3, 1)
            self.assertEqual(await self.tick(), "paused_budget")
            self.m._cfg["v3_max_requests"] = 2
            clock_mock.now.return_value = datetime(2092, 2, 4, 1)
            self.assertEqual(await self.tick(at(4)), "completed")
        first, second = self.fake.await_args_list
        self.assertEqual(first.kwargs["system"], second.kwargs["system"])
        self.assertIn("EFGH", second.kwargs["prompt"])

    async def test_template_change_during_dispatch_is_recoverable(self):
        self.turn("Arc", at(2))
        async def generate(*args, **kwargs):
            self.app.state.config.memory = {"task_prompts": {"day_summary_prompt": "Use concise labels."}}
            return 'I saw Stale.'
        self.fake.side_effect = generate
        self.assertEqual(await self.tick(), "conflict")
        self.fake.side_effect = None
        self.assertEqual(await self.tick(), "completed")
        self.assertIn("Use concise labels.", self.fake.await_args.kwargs["system"])
        self.assertNotIn("Stale", str(diary.prompt_rows(self.m)))

    async def test_group_requires_original_audience_and_live_membership(self):
        from src.core.group_manager import GroupManager
        group_manager = GroupManager(storage_root=Path(self.session.storage_root).parents[1])
        self.app.state.group_manager = group_manager
        members = [dict(profile_id=k, name=k) for k in ("fixture", "second")]
        gid = group_manager.create_group("geometry", members)["group_id"]
        store = group_manager.get_conversation_store(gid)
        self.addCleanup(store.close)
        ledger = TurnLedger(store)
        for audience, text in (("e"*32, "Excluded"), (self.turns.instance, "Circle")):
            t = ledger.accept("group:" + gid, [audience], text, {"text": text})
            with patch("time.time", return_value=at(2)):
                store.append("user", text, turn=t)
                store.append("assistant", "Another speaker", speaker="second", turn=t, final_status="completed")
        self.assertEqual(await self.tick(), "completed")
        raw = self.fake.await_args.kwargs["prompt"]
        self.assertIn("Circle", raw)
        self.assertNotIn("Excluded", raw)
        self.assertNotIn("Another speaker", raw)
        self.m._cfg["group_chat_merge_into_history"] = False
        self.assertEqual(diary.get_day(self.m, "2092-02-02")["status"], "withdrawn")

    async def test_single_plain_entry_and_legacy_dual_read(self):
        from src.config.prompt_loader import get_prompt
        self.turn("Tile", at(2))
        self.fake.return_value = "I liked the tile."
        self.assertEqual(await self.tick(), "completed")
        self.fake.assert_awaited_once()
        args = self.fake.await_args.kwargs
        self.assertIn(get_prompt("memory.day_summary_task").strip(), args["system"])
        self.assertIn(get_prompt("memory.day_summary_input").split("$")[0] + "2092-02-02", args["prompt"])
        self.assertNotIn("$conv_text", args["prompt"])
        day = "2092-02-02"
        with self.m.facts.transaction() as db:
            parts = json.loads(db.execute("SELECT parts FROM v3_days").fetchone()[0])
            self.assertEqual(parts, [{"diary": "I liked the tile."}])
            db.execute("UPDATE v3_days SET parts=?", (json.dumps([dict(summary="Tile", diary="I liked it.")]),))
        self.assertEqual(diary.list_days(self.m)["items"], [diary.get_day(self.m, day)])
        self.assertEqual(diary.prompt_rows(self.m), [dict(date=day, summary="Tile", diary="I liked it.")])
        self.m._cfg["day_summary_enabled"] = False
        self.assertFalse(diary.prompt_rows(self.m))
        self.assertEqual(diary.get_day(self.m, day)["summary"], "Tile")

    async def test_resolved_legacy_diary_window_survives_upgrade(self):
        # The settings resolver supplies the unified flag, the database still has the old window.
        self.m._cfg.pop("v3_diary_enabled", None)
        with self.m.facts.transaction() as db:
            db.execute("UPDATE v3_day_settings SET day_since=NULL, diary_since=?", (at(2, 2),))
        self.turn("Excluded shape", at(2, 1))
        self.turn("Included shape", at(2, 3))
        self.assertEqual(await self.tick(), "completed")
        prompt = self.fake.await_args.kwargs["prompt"]
        self.assertIn("Included shape", prompt)
        self.assertNotIn("Excluded shape", prompt)

    async def test_reopen_skips_disabled_messages(self):
        self.m._cfg["day_summary_enabled"] = False
        diary.sync_settings(self.m, now=at(1, 2))
        self.turn("First shape", at(2, 1))
        self.assertEqual(await self.tick(), "disabled")
        self.m._cfg["day_summary_enabled"] = True
        diary.sync_settings(self.m, now=at(2, 2))
        self.turn("Second shape", at(2, 3))
        self.assertEqual(await self.tick(), "completed")
        self.fake.assert_awaited_once()
        self.assertNotIn("First shape", self.fake.await_args.kwargs["prompt"])

    async def test_session_path_is_rechecked_before_commit(self):
        self.turn("Arc", at(2))
        async def moved(*args, **kwargs):
            self.session.storage_root = str(Path(self.session.storage_root).parent / "other")
            return 'I saw Arc.'
        self.fake.side_effect = moved
        self.assertEqual(await self.tick(), "conflict")
        self.assertFalse(diary.prompt_rows(self.m))
