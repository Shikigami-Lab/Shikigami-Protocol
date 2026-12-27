"""Exercise source binding at the same boundaries as chat, reflection and extraction."""
import unittest
import json
from types import SimpleNamespace as NS

from src.agent.memory_tools import Add, Update, _commit
from src.memory.long_term_store import LongTermFact, fact_action_revision
from src.memory.v3 import cognition, outbox, visibility
from src.memory.v3.store import V3Store
import test_v3_channels as channels
import test_v3_operations as commands


class PersonalNotes(unittest.IsolatedAsyncioTestCase):
    setUp = channels.Channels.setUp
    snapshot = channels.Channels.snapshot
    change = channels.Channels.change

    async def test_agent_insight_survives_reopen_without_loosening_other_sources(self):
        m = self.manager
        store = m.facts
        note = "The violet marbling on a book cover makes me want to learn bookbinding."
        result = _commit(store, NS(), Add(subject="self", note=note))
        self.assertTrue(result["changed"])
        rev, cursors, records = store.extraction_snapshot()
        records.extend(LongTermFact(content="violet " + origin, subject=subject,
                                   source=origin, is_manual=False)
                       for origin, subject in (("auto", "self"), ("agent", "user"), ("agent", "shared")))
        self.assertTrue(store.apply_extraction(rev, records, cursors))
        m.facts = V3Store(store.registry, store.version)
        visible = visibility.authorized(m, active=True)
        self.assertEqual([f.content for f in visible], [note])
        for channel, body in (await self.snapshot()).items():
            self.assertIn(note, body, channel)
        edit = Update(fact_id=result["id"], revision=fact_action_revision(visible[0]),
                      note="I want to make a violet book cover.")
        _commit(m.facts, NS(memory_revisions={result["id"]:edit.revision}), edit)
        self.assertEqual([f.content for f in visibility.authorized(m, active=True)], [edit.note])

    async def test_self_edit_does_not_detach_a_revocable_source(self):
        mid = await self.change("The violet glaze is new.", op="add", subject="self",
                                content="I want to try the new violet glaze.")
        m = self.manager
        f, = visibility.authorized(m, active=True)
        rev = fact_action_revision(f)
        _commit(m.facts, NS(memory_revisions={f.id:rev}),
                Update(fact_id=f.id, revision=rev, note="I like the new violet glaze."))
        current, = visibility.authorized(m, active=True)
        self.assertEqual(current.evidence, f.evidence)
        channels.SourcePolicy.for_session(self.session).restrict("single", mid, "no_record")
        self.assertFalse(visibility.authorized(m, active=True))


