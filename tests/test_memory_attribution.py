"""Regression tests for model decisions vs verifiable provenance."""
from copy import deepcopy
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from src.memory.recall import RecallCandidates

from src.core.user_portrait import _get_facts_text
from src.memory.extraction_review import reconcile
from src.memory.fact_operations import choose_candidates
from src.memory.long_term_store import LongTermFact, fact_action_revision
from src.memory.memory_manager import MemoryManager
from src.prompt.base import BuildContext, ReflectionBuildContext
from src.prompt.segments.long_term_facts import LongTermFactsSegment
from src.prompt.segments.user_persona import UserPersonaSegment
from src.prompt.segments.reflection.user_persona import ReflectionUserPersonaSegment


def evidence(i, role):
    return dict(id=i, source="single", role=role, reference=f"single:{i}", timestamp=1704000000+i,
                generation_status="completed", content="Test conversation")


def operation(**fields):
    return {"op": "add", "content": "A memory", "evidence": ["single:1"], **fields}


def prior(key="f_abcd1234ee21", **fields):
    return LongTermFact(id=key, content="Before", source="auto", is_manual=False, **fields)


class AttributionTests(TestCase):
    def setUp(self):
        self.rows = [evidence(1, "user"), evidence(2, "assistant")]
        self.facts = []
        self.state = {}

    def apply(self, *operations, candidates=None):
        reconcile(self.facts, list(operations), self.rows,
                  deepcopy(self.facts if candidates is None else candidates), .5, self.state)
        return self.state["extraction"]["latest"]

    def test_independent_subject_and_source(self):
        for subject in ("user", "self", "shared"):
            for refs in (["single:1"], ["single:2"], ["single:1","single:2"]):
                op = operation(subject=subject, evidence=refs, content=subject+str(refs))
                self.assertEqual(self.apply(op)["failed"], 0)
                self.assertEqual(self.facts[-1].subject, subject)
                self.assertEqual([r["id"] for r in self.facts[-1].evidence], [int(k[-1]) for k in refs])

    def test_aliases_survive_reload_in_both_prompts_without_double_injection(self):
        for name, subject in zip(("Moss","Finch","Leaf"), ("user","self","shared")):
            self.apply(operation(kind="address", subject=subject, content=name, category="relationship",
                                 evidence=["single:2"] if subject=="self" else ["single:1"]))
        self.assertEqual(len(self.facts), 3)
        self.assertEqual({f.category for f in self.facts}, {"relationship"})
        self.assertEqual(len(choose_candidates(self.facts,self.rows)),3)
        root = self.enterContext(TemporaryDirectory())
        mgr = MemoryManager("x", root, profile_memory_cfg={"enabled":True})
        revision, _, _ = mgr.facts.extraction_snapshot()
        self.assertTrue(mgr.facts.apply_extraction(revision,self.facts,{}))
        mgr = MemoryManager("x", root, profile_memory_cfg={"enabled":True})
        ctx = BuildContext(SimpleNamespace(profile_id="x"), {}, None, "Finch Moss Leaf",
                           extras={"app":SimpleNamespace(state=SimpleNamespace(memory_managers={"x":mgr}))})
        ref = ReflectionBuildContext("x",{},[],None,None,0,"","",None,None,[],None,None,memory_manager=mgr)
        for seg, context in ((UserPersonaSegment(),ctx), (ReflectionUserPersonaSegment(),ref)):
            text = seg.build(context).messages[0]["content"]
            for name in ("Moss","Finch","Leaf"):
                self.assertEqual(text.count(name),1)
        self.assertFalse(LongTermFactsSegment().build(ctx).messages)

    def test_only_unique_truncated_id_with_snapshot_version_is_resolved(self):
        self.facts = [prior()]
        op = operation(op="confirm",fact_id="f_abcd1234",expected_version=1)
        raw = deepcopy(op)
        self.assertEqual(self.apply(op)["confirmed"],1)
        self.assertEqual(op, raw)
        self.assertTrue(self.state["extraction"]["latest"]["repairs"])
        self.facts.append(prior("f_abcd1234eeee"))
        before = deepcopy(self.facts)
        self.assertEqual(self.apply(op,candidates=self.facts[:1])["failed"],1)
        self.assertEqual(before,self.facts)
        self.facts.pop()
        self.assertEqual(self.apply(op,candidates=[])["failed"],1)
        self.assertEqual(self.apply(dict(op,expected_version=2))["failed"],1)
        self.assertEqual(self.apply(dict(op,fact_id="f_ab"))["failed"],1)
        self.facts[0].pinned = True
        self.assertEqual(self.apply(op)["failed"],1)

    def test_foreign_deleted_and_partial_references_cannot_write(self):
        self.rows[1]["foreign_speaker"] = True
        op = operation(evidence=["single:2"],subject="shared")
        self.assertEqual(self.apply(op)["failed"],1)
        self.rows[1].update(foreign_speaker=False,generation_status="failed")
        self.assertEqual(self.apply(op)["failed"],1)
        self.rows.pop()
        self.assertEqual(self.apply(op)["failed"],1)
        self.assertEqual(self.facts,[])

    def test_reclassification_is_versioned_and_reversible(self):
        self.facts = [prior(kind="stable",category="career")]
        f = self.facts[0]
        self.assertEqual(self.apply(operation(op="update", fact_id=f.id, expected_version=1,
                                               subject="shared",kind="address",category="social"))["updated"],1)
        self.assertEqual((f.record_version,f.subject,f.kind),(2,"shared","address"))
        root = self.enterContext(TemporaryDirectory())
        store = MemoryManager("x",root).facts
        self.assertTrue(store.apply_extraction(store.extraction_snapshot()[0],self.facts,{}))
        self.assertTrue(store.restore_version(f.id,0,fact_action_revision(f)))
        old = store.get_by_id(f.id)
        self.assertEqual((old.subject, old.kind,old.category),("user","stable","career"))

    def test_assistant_provenance_is_not_a_user_statement(self):
        root = self.enterContext(TemporaryDirectory())
        store = MemoryManager("x",root).facts
        self.apply(operation(content="Evidence from the character only",subject="user",evidence=["single:2"]))
        self.assertTrue(store.apply_extraction(store.extraction_snapshot()[0],self.facts,{}))
        f = store.get_all()[0]
        self.assertEqual(f.evidence[0]["speaker_role"], "assistant")
        self.assertNotIn(f.content, _get_facts_text(root))
        self.assertIn("仅引用角色发言", f.contextual_content())

    def test_unknown_types_do_not_fall_back_to_permanent_facts(self):
        for subject in ("user", "self", "shared"):
            for timing in ({}, {"event_date": "2028-04-05"}, {"expires_on": "2028-12-18"},
                           {"occurred_from": "2026-04-05"}):
                with self.subTest(subject=subject, timing=timing):
                    raw = operation(kind=subject, subject=subject, **timing)
                    report = self.apply(raw)
                    self.assertEqual(report["failed"], 1)
                    self.assertFalse(self.facts)
                    self.assertTrue(any(item["operations"] == [raw]
                                        for item in self.state["extraction"]["pending"].values()))
        self.assertEqual(self.apply(operation(kind="new_kind",subject="shared"))["failed"],1)

    def test_experience_dates_and_status_survive_update_reload_and_restore(self):
        fields = dict(kind="experience", event_date="2024-02-29", event_status="completed",
                      occurred_from="2024-02-28", occurred_to="2024-03-02")
        self.assertEqual(self.apply(operation(**fields))["added"], 1)
        f = self.facts[0]
        self.assertEqual(f.status_on(), "completed")
        self.assertIn("已发生", f.contextual_content())
        change = dict(op="update", fact_id=f.id, expected_version=1, content="Edited",
                      evidence=["single:1"])
        self.assertEqual(self.apply(change)["updated"], 1)
        root = self.enterContext(TemporaryDirectory())
        store = MemoryManager("x", root).facts
        self.assertTrue(store.apply_extraction(store.extraction_snapshot()[0], self.facts, {}))
        store = MemoryManager("x", root).facts
        saved = store.get_by_id(f.id)
        self.assertTrue(store.restore_version(f.id, 0, fact_action_revision(saved)))
        for restored in [saved, store.get_by_id(f.id)]:
            self.assertEqual({k: getattr(restored, k) for k in fields}, fields)

    def test_experience_date_does_not_imply_status_or_erase_a_range(self):
        self.apply(operation(kind="experience", event_date="2025-05-08"))
        f = self.facts[0]
        self.assertEqual((f.event_date, f.status_on()), ("2025-05-08", ""))
        self.assertEqual(self.apply(operation(kind="experience", event_date=f.event_date,
                                              event_status="completed"))["failed"], 1)
        self.assertFalse(f.event_status)

    def test_temporal_fields_cannot_be_silently_dropped(self):
        for fields in ({"expires_on":"2028-09-09"}, {"event_status":"planned"},
                       {"kind":"experience","event_date":"2028-02-30"},
                       {"kind":"experience","event_status":"unsupported"},
                       {"kind":"experience","expires_on":"2028-03-02"},
                       {"kind":"stable","occurred_to":"2020-03-02"}):
            self.assertEqual(self.apply(operation(**fields))["failed"], 1)
        self.assertFalse(self.facts)

    def test_valid_updates_survive_malformed_siblings_in_either_order(self):
        for broken in (dict(keywords=[1]), dict(category="bad/category"), dict(weight=99),
                       dict(emotional_note=1), dict(expected_version=0), dict(evidence=["single:404"]),
                       dict(kind="bad"), dict(subject="invalid"), dict(related_ids=["missing"]),
                       dict(date_basis="invalid"), dict(event_date="not-a-date", kind="event")):
            for reverse in (True,False):
                with self.subTest(broken=broken, reverse=reverse):
                    item = prior()
                    self.facts = [item]
                    valid = operation(op="update", fact_id=item.id, expected_version=1)
                    invalid = dict(valid,**broken)
                    result = self.apply(*([invalid,valid] if reverse else [valid,invalid]))
                    self.assertEqual((result["failed"],result.get("updated")), (1,1))
                    self.assertEqual((item.content,item.record_version),("A memory",2))
                    self.assertTrue(any(q["operations"] == [invalid]
                                        for q in self.state["extraction"]["pending"].values()))

    def test_date_ranges_persist_and_distinguish_events(self):
        base = operation(kind="event",event_date="2026-04-15",occurred_from="2026-04-15",
                         occurred_to="2026-04-18",event_status="completed",content="Spring festival")
        report = self.apply(base,dict(base,occurred_to="2026-04-20"))
        self.assertEqual(report.get("added"),2)
        self.assertEqual(self.apply(base)["duplicate"],1)
        record = LongTermFact.from_dict(self.facts[0].to_dict())
        self.assertEqual(record.occurred_to,"2026-04-18")
        self.assertIn("2026-04-18",record.contextual_content())
        self.assertEqual(self.apply(dict(base,occurred_to="2026-04-14"))["failed"],1)

    def test_corrected_logistics_expire_separately_from_the_experience(self):
        root = self.enterContext(TemporaryDirectory())
        manager = MemoryManager("x", root)
        self.apply(operation(kind="experience", content="Selected for the music festival",
                             event_date="2024-02-29", event_status="completed"),
                   operation(kind="temporary", content="Meet at gate B", expires_on="2098-05-06"))
        memory, detail = self.facts
        self.apply(operation(op="update", fact_id=detail.id, content="Meet at gate C",
                             expires_on="2098-05-07"))
        self.assertEqual(detail.versions[0]["content"], "Meet at gate B")
        self.assertEqual(detail.content, "Meet at gate C")
        prompt = manager._extraction_messages(self.rows, {}, None, self.facts)[-1]["content"]
        self.assertIn('"expires_on": "2098-05-07"', prompt)
        self.assertNotIn("Meet at gate B", prompt)
        self.assertTrue(manager.facts.apply_extraction(manager.facts.extraction_snapshot()[0], self.facts, {}))
        with patch("time.time", return_value=detail.expires_at - 1):
            self.assertEqual(set(RecallCandidates(manager.facts).active), {memory.id, detail.id})
        with patch("time.time", return_value=detail.expires_at):
            self.assertEqual(set(RecallCandidates(manager.facts).indexable), {memory.id})
            self.assertNotIn(detail.id, [f.id for f in choose_candidates(self.facts, self.rows)])
            self.assertIsNotNone(manager.facts.get_by_id(detail.id))

    def test_edit_of_temporary_fact_keeps_original_expiry(self):
        f = prior(kind="temporary",expires_at=4102444800)
        self.facts = [f]
        self.assertEqual(self.apply(operation(op="update",fact_id=f.id))["updated"],1)
        self.assertEqual(f.expires_at,4102444800)

    def test_malformed_sibling_does_not_poison_same_target(self):
        self.facts = [prior()]
        change = operation(op="update", fact_id=self.facts[0].id, expected_version=1)
        report = self.apply(dict(change, evidence=["single:999"]), change)
        self.assertEqual((report["failed"], report["updated"]), (1, 1))
        self.assertEqual(self.facts[0].content, change["content"])
        self.assertEqual(self.facts[0].record_version, 2)

    def test_iso_datetime_preserves_calendar_day_and_bad_values_stay_deferred(self):
        when = "2026-02-04T01:15:00+13:00"
        op = operation(kind="experience",subject="shared",occurred_from=when)
        result = self.apply(op,dict(op,occurred_from="2026-02-30T01:15:00+13:00"))
        self.assertEqual((result["added"],result["failed"]),(1,1))
        self.assertEqual(self.facts[0].occurred_from,"2026-02-04")
        self.assertEqual(result["repairs"][0]["before"],when)

    def test_nonunique_or_out_of_snapshot_prefix_never_redirects_updates(self):
        f = prior()
        op = operation(op="update",fact_id="f_abcd1234",expected_version=1)
        self.facts = [f, prior("f_abcd1234")]
        self.facts[1].pinned = True
        self.assertEqual(self.apply(op,candidates=[f])["failed"],1)
        self.assertEqual([item.content for item in self.facts],["Before","Before"])
        self.facts.pop()
        self.assertEqual(self.apply(dict(op,expected_version=None))["failed"],1)
        self.assertEqual(self.apply(op,candidates=[])["failed"],1)
        self.assertEqual(f.record_version,1)
