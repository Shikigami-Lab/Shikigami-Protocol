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

    def turn(self, text, stamp, reply=None, answer="After midnight"):
        t = self.turns.accept("single", [self.turns.instance], str(self.chat.memory_tail_id()), {"text": text})
        with patch("time.time", return_value=stamp):
            mid = self.chat.append("user", text, turn=t)
        if reply:
            with patch("time.time", return_value=reply):
                self.chat.append("assistant", answer, turn=t, speaker="fixture", final_status="completed")
        else:
            t.finish("completed")
        return mid

    def chat_prompt(self):
        from src.prompt import pipeline
        from src.prompt.segment_config import SegmentConfig
        from src.prompt.segments.mid_term_memory import MidTermMemorySegment
        from src.prompt.segments.persona import PersonaSegment
        self.app.state.config.get_memory_config = lambda: self.m._cfg
        with (patch.object(pipeline._profile_loader, "load", return_value=self.card),
              patch.object(pipeline, "get_registered", return_value=[PersonaSegment, MidTermMemorySegment]),
              patch.object(pipeline, "load_segment_config", return_value=SegmentConfig()),
              patch.object(pipeline, "_segment_instances", {})):
            messages = pipeline.build_messages(self.session, "Sketch", self.chat, app=self.app)
            return str([msg for msg in messages if msg["role"] == "system"])

    async def evolve(self):
        from src.memory.v3 import cognition
        for hour in (2, 3):
            self.turn("Draw", at(2, hour), at(2, hour, 5),
                      answer="Use cobalt-741." if hour == 2 else "Use cobalt.")
        work = host.capture(self.m, self.session, self.app, self.card, reason="manual")
        anchor = self.card["base_prompt"]
        self.fake.side_effect = [json.dumps(dict(core_anchor=anchor)), json.dumps(dict(
            base_prompt=anchor+" Use cobalt-741.", core_anchor=anchor, anchor_preserved=True,
            style_preserved=True, evidence=["single:2", "single:4"], quote="Use cobalt-741.",
            quotes={"single:4": "Use cobalt."}, reason="Repeated motif"))]
        ledger = BudgetLedger(Path(self.session.storage_root)/"usage.db", Limits(), strict=False)
        result = await cognition.process(self.app, self.session, self.m, work, ["evolution"], ledger=ledger)
        self.assertEqual(result["results"].get("evolution"), "applied", result)
        self.fake.side_effect = None

    @patch("time.time", return_value=at(5))
    async def test_dependency(self, _clock):
        await self.evolve()
        self.turn("Oval", at(3))
        self.turn("Square", at(4))
        for n in (4, 3):
            self.m._cfg["v3_evolution_enabled"] = n == 3
            day = f"2092-02-0{n}"
            item = diary.preview(self.app, self.session, self.m, day, day)["items"][0]
            self.fake.return_value = "cobalt-741" if n == 3 else "Square"
            result = await diary.process(self.app, self.session, self.m, ledger=self.ledger,
                                         date=day, revision=item["revision"])
            self.assertEqual(result["status"], "completed")
            self.assertEqual("cobalt-741" in self.fake.await_args.kwargs["system"], n == 3)
        self.m._cfg["v3_evolution_enabled"] = False
        self.assertIn("cobalt-741", self.chat_prompt())
        self.policy.restrict("single", 2, "deny_model")
        self.assertTrue(self.chat.delete_by_id(2))
        context = self.chat_prompt()
        self.assertNotIn("cobalt-741", context)
        self.assertIn("Square", context)
        self.assertEqual(diary.get_day(self.m, day)["status"], "withdrawn")
        self.assertEqual(diary.get_day(self.m, "2092-02-04")["diary"], "Square")

    @patch("time.time", return_value=at(5))
    async def test_evolution_can_verify_a_journal_without_leaking_hashes_to_ui(self, _clock):
        from src.memory.v3 import cognition, persona_reading
        self.turn("Oval", at(3), at(3, 2))
        date = "2092-02-03"
        item = diary.preview(self.app, self.session, self.m, date, date)["items"][0]
        result = await diary.process(self.app, self.session, self.m, ledger=self.ledger,
                                     date=date, revision=item["revision"])
        self.assertEqual(result["status"], "completed")
        ui = diary.get_day(self.m, date)
        self.assertNotIn("content_hash", ui["sources"][0])
        book = persona_reading.Reading(self.m, [], {})
        proof = book.sources["d"+date]
        self.assertIn("content_hash", proof[0])
        self.assertIn(0, cognition._verify(self.m, stored=True)({0:proof}))
        self.assertNotIn("content_hash", str(book.context()))

    async def reflection_prompt(self):
        from src.core import reflection
        from src.prompt.segment_config import SegmentConfig
        from src.prompt.segments.reflection.persona import ReflectionPersonaSegment

        class Captured(Exception):
            pass

        build = reflection.build_reflection_messages

        def capture(*args):
            raise Captured(build(*args))

        root = Path(self.session.storage_root).parent.parent
        (root / "profiles" / "fixture.json").write_text(json.dumps(self.card), encoding="utf8")
        with (patch.object(reflection, "get_project_root", return_value=str(root)),
              patch.object(reflection, "load_segment_config", return_value=SegmentConfig()),
              patch("src.prompt.registry.get_registered", return_value=[ReflectionPersonaSegment]),
              patch.object(reflection, "build_reflection_messages", side_effect=capture),
              self.assertRaises(Captured) as result):
            await reflection.ReflectionEngine(self.app)._reflect(self.session, {})
        return str(result.exception)

    async def test_report_projection(self):
        from threading import RLock
        from src.agent import daily_report_delivery as delivery
        await self.evolve()
        self.app.state.config.get_active_llm_preset = lambda: {"model":"stub", "base_url":"http://fixture"}
        runtime = NS(app=self.app, profile_loader=lambda _: self.card, _mutations={}, _state_lock=RLock(),
                     store=NS(revision=lambda _: 1), tools_allowed=lambda _: False)
        prompts = []
        async def stream(messages):
            prompts.append(messages[0]["content"])
            if len(prompts) == 2:
                self.policy.restrict("single", 2, "deny_model")
                self.assertTrue(self.chat.delete_by_id(2))
            yield "Done."
        with patch.object(delivery, "get_provider", return_value=NS(stream_chat=stream)), \
             patch.object(delivery.broadcast, "push", AsyncMock()), patch.object(delivery.broadcast, "push_all", AsyncMock()):
            for active, status in ((True, "completed"), (True, "skipped"), (False, "completed")):
                self.assertEqual("cobalt-741" in self.chat_prompt(), active)
                self.assertEqual("cobalt-741" in await self.reflection_prompt(), active)
                result = await delivery.run_daily_report(runtime, "fixture", "Outline", lambda: True)
                self.assertEqual(result, status)
                self.assertEqual("cobalt-741" in prompts[-1], active)

    async def test_preview_cap(self):
        self.m._cfg.update(v3_max_requests=1)
        self.turn("Line", at(2))
        self.turn("Circle", at(3))
        self.assertEqual(await self.tick(), "completed")
        a, b = diary.preview(self.app, self.session, self.m, "2092-02-02", "2092-02-03")["items"]
        self.assertFalse(a["can_generate"])
        self.assertEqual(a["reason"], "request_limit")
        self.assertTrue(b["can_generate"])

    def recall(self, query, *source_days):
        from src.memory.recall_service import journal_context
        return journal_context(NS(session=self.session, extras={}, user_msg=query, _memory_source_days=source_days), self.m)

    def test_recent_days_are_complete_and_older_snippets_are_separate(self):
        self.m._cfg.update(recall_budget=1, diary_older_limit=1)
        for n in range(1, 10):
            self.m.day_store.add_summary(f"2092-02-{n:02}", f"Prism {n}。Full text {n}。")
        with patch("time.time",return_value=at(9,8)):
            text = self.recall("Prism")
            for n in range(5,9):
                self.assertEqual(text.count(f"Prism {n}。Full text {n}。"),1)
            self.assertNotIn("Prism 4。",text)
            self.assertNotIn("Prism 1。",text)
            linked = self.recall("Unrelated", "2092-02-01")
            self.assertIn("Prism 1。Full text 1。", linked)
            self.assertNotIn("Prism 9",text)
            self.m._cfg.update(diary_recent_days=2,diary_older_limit=0)
            self.m.day_store.invalidate(["2092-02-07"])
            text = self.recall("Unrelated")
            self.assertIn("Full text 8。",text)
            self.assertNotIn("Full text 7。",text)
            self.assertNotIn("Full text 6。",text)
            self.m._cfg["diary_recent_days"]=0
            self.assertFalse(self.recall("Prism"))

    @patch("time.time", return_value=at(22))
    async def test_imported_days_in_mixed_journal(self, _clock):
        for n in range(1, 8):
            self.m.day_store.add_summary(f"2092-02-0{n}", f"Prism {n}")
        before = Path(self.m.day_store._path).read_bytes()
        self.turn("Circle", at(8))
        self.assertEqual(await self.tick(at(9)), "completed")
        self.assertEqual(diary.list_days(self.m)["total"], 8)
        row = diary.get_day(self.m, "2092-02-02")
        self.assertEqual((row["legacy"], row["summary"], row["sources"]), (True, "", []))
        self.assertIn("Prism 2", self.recall("Unrelated", "2092-02-02"))
        self.m._cfg["recall_budget"] = 1
        self.assertIn("Prism", self.recall("Prism", "2092-02-02"))
        self.m._cfg["recall_budget"] = 384
        self.policy.restrict("single", 1, "no_record")
        self.assertFalse(self.recall("Prism", "2092-02-02"))
        self.assertEqual(Path(self.m.day_store._path).read_bytes(), before)

    async def test_preview_history_and_page_settings(self):
        with patch("time.time", return_value=at(1)):
            self.chat.append("user", "Hexagon")
        self.turn("Arc", at(1, 2))
        day = "2092-02-01"
        def preview():
            return diary.preview(self.app, self.session, self.m, day, day)["items"][0]
        self.m._cfg.update(day_summary_max_messages=1, day_summary_max_conv_chars=10)
        self.assertEqual(preview()["pages"], 2)
        self.m._cfg.update(day_summary_max_messages=10, day_summary_max_conv_chars=3)
        self.assertEqual(preview()["pages"], 4)
        self.m._cfg["day_summary_max_conv_chars"] = 10
        self.assertEqual(preview()["pages"], 1)
        self.fake.assert_not_awaited()

    async def test_range_revision_is_per_day(self):
        from src.memory.v3 import management
        for day in (2, 3):
            self.turn("Shape", at(day))
        items = diary.preview(self.app, self.session, self.m, "2092-02-02", "2092-02-03")["items"]
        for item in items:
            day = item["date"]
            result = await diary.process(self.app, self.session, self.m, ledger=self.ledger,
                                         date=day, revision=item["revision"])
            self.assertEqual(result["status"], "completed")
            detail = management.day_item(self.m, diary.get_day(self.m, day))
            self.assertEqual(detail["revision"],
                             diary.preview(self.app, self.session, self.m, day, day)["items"][0]["revision"])
            self.assertEqual(detail, management.day_item(self.m, management.days(self.m)[0]))

    async def test_message_delete_does_not_revive_import(self):
        day = "2092-02-02"
        mid = self.turn("Sector", at(2))
        self.m.day_store.add_summary(day, "Prior sketch")
        item = diary.preview(self.app, self.session, self.m, day, day)["items"][0]
        result = await diary.process(self.app, self.session, self.m, ledger=self.ledger,
                                     date=day, revision=item["revision"], overwrite=True)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(self.chat.delete_by_id(mid))
        self.assertEqual(diary.get_day(self.m, day)["status"], "completed")
        self.assertNotIn("Prior sketch", self.recall("Unrelated", day))
        self.policy.restrict("single", mid, "deny_model")
        self.assertFalse(self.recall("Unrelated", day))
        self.assertEqual(diary.get_day(self.m, day)["status"], "withdrawn")
        self.assertFalse(diary.preview(self.app, self.session, self.m, day, day)["items"][0]["can_generate"])

    async def test_manual_legacy_input_budget_and_masks(self):
        day = "2092-02-02"
        with patch("time.time", return_value=at(2)):
            mid = self.chat.append("user", "Arc Grey Dot")
        self.policy.restrict("single", mid, "no_record", content="Arc Grey Dot", start=4, end=8)
        self.m._cfg.update(day_summary_max_messages=1, v3_max_requests=1)
        item = diary.preview(self.app, self.session, self.m, day, day)["items"][0]
        self.assertEqual((item["message_count"], item["pages"]), (1, 2))
        for limit, expected in ((1, "paused_budget"), (2, "completed")):
            self.m._cfg["v3_max_requests"] = limit
            result = await diary.process(self.app, self.session, self.m, ledger=self.ledger,
                                         date=day, revision=item["revision"])
            self.assertEqual(result["status"], expected)
        self.assertEqual(self.fake.await_count, 2)
        self.assertNotIn("Grey", str(self.fake.await_args_list))

    async def test_manual_one_day_includes_reply_across_midnight(self):
        self.turn("Octagon", at(2, 23), at(3))
        day = "2092-02-03"
        row = diary.preview(self.app, self.session, self.m, day, day)["items"][0]
        self.assertEqual((row["user_count"], row["assistant_count"]), (0, 1))

    @patch("time.time", return_value=at(22))
    async def test_unrelated_expiry_forgotten_and_missing_fact_evidence_do_not_hide_diary(self, _clock):
        from src.memory.long_term_store import LongTermFact
        from src.memory.v3 import management
        from src.memory.v3.store import save_facts
        days = ["2092-02-02", "2092-02-03", "2092-02-04", "2092-02-05"]
        for day, label in zip(days, ("Crystal", "Mosaic", "Spiral", "Lattice")):
            self.m.day_store.add_summary(day, label)
        self.m.day_store.invalidate([days[2]])
        def refs(n):
            return [dict(timestamp=at(n, 12), source="single", id=i) for i in (501, 502)]
        with self.m.facts.transaction() as db:
            save_facts(db, [
                LongTermFact("Timer", evidence=refs(2), expires_at=1),
                LongTermFact("Unknown", evidence=refs(3), archived=True, archive_reason="source_changed"),
                LongTermFact("Removed", evidence=refs(5), archived=True, archive_reason="forgotten"),
            ])
        rows = {r["date"]: management.day_item(self.m, r) for r in management.days(self.m)}
        self.assertEqual(rows[days[0]]["diary"], "Crystal")
        self.assertIn("Crystal", self.recall("Unrelated", days[0]))
        self.assertEqual(rows[days[1]]["diary"], "Mosaic")
        self.assertEqual(rows[days[1]]["sources"], [])
        self.assertIn("Mosaic", self.recall("Unrelated", days[1]))
        self.assertNotIn("Mosaic", self.recall("你还记得 2 月 3 日写了什么吗？"))
        self.assertNotIn("Mosaic", self.recall("2091年2月3日的随记"))
        self.assertEqual([r["date"] for r in diary.prompt_rows(self.m)], days[:2]+days[3:])
        self.assertIn("Lattice", self.recall("Unrelated", days[3]))
        for day in days[2:3]:
            self.assertEqual(rows[day]["status"], "withdrawn")
            self.assertIsNone(rows[day]["diary"])
        self.policy.restrict("single", 501, "deleted")
        self.assertIsNone(diary.get_day(self.m, days[1])["diary"])

    @patch("time.time", return_value=at(22))
    async def test_import_authority_change_blocks_even_linked_note(self, _clock):
        from src.memory.long_term_store import LongTermFact
        from src.memory.v3.store import save_facts
        day = "2092-02-02"
        fact = LongTermFact("Pattern")
        with self.m.facts.transaction() as db:
            save_facts(db, [fact])
        self.m.day_store.add_summary(day, "Canvas", experience_ids=[fact.id])
        self.assertIn("Canvas", self.recall("Unrelated", day))
        self.policy.restrict("single", 101, "no_record")
        self.assertIsNone(diary.get_day(self.m, day)["diary"])
        self.assertFalse(self.recall("Unrelated", day))

    @patch("time.time", return_value=at(22))
    async def test_manual_api(self, _clock):
        from fastapi import FastAPI
        from src.api.v3_diary import router
        from src.api.memory_v3 import router as center
        from src.memory.v3.api_guard import HEADER, version_key
        app = FastAPI()
        app.include_router(router)
        app.include_router(center)
        app.state = self.app.state
        app.state.session_manager.get_by_id = lambda pid: self.session
        self.enterContext(patch.object(host, "_ledger", return_value=self.ledger))
        client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost/memory/fixture/v3/diary/",
            headers={HEADER: version_key(self.m.engine_version)}))
        day = "2092-02-02"
        self.turn("Arc", at(2), at(2, 2))
        self.m.day_store.add_summary(day, "Prism")
        async def preview():
            response = await client.post("preview", json=dict(start=day, end="2092-02-03"))
            self.assertEqual(response.status_code, 200, response.text)
            a, b = response.json()["items"]
            self.assertEqual((a["message_count"], a["assistant_count"], b["message_count"]), (2, 1, 0))
            return dict(date=day, revision=a["revision"])
        body = await preview()
        path = "/memory/fixture/v3/days"
        for route in (path, path + "/" + day):
            response = await client.get("http://localhost" + route)
            self.assertEqual(response.status_code, 200, response.text)
            row = response.json()["items"][0] if route == path else response.json()
            self.assertEqual((row["revision"], row["legacy"], row["sources"]), (body["revision"], True, []))
        self.assertEqual((await client.post("generate", json=body)).status_code, 409)
        self.fake.assert_not_awaited()
        self.fake.side_effect = [BudgetDenied(), "Triangle"]
        for status in ("paused_budget", "completed"):
            response = await client.post("generate", json=dict(await preview(), overwrite=True))
            self.assertEqual(response.json().get("status"), status, response.text)
            if status == "paused_budget":
                self.assertIn("Prism", self.recall("Prism", "2092-02-02"))
        self.assertEqual(diary.list_days(self.m)["total"], 1)
        self.assertIn("Triangle", self.recall("Triangle", "2092-02-02"))
        self.assertEqual((await client.post("delete", json=body)).status_code, 409)
        fresh = (await client.get("http://localhost" + path + "/" + day)).json()
        delete = dict(date=day, revision=fresh["revision"])
        self.assertEqual((await client.post("delete", json=delete)).json()["status"], "deleted")
        self.assertFalse(diary.list_days(self.m)["items"])
        self.assertFalse(self.recall("Prism", "2092-02-02"))
        self.assertEqual(self.m.day_store.get_all()[0]["summary"], "Prism")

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
        self.assertEqual(diary.list_days(self.m, 0, 1)["items"][0]["date"], "2092-02-03")
        self.assertEqual(diary.list_days(self.m, 2, 1)["items"][0]["date"], "2092-02-01")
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

    async def test_activity_counts_unique_messages_and_ase_diary(self):
        from src.memory.recall_service import journal_context
        for d in (2, 3):
            self.turn("Paper", at(d))
            self.assertEqual(await self.tick(at(d+1)), "completed")
        self.turn("Pigment", at(4), at(4, 2))
        self.assertEqual(await self.tick(at(5)), "completed")
        self.assertIn("今天聊了 2 条", self.fake.await_args.kwargs["prompt"])
        self.assertEqual(1, diary._message_count([dict(source="single", id=7, start_char=i) for i in (0, 42)]))
        ctx = NS(session=self.session, extras={"app": self.app, "ase_grounded_topics": True})
        with patch("time.time", return_value=at(5)):
            text = journal_context(ctx, self.m)
            self.assertIn("Blue circle", text)
            self.assertNotIn("Blue circle", journal_context(
                NS(session=self.session, extras={**ctx.extras, "current_group_id":"room"}), self.m))
            self.policy.restrict("single", 1, "deny_model")
            self.assertNotIn("2092-02-02", journal_context(ctx, self.m))

    async def test_daily_prompt_editor_reaches_generation(self):
        self.app.state.config.memory = {"task_prompts": {"day_summary_prompt": "Prior global"}}
        self.card["memory_config"]["v3_prompts"] = {"daily_summary": {"zh":"Local diary", "en":"Local diary"}}
        self.turn("Ink", at(2))
        self.fake.return_value = "Blue."
        self.assertEqual(await self.tick(), "completed")
        prompt = self.fake.await_args.kwargs["system"]
        self.assertIn("Local diary",prompt)
        self.assertNotIn("Prior global",prompt)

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

    async def test_independent_daily_summaries_survive_an_earlier_withdrawal(self):
        first = self.turn("Prepare paper", at(2))
        for d, item in [(2, "paper"), (3, "brush"), (4, "ink")]:
            if d != 2:
                self.turn(item, at(d))
            self.fake.return_value = json.dumps({"summary": item, "diary": "A note" if d == 3 else ""})
            self.assertEqual(await self.tick(at(d+1)), "completed")
        self.policy.restrict("single", first, "deny_model")
        self.assertEqual(diary.get_day(self.m, "2092-02-02")["status"], "withdrawn")
        self.assertEqual(diary.get_day(self.m, "2092-02-03")["diary"], "A note")
        last = diary.get_day(self.m, "2092-02-04")
        self.assertEqual(last["summary"], "ink")
        self.assertIsNone(last["diary"])
        self.assertEqual(self.fake.await_count, 3)

    async def test_reflections_share_the_daily_pages_once(self):
        self.m._cfg.update(reflection_history_enabled=True, day_summary_max_conv_chars=720)
        self.turn("Glaze", at(2))
        for i in range(22):
            self.m.reflections.append(f"idea-{i:02d}", at(2, 2, i))
        self.m.reflections.append("slip " * 180 + "last thought", at(2, 3))
        self.m.reflections.append("another day", at(3, 6))
        self.fake.return_value = json.dumps({"summary":"Glaze", "diary":"Clay"})
        self.assertEqual(await self.tick(), "completed")
        sent = [call.kwargs["prompt"] for call in self.fake.await_args_list]
        self.assertGreater(len(sent), 1)
        for word in ("idea-00", "idea-21", "last thought"):
            self.assertEqual(sum(word in text for text in sent), 1)
        self.assertNotIn("another day", str(sent))
        self.assertEqual(diary.get_day(self.m, "2092-02-02")["diary"], "Clay")

    async def test_private_thoughts_are_scoped_to_their_own_day(self):
        self.m._cfg["reflection_history_enabled"] = True
        self.turn("Fold a crane", at(2))
        self.m.reflections.append("I kept the first fold", at(2, 3))
        self.m.reflections.append("Later", at(4))
        self.fake.return_value = "A note about paper"
        self.assertEqual(await self.tick(), "completed")
        first = self.fake.await_args.kwargs["prompt"]
        self.assertIn("I kept the first fold", first)
        self.assertNotIn("Later", first)
        self.turn("Choose ink", at(3))
        self.assertEqual(await self.tick(at(4)), "completed")
        self.assertNotIn("A note about paper", self.fake.await_args.kwargs["prompt"])
        self.m._cfg["reflection_history_enabled"] = False
        self.assertEqual([record["date"] for record in diary.prompt_rows(self.m)], ["2092-02-03"])

    async def test_checkpoint_from_before_paged_reflections_keeps_paid_prefix(self):
        self.m._cfg.update(v3_page_chars=4, reflection_history_enabled=True)
        self.turn("ABCDEFGH", at(2))
        self.m.reflections.append("Idea", at(2, 2))
        day = "2092-02-02"
        with self.m.facts.transaction() as db:
            starts = diary._settings(db)
        _, entries = next(diary._sources(self.m, self.session, self.app, self.card, starts, at(3), set()))
        refs = [page["refs"] for page in diary._pages(self.m, entries)]
        template = diary._hash(["private-entry-v2"])
        signature = diary._hash([template, starts, refs])
        with self.m.facts.transaction() as db:
            db.execute("""INSERT INTO v3_days(date, status, updated, template, fingerprint, refs, parts)
                VALUES(?, 'paused_budget', ?, ?, ?, ?, ?)""",
                (day, at(3), template, signature, json.dumps(sum(refs, [])), '[{"diary":"Earlier draft"}]'))
        self.assertEqual(await self.tick(at(4)), "completed")
        prompts = [c.kwargs["prompt"] for c in self.fake.await_args_list]
        self.assertIn("Earlier draft", prompts[0])
        self.assertNotIn("ABCD", str(prompts))
        self.assertIn("EFGH", prompts[0])
        self.assertIn("Idea", prompts[-1])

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
        self.assertIn("I saw Letters.", calls[2]["prompt"])
        from src.config.prompt_loader import get_prompt
        self.assertTrue(calls[2]["prompt"].endswith(get_prompt("memory_v3.day_end")))
        self.assertEqual(diary.prompt_rows(self.m)[0]["diary"], "I saw Digits.")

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
        with patch.object(host, "_ledger", return_value=self.ledger):
            item, = diary.preview(self.app, self.session, self.m, "2092-02-02", "2092-02-02")["items"]
            self.assertEqual((item["can_generate"], item["calls"], item["reason"]), (False, 1, "daily_calls"))
        row, = self.ledger.rows()
        self.assertEqual((row["purpose"], row["cost"], row["state"]), ("diary", 90, "settled"))
        with patch.object(specialist, "generate", self.generate):
            billing_day = "2092-02-04"
            with patch.object(host, "_ledger", return_value=self.ledger):
                item, = diary.preview(self.app, self.session, self.m, "2092-02-02", "2092-02-02")["items"]
                self.assertTrue(item["can_generate"])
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
        self.assertEqual(diary.prompt_rows(self.m)[0]["diary"], "I saw End.")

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

    async def test_group_material_stays_on_the_group_day(self):
        from src.core.group_manager import GroupManager
        groups = GroupManager(storage_root=Path(self.session.storage_root).parents[1])
        self.app.state.group_manager = groups
        gid = groups.create_group("print", [dict(profile_id=k, name=k)
                                             for k in ("fixture", "second")])["group_id"]
        store = groups.get_conversation_store(gid)
        self.addCleanup(store.close)
        turn = TurnLedger(store).accept("group:" + gid, [self.turns.instance], "ink", {"text": "ink"})
        with patch("time.time", return_value=at(2)):
            store.append("user", "ink", turn=turn)
            turn.finish("completed")
        # A group entry must not become a dependency of a later private day.
        self.fake.return_value = "x" * 2401
        self.assertEqual(await self.tick(at(3)), "completed")
        self.fake.return_value = "Fresh paper"
        self.turn("Roll", at(3))
        self.assertEqual(await self.tick(at(4)), "completed")
        self.turn("Press", at(4), at(4, 2))
        self.fake.return_value = "Busy press"
        self.assertEqual(await self.tick(at(5)), "completed")
        self.assertIn("今天聊了 2 条", self.fake.await_args.kwargs["prompt"])
        self.assertNotIn("x" * 2401, self.fake.await_args.kwargs["prompt"])
        self.assertNotIn("Fresh paper", self.fake.await_args.kwargs["prompt"])
        self.assertIn("Busy press", str(diary.prompt_rows(self.m)))
        private = diary.prompt_rows(self.m, single_only=True)
        self.assertIn("Fresh paper", str(private))
        self.assertNotIn("x" * 2401, str(private))
        self.assertIn("Busy press", str(private))
        self.m._cfg["group_chat_merge_into_history"] = False
        self.assertEqual("withdrawn", diary.get_day(self.m, "2092-02-02")["status"])
        self.assertEqual("completed", diary.get_day(self.m, "2092-02-04")["status"])
        self.assertEqual("completed", diary.get_day(self.m, "2092-02-03")["status"])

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
        self.assertIn(get_prompt("memory_v3.day_record").strip(), args["system"])
        self.assertNotIn(get_prompt("memory.day_plain_output").strip(), args["system"])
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