class BindSources(unittest.TestCase):
    setUp = commands.Commands.setUp
    apply = commands.Commands.apply
    facts = commands.Commands.facts

    def test_profile_uses_ids_and_keeps_the_two_source_spans(self):
        data = dict(content="Keeps prints.\nCounts them twice.", reason="New exhibition.",
                    evidence=["a", "b"], line_evidence=[["a"], ["b"]])
        draft, _ = cognition._candidate(json.dumps(data), "portrait", dict(fields={},refs=[]),
                                        {}, self.rows)
        self.assertEqual(draft["parts"], [[0], [1]])
        self.assertEqual([r["id"] for r in draft["refs"]], [1, 2])

    def test_one_message_can_support_different_facts_and_replay(self):
        left = dict(op="add", content="Uses copper relief plates.", evidence=["a"])
        right = dict(left, content="Prefers linen paper.")
        self.rows["a"] = commands.row(1, "I use copper relief plates and prefer linen paper.")
        self.assertEqual(self.apply(left, right), ["applied", "applied"])
        self.assertEqual(self.apply(right, left), ["unchanged", "unchanged"])
        self.assertEqual(len(self.facts()), 2)

    def test_independent_passages_keep_separate_offsets_without_a_quote(self):
        text = "The oar is cedar. The seat is ash."
        self.rows = {"row": commands.row(5, text)}
        first = dict(op="add", content="The seat is ash.", evidence=["row"])
        second = dict(first, content="The oar is cedar.")
        self.assertEqual(self.apply(first, second), ["applied", "applied"])
        for f in self.facts():
            ref, = f.evidence
            self.assertEqual(text[ref["start_char"]:ref["end_char"]], f.content)

    def test_legacy_address_form_does_not_need_a_quote_map(self):
        self.rows = {"v":commands.row(6, "Linden, the dye has set.")}
        proposal = dict(content="Enjoys dyeing.",reason="Observed.",evidence=["v"],
                        address_forms=[dict(form="Linden")])
        draft, _ = cognition._candidate(json.dumps(proposal), "portrait", dict(fields={},refs=[]),
                                        {}, self.rows)
        self.assertEqual(draft["fields"]["address_forms"]["forms"][0]["form"], "Linden")

    def test_mandate_binds_the_selected_statement(self):
        op = dict(op="record", evidence=["a"], commitment_id="prints", version=1, values={"copies":2})
        task = dict(id="prints", version=1, fields=["copies"], status="active")
        intent = outbox.prepare(op, dict(rows=self.rows, mandates=[task]))
        self.assertEqual(intent["quote"],self.rows["a"]["content"])

    def test_explicit_and_implicit_source_are_the_same_write(self):
        self.rows = {"w": commands.row(14, "I fired the vase before noon.")}
        op = dict(op="add",content="The vase was fired in the morning.", evidence=["w"])
        copied = dict(op,quote=self.rows["w"]["content"])
        self.assertEqual(self.apply(copied, op), ["applied", "unchanged"])
        self.assertEqual(len(self.facts()), 1)

    def test_update_uses_the_existing_subject_to_bind_the_speaker(self):
        self.rows = {"j":commands.row(3, "I like steam whistles.", role="assistant")}
        self.assertEqual(self.apply(dict(op="add", subject="self", content="I like whistles.")), ["applied"])
        fact, = self.facts()
        self.rows = {"k":commands.row(4, "And now?"),
                     "l":commands.row(5, "I prefer bells now.", role="assistant")}
        edit = dict(op="update", id=fact.id, expected_revision=fact_action_revision(fact),
                    content="I prefer bells.")
        self.assertEqual(self.apply(edit), ["applied"])
        self.assertEqual(self.facts()[0].evidence[0]["id"], 5)

    def test_line_references_do_not_need_a_second_list(self):
        data = dict(content="One.\nTwo.",reason="Fresh.",line_evidence=[["a"],["b"]])
        draft, _ = cognition._candidate(json.dumps(data), "portrait", dict(fields={},refs=[]),
                                        {}, self.rows)
        self.assertEqual(draft["parts"], [[0],[1]])

    def test_legacy_mapping_does_not_fall_back_to_a_different_message(self):
        self.rows = {"w":commands.row(1,"A windmill.")}
        op = dict(op="add", content="A windmill.", quotes={"x":"Wrong."})
        self.assertEqual(self.apply(op, dict(op, quotes={"w":"Wrong."})), ["invalid", "invalid"])
        self.assertEqual(self.facts(), [])

    def test_unique_message_is_already_bound_but_multiple_require_selection(self):
        op = dict(op="add",content="Uses vegetable dyes.")
        self.assertEqual(self.apply(op), ["invalid"])
        self.rows = {"d":commands.row(12, "I dye every skein with plants.")}
        self.assertEqual(self.apply(op), ["applied"])
        self.assertEqual(self.facts()[0].evidence[0]["id"], 12)

    def test_unknown_source_is_not_guessed(self):
        bad = dict(op="add",content="A",evidence=["no-row"])
        ok = dict(op="add",content="B",evidence=["a"])
        self.assertEqual(self.apply(bad, ok), ["invalid", "applied"])
        self.assertEqual([f.content for f in self.facts()], ["B"])
