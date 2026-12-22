import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import test_v3_api
import test_v3_organize
from src.memory.memory_manager import MemoryManager
from src.memory.v3 import classification, organize
from src.memory.v3.budget import BudgetLedger, Limits
from src.memory.v3 import host, specialist, topics
from src.memory.source_guard import revoke
from src.memory.source_policy import SourcePolicy


class Classification(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_v3_api.CenterTests.asyncSetUp
    seed = test_v3_api.CenterTests.seed
    call = test_v3_api.CenterTests.call
    write = test_v3_api.CenterTests.write

    async def test_edit(self):
        self.configure()
        f = self.seed("Life", "Morning run")
        path = "facts/" + f.id
        item = await self.call(path)
        data = self.write(item, topic_revision=item["topic_revision"], primary="Sport", related=["Nutrition"])
        result = await self.call(path+"/membership", data)
        self.assertEqual(await self.call(path+"/membership", data), result)
        changed = await self.call(path)
        self.assertEqual(changed["topics"], ["Sport", "Nutrition"])
        self.assertEqual(item["revision"], changed["revision"])
        entries = {e["name"]: e for e in (await self.call("topics"))["items"]}
        self.assertEqual(set(entries), {"Sport", "Nutrition"})
        for entry in entries.values():
            timeline = await self.call("topics/"+entry["id"]+"/timeline")
            self.assertEqual([row["id"] for row in timeline["items"]], [f.id])
        a, b = entries["Sport"], entries["Nutrition"]
        preview = await self.call("topics/"+a["id"]+"/merge/preview", dict(
            expected_revision=a["revision"], target_id=b["id"], target_revision=b["revision"]))
        change, = preview["changes"]
        self.assertEqual((change["source"]["primary"], change["destination"]["related"], change["duplicates"]),
                         (1, 1, 1))
        await self.call(path+"/membership", self.write(item, topic_revision=item["topic_revision"],
                                                       primary="Stale"), code=409)
        plan = await self.call("classification")
        self.assertEqual(plan["locked"], 1)
        await self.call("classification/undo", self.write(plan))
        self.assertEqual((await self.call(path))["topics"], ["Life"])

    def configure(self):
        self.enterContext(patch.object(host, "_profile", return_value=dict(display_name="Fixture")))
        self.app.state.config = SimpleNamespace(get_llm_preset=lambda k: dict(
            model="memory", type="openai_compat", base_url="https://fixture.invalid/v1", api_key="fixture"))
        self.m._cfg["extraction_llm_preset"] = "memory"
        self.enterContext(patch.object(host, "_ledger", return_value=object()))
        return self.enterContext(patch.object(specialist, "generate", return_value='{"groups":{"Sport":[1]}}'))

    async def test_stage_apply_undo(self):
        model = self.configure()
        f = self.seed("Life", "Morning run")
        self.seed("Gone", "Excluded", forgotten=True)
        path = "facts/" + f.id
        plan = await self.call("classification")
        self.assertEqual(plan["pending"], 1)
        await self.call("classification/generate", self.write(plan))
        ready = await self.call("classification")
        self.assertTrue(ready["ready"], ready)
        self.assertEqual((await self.call(path))["topics"], ["Life"])
        await self.call("classification/apply", self.write(ready))
        self.assertEqual((await self.call(path))["topics"], ["Sport"])
        await self.call("classification/undo", self.write(await self.call("classification")))
        self.assertEqual((await self.call(path))["topics"], ["Life"])
        model.assert_awaited_once()

    async def test_revocation_hides_preview_and_blocks_apply(self):
        self.configure()
        self.seed("A", "Sensitive text")
        await self.call("classification/generate", self.write(await self.call("classification")))
        ready = await self.call("classification")
        revoke(self.registry.root)
        await self.call("classification/apply", self.write(ready), code=409)
        stale = await self.call("classification")
        self.assertTrue(stale["stale"])
        self.assertNotIn("Sensitive text", json.dumps(stale))
        await self.call("classification/cancel", self.write(stale))
        self.assertFalse((await self.call("classification"))["saved"])

    async def test_no_record_during_send_invalidates_result(self):
        model = self.configure()
        fact = self.seed("Start", "Sensitive")
        plan = await self.call("classification")

        async def revoke_page(*args, **kwargs):
            SourcePolicy.for_session(self.session).restrict("single", fact.evidence[0]["id"], "no_record")
            return '{"groups":{"Hidden":[1]}}'

        model.side_effect = revoke_page
        await self.call("classification/generate", self.write(plan), code=409)
        current = await self.call("classification")
        self.assertEqual(current["total"], 0)
        self.assertNotIn("Sensitive", json.dumps(current))
        self.assertFalse(current["saved"])
        model.assert_awaited_once()

    async def test_partial_then_resume_and_atomic_rollback(self):
        model = self.configure()
        a = self.seed("A", "First")
        b = self.seed("B", "Second")
        def snapshot():
            with self.m.facts._connection(write=False) as db:
                return [list(map(tuple, db.execute("SELECT * FROM "+table))) for table in
                        ("v3_facts","topic","topic_member","topic_digest","v3_fact_state")]
        old = snapshot()
        data = self.write(await self.call("classification"))
        receipt = await self.call("classification/generate", data)
        self.assertEqual(receipt["reason"], "partial_assignment")
        self.assertEqual(receipt, await self.call("classification/generate", data))
        model.assert_awaited_once()
        pending = await self.call("classification")
        self.assertEqual(pending["pending"], 1)
        await self.call("classification/generate", self.write(pending))
        self.assertEqual(len(json.loads(model.await_args.kwargs["prompt"])["facts"]), 1)
        self.assertEqual(old, snapshot())
        ready = await self.call("classification")
        self.assertEqual(ready["combined"], [dict(destination="Sport", sources=["A", "B"])])
        original = topics.assign
        def fail(db, fact, *args):
            if fact.id == b.id:
                raise ValueError("interrupted")
            return original(db, fact, *args)
        with patch.object(topics, "assign", fail):
            await self.call("classification/apply", self.write(ready), code=422)
        self.assertEqual(old, snapshot())
        self.assertEqual(await self.call("classification"), ready)
        await self.call("classification/apply", self.write(ready))
        self.assertEqual(old[0], snapshot()[0])
        path = "facts/" + a.id
        item = await self.call(path)
        undo = await self.call("classification")
        await self.call(path+"/membership", self.write(item, topic_revision=item["topic_revision"], primary="Manual"))
        await self.call("classification/undo", self.write(undo), code=409)
        self.assertEqual((await self.call(path))["topics"], ["Manual"])

    async def test_clear_related_and_reject_hidden(self):
        self.configure()
        self.seed("Hidden", "Gone", forgotten=True)
        f = self.seed("Primary", "Visible")
        path = "facts/"+f.id
        async def edit(code=200, **kw):
            item = await self.call(path)
            await self.call(path+"/membership", self.write(item, topic_revision=item["topic_revision"], **kw), code)
        await edit(403, primary="Hidden")
        await edit(related=["Secondary"])
        await edit(primary="Another")
        self.assertEqual((await self.call(path))["topics"], ["Another", "Secondary"])
        await edit(related=[])
        item = await self.call(path)
        self.assertEqual(item["topics"], ["Another"])
        await self.call(path+"/correct", self.write(item, content="New text"))
        self.assertEqual((await self.call(path))["topics"], ["Another"])

    async def test_model_change_and_manual_lock(self):
        model = self.configure()
        f = self.seed("Old", "Keep")
        self.seed("Other", "Move")
        path = "facts/"+f.id
        item = await self.call(path)
        await self.call(path+"/membership", self.write(item, topic_revision=item["topic_revision"], primary="Manual"))
        plan = await self.call("classification")
        self.assertEqual((plan["total"], plan["pending"], plan["locked"]), (2, 1, 1))
        await self.call("classification/generate", self.write(plan))
        self.assertEqual([i["content"] for i in json.loads(model.await_args.kwargs["prompt"])["facts"]], ["Move"])
        ready = await self.call("classification")
        self.m._cfg["v3_max_requests"] = 3
        await self.call("classification/apply", self.write(ready), code=409)
        self.assertTrue((await self.call("classification"))["stale"])
        self.assertEqual((await self.call(path))["topics"], ["Manual"])

    async def test_budget_and_no_active(self):
        model = self.configure()
        plan = await self.call("classification")
        self.assertFalse(plan["can_generate"])
        await self.call("classification/generate", self.write(plan), code=409)
        model.assert_not_awaited()
        self.seed("Start", "Long record")
        self.m._cfg["v3_page_chars"] = 2
        too_small = await self.call("classification")
        self.assertEqual(too_small["reason"], "page_capacity")
        await self.call("classification/generate", self.write(too_small))
        model.assert_not_awaited()


class OfflineDraft(unittest.IsolatedAsyncioTestCase):
    setUp = test_v3_organize.Organize.setUp
    migrate = test_v3_organize.Organize.migrate
    click = test_v3_organize.Organize.click
    snapshot = test_v3_organize.Organize.snapshot

    def draft(self):
        return classification.Draft(self.app, self.session, self.m)

    async def test_resume_reopened_store_and_real_ledger(self):
        self.migrate(41)
        self.m._cfg["v3_max_requests"] = 1
        before = self.snapshot()
        first = await self.click(draft=self.draft())
        self.assertEqual((first["reason"], first["covered"], first["pending"]), ("max_requests", 40, 1))
        config = dict(self.m._cfg)
        self.m.shutdown()
        self.m = MemoryManager("fixture", str(self.root), config)
        self.addCleanup(self.m.shutdown)
        self.app.state.memory_managers["fixture"] = self.m
        resumed = await self.click(draft=self.draft())
        self.assertEqual((resumed["status"], resumed["requests"]), ("completed", 1))
        self.assertEqual((await self.click(draft=self.draft()))["requests"], 0)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual([r["state"] for r in self.ledger.rows()], ["settled", "settled"])
        self.assertEqual([len(json.loads(p[-1]["content"])["facts"]) for p in self.sent], [40, 1])
        self.assertEqual(before, self.snapshot())
        self.assertEqual(organize.status(self.m)["pending"], 41)

    async def test_unsent_and_unknown_do_not_retry(self):
        self.migrate(2)
        ledger = self.ledger
        self.ledger = BudgetLedger(self.root / "limited.db", Limits(global_calls=0))
        result = await self.click(draft=self.draft())
        self.assertEqual((result["reason"], result["sent"], self.sent), ("daily_calls", False, []))
        self.ledger = ledger

        def timeout(page):
            raise httpx.ReadTimeout("secret")
        self.reply = timeout
        result = await self.click(draft=self.draft())
        self.assertEqual((result["reason"], result["sent"]), ("unknown_outcome", True))
        self.assertNotIn("secret", str(result))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.draft().todo), 2)

    async def test_legacy_payload_and_grants_unchanged(self):
        self.migrate(3)
        before = self.snapshot()
        result = await self.click()
        self.assertEqual(result["status"], "completed")
        after = self.snapshot()
        self.assertEqual(before[0], after[0])
        self.assertEqual(before[2], after[2])
        self.assertEqual(len(self.draft().todo), 3)
