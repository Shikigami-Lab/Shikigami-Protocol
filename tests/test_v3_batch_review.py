"""Offline owner and timer checks against one synthetic generation."""
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import json
import httpx
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import test_v3_api as fixture
from src.core import daily_memory_job as daily
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import host, specialist
from src.memory.v3.budget import BudgetDenied, BudgetLedger, Limits


class ReviewTests(IsolatedAsyncioTestCase):
    seed = fixture.CenterTests.seed
    call = fixture.CenterTests.call
    write = fixture.CenterTests.write

    async def asyncSetUp(self):
        await fixture.CenterTests.asyncSetUp(self)
        from src.api import v3_maintenance
        self.app.include_router(v3_maintenance.router)
        self.m._cfg.update(curation_batch_size=2, curation_interval_days=3,
                           curation_active_limit=1, curation_run_at_hour=9, curation_run_at_minute=0,
                           v3_allow_forget=False, v3_auto_enabled=False)
        self.a = self.seed("Tiles", "Matte sample")
        self.b = self.seed("Tiles", "Satin sample")
        self.generate = specialist.generate
        self.send = self.enterContext(patch.object(specialist, "generate", side_effect=self.respond))

    async def respond(self, *args, prompt, valid, **kwargs):
        self.assertTrue(valid())
        return json.dumps(dict(items=[dict(id=r["id"], action="archive", reason="redundant")
                                      for r in json.loads(prompt)["records"]]))

    async def preview(self, **kwargs):
        old = await self.call("maintenance/old")
        return await self.call("maintenance/review", self.write(old, **kwargs))

    async def test_override_reaches_review_and_invalidates_old_selection(self):
        self.m._cfg["v3_prompts"] = {"review":{"zh":"Review amber","en":"Review amber"}}
        result = await self.preview()
        self.assertIn("Review amber",self.send.await_args.kwargs["system"])
        self.m._cfg["v3_prompts"]["review"] = "Other policy"
        await self.call("maintenance/apply",self.write(result, review_id=result["review_id"],
                                                       fact_ids=[self.a.id]),409)

    async def test_selection_history_and_undo(self):
        view = await self.preview()
        self.assertEqual("preview", view["status"])
        self.assertEqual(2, (await self.call("maintenance/old"))["total"])
        cmd = self.write(view, review_id=view["review_id"], fact_ids=[self.a.id])
        result = await self.call("maintenance/apply", cmd)
        self.assertEqual([self.a.id], result["changed_ids"])
        row, = (await self.call("maintenance/history"))["items"]
        self.assertEqual("applied", row["status"])
        detail = await self.call("maintenance/history/" + row["review_id"])
        self.assertEqual({self.a.id, self.b.id}, {d["id"] for d in detail["items"]})
        self.assertEqual([self.b.id], [x["id"] for x in (await self.call("maintenance/old"))["items"]])
        path = "jobs/" + row["job_id"]
        job = await self.call(path)
        plan = await self.call(path + "/undo/preview", dict(expected_revision=job["revision"]))
        await self.call(path + "/undo", self.write(job, signature=plan["signature"]))
        restored = self.m.facts.get_by_id(self.a.id)
        self.assertTrue(restored.is_active() and restored.curation_protected)
        self.assertEqual(1, (await self.call("maintenance/old"))["total"])

    async def test_actual_ledger_caps_mock_transport_and_keep_cannot_be_applied(self):
        ledger = BudgetLedger(Path(self.m._storage_root) / "test.sqlite3",
                              Limits(profile_calls=1), strict=False)
        cfg = SimpleNamespace(memory={}, get_active_llm_preset=lambda: dict(
            model="fake", base_url="https://example.invalid/v1", api_key="dummy"))
        self.app.state.config = cfg
        sent = []

        def capture(request):
            sent.append(json.loads(request.content)["messages"][-1]["content"])
            reply = json.dumps(dict(items=[dict(id=1, action="keep", reason="useful")]))
            return httpx.Response(200, json={"choices": [{"message": {"content": reply}}],
                                             "usage": {"prompt_tokens": 25, "completion_tokens": 9}})

        async def generate(*args, **kwargs):
            return await self.generate(*args, **kwargs, ledger=ledger, transport=httpx.MockTransport(capture))

        self.send.side_effect = generate
        view = await self.preview(fact_ids=[self.b.id])
        self.assertEqual("preview", view["status"])
        await self.call("maintenance/apply", self.write(view, review_id=view["review_id"],
                                                       fact_ids=[self.b.id]), code=409)
        self.assertEqual("paused_budget", (await self.preview())["status"])
        self.assertEqual(1, len(sent))
        self.assertNotIn(self.a.content, sent[0])
        self.assertIn(self.b.content, sent[0])
        self.assertEqual(1, json.loads(sent[0])["capacity"]["excess"])

    async def test_changed_configuration_during_send_discards_response(self):
        async def mutate(*args, **kwargs):
            reply = await self.respond(*args, **kwargs)
            self.m._cfg["curation_active_limit"] += 1
            return reply
        self.send.side_effect = mutate
        old = await self.call("maintenance/old")
        await self.call("maintenance/review", self.write(old), code=409)
        self.assertEqual("conflict", (await self.call("maintenance/history"))["items"][0]["status"])
        self.assertFalse(any(x["reviewed"] for x in (await self.call("maintenance/old"))["items"]))

    async def test_revoke_after_preview_invalidates_entire_batch(self):
        view = await self.preview()
        SourcePolicy.for_session(self.session).restrict("single", self.a.evidence[0]["id"], "no_record")
        await self.call("maintenance/apply", self.write(view, review_id=view["review_id"],
                                                       fact_ids=[self.b.id]), code=409)
        detail = await self.call("maintenance/history/" + view["review_id"])
        self.assertNotIn(self.a.content, str(detail))
        self.assertFalse(self.m.facts.get_by_id(self.b.id).archived)

    async def test_budget_denial_and_invalid_response(self):
        self.send.side_effect = BudgetDenied("cap")
        self.assertEqual("paused_budget", (await self.preview())["status"])
        self.send.side_effect = None
        self.send.return_value = '{"items":[]}'
        self.assertEqual("failed", (await self.preview())["status"])
        self.assertEqual(2, (await self.call("maintenance/old"))["total"])

    async def test_new_keep_supersedes_prior_archive_and_unchanged_versions_skip(self):
        first = await self.preview()
        self.send.side_effect = None
        self.send.return_value = json.dumps(dict(items=[dict(id=1, action="keep", reason="distinct")]))
        await self.preview(fact_ids=[self.a.id])
        await self.call("maintenance/apply", self.write(first, review_id=first["review_id"],
                                                       fact_ids=[self.a.id, self.b.id]), code=409)
        self.assertEqual("empty", (await self.preview())["status"])
        self.assertEqual(2, self.send.await_count)
        self.assertEqual(2, (await self.call("maintenance/old"))["total"])

    async def test_inflight_revocation_and_concurrent_review_do_not_commit(self):
        old = await self.call("maintenance/old")
        async def revoke(*args, **kwargs):
            await self.call("maintenance/review", self.write(old), code=409)
            SourcePolicy.for_session(self.session).restrict("single", self.a.evidence[0]["id"], "deleted")
            return json.dumps(dict(items=[dict(id=i, action="archive", reason="obsolete") for i in (1, 2)]))
        self.send.side_effect = revoke
        await self.call("maintenance/review", self.write(old), code=409)
        self.send.assert_awaited_once()
        self.assertFalse(self.m.facts.get_by_id(self.b.id).archived)
        self.assertFalse((await self.call("maintenance/old"))["items"][0]["reviewed"])

    async def test_independent_past_arrangement_can_leave_recall_without_marking_done(self):
        from src.memory.v3 import store
        with self.m.facts.transaction() as db:
            facts = store.load_facts(db)
            item = next(f for f in facts if f.id == self.a.id)
            item.kind = "event"
            item.event_status = "planned"
            item.timeline["id"] = "schedule"
            item.event_date = "2020-03-04"
            other = next(f for f in facts if f.id == self.b.id)
            other.pinned = True
            store.save_facts(db, facts)
        self.m._cfg.update(v3_allow_forget=True)
        await host.scheduled_review(self.app, self.session, self.m, datetime(2030, 2, 4, 9))
        with self.m.facts.transaction() as db:
            rows = {f.id: f for f in store.load_facts(db)}
        self.assertTrue(rows[self.a.id].archived)
        self.assertEqual(rows[self.a.id].event_status, "planned")
        self.assertFalse(rows[self.b.id].archived)

    async def test_timer_uses_clock_interval_batch_and_no_repeat(self):
        now = datetime(2030, 2, 4, 9)
        self.enterContext(patch.object(daily, "_get_manager_for_session", return_value=self.m))
        self.enterContext(patch.object(daily, "_run_v3_day"))
        self.enterContext(patch.object(host, "process"))
        async def tick(stamp):
            await daily._run_scheduled_curation(self.session, self.app, now=stamp)
        await tick(now)
        self.m._cfg.update(v3_allow_forget=True, curation_batch_size=1)
        await tick(now - timedelta(minutes=1))
        self.send.assert_not_awaited()
        await tick(now)
        self.assertEqual(1, (await self.call("maintenance/old"))["total"])
        await tick(now + timedelta(days=2))
        self.send.assert_awaited_once()
        await tick(now + timedelta(days=3))
        self.assertEqual(2, self.send.await_count)
        await tick(now + timedelta(days=6))
        self.assertEqual(2, self.send.await_count)
