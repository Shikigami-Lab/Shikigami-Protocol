import json
from unittest import IsolatedAsyncioTestCase, TestCase
from tempfile import TemporaryDirectory

from src.memory.curation import MemoryCuration
from src.memory.long_term_store import LongTermStore
from src.memory.recall import RecallCandidates

from src.memory.batch_curation import (
    make_review_batch, review_batch_messages, select_review_subjects, validate_batch_review,
)
from src.memory.long_term_store import LongTermFact


def fact(id, content="The character waved once.", age=1, **kwargs):
    return LongTermFact(id=id, content=content, source="auto", is_manual=False, updated_at=age, **kwargs)


def answer(*actions):
    return {"items": [
        {"id":i, "action":action, "reason":"Review reason"}
        for i,action in enumerate(actions, 1)
    ]}


class DailyRetentionTests(IsolatedAsyncioTestCase):
    async def test_model_can_archive_spent_logistics_without_erasing_history(self):
        root = self.enterContext(TemporaryDirectory())
        store = LongTermStore(root)
        rows = [fact("trip", "Prize at the festival", kind="experience", event_status="completed"),
                fact("gate", "Queue at entrance C", kind="event", event_status="completed"),
                fact("protected", "Keep the ticket", pinned=True)]
        self.assertTrue(store.apply_extraction(store.extraction_snapshot()[0], rows, {}))

        async def decide(batch):
            self.assertEqual({s.id for s, _ in batch.pairs}, {"trip", "gate"})
            return answer(*("archive" if s.id == "gate" else "keep" for s, _ in batch.pairs))

        service = MemoryCuration("test", store)
        await service.run_daily("2026-01-01", decide, review_limit=500)
        reopened = LongTermStore(root)
        self.assertEqual(set(RecallCandidates(reopened).indexable), {"trip", "protected"})
        archived = reopened.get_by_id("gate")
        self.assertEqual(archived.archive_reason, "low_value")
        service.restore("gate", archived.archive_revision)
        self.assertIn("gate", RecallCandidates(reopened).active)


class CapacityReviewTests(TestCase):
    def test_completed_record_becomes_reviewable_again_after_status_change(self):
        row = fact("a", "Collect the badge", kind="event", event_status="planned")
        batch = make_review_batch([row], [row], 1, 500)
        _, reviewed = validate_batch_review(batch, answer("keep"))
        row.event_status = "completed"
        self.assertEqual(select_review_subjects([row], reviewed, 500)[0], [row])

    def test_cap_selects_oldest_thirty_and_excludes_archives_and_protected(self):
        rows = [fact(f"f{i}", age=i) for i in range(45, 0, -1)]
        rows += [fact("protected", pinned=True), fact("archived", archived=True)]
        subjects, active = select_review_subjects(rows, {}, 20)
        self.assertEqual(active, 46)
        self.assertEqual([row.id for row in subjects], [f"f{i}" for i in range(1,31)])

    def test_repeat_evidence_weight_and_clock_do_not_requeue_but_content_does(self):
        row = fact("f1", "The character waved once.")
        batch = make_review_batch([row], [row], 1, 500)
        _, reviewed = validate_batch_review(batch, answer("keep"))
        row.updated_at += 10
        row.weight = 0.2
        row.evidence = [{"speaker_role":"assistant"}]
        self.assertEqual(select_review_subjects([row], reviewed, 500)[0], [])
        row.content = "The character nodded once."
        self.assertEqual(select_review_subjects([row], reviewed, 500)[0], [row])

    def test_batch_includes_only_verified_calendar_coordinates(self):
        first = fact("a", "Temporary counter this week", kind="event", category="change")
        first.evidence = [dict(source="single", id=2, local_date="2025-05-11", quote="sensitive"),
                          dict(source="single", id=3, local_date="not a date")]
        batch = make_review_batch([first], [first], 1, 1)
        prompt = review_batch_messages(batch, review_prompt="Assess utility.")[-1]["content"]
        self.assertEqual(json.loads(prompt)["records"][0]["subject"]["source_dates"], ["2025-05-11"])
        self.assertNotIn("sensitive", prompt)
        self.assertNotIn("not a date", prompt)

    def test_cross_batch_exact_target_and_capacity_in_request(self):
        first = fact("a", "The user prefers unsweetened tea.", kind="stable", category="preference")
        outside = fact("b", "The user prefers unsweetened tea.", kind="stable", category="preference")
        batch = make_review_batch([first], [first, outside], 2, 1, comparison=lambda *_: outside)
        payload = json.loads(review_batch_messages(batch, review_prompt="Judge utility.")[-1]["content"])
        self.assertEqual(payload["capacity"], {"active":2,"limit":1,"excess":1})
        self.assertEqual(payload["records"][0]["comparison"]["content"], outside.content)
        decisions, _ = validate_batch_review(batch, answer("merge"))
        self.assertEqual(decisions[0]["target_id"], outside.id)

    def test_near_match_cannot_hide_independent_information(self):
        source = fact("a", "The user is allergic to peanuts and sesame.", kind="stable", category="preference")
        target = fact("b", "The user is allergic to peanuts.", kind="stable", category="preference")
        batch = make_review_batch([source], [source, target], 2, 1, comparison=lambda *_: target)
        self.assertEqual(validate_batch_review(batch, answer("merge"))[0][0]["action"], "keep")

    def test_existing_merge_representative_cannot_be_remerged_but_can_be_archived(self):
        source = fact("a", "The user prefers unsweetened tea.", kind="stable", category="preference")
        target = fact("b", source.content, kind="stable", category="preference")
        archived = fact("old", source.content, archived=True, archive_reason="merged", merged_into=source.id)
        batch = make_review_batch([source], [source, target, archived], 2, 1, comparison=lambda *_: target)
        self.assertEqual(validate_batch_review(batch, answer("merge"))[0][0]["action"], "keep")
        self.assertEqual(validate_batch_review(batch, answer("archive"))[0][0]["action"], "archive")

    def test_archive_uses_model_decision_without_a_text_whitelist(self):
        action = answer("archive")
        real = fact("a", "My sister lives in Toronto.", category="relationship")
        question = fact("b", "角色观察到用户询问IPv4和IPv6。关键词：IPv4 IPv6")
        for row in (real, question):
            with self.subTest(row=row.id):
                batch = make_review_batch([row], [row], 1, 1)
                self.assertEqual(validate_batch_review(batch, action)[0][0]["action"], "archive")

    def test_capacity_never_forces_an_archive_or_rebills_same_keep(self):
        first = fact("a")
        protected = fact("b", "The user has a passport.", pinned=True)
        batch = make_review_batch([first], [first, protected], 2, 1)
        actions, reviewed = validate_batch_review(batch, answer("keep"))
        self.assertEqual(actions[0]["action"], "keep")
        self.assertEqual(select_review_subjects([first,protected], reviewed, 1)[0], [])

    def test_explicitly_protected_facts_and_conflicting_ids_are_blocked(self):
        row = fact("a", "角色得知用户喷了名为 Harbor Mist 的香水。", pinned=True)
        batch = make_review_batch([row], [row], 1, 1)
        decisions, _ = validate_batch_review(batch, answer("archive"))
        self.assertEqual(decisions[0]["action"], "keep")
        with self.assertRaises(ValueError):
            validate_batch_review(batch, {"items":[*answer("archive")["items"], *answer("keep")["items"]]})
