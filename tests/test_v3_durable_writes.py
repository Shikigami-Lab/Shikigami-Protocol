"""Writer routing must follow the approved directory and supplied evidence."""
from datetime import datetime
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
import test_v3_recall as fixture
from src.memory.v3 import decision, topics, visibility, operations, maintenance
from src.memory.long_term_store import fact_action_revision


class DurableWrites(IsolatedAsyncioTestCase):
    setUp = fixture.Recall.setUp
    fact = fixture.Recall.fact

    def test_real_title_is_not_split_by_language(self):
        for title in ("演出与每周计划", "Water and daily logs", "原稿与日常记录"):
            self.assertEqual(topics.proposal(title, []), title)
        self.assertEqual(topics.proposal("GLAZE", ["Glaze"]), "Glaze")

    def test_write_candidates_merge_local_hits_with_bm25(self):
        first = self.fact("ceramic sample", "Kiln")
        second = self.fact("fern", "Garden")
        self.m._cfg.update(vector_enabled=False)
        self.assertEqual(decision.write_candidates(self.m, [first, second], "ceramic sample"), ([first], []))
        self.m._cfg.update(vector_enabled=True, embedding={"provider":"local","local_model":"fixture"})
        with patch("src.memory.v3.vectors.recall_hits", return_value=([second.id], [])) as hits:
            found, _ = decision.write_candidates(self.m, [first, second], "ceramic sample")
        hits.assert_called_once()
        self.assertEqual([f.id for f in found], [first.id, second.id])

    def test_write_scope_exposes_relations_and_dates_without_truncating_evidence(self):
        t = self.fact("ceramic " + "x"*630 + " except on holidays", "Studio")
        with self.m.facts.transaction() as db:
            topics.assign(db, t, "Studio", ["Calendar"])
        with patch.object(maintenance,"select",return_value=([],{},{})), patch.object(decision,"write_candidates",return_value=([t], [])):
            data=decision._materials(self.m, self.card,
                {"rows":{"ref":dict(id=77,source="single",role="user",timestamp=1700000000,content="ceramic")}},
                {},datetime.now(),None)
        candidate=data["candidates"][0]
        self.assertEqual(candidate["content"],t.content)
        self.assertEqual(candidate["related_topics"],["Calendar"])
        self.assertTrue(candidate["source_dates"])

    def test_each_proposal_is_checked_against_the_same_visible_directory(self):
        reply={"operations":[dict(op="add",topic="Garden log",related_topics=["firing","Kiln"])]}
        decision._resolve_topics(reply, [
            dict(name="Horticulture", aliases=["Garden log"]), dict(name="Kiln",aliases=["Firing"])])
        self.assertEqual(reply["operations"][0]["topic"],"Horticulture")
        self.assertEqual(reply["operations"][0]["related_topics"],["Kiln"])

    def test_multi_source_quote_always_runs_full_validation(self):
        import json
        reply = decision._parse(json.dumps(dict(operations=[
            dict(op="add", evidence=["a", "b"], quotes={"a":"alpha","b":"beta"}),
            dict(op="keep", id="entry", revision="reference"),
        ])))
        self.assertEqual(reply["operations"][0]["quote"], "alpha")
        self.assertEqual(reply["operations"][1]["expected_revision"], "reference")
        for cmd in [dict(op="update", revision="one", expected_revision="two"),
                    dict(op="add", quote="x", evidence=["a"], quotes={"a":"other"})]:
            with self.assertRaises(ValueError):
                decision._parse(json.dumps({"operations":[cmd]}))

    def test_manual_topic_ownership_is_not_reset_by_content_correction(self):
        from test_v3_operations import Commands, change
        from src.memory.v3 import classification
        t=Commands()
        t.setUp()
        self.addCleanup(t.doCleanups)
        t.apply(t.add)
        f,=t.facts()
        classification.assign(t.db, {f.id:f}, {f.id:["Publishing","Stationery"]}, authority="version", manual=True)
        result=t.apply(change("update", f, "b", "昨天印了三张", content="印了三张", topic="misc"))
        self.assertEqual(result, ["applied"])
        edited,=t.facts()
        self.assertEqual(topics.for_fact(t.db, f.id), ["Publishing","Stationery"])
        self.assertEqual(edited.timeline["topic"], "Publishing")

    def test_operation_envelope_does_not_permit_empty_or_mixed_arrays(self):
        self.assertEqual(decision._parse('[{"op":"keep"}]')["operations"], [{"op":"keep"}])
        for raw in ['[]', '[{"id":1}]', '[{"op":"add"},null]', '[{"op":"add","op":"update"}]']:
            with self.assertRaises(ValueError):
                decision._parse(raw)

    def test_short_reference_preserves_snapshot_revision_and_never_changes_target(self):
        candidates = [dict(id="tile",revision="v3"),dict(id="ink",revision="v4")]
        for op in [dict(op="update",ref=1),dict(op="update",id="tile")]:
            decision._bind_candidates([op], candidates)
            self.assertEqual(op,dict(op="update",id="tile",expected_revision="v3"))
        for op in [dict(op="update",ref=True),dict(op="update",ref=3),
                   dict(op="update",ref=2,id="tile"),dict(op="archive",id="hidden")]:
            decision._bind_candidates([op],candidates)
            self.assertNotIn("expected_revision",op)
        stale=dict(op="archive",id="ink",expected_revision="old")
        decision._bind_candidates([stale],candidates)
        self.assertEqual(stale["expected_revision"],"old")

    def test_temporary_arrangement_expires_without_mixed_event_fields(self):
        from test_v3_operations import Commands
        t=Commands()
        t.setUp()
        self.addCleanup(t.doCleanups)
        op=dict(t.add,kind="temporary",event_status="planned",event_date="2024-01-03",
                expires_on="2024-01-04")
        self.assertEqual(t.apply(dict(op,event_date="2024-02-01")),["invalid"])
        op.pop("event_date")
        op.pop("event_status")
        self.assertEqual(t.apply(op),["applied"])
        saved,=t.facts()
        self.assertTrue(saved.is_active(datetime(2024,1,4,15).timestamp()))
        self.assertFalse(saved.is_active(datetime(2024,1,5).timestamp()))
        self.assertNotEqual(saved.event_status,"completed")

    def test_bare_read_array_is_read_only_and_never_skips_validation(self):
        import json
        read = dict(name="memory_search",query="pottery")
        parsed = decision._parse(json.dumps([read]))
        self.assertEqual(parsed["operations"],[])
        self.assertEqual(parsed["reads"],[read])
        for bad in [dict(read, name="write"), dict(read, query=""), dict(read, op="delete", id="x")]:
            with self.assertRaises(ValueError):
                decision._parse(json.dumps([bad]))

    def test_mixed_read_only_batch_does_not_discard_valid_context_or_ack_page(self):
        import json
        good=dict(name="memory_search",query="chart")
        bad=dict(name="missing")
        payload=dict(operations=[],reads=[good,bad])
        r=decision._parse(json.dumps(payload))
        self.assertEqual(r["reads"],[good])
        self.assertTrue(r["continue"])
        self.assertNotIn("missing",str(r))
        for v in [dict(payload,reads=[bad]),dict(payload,operations=[dict(op="add")])]:
            with self.assertRaises(ValueError):
                decision._parse(json.dumps(v))

    def test_ordinal_has_no_proof_but_semantically_related_memory_remains_background(self):
        from src.memory.v3 import recall
        item = self.fact("A terracotta sketch from the open-air fair", "Pottery")
        self.m._cfg.update(vector_enabled=True,embedding={"provider":"local","local_model":"fixture"})
        with patch("src.memory.v3.vectors.recall_hits", return_value=([item.id], [])):
            rows, _, trace = recall.ranked(self.m, "第一次去集市时，看中了哪个作品？", limit=4,details=True)
            self.assertEqual([r.id for r in rows],[item.id])
            self.assertEqual(trace["reasons"][item.id], "vector")

    def test_question_date_does_not_override_bm25(self):
        from src.memory.v3 import recall
        row = self.fact("修复园区围栏","工程", event_date="2024-10-08")
        self.fact("演奏组曲","排练", event_date="2024-10-08")
        rows,_,trace=recall.ranked(self.m, "10月8日我说过学校外面的围栏是什么颜色的吗？",limit=3,details=True)
        # The two records share the month. Additional text overlap wins.
        self.assertEqual(rows[0].id, row.id)
        self.assertIn("bm25", trace["channels"][row.id])
        self.assertEqual(trace["channels"][row.id]["bm25"], 1)
