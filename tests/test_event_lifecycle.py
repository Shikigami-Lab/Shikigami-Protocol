"""Synthetic integration cases. All data lives under TemporaryDirectory."""
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
import os

from src.agent.business_tools import call_business_tool
from src.memory.curation import MemoryCuration, CurationConflict
from src.memory.fact_operations import apply_operations
from src.memory.memory_manager import MemoryManager
from src.memory.timeline_query import timeline
from src.memory.conversation_store import ConversationStore
from src.memory.consolidation import render


class LifecycleTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, SHIKIGAMI_MEMORY_V2="1"))
        self.root = self.enterContext(TemporaryDirectory())
        self.conv = ConversationStore(self.root, 0)
        self.addCleanup(self.conv.close)
        self.manager = MemoryManager("demo", self.root, dict(enabled=True))
        self.store = self.manager.facts
        self.cur = MemoryCuration("demo", self.store)

    def put(self, text, key="new:1", target=None, day="2026-03-08", state="completed", **data):
        mid = self.conv.append("user", text)
        ref = f"single:{mid}"
        row = dict(id=mid, role="user", source="single", timestamp=mid, content=text)
        rev, cursors, facts = self.store.extraction_snapshot()
        op = dict(op="add", content=text, topic="craft", activity="firing", kind="event",
                  event_date=day, event_status=state, event_ref=key, evidence=[ref], **data)
        if target:
            op.update(op="update", fact_id=target.id)
        apply_operations(facts, [op], {ref:row}, list(facts), .5)
        self.assertTrue(self.store.apply_extraction(rev, facts, cursors))
        return self.store.get_by_id(target.id) if target else facts[-1]

    def query(self, **kw):
        return timeline(self.store.get_all(), "craft", "firing", **kw)

    async def test_sameday_repeat_correction_paging_restart_and_delete(self):
        def units(n):
            return [dict(name="pieces", value=n, unit="pcs")]
        f = self.put("Fired five pieces", metrics=units(5))
        g = self.put("Fired five pieces", metrics=units(5))
        self.assertNotEqual(f.timeline["id"], g.timeline["id"])
        self.put("Next session", state="planned", day="2026-03-09")
        self.put("No session", state="cancelled")
        q = self.query(limit=1)
        self.assertEqual((q["completed"],q["days"]), (2,1))
        self.assertEqual(len(self.query(cursor=q["next_cursor"])["events"]), 1)
        self.put("Four pieces actually", g.timeline["id"], g, metrics=units(4), change_type="correction")
        with self.assertRaises(ValueError):
            self.query(cursor=q["next_cursor"])
        self.store = MemoryManager("demo", self.root, dict(enabled=True)).facts
        self.assertEqual(sum(r["details"][0]["metrics"][0]["value"] for r in self.query()["events"]),9)
        self.conv._read_scope()[0].restrict("single", 5, "deny_model")
        self.conv.delete_by_id(5)
        self.assertEqual(self.query()["completed"],1)
        self.assertEqual(self.query(end="2026-03-08")["completed"],0)

    async def test_organize_and_restore(self):
        a = self.put("Glaze trial")
        self.put("Temperature measured", a.timeline["id"])
        self.put("Kiln cooled", a.timeline["id"])
        before = self.query()
        async def decide(batch):
            return dict(items=[dict(id=i,action="consolidate",reason="one session")
                               for i in range(1,len(batch.pairs)+1)])
        preview = await self.cur.preview_batch(decide,limit=500,batch_size=30,comparison=None,
                                               review_is_current=lambda:True)
        items = [x for x in preview["items"] if x["action"]=="archive"]
        self.assertEqual(len(items),2)
        with self.assertRaises(CurationConflict):
            self.cur.apply(preview["preview_id"],[items[0]["fact_id"]])
        self.cur.apply(preview["preview_id"])
        self.assertEqual(1,len(self.store.get_active()))
        self.assertIn("Kiln cooled", render(self.store.get_all(),self.store.get_active())[0].content)
        self.assertEqual(before,self.query())
        self.cur.restore(items[0]["fact_id"],preview["preview_id"])
        self.assertEqual(len(self.store.get_active()),3)
        self.assertEqual(before,self.query())

    async def test_topics_and_tool(self):
        first = self.put("Amber kiln", day="2026-01-04")
        other = self.put("Azure kiln", day="2026-02-03")
        self.put("Opal kiln", other.timeline["id"], other, day="2026-02-03", change_type="correction")
        app = NS(state=NS(memory_managers={"demo":self.manager}))
        session = NS(profile_id="demo", id="demo")
        r = await call_business_tool(app,session,"memory_search",dict(query="craft"))
        self.assertEqual({f["id"] for f in r["facts"]},{first.id,other.id})
        self.assertNotIn("Azure",str(r))
        page = await call_business_tool(app,session,"memory_search",dict(query="craft",activity="firing"))
        self.assertEqual(page["completed"],2)
        with patch.dict(os.environ,SHIKIGAMI_MEMORY_V2="0"):
            page = await call_business_tool(app,session,"memory_search",dict(query="craft",activity="firing"))
            self.assertNotIn("events",page)
            self.conv.append("user","Still here")
            self.assertEqual(len(self.conv.get_all()),4)

    async def test_oversize_fallback_and_history(self):
        from src.memory.batch_curation import select_review_subjects, make_review_batch
        f = self.put("Orbit", metrics=[dict(name="tiles",unit="pcs",value=8)])
        for i in range(30):
            self.put(f"Layer {i}",f.timeline["id"])
        facts = self.store.get_all()
        for limit in (1,30):
            ids, count = select_review_subjects(facts, {}, 10, limit)
            self.assertEqual(len(ids), limit)
            self.assertFalse(make_review_batch(ids, facts, count, 10).groups)
        async def decide(batch):
            return {"items":[dict(id=i,action="archive",reason="transient")
                             for i in range(1,len(batch.pairs)+1)]}
        await self.cur.run_daily("2026-04-01",decide,review_limit=1,review_batch_size=1)
        self.assertEqual(self.query()["completed"],1)
        self.assertEqual(self.store.get_by_id(f.id).archive_reason,"event_history")
        self.conv._read_scope()[0].restrict("single", 1, "deny_model")
        self.conv.delete_by_id(1)
        self.assertFalse(self.query()["measurement_sums"])

    async def test_persona_and_old_versions(self):
        from src.memory.source_guard import bind_card
        from src.utils.persona_context import persona_prompt_parts
        from src.memory.long_term_store import fact_action_revision
        card = bind_card({"base_prompt":"base","persona_evolved":{"evolution_count":2,
                          "base_prompt":"edited"}},self.root)
        self.assertEqual(persona_prompt_parts(card),["edited"])
        f=self.put("Trial")
        g=self.put("Revised",f.timeline["id"],f,change_type="correction")
        self.conv._read_scope()[0].restrict("single", 1, "deny_model")
        self.conv.delete_by_id(1)
        self.assertEqual(persona_prompt_parts(card),["base"])
        current = self.store.get_by_id(g.id)
        self.assertTrue(current.is_active())
        self.assertFalse(self.store.restore_version(g.id,0,fact_action_revision(current)))

    async def test_change_and_plan(self):
        from datetime import date
        f=self.put("Reserved",state="planned")
        self.assertEqual(f.status_on(date(2027,1,1)),"unconfirmed")
        self.assertFalse(self.query()["completed"])
        g=self.put("Done on March 8", f.timeline["id"], f, change_type="progress",
                   completion_date_confirmed=True)
        self.assertEqual(g.change_type,"progress")
        self.assertEqual(g.versions[-1]["event_status"],"planned")
        self.assertEqual(self.query()["completed"],1)
        self.assertEqual(self.query()["days"],1)

    async def test_daily_consolidation_reopens_only_valid_siblings(self):
        anchor=self.put("Copper")
        self.put("Matte",anchor.timeline["id"])
        self.put("Satin",anchor.timeline["id"])
        async def model(batch):
            return {"items":[{"id":i,"action":"consolidate","reason":"one event"}
                             for i in range(1,len(batch.pairs)+1)]}
        await self.cur.run_daily("2026-05-01",model,review_limit=1,review_batch_size=30)
        self.assertEqual(len(self.store.get_active()),1)
        self.conv._read_scope()[0].restrict("single", 2, "deny_model")
        self.conv.delete_by_id(2)
        self.assertEqual({f.content for f in self.store.get_active()},{"Copper","Satin"})
        self.assertNotIn("Matte",str(self.query()))
        self.assertEqual(self.query()["completed"],1)

    async def test_no_cross_profile_old_data_or_invalid_references(self):
        from src.agent.business_tools import call_business_tool
        self.store.add("A legacy entry")
        other = self.put("Separate record")
        self.assertEqual(self.query()["completed"],1)
        self.assertTrue(self.store.get_all()[0].is_active())
        app=NS(state=NS(memory_managers={"demo":self.manager}))
        result=await call_business_tool(app,NS(id="other",profile_id="other"),"memory_search",
                                        dict(query="craft",activity="firing"))
        self.assertNotIn(other.content,str(result))
        with self.assertRaises(ValueError):
            self.put("Unknown", "e_foreign")
        with patch.dict(os.environ, SHIKIGAMI_MEMORY_V2="0"):
            self.put("Plain")
        self.assertEqual(len(self.store.get_all()),3)
        self.assertEqual(self.query()["completed"],1)

    async def test_legacy_roundtrip_and_source_revision(self):
        import json
        from pathlib import Path
        from src.memory.long_term_store import LongTermStore
        self.put("Porcelain")
        path = Path(self.root, "long_term_facts.json")
        raw = json.loads(path.read_bytes())
        self.assertNotIn("timeline",raw["facts"][0])
        self.assertTrue(LongTermStore(self.root).get_all()[0].timeline)
        raw["facts"][0]["content"] = "Changed outside timeline"
        path.write_text(json.dumps(raw),"utf8")
        self.assertFalse(LongTermStore(self.root).get_all()[0].timeline)
