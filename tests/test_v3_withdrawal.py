"""Offline source and projection checks on disposable databases."""
from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.memory.conversation_store import ConversationStore
from src.memory.day_store import DaySummaryStore
from src.memory.engine import EngineRegistry
from src.memory.extraction_batches import message_hash
from src.memory.long_term_store import LongTermFact, fact_action_revision
from src.memory.source_guard import epoch, current_evolution
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import topics, visibility
from src.memory.v3.store import V3Store, save_facts


class Withdrawal(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.base / "profiles" / "unit"
        self.chat = self.open_chat(self.root)
        self.registry = EngineRegistry(self.root, "unit")
        self.manager = SimpleNamespace(_storage_root=self.root, _profile_id="unit", _cfg={})
        self.switch("a")
        self.policy = SourcePolicy(self.root, self.manager.engine_version.profile_instance)

    def open_chat(self, root):
        store = ConversationStore(root)
        self.addCleanup(store.close)
        return store

    def switch(self, key):
        ver = self.registry.activate(self.registry.ensure(), "v3", key * 32)
        self.manager.engine_version = ver
        self.store = self.manager.facts = V3Store(self.registry, ver)

    def fact(self, text, chat=None, **kwargs):
        chat = chat or self.chat
        mid = chat.append("user", text)
        ts = chat.get_all()[-1].timestamp
        ref = dict(source=chat._read_scope()[1], id=mid, timestamp=ts, speaker_role="user",
                   content_hash=message_hash(text), start_char=0, end_char=len(text),
                   quote_hash=message_hash(text))
        return LongTermFact(text, source="auto", is_manual=False, evidence=[ref], **kwargs)

    def save(self, *facts):
        with self.store.transaction() as db:
            save_facts(db, list(facts))

    def read(self, **kwargs):
        return visibility.authorized(self.manager, **kwargs)

    def test_permissions_expiry_and_restore(self):
        manual = LongTermFact("plain")
        facts = [self.fact(reason, archived=True, archive_reason=reason)
                 for reason in ("archived", "consolidated", "forgotten", "source_changed",
                                "merged", "low_value", "unknown")]
        self.save(manual, *facts, self.fact("late", kind="event", event_date="2020-02-01",
                                             expires_at=1), self.fact("alias", merged_into=manual.id),
                  self.fact("stale", archived=True, archive_reason="consolidated", expires_at=1))
        self.assertEqual([f.content for f in self.read()], ["plain", "consolidated"])
        self.assertEqual(self.read(history=True, active=True), [manual])
        self.assertEqual([f.content for f in self.read(history=True)], ["plain", "archived", "consolidated"])
        facts[2].archived, facts[2].archive_reason = False, ""
        self.save(*facts)
        self.assertIn(facts[2], self.read(active=True))

    def test_reject_unsupported_and_tampered_references(self):
        missing = self.fact("missing")
        del missing.evidence[0]["content_hash"]
        wrong = self.fact("wrong")
        wrong.evidence[0]["quote_hash"] = message_hash("other")
        self.save(missing, wrong, LongTermFact("orphan", source="auto", is_manual=False))
        self.assertFalse(self.read())

    def test_user_restore_and_edit_revoke_cached_text(self):
        fact = self.fact("navy", kind="stable")
        self.save(fact)
        before = epoch(self.root)
        fact.versions.append(fact.snapshot())
        fact.archived, fact.archive_reason = True, "archived"
        self.save(fact)
        self.assertNotEqual(epoch(self.root), before)
        self.assertFalse(self.read())
        self.assertTrue(self.store.restore_version(fact.id, 0, fact_action_revision(fact)))
        restored, = self.read()
        before = epoch(self.root)
        self.assertTrue(self.store.update(fact.id, content="yellow", expected_revision=visibility.revision(restored)))
        self.assertNotEqual(epoch(self.root), before)
        self.assertEqual(self.read()[0].content, "yellow")
        self.assertNotIn("navy", repr(self.read()))
        self.assertTrue(self.store.delete(fact.id))
        self.assertFalse(self.read(history=True))

    def test_correction_does_not_expose_superseded_version_or_raw_reference(self):
        old = self.fact("lot-17")
        new = self.fact("lot-19", versions=[old.snapshot()], change_type="correction")
        new.evidence[0]["quote"] = "lot-17"
        new.related_ids = [old.id]
        self.save(new)
        self.policy.restrict("single", old.evidence[0]["id"], "deny_model")
        self.chat.delete_by_id(old.evidence[0]["id"])
        projected, = self.read()
        self.assertNotIn("lot-17", repr(projected.to_dict()))
        self.assertEqual(projected.related_ids, [])
        audit, = self.store.get_all()
        self.assertTrue(audit.versions[0]["source_changed"])
        self.assertEqual(projected.record_version, audit.record_version)
        self.assertEqual(visibility.revision(projected), fact_action_revision(audit))
        self.chat.delete_at_index(0)
        self.assertEqual([f.id for f in self.read()], [new.id])
        self.policy.restrict("single", new.evidence[0]["id"], "deny_model")
        self.assertFalse(self.read())

    def test_edit_delete_cold_generation_and_replayed_row(self):
        first = self.fact("violet", pinned=True)
        other = self.fact("cyan")
        self.save(first, other)
        self.switch("b")
        self.save(first, other)
        rows = self.chat.get_all()
        before = self.policy.snapshot("single")
        rows[0].content = "amber"
        self.chat.save_all(rows)
        self.assertFalse(before.current())
        from src.memory.v3 import management
        self.assertTrue(self.store.get_by_id(first.id).is_active())
        self.assertEqual(self.chat.get_recent()[0]["content"], "amber")
        self.assertFalse(management.sources(self.manager, first.evidence))
        self.assertEqual([f.content for f in self.read()], ["violet","cyan"])
        self.switch("a")
        self.assertEqual([f.content for f in self.read()], ["violet","cyan"])
        self.chat.delete_from_index(1)
        self.chat.save_all(rows)
        self.assertEqual([f.content for f in self.read()], ["violet","cyan"])
        self.assertIsNone(self.policy.filter_content("single", rows[1].id, "cyan", purpose="explicit"))
        self.policy.restrict("single", rows[0].id, "no_record")
        self.assertEqual([f.id for f in self.read()], [other.id])

    def test_partial_mask_after_completed_write_keeps_exact_other_span(self):
        left = self.fact("redred")
        ref, = left.evidence
        ref.update(end_char=3, quote_hash=message_hash("red"))
        left.content = "left"
        right = LongTermFact("right", source="auto", is_manual=False,
                             evidence=[dict(ref, start_char=3, end_char=6)])
        self.save(left, right)
        before = epoch(self.root)
        self.policy.restrict("single", ref["id"], "no_record", content="redred", start=0, end=3)
        self.assertEqual([f.id for f in self.read()], [right.id])
        self.assertNotEqual(epoch(self.root), before)
        self.assertEqual(self.store.get_by_id(left.id).archive_reason, "source_changed")

    def test_group_revocation_invalidates_digest_and_derived_epoch(self):
        folder = self.base / "groups" / "cell"
        group = self.open_chat(folder)
        (folder / "group_config.json").write_text(json.dumps(
            {"participants": [{"profile_id": "unit"}]}), encoding="utf-8")
        a, b = [self.fact(name, chat, kind="event", event_status="completed",
                          timeline={"id": name}) for name, chat in (("gear", group), ("bolt", self.chat))]
        with self.store.transaction() as db:
            for fact in (a, b):
                topics.assign(db, fact, "parts", [])
            topics.consolidate(db, [a, b], [a.id, b.id], "two pieces")
            for fact in (a, b):
                fact.versions.append(fact.snapshot())
                fact.archived, fact.archive_reason = True, "consolidated"
            save_facts(db, [a, b])
        def summary():
            facts = self.read()
            with self.store.transaction() as db:
                return topics.directory(db, facts=facts)[0]["summary"]
        self.assertEqual(summary(), "two pieces")
        self.manager._cfg["group_chat_merge_into_history"] = False
        self.assertEqual(summary(), "")
        self.manager._cfg["group_chat_merge_into_history"] = True
        diary = DaySummaryStore(self.root)
        diary.add_summary(date.today().isoformat(), "two pieces")
        card = {"persona_evolved": {"base_prompt": "two pieces", "memory_generation": epoch(self.root)}}
        token = self.policy.snapshot("single")
        with token.capture():
            self.assertEqual(summary(), "two pieces")
        SourcePolicy(self.root.parent).revoke_group("cell", [a.evidence[0]["id"]])
        self.assertFalse(token.current())
        self.assertFalse(diary.get_all())
        self.assertNotIn("base_prompt", current_evolution(card, self.root))
        self.assertEqual(summary(), "")
        self.assertEqual(self.store.get_by_id(a.id).archive_reason, "source_changed")
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT stale FROM topic_digest").fetchone()[0], 1)

    def test_change_during_query_invalidates_result(self):
        self.save(self.fact("cobalt"))
        verify = visibility._verify_stream
        def mutate(*args):
            result = verify(*args)
            self.store.clear_all()
            return result
        with patch.object(visibility, "_verify_stream", side_effect=mutate):
            self.assertFalse(self.read())

    def test_live_and_dormant_diaries_and_independent_relation_evidence(self):
        a, b, reason = [self.fact(value) for value in ("rail", "wheel", "assembly")]
        day = date.today().isoformat()
        diaries = []
        for key in ("a", "b"):
            if key == "b":
                self.switch(key)
            self.save(a, b)
            diary = DaySummaryStore(self.store.path.parent)
            diary.add_summary(day, "assembly")
            diary.add_summary("2001-03-04", "unrelated")
            diaries.append(diary)
            with self.store.transaction() as db:
                topics.link(db, a.id, b.id, "related_to", evidence=["single:3#0-8"])
        self.policy.restrict("single", reason.evidence[0]["id"], "deny_model")
        self.chat.delete_by_id(reason.evidence[0]["id"])
        for diary in diaries:
            self.assertEqual([r["summary"] for r in diary.get_all()], ["unrelated"])
        self.assertEqual(self.read(), [a, b])
        with self.store.transaction() as db:
            self.assertFalse(db.execute("SELECT 1 FROM topic_edge WHERE active").fetchone())

    def test_group_original_audience_own_speaker_and_leave(self):
        from src.memory.v3.turns import TurnLedger
        folder = self.base / "groups" / "bin"
        group = self.open_chat(folder)
        (folder / "group_config.json").write_text(json.dumps(
            {"participants": [{"profile_id": "unit"}]}), encoding="utf-8")
        ledger = TurnLedger(group)
        facts = []
        for audience, speaker in (("else", "unit"), (self.policy.instance, "peer"),
                                  (self.policy.instance, "unit")):
            turn = ledger.accept("group:bin", [audience], None, {"message": "rack"})
            group.append("user", "rack", turn=turn)
            group.append("assistant", "hook", turn=turn, speaker=speaker, final_status="completed")
            for msg in group.get_all()[-2:]:
                ref = dict(id=msg.id, timestamp=msg.timestamp, speaker_role=msg.role,
                           source="group:bin", turn_id=turn.turn_id, content_hash=message_hash(msg.content))
                facts.append(LongTermFact(msg.content, source="auto", is_manual=False,
                                          subject="self" if msg.role == "assistant" else "user", evidence=[ref]))
        self.save(*facts)
        self.assertEqual(self.read(), [facts[2], facts[4], facts[5]])
        self.policy.membership("bin", ["unit"], [], 0)
        self.policy.membership("bin", [], ["unit"], 6)
        self.assertFalse(self.read(history=True))
        self.assertFalse(self.store.get_active())

    def test_no_proactive_and_current_only_cannot_use_legacy_recall_shortcut(self):
        first, second = self.fact("oak"), self.fact("elm")
        self.save(first, second)
        self.policy.restrict("single", 1, "no_proactive")
        self.policy.restrict("single", 2, "no_record_current_ok")
        self.assertEqual(self.policy.filter_content("single", 2, "elm", purpose="current"), "elm")
        self.assertFalse(self.read())
        self.assertFalse(self.store.get_recallable())

    def test_disallow_group_prompt_and_mid_read_config_toggle(self):
        f = self.fact("private dye")
        self.save(f)
        with self.policy.snapshot("group:bin").capture():
            self.assertFalse(self.read())
            with self.policy.snapshot("single").capture():
                self.assertFalse(self.read())
        verify = visibility._verify_stream
        def toggle(*args):
            self.manager._cfg["enabled"] = False
            return verify(*args)
        with patch.object(visibility, "_verify_stream", side_effect=toggle):
            self.assertFalse(self.read())

    def test_summary_command_citation_withdrawn_without_losing_members(self):
        from src.memory.v3 import operations
        a, b = [self.fact(name, kind="event", event_status="completed", timeline={"id": name})
                for name in ("top", "base")]
        mid = self.chat.append("user", "stack")
        row = dict(self.chat.get_memory_source_message(mid), source="single",
                   reference=f"single:{mid}", content_hash=message_hash("stack"))
        op = dict(op="consolidate", evidence=["r"], quote="stack", content="stack",
                  member_ids=[a.id, b.id], member_revisions={f.id: fact_action_revision(f) for f in (a, b)})
        with self.store.transaction() as db:
            for f in (a, b):
                topics.assign(db, f, "boxes", [])
            save_facts(db, [a, b])
            result, = operations.apply(db, [op], {"r": row})
            self.assertEqual(result["status"], "applied")
        self.chat.delete_by_id(mid)
        with self.store.transaction() as db:
            self.assertEqual(topics.directory(db, facts=self.read())[0]["summary"], "stack")
        self.policy.restrict("single", mid, "deny_model")
        facts = self.read()
        self.assertEqual(len(facts), 2)
        with self.store.transaction() as db:
            self.assertFalse(topics.directory(db, facts=facts)[0]["summary"])

    def test_no_hidden_or_misattributed_turn(self):
        from src.memory.v3.turns import TurnLedger
        ledger = TurnLedger(self.chat)
        turn = ledger.accept("single", [ledger.instance], None, {"message": "mark"})
        mid = self.chat.append("user", "mark", turn=turn)
        turn.finish("failed")
        ref = dict(source="single", id=mid, timestamp=self.chat.get_all()[0].timestamp,
                   speaker_role="user", content_hash=message_hash("mark"), turn_id="other")
        self.save(LongTermFact("mark", source="auto", is_manual=False, evidence=[ref]),
                  self.fact("hidden", timeline={"hidden": True}))
        self.assertFalse(self.read())

    def test_tail_edit_does_not_reauthorize_a_pre_policy_checkpoint(self):
        from src.memory.rolling_store import RollingSummaryStore
        rolling = RollingSummaryStore(self.root)
        mid = self.chat.append("user", "basalt")
        tail = self.chat.append("user", "slate")
        rolling.update("basalt", mid)
        self.policy.restrict("single", mid, "deny_model")
        self.chat.delete_by_id(tail)
        self.assertIsNone(rolling.get())

    def test_existing_memory_survives_chat_clear_and_restart_not_deny(self):
        from src.memory.v3 import management
        f = self.fact("Source detail")
        f.content = "A durable observation"
        self.save(f)
        self.chat.clear()
        self.assertEqual(self.chat.get_all(), [])
        self.store = self.manager.facts = V3Store(self.registry, self.registry.inspect())
        self.assertEqual([x.content for x in self.read(active=True)], [f.content])
        self.assertEqual(management.sources(self.manager, f.evidence), [])
        self.policy.restrict("single", f.evidence[0]["id"], "no_record")
        self.assertFalse(self.read())

    def test_changed_turn_reprocessing_keeps_existing_claim_but_not_old_text(self):
        from src.memory.v3 import operations, management
        f = self.fact("Original message")
        f.content = "Persist this fact"
        self.save(f)
        messages = self.chat.get_all()
        messages[0].content = "Replacement"
        self.chat.save_all(messages)
        ref = f.evidence[0]
        mid = ref["id"]
        row = dict(self.chat.get_memory_source_message(mid),source="single",reference=f"single:{mid}")
        with self.store.transaction() as db:
            operations.revalidate_source(db, ref, row)
        self.assertEqual([x.content for x in self.read()], [f.content])
        self.assertEqual(management.sources(self.manager, f.evidence), [])
        self.assertFalse(self.policy.filter_content("single",mid,"Original message",purpose="explicit"))
        self.assertEqual(self.chat.get_recent()[0]["content"], "Replacement")

    def test_ordinary_delete_never_undoes_explicit_no_record(self):
        f = self.fact("Temporary chat")
        self.save(f)
        mid = f.evidence[0]["id"]
        self.policy.restrict("single",mid,"no_record")
        self.chat.delete_by_id(mid)
        self.assertFalse(self.read())
        self.assertFalse(self.policy.retained([mid]))
