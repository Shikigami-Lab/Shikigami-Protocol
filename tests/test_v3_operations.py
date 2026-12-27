"""Synthetic command tests. The caller owns the SQLite transaction."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

from src.memory.engine import EngineVersion
from src.memory.extraction_batches import message_hash
from src.memory.long_term_store import fact_action_revision as revision
from src.memory.v3 import operations


def row(mid, text, **kw):
    return dict(dict(source="single", id=mid, content=text, role="user",
                     reference=f"single:{mid}", content_hash=message_hash(text),
                     timestamp=datetime(2024, 1, 3, 12).timestamp()), **kw)


def change(action, fact, ref, quote, **kw):
    return dict(op=action, id=fact.id, expected_revision=revision(fact),
                evidence=[ref], quote=quote, **kw)


class Commands(unittest.TestCase):
    def setUp(self):
        from src.memory.v3 import store, topics
        self.store = store
        self.topics = topics
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.row_factory = sqlite3.Row
        self.db.execute("BEGIN")
        store._init(self.db, EngineVersion("fixture", "a"*32, "v3", "b"*32, 1))
        topics.init(self.db)
        operations.init(self.db)
        self.rows = {"a": row(1, "今天印了两张"), "b": row(2, "更正，昨天印了三张",
                     timestamp=datetime(2024, 1, 4, 12).timestamp()), "c": row(3, "今天印了两张")}
        self.add = dict(op="add", content="印了两张", topic="印刷", evidence=["a"],
                        quote="今天印了两张", kind="event", event_status="completed")

    def apply(self, *ops, **kw):
        results = operations.apply(self.db, list(ops), self.rows, **kw)
        self.assertEqual(len(results), len(ops))
        self.assertTrue(all({"op", "id", "status", "reason"} <= r.keys() for r in results))
        return [r["status"] for r in results]

    def facts(self):
        return self.store.load_facts(self.db)

    def pair(self):
        self.assertEqual(self.apply(self.add, dict(self.add, evidence=["c"])), ["applied"] * 2)
        return sorted(self.facts(), key=lambda f: f.evidence[0]["id"])

    def test_rewrite_without_routing_keeps_memberships_and_their_evidence(self):
        self.apply(dict(self.add, related_topics=["纸张"]))
        original, = self.facts()
        result = self.apply(change("update", original, "b", "昨天印了三张", content="昨日的印刷数量调整为三张"))
        self.assertEqual(result, ["applied"])
        edited, = self.facts()
        self.assertEqual(self.topics.for_fact(self.db, edited.id), ["印刷", "纸张"])
        self.assertEqual([r["id"] for r in edited.evidence], [2, 1])
        self.assertEqual(edited.timeline["topic"], "印刷")

    def test_numeric_edit_roundtrip_keeps_other_readings_and_secondary_quote(self):
        import json
        from src.memory.v3.decision import _parse
        self.rows["a"] = row(1, "Sample 12.5 ml, 8 cycles.")
        self.rows["b"] = row(2, "It was a relief.")
        self.rows["c"] = row(3, "Correction: 12.75 ml.")
        measures = [dict(name="volume", value=12.5, unit="ml"),
                    dict(name="cycles", value=8, unit="cycles")]
        add = dict(self.add, quote=self.rows["a"]["content"], quotes={"b": self.rows["b"]["content"]},
                   content="Sample 12.5 ml, 8 cycles. It was a relief.", activity="Mixing",
                   metrics=measures, emotional_note="Relief")
        op, = _parse(json.dumps({"operations": [add]}))["operations"]
        self.assertEqual(op["evidence"], ["a", "b"])
        self.assertEqual(self.apply(op), ["applied"])
        first, = self.facts()
        edit = change("update", first, "c", self.rows["c"]["content"],
                      content="Sample 12.75 ml, 8 cycles. It was a relief.", topic="Samples")
        self.assertEqual(self.apply(edit, edit), ["applied", "unchanged"])
        result, = self.facts()
        self.assertEqual(result.timeline["metrics"], [dict(measures[0], value=12.75), measures[1]])
        self.assertEqual(result.timeline["activity"], first.timeline["activity"])
        self.assertEqual(result.versions[-1]["timeline"]["metrics"], measures)
        self.assertEqual(result.emotional_note, "Relief")
        self.assertEqual([r["id"] for r in result.evidence], [3, 1, 2])
        operations.revalidate_source(self.db, self.rows["b"], None)
        self.assertFalse(self.facts()[0].is_active())

    def test_extra_quote_cannot_bypass_page_or_authorization(self):
        import json
        from src.memory.v3.decision import _parse
        op = dict(self.add, quotes={"b": self.rows["b"]["content"]})
        def parse():
            return _parse(json.dumps({"operations": [op]}))["operations"][0]
        self.rows["b"]["denied"] = True
        self.assertEqual(self.apply(parse()), ["blocked"])
        op["quotes"] = {"unknown": "Not on this page"}
        self.assertEqual(self.apply(parse()), ["invalid"])
        op["quotes"] = {"c": "Fabricated"}
        self.assertEqual(self.apply(parse()), ["invalid"])
        self.assertFalse(self.facts())

    def test_metric_delta_never_guesses_between_columns_or_source_values(self):
        metric = dict(name="depth", unit="cm", value=15)
        self.rows["a"] = row(1, "Sample 15cm")
        self.apply(dict(self.add, content="Sample 15cm", quote="Sample 15cm", metrics=[metric]))
        fact, = self.facts()
        edit = dict(content="Sample 10cm", quote="10cm")
        self.assertEqual(operations._metric_delta(fact, edit), [dict(metric, value=10)])
        for patch_value in (dict(quote="110cm"), dict(quote="10cm/h"), dict(quote="10mm"),
                            dict(content="New sample 10cm"), dict(content="Sample 10mm"),
                            dict(quote="10cm or 10cm"), dict(event_date="2001-01-01")):
            self.assertIsNone(operations._metric_delta(fact, dict(edit, **patch_value)))
        fact.timeline["metrics"].append(dict(metric, name="height"))
        self.assertIsNone(operations._metric_delta(fact, edit))

    def test_explicit_metric_removal_and_replacement_win_over_compatibility(self):
        self.rows["a"] = row(1, "Sample 15cm")
        self.rows["b"] = row(2, "Correction 10cm")
        self.rows["c"] = row(3, "Correction 11cm")
        metric = dict(name="depth", unit="cm", value=15)
        self.apply(dict(self.add, content="Sample 15cm", quote="Sample 15cm", metrics=[metric]))
        edited = dict(metric, name="length", value=10)
        self.apply(change("update", self.facts()[0], "b", "10cm", content="Sample 10cm", metrics=[edited]))
        self.assertEqual(self.facts()[0].timeline["metrics"], [edited])
        self.apply(change("update", self.facts()[0], "c", "11cm", content="Sample 11cm", metrics=[]))
        self.assertEqual(self.facts()[0].timeline["metrics"], [])

    def test_correction_and_replay(self):
        first, second = self.pair()
        self.assertNotEqual(first.timeline["id"], second.timeline["id"])
        edit = change("update", first, "b", "昨天印了三张", content="印了三张", event_date="2024-01-03")
        self.assertEqual(self.apply(edit, edit, self.add), ["applied", "unchanged", "unchanged"])
        self.assertEqual(self.apply(dict(edit, content="印了九张")), ["blocked"])
        current = next(f for f in self.facts() if f.id == first.id)
        self.assertEqual(current.versions, [first.snapshot()])
        self.assertEqual(current.timeline["id"], first.timeline["id"])
        self.assertEqual(current.event_date, "2024-01-03")
        self.assertEqual(current.content, "印了三张")
        self.assertEqual(current.evidence[0]["id"], 2)
        self.assertEqual(len(self.facts()), 2)

    def test_repage_distinct_spans_and_ambiguous_quote(self):
        self.rows["a"] = row(1, "印了两张 印了两张")
        add = dict(self.add, quote="印了两张")
        self.assertEqual(self.apply(add), ["invalid"])
        self.assertEqual(self.apply(dict(add, quote_start=5), dict(add, quote_start=0)), ["applied"] * 2)
        self.rows["s"] = dict(self.rows["a"], reference="single:1#5-9", content="印了两张",
                              start_char=5, end_char=9)
        self.assertEqual(self.apply(dict(add, evidence=["s"])), ["unchanged"])
        self.assertEqual(sorted(f.evidence[0]["start_char"] for f in self.facts()), [0, 5])

    def scheduled_message(self, text, page_chars):
        from src.memory.conversation_store import ConversationStore
        from src.memory.source_policy import SourcePolicy
        from src.memory.v3 import scheduler
        from src.memory.v3.turns import TurnLedger

        root = self.enterContext(tempfile.TemporaryDirectory())
        chat = ConversationStore(root, max_turns=0)
        self.addCleanup(chat.close)
        ledger = TurnLedger(chat)
        scheduler.init(self.db)
        session = SimpleNamespace(profile_id="fixture", conversation_store=chat)
        app = SimpleNamespace(state=SimpleNamespace())
        config = {"page_chars": page_chars}
        manager = SimpleNamespace(_storage_root=root, _profile_id=SourcePolicy(root).profile,
                                  engine_version=EngineVersion("fixture", "a"*32, "v3", "b"*32, 1),
                                  facts=SimpleNamespace(get_all=self.facts))

        def prepare():
            return scheduler.prepare(self.db, session, app, {}, config=config, reason="manual",
                                     now=datetime(2035, 1, 1).timestamp())

        turn = ledger.accept("single", [ledger.instance], None, {"message": text})
        mid = chat.append("user", text, turn=turn)
        turn.finish("failed")
        return SourcePolicy(root), mid, manager, config, prepare

    def test_restrict_first_identical_span_preserves_second_event(self):
        from src.memory.v3 import scheduler, visibility

        text = "blueblue"
        policy, mid, manager, _, prepare = self.scheduled_message(text, 4)
        first = prepare()

        def write(work):
            ref, = work["rows"]
            op = dict(op="add", kind="experience", evidence=[ref], quote="blue", content="blue")
            return operations.apply(self.db, [op], work["rows"])[0]

        removed = write(first)
        self.assertTrue(scheduler.ack(self.db, first))
        second = prepare()
        retained = write(second)
        self.assertNotEqual(removed["id"], retained["id"])
        policy.restrict("single", mid, "no_record", content=text, start=0, end=4)
        # A completed window might never be reissued. Check authorized reads first.
        self.assertEqual([f.id for f in visibility.authorized(manager)], [retained["id"]])
        revised = prepare()
        self.assertEqual([f.id for f in visibility.authorized(manager)], [retained["id"]])
        self.assertFalse(scheduler.ack(self.db, second))
        self.assertEqual(list(revised["rows"]), [f"single:{mid}#4-8"])
        retry = write(revised)
        self.assertEqual((retry["status"], retry["id"]), ("unchanged", retained["id"]))
        hidden, kept = self.facts()
        self.assertEqual((hidden.id, hidden.archive_reason), (removed["id"], "source_changed"))
        self.assertEqual((kept.evidence[0]["start_char"], kept.evidence[0]["end_char"]), (4, 8))
        self.assertTrue(scheduler.ack(self.db, revised))
        self.assertIsNone(prepare())

    def test_masked_gap_cannot_serve_as_part_of_a_quote(self):
        text = "teal🟦navy"
        policy, mid, _, _, prepare = self.scheduled_message(text, 20)
        policy.restrict("single", mid, "no_record", content=text, start=4, end=5)
        self.rows = prepare()["rows"]
        ref, = self.rows
        masked = self.rows[ref]["content"]
        self.assertEqual(masked, "teal navy")
        add = dict(op="add", evidence=[ref], content="tones", quote=masked)
        self.assertEqual(self.apply(add, dict(add, quote=" navy"), dict(add, quote="navy")),
                         ["blocked", "blocked", "applied"])
        self.assertEqual(self.facts()[0].evidence[0]["start_char"], 5)

    def test_restricting_a_literal_space_invalidates_a_crossing_quote(self):
        from src.memory.v3 import visibility
        text = "jade blue"
        policy, mid, manager, _, prepare = self.scheduled_message(text, 20)
        work = prepare()
        self.rows = work["rows"]
        op = dict(op="add", evidence=list(self.rows), content=text, quote=text)
        self.assertEqual(self.apply(op), ["applied"])
        policy.restrict("single", mid, "no_record", content=text, start=4, end=5)
        self.assertFalse(visibility.authorized(manager))
        revised = prepare()
        self.assertNotEqual(revised["key"], work["key"])
        self.assertEqual(self.facts()[0].archive_reason, "source_changed")
        self.rows = revised["rows"]
        self.assertEqual(self.apply(op), ["blocked"])

    def test_partial_restriction_after_first_page_and_partial_commit(self):
        from src.memory.v3 import scheduler, visibility

        def write(page, quote=None):
            (ref, source), = page["rows"].items()
            text = quote or source["content"]
            result, = operations.apply(self.db, [dict(op="add", evidence=[ref], quote=text,
                                                     content=text, kind="experience")], page["rows"])
            return result

        text = "bluenavyjadegoldblue"
        policy, mid, manager, config, prepare = self.scheduled_message(text, 4)
        first = prepare()
        original = write(first)
        self.assertTrue(scheduler.ack(self.db, first))
        second = prepare()
        other = write(second)
        self.assertTrue(scheduler.ack(self.db, second))
        third = prepare()
        off_page = write(third)
        self.assertTrue(scheduler.ack(self.db, third))
        pending = prepare()
        removed = write(pending)
        self.assertEqual([r["status"] for r in (original, other, off_page, removed)], ["applied"] * 4)
        self.assertEqual(len(visibility.authorized(manager)), 4)
        policy.restrict("single", mid, "no_record", content=text, start=12, end=16)
        config["page_chars"] = 8
        revised = prepare()
        self.assertNotEqual(first["key"], revised["key"])
        self.assertFalse(scheduler.ack(self.db, pending))
        self.assertEqual(list(revised["rows"]), [f"single:{mid}#0-8"])
        # Revalidation must finish before handing this page to the model.
        kept = visibility.authorized(manager)
        self.assertEqual([f.id for f in kept], [original["id"], other["id"], off_page["id"]])
        self.assertTrue(all(f.evidence[0]["content_hash"] == message_hash("bluenavyjade    blue") for f in kept))
        for fact in reversed(kept[:2]):
            retry = write(revised, fact.content)
            self.assertEqual((retry["status"], retry["id"]), ("unchanged", fact.id))
        self.assertEqual(len(self.facts()), 4)
        hidden = self.facts()[3]
        self.assertEqual(hidden.archive_reason, "source_changed")
        self.assertFalse(hidden.is_active())
        self.assertEqual(visibility.authorized(manager), kept)
        self.assertTrue(scheduler.ack(self.db, revised))
        last = prepare()
        self.assertEqual(list(last["rows"]), [f"single:{mid}#8-16"])
        retry = write(last, "jade")
        self.assertEqual((retry["status"], retry["id"]), ("unchanged", off_page["id"]))
        self.assertEqual(last["rows"][f"single:{mid}#8-16"]["content"], "jade    ")
        self.assertTrue(scheduler.ack(self.db, last))
        tail = prepare()
        self.assertEqual(list(tail["rows"]), [f"single:{mid}#16-20"])
        another = write(tail, "blue")
        self.assertEqual(another["status"], "applied")
        self.assertNotIn(another["id"], (original["id"], other["id"], off_page["id"], removed["id"]))
        self.assertTrue(scheduler.ack(self.db, tail))
        self.assertIsNone(prepare())
        visible = visibility.authorized(manager)
        self.assertEqual(visible[:3], kept)
        self.assertEqual([f.content for f in visible], ["blue", "navy", "jade", "blue"])

    def test_partial_page_cannot_withdraw_or_reauthorize_other_spans(self):
        self.rows = {"a": row(5, "tealnavygray", turn_id="closed")}
        add = dict(op="add", evidence=["a"], kind="experience")
        self.apply(*(dict(add, content=q, quote=q) for q in ("teal", "navy")))
        before = self.facts()
        current = row(5, "tealnavy", turn_id="closed")
        self.rows = {"p": dict(current, reference="single:5#0-4", start_char=0, end_char=4, content="teal")}
        self.assertEqual(self.apply(), [])
        with self.assertRaisesRegex(ValueError, "full_source_required"):
            operations.revalidate_source(self.db, old=self.rows["p"], msg=self.rows["p"])
        self.assertEqual(self.facts(), before)
        operations.revalidate_source(self.db, self.rows["p"], current)
        self.assertEqual([f.id for f in self.facts() if f.is_active()], [f.id for f in before])

    def test_empty_decision_after_partial_restriction_hides_invalid_evidence(self):
        self.rows["r"] = row(10, "wood clay", turn_id="sealed")
        a = dict(op="add", content="clay", evidence=["r"], quote="clay")
        self.assertEqual(self.apply(a), ["applied"])
        self.rows["r"] = row(10, "wood", turn_id="sealed")
        self.assertEqual(self.apply(), [])
        self.assertFalse(self.facts()[0].is_active())
        self.assertEqual(self.topics.directory(self.db), [])

    def test_reused_message_number_in_another_turn_is_not_replay(self):
        self.rows["a"]["turn_id"] = "original"
        self.assertEqual(self.apply(self.add), ["applied"])
        self.rows["a"]["turn_id"] = "replacement"
        self.assertEqual(self.apply(self.add), ["applied"])
        self.assertNotEqual(self.facts()[0].id, self.facts()[1].id)

    def test_full_view_hook_keeps_other_pages_and_hides_before_model(self):
        old = row(11, "tealnavygray", turn_id="closed")
        self.rows = {"r": old}
        add = dict(op="add", kind="experience", evidence=["r"])
        self.apply(*(dict(add, quote=q, content=q) for q in ("teal", "navy", "gray")))
        before = self.facts()
        current = row(11, "tealnavy", turn_id="closed")
        operations.revalidate_source(self.db, old, current)
        visible = [f for f in self.facts() if f.is_active()]
        self.assertEqual([f.id for f in visible], [f.id for f in before[:2]])
        self.assertTrue(all(f.evidence[0]["content_hash"] == current["content_hash"] for f in visible))
        self.rows = {"r": dict(current, reference="single:11#0-4", start_char=0, end_char=4, content="teal")}
        self.assertEqual(self.apply(dict(add, content="teal", quote="teal")), ["unchanged"])
        self.assertEqual([f for f in self.facts() if f.is_active()], visible)
        operations.revalidate_source(self.db, current, None)
        self.assertFalse(any(f.is_active() for f in self.facts()))

    def test_partial_restriction_with_minimal_rows(self):
        self.rows = {"k": row(13, "print card")}
        keep = dict(op="add", evidence=["k"], quote="print", content="print")
        self.apply(keep, dict(keep, quote="card", content="card"))
        self.rows = {"k": row(13, "print")}
        self.assertEqual(self.apply(keep), ["unchanged"])
        self.assertEqual([f.content for f in self.facts() if f.is_active()], ["print"])

    def test_speaker_source_and_exact_evidence(self):
        for bad in (dict(role="assistant"), dict(source="web", reference="web:1"),
                    dict(content_hash="0"*64), dict(reference="single:3"), dict(role="tool"),
                    dict(generation_status="failed"), dict(foreign_speaker=True, role="assistant")):
            self.rows["x"] = dict(self.rows["a"], **bad)
            self.assertIn(self.apply(dict(self.add, evidence=["x"]))[0], ("invalid", "blocked"))
        self.rows["x"] = row(4, "色块很亮", source="reflection", reference="reflection:4", role="assistant")
        thought = dict(op="add", content="色块明亮", evidence=["x"], quote="色块很亮")
        self.assertEqual(self.apply(thought, dict(thought, subject="self")), ["blocked", "applied"])
        fact, = self.facts()
        self.assertEqual(fact.evidence[0]["assertion"], "inner_thought")
        self.assertEqual(fact.source, "reflection")
        self.rows["d"] = dict(self.rows["a"], no_record=True)
        self.assertEqual(self.apply(dict(self.add, evidence=["d"])), ["blocked"])

    def test_invalid_items_and_atomic_group(self):
        good = dict(self.add, group="g")
        bad = dict(self.add, group="g", evidence=["b"], quote="没有这段")
        self.assertEqual(self.apply(good, dict(self.add, evidence=["c"]), bad, {"op":"keep"},
                                    None, dict(self.add, evidence=["?"]), dict(self.add, related_ids=["?"])),
                         ["blocked", "applied", "invalid", "unchanged", "invalid", "invalid", "invalid"])
        self.assertEqual([f.evidence[0]["id"] for f in self.facts()], [3])
        self.assertEqual(self.apply(good), ["applied"])
        self.assertTrue(self.db.in_transaction)

    def test_scheduler_reference_then_forget_corrected_id(self):
        self.rows["single:1"] = dict(self.rows["a"], start_char=0, end_char=6)
        self.assertEqual(self.apply(dict(self.add, evidence=["single:1"])), ["applied"])
        original, = self.facts()
        edit = change("update", original, "b", "昨天印了三张", content="印了三张")
        self.assertEqual(self.apply(edit), ["applied"])
        current, = self.facts()
        self.assertEqual(original.id, current.id)
        self.rows["z"] = row(5, "忘掉试印次数")
        stale = change("forget", original, "z", "忘掉试印次数", subject="user")
        forget = dict(stale, expected_revision=revision(current))
        self.assertEqual(self.apply(stale, forget, forget, allow_forget=True),
                         ["blocked", "applied", "unchanged"])
        self.assertEqual(self.apply(dict(self.add, quote="印了两张")), ["blocked"])
        self.assertFalse(any(f.is_active() for f in self.facts()))

    def test_group_speaker_and_secondary_evidence(self):
        self.rows["g"] = row(6, "blue", source="group:art", reference="g", speaker="author")
        add = dict(op="add", evidence=["g", "a"], quote="blue", content="蓝色印刷")
        self.assertEqual(self.apply(dict(add, quotes={"a": "fabricated"}), add), ["invalid", "applied"])
        fact, = self.facts()
        self.assertEqual(fact.evidence[0]["speaker"], "author")
        self.assertEqual([e["source"] for e in fact.evidence], ["group:art", "single"])

    def test_silent_field_changes_and_unsupported_dates(self):
        self.assertEqual(self.apply(dict(self.add, weight="bad"), dict(self.add, source="manual"),
                                    dict(self.add, event_date="2013-02-30")),
                         ["invalid"] * 3)
        self.apply(self.add)
        fact, = self.facts()
        self.assertEqual(self.apply(change("reinforce", fact, "b", "更正", content="不应改写")),
                         ["invalid"])

    def test_model_supplied_dates_survive_without_literal_calendar_text(self):
        for index, (quote, proposed) in enumerate([
                ("早些时候试了纸样", "2023-12-01"), ("试过纸样", "2024-01-03"),
                ("昨天或前天试了纸样", "2024-01-02")], 10):
            self.rows["x"] = row(index, quote)
            op = dict(self.add, content=quote, quote=quote, evidence=["x"],
                      kind="experience", event_date=proposed, occurred_from=proposed,
                      occurred_to=proposed)
            self.assertEqual(self.apply(op, op), ["applied", "unchanged"])
            fact = next(f for f in self.facts() if f.evidence[0]["id"] == index)
            self.assertEqual((fact.event_date, fact.occurred_from, fact.occurred_to,
                              fact.date_basis, fact.expires_at), (proposed, proposed, proposed, "unknown", None))
            self.assertTrue(fact.recorded_at)
            self.assertEqual(fact.evidence[0]["quote_hash"], message_hash(quote))
            self.assertEqual(fact.evidence[0]["timestamp"], self.rows["x"]["timestamp"])

    def test_unknown_plan_remains_open_until_explicit_date_update(self):
        self.rows["p"] = row(15, "过些时候再校样")
        plan = dict(self.add, evidence=["p"], quote="过些时候再校样", content="再校样",
                    event_status="planned", date_basis="unknown")
        self.assertEqual(self.apply(plan), ["applied"])
        fact, = self.facts()
        self.assertEqual(fact.status_on(date(2030, 1, 1)), "planned")
        self.assertIsNone(fact.event_date)
        self.assertIsNone(fact.expires_at)
        edit = change("update", fact, "b", "更正", event_date="2024-01-09")
        self.assertEqual(self.apply(edit), ["applied"])
        self.assertEqual(self.facts()[0].event_date, "2024-01-09")

    def test_supported_range_and_conflicting_boundary(self):
        quote = "从2024-01-01到2024-01-02校样"
        self.rows["p"] = row(15, quote)
        op = dict(self.add, evidence=["p"], quote=quote, content="校样",
                  occurred_from="2024-01-01", occurred_to="2024-01-02")
        self.assertEqual(self.apply(dict(op, occurred_to="2023-12-31"), op), ["invalid", "applied"])
        fact, = self.facts()
        self.assertEqual((fact.occurred_from, fact.occurred_to, fact.event_date),
                         ("2024-01-01", "2024-01-02", None))

    def test_merge_accepts_user_with_character_context(self):
        self.rows.update(u=row(7, "看到了"), r=row(8, "你偏爱细纹纸", role="assistant"),
                         x=row(9, "我用纸"), y=row(10, "我用纸张"))
        for key in ("x", "y"):
            quote = self.rows[key]["content"]
            self.assertEqual(self.apply(dict(op="add", content=quote, quote=quote,
                                             evidence=[key])), ["applied"])
        a, b = self.facts()
        op = change("merge", a, "u", "看到了", target_id=b.id, target_revision=revision(b),
                    content="偏爱细纹纸", quotes={"r": "你偏爱细纹纸"})
        self.assertEqual(self.apply(dict(op, evidence=["u", "r"])), ["applied"])

    def test_mixed_user_evidence_is_order_independent_and_revocable(self):
        self.rows["r"] = row(8, "细纹纸", role="assistant")
        self.rows["u"] = row(7, "就选这个")
        op = dict(op="add", kind="stable", content="偏爱细纹纸", evidence=["r"],
                  quote="细纹纸", quotes={"u": "就选这个"})
        mixed = dict(op, evidence=["r", "u"])
        self.assertEqual(self.apply(op, dict(mixed, quotes={"u": "伪造"}), mixed),
                         ["blocked", "invalid", "applied"])
        fact, = self.facts()
        self.assertEqual([e["speaker_role"] for e in fact.evidence], ["assistant", "user"])
        operations.revalidate_source(self.db, self.rows["u"], None)
        self.assertTrue(self.facts()[0].archived)

    def test_explicit_subject_correction_requires_user_evidence(self):
        self.rows["r"] = row(8, "试印", role="assistant")
        self.apply(dict(self.add, subject="self"))
        fact, = self.facts()
        edit = change("update", fact, "r", "试印", subject="user")
        mixed = dict(edit, evidence=["r", "b"], quotes={"b": "更正"})
        self.assertEqual(self.apply(edit, mixed), ["blocked", "applied"])
        current, = self.facts()
        self.assertEqual(current.subject, "user")
        self.assertEqual([e["id"] for e in current.evidence], [8, 2, 1])

    def test_reinforce_requires_fresh_user_in_mixed_sources(self):
        self.apply(self.add)
        fact, = self.facts()
        self.rows["r"] = row(8, "试印", role="assistant")
        op = change("reinforce", fact, "r", "试印")
        reused = dict(op, evidence=["r", "a"], quotes={"a": self.add["quote"]})
        fresh = dict(op, evidence=["r", "b"], quotes={"b": "更正"})
        self.assertEqual(self.apply(reused, fresh), ["unchanged", "applied"])
        self.assertEqual([e["id"] for e in self.facts()[0].evidence], [1, 8, 2])

    def test_literal_rewrite_also_keeps_implicit_routing_dependencies(self):
        self.apply(dict(self.add, related_topics=["纸张"]))
        fact, = self.facts()
        edit = change("update", fact, "b", "昨天印了三张", content="印了三张")
        self.assertEqual(self.apply(edit), ["applied"])
        self.assertEqual(self.topics.for_fact(self.db, fact.id), ["印刷", "纸张"])
        operations.revalidate_source(self.db, self.rows["a"], None)
        self.assertTrue(self.facts()[0].archived)

    def test_topic_move_preserves_event_date_and_evidence(self):
        self.apply(self.add)
        fact, = self.facts()
        self.rows["x"] = row(9, "今天换目录", timestamp=datetime(2024, 2, 1, 12).timestamp())
        self.assertEqual(self.apply(change("update", fact, "x", "今天换目录", topic="版画")), ["applied"])
        moved, = self.facts()
        self.assertEqual(moved.timeline["id"], fact.timeline["id"])
        self.assertEqual(moved.event_date, fact.event_date)
        # A later relabel must keep the original assertion and also depend
        # on the message authorizing its new topic.
        self.assertEqual(moved.evidence[:-1], fact.evidence)
        self.assertEqual(moved.evidence[-1]["id"], 9)
        self.assertEqual(moved.evidence[-1]["source"], "single")
        self.assertEqual(self.topics.for_fact(self.db, moved.id), ["版画"])

    def test_summary_cannot_write_its_own_group_topic_onto_members(self):
        a, b = self.pair()
        before = self.topics.directory(self.db)
        self.rows["g"] = row(6, "zircon", source="group:art", reference="g", speaker="author")
        proposal = dict(op="consolidate", member_ids=[a.id, b.id], content="zircon", evidence=["g"],
                        quote="zircon", member_revisions={a.id:revision(a), b.id:revision(b)})
        for field in ({"topic":"zircon"}, {"related_topics":["zircon"]}):
            self.assertEqual(self.apply(dict(proposal, **field)), ["invalid"])
            self.assertEqual(before, self.topics.directory(self.db))

    def test_normalized_topic_activity_and_alias_noop_keeps_edges_and_revisions(self):
        self.add.update(topic="Press Line", related_topics=["Ink", "Paper"], activity="Stamp")
        a, b = self.pair()
        self.topics.assign(self.db, a, "Press Line", ["Ink", "Paper"], aliases=["Printer"])
        self.topics.link(self.db, a.id, b.id, "related_to")
        before = self.topics.directory(self.db)
        writes = self.db.execute("SELECT revision FROM v3_fact_state").fetchone()[0]
        for fields in (dict(topic="Press Line"), dict(topic="  ＰＲＥＳＳ   line  "),
                       dict(topic="printer", related_topics=["INK", "Paper", "ink", "Printer"]),
                       dict(related_topics=["Paper", "Ink"]), dict(activity=" ＳＴＡＭＰ ")):
            with self.subTest(fields=fields):
                op = change("update", a, "b", "更正", **fields)
                self.assertEqual(self.apply(op), ["unchanged"])
        self.assertEqual(self.facts(), [a, b])
        self.assertEqual(self.topics.directory(self.db), before)
        self.assertEqual(self.topics.for_fact(self.db, a.id), ["Press Line", "Ink", "Paper"])
        self.assertTrue(self.topics.edges(self.db, a.id))
        self.assertEqual(self.db.execute("SELECT revision FROM v3_fact_state").fetchone()[0], writes)
        self.assertEqual(self.apply(change("update", a, "b", "更正", related_topics=["Ink"])), ["applied"])
        updated = self.facts()[0]
        self.assertEqual(updated.versions, [a.snapshot()])
        self.assertEqual(self.topics.for_fact(self.db, a.id), ["Press Line", "Ink"])
        self.assertEqual(self.apply(change("update", updated, "b", "更正", activity="Cut")), ["applied"])
        self.assertEqual(self.facts()[0].timeline["activity"], "cut")

    def test_records_from_before_types_existed_can_be_updated(self):
        self.apply(self.add)
        original, = self.facts()
        for date, kind in ((None, "stable"), ("2024-01-02", "event")):
            older = replace(original, kind="", event_status="", event_date=date, category="milestone")
            with self.subTest(date=date):
                self.db.execute("SAVEPOINT s")
                self.store.save_facts(self.db, [older])
                current, = self.facts()
                self.assertEqual(self.apply(change("update", current, "b", "昨天印了三张", content="昨天印了三张。")),
                                 ["applied"])
                fact, = self.facts()
                self.assertEqual((fact.content, fact.kind, fact.event_date), ("昨天印了三张。", kind, date))
                self.db.execute("ROLLBACK TO s")
                self.store.save_facts(self.db, [older])
                current, = self.facts()
                self.assertEqual(self.apply(change("update", current, "b", "昨天印了三张", weight=1.5)), ["applied"])
                self.assertEqual(self.facts()[0].kind, kind)
                self.db.execute("ROLLBACK TO s")

    def test_runner_pauses_on_repeated_current_topic_updates(self):
        import asyncio
        from src.memory.engine import EngineRegistry
        from src.memory.v3 import runner
        root = self.enterContext(tempfile.TemporaryDirectory())
        registry = EngineRegistry(root, "fixture")
        version = registry.activate(registry.ensure(), "v3", "b" * 32)
        store = self.store.V3Store(registry, version)
        manager = SimpleNamespace(facts=store, engine_version=version)
        with store.transaction() as db:
            operations.apply(db, [self.add], self.rows)
        original, = store.get_all()

        async def decide(work, context):
            current, = store.get_all()
            op = change("update", current, "b", "更正", topic=current.timeline["topic"])
            return {"operations": [op], "continue": True}

        work = dict(key="repeated-topic", rows=self.rows, mandates=[], visible_ids=[original.id])
        result = asyncio.run(runner.run(manager, work, decide=decide, read=None,
                                        validate=lambda: True, max_requests=4))
        self.assertEqual((result["status"], result["progress_count"]), ("paused_no_progress", 0))
        self.assertEqual(store.get_all(), [original])

    def test_store_corruption_propagates(self):
        self.db.execute("INSERT INTO v3_facts VALUES('broken',0,'{')")
        with self.assertRaises(ValueError):
            self.apply(self.add)

    def test_database_failure_is_not_a_model_decision(self):
        with patch.object(self.store, "save_facts", side_effect=sqlite3.OperationalError("disk")):
            with self.assertRaises(sqlite3.OperationalError):
                self.apply(self.add)
        self.assertFalse(self.topics.directory(self.db))
        self.assertEqual(self.apply(self.add), ["applied"])

    def test_completion_cannot_postdate_all_its_sources(self):
        op = dict(self.add, event_date="2099-01-01")
        self.assertEqual(self.apply(op), ["invalid"])
        self.assertEqual(self.apply(dict(op, event_status="planned")), ["applied"])

    def test_anchored_plan(self):
        self.rows["a"] = row(1, "下周一试印")
        plan = dict(self.add, quote="下周一试印", content="试印", event_status="planned")
        self.assertEqual(self.apply(dict(plan, event_date="2024-02-30"),
                                    dict(plan, event_status="invalid", event_date="2024-01-08"),
                                    dict(plan, event_date="2024-01-08", date_basis="relative")),
                         ["invalid", "invalid", "applied"])
        fact, = self.facts()
        self.assertEqual((fact.event_date, fact.date_basis, fact.event_status),
                         ("2024-01-08", "relative", "planned"))
        self.assertEqual(fact.status_on(date(2024, 2, 1)), "unconfirmed")

    def test_dated_activity(self):
        self.rows["a"] = row(1, "2024-01-02 试印")
        add = dict(self.add, content="试印", quote=self.rows["a"]["content"], activity="试印",
                   event_date="2024-01-02", date_basis="explicit")
        self.assertEqual(self.apply(add), ["applied"])
        fact, = self.facts()
        self.assertEqual(fact.timeline["activity"], "试印")

    def test_confirmation_requires_independent_user_evidence(self):
        self.apply(self.add)
        fact, = self.facts()
        self.rows["d"] = dict(self.rows["c"], role="assistant")
        confirm = change("reinforce", fact, "a", self.add["quote"])
        self.assertEqual(self.apply(confirm, dict(confirm, evidence=["d"]), dict(confirm, evidence=["c"])),
                         ["unchanged", "blocked", "applied"])
        updated, = self.facts()
        self.assertEqual([e["id"] for e in updated.evidence], [1, 3])
        self.assertEqual(updated.record_version, 2)

    def test_link_target_revision_and_distinct_events(self):
        a, b = self.pair()
        link = change("link", a, "b", "更正", target_id=b.id)
        merge = dict(link, op="merge", target_revision="stale", content="印刷")
        self.assertEqual(self.apply(link, dict(link, target_revision="old"), merge,
                                    dict(link, target_revision=revision(b))),
                         ["invalid", "blocked", "blocked", "applied"])
        self.assertTrue(all(f.is_active() for f in self.facts()))
        edge, = self.topics.edges(self.db, a.id)
        self.assertEqual(edge["to_id"], b.id)
        self.assertEqual(edge["evidence"], ["single:2#0-2"])

    def test_irrelevant_fields_do_not_bypass_replay_or_mutate_another_action(self):
        self.apply(self.add)
        fact, = self.facts()
        self.assertEqual(self.apply(dict(self.add, relation="related_to"),
                                    change("reinforce", fact, "c", self.add["quote"], event_status="planned"),
                                    change("update", fact, "c", self.add["quote"], expected_version=1),
                                    dict(self.add, event_ref="unseen")), ["invalid"] * 4)
        self.assertEqual(self.facts(), [fact])

    def test_invalid_command_rolls_back_edge_and_previous_changes_in_group(self):
        a, b = self.pair()
        link = change("link", a, "b", "更正", target_id=b.id, target_revision=revision(b), group="h")
        edit = change("update", b, "b", "昨天印了三张", content="印了三张", group="h")
        stale = dict(edit, expected_revision="stale")
        self.assertEqual(self.apply(link, edit, stale), ["blocked"]*3)
        self.assertFalse(self.topics.edges(self.db, a.id))
        self.assertEqual(self.facts(), [a, b])
        self.assertEqual(self.apply(link), ["applied"])

    def test_same_message_can_document_plan_and_completion(self):
        self.rows["a"] = row(1, "今天准备试印，后来已完成")
        self.apply(dict(self.add, content="试印", event_status="planned", quote="今天准备试印"))
        fact, = self.facts()
        done = change("update", fact, "a", "后来已完成", event_status="completed")
        self.assertEqual(self.apply(done), ["applied"])
        self.assertEqual(self.facts()[0].event_status, "completed")

    def test_merge_preserves_both_originals(self):
        self.add = dict(op="add", evidence=["a"], quote="印了两张", content="双色试印")
        a, b = self.pair()
        merged = change("merge", a, "b", "更正", target_id=b.id, target_revision=revision(b),
                        content="双颜色试印")
        self.assertEqual(self.apply(merged), ["applied"])
        old, new = self.facts()
        self.assertEqual(old.merged_into, new.id)
        self.assertEqual(new.content, merged["content"])
        self.assertTrue({1, 3}.issubset(e["id"] for e in new.evidence))
        self.assertEqual(new.versions, [b.snapshot()])
        self.assertTrue(old.archived)

    def test_protection_and_lifecycle(self):
        a, b = self.pair()
        forget = change("forget", a, "b", "更正")
        self.assertEqual(self.apply(forget), ["blocked"])
        for key in ("pinned", "is_manual", "curation_protected"):
            setattr(a, key, True)
            self.store.save_facts(self.db, [a, b])
            self.assertEqual(self.apply(change("forget", a, "b", "更正"), allow_forget=True), ["blocked"])
            setattr(a, key, False)
        self.store.save_facts(self.db, [a, b])
        self.assertEqual(self.apply(forget, change("archive", b, "b", "更正"), allow_forget=True),
                         ["applied"] * 2)
        self.assertEqual({f.archive_reason for f in self.facts()}, {"forgotten", "archived"})
        self.assertFalse(any(f.is_active() for f in self.facts()))

    def test_coverage_requires_current_members(self):
        a, b = self.pair()
        op = dict(op="consolidate", member_ids=[a.id, b.id], content="两次试印", evidence=["a"],
                  quote=self.add["quote"], member_revisions={a.id:revision(a), b.id:revision(b)})
        self.assertEqual(self.apply(dict(op, member_revisions={}), dict(op, member_revisions={
            a.id:revision(a), b.id:"old"}), op, op), ["invalid", "blocked", "applied", "unchanged"])
        self.assertEqual([f.archive_reason for f in self.facts()], ["consolidated"]*2)
        self.assertEqual(self.topics.directory(self.db)[0]["summary"], op["content"])
        archived = next(f for f in self.facts() if f.id == a.id)
        self.assertEqual(self.apply(change("update", archived, "b", "昨天印了三张", content="印了三张")),
                         ["applied"])
        self.assertEqual(self.topics.directory(self.db)[0]["summary"], "")
