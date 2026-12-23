"""Offline history, replay, permission and multi-turn comparison checks."""
from datetime import datetime, timedelta
import json
import unittest
from unittest.mock import patch

import test_v3_api as fixture
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import batch_review, decision, episodes, specialist, store, topics, undo, visibility


class Episodes(unittest.IsolatedAsyncioTestCase):
    seed = fixture.CenterTests.seed

    async def asyncSetUp(self):
        await fixture.CenterTests.asyncSetUp(self)
        from src.api import v3_maintenance
        self.app.include_router(v3_maintenance.router)
        self.m._cfg.update(curation_batch_size=8, curation_interval_days=1, v3_allow_forget=True,
                           curation_run_at_hour=0, curation_run_at_minute=0)
        self.when = datetime(2032, 5, 10, 10)
        self.first = self.add("A first afternoon observing swifts")
        self.second = self.add("More swifts near the pier")

    def add(self, text):
        f = self.seed("Birds", text)
        f.kind = "experience"
        f.subject = "shared"
        with self.m.facts.transaction() as db:
            store.save_facts(db, [f], incremental=True)
        return f.id

    async def review(self, decide):
        async def answer(*args, prompt, valid, **kwargs):
            self.assertTrue(valid())
            data = json.loads(prompt)
            return json.dumps(dict(items=[dict(id=r["id"], action="keep", reason="retain")
                                          for r in data["records"]], series=decide(data)))
        with patch.object(specialist, "generate", side_effect=answer) as send:
            result = await batch_review.run(self.app, self.session, self.m, now=self.when)
            self.assertEqual(send.call_count, 1)
        self.when += timedelta(days=1)
        return result

    def visible(self):
        with self.m.facts._connection(write=False) as db:
            return [row["summary"] for row in topics.directory(db, facts=visibility.authorized(self.m))
                    if row["summary"]]

    async def test_revise_one_summary_across_days_and_undo(self):
        first = await self.review(lambda d: [dict(members=[1,2],keep=[1],content="Two visits")])
        self.assertEqual(first["status"], "applied")
        self.assertEqual(self.visible(), ["Two visits"])
        self.assertTrue(self.m.facts.get_by_id(self.first).is_active())
        self.assertEqual(self.m.facts.get_by_id(self.second).archive_reason, "consolidated")
        for n in (3, 4, 5):
            added = self.add(f"Visit {n} at the pier")
            def decide(d):
                self.assertEqual(len(d["previous"]),1)
                i = next(r["id"] for r in d["records"] if r["subject"]["content"].startswith(f"Visit {n}"))
                return [dict(previous=1, members=[i], keep=[], content=f"{n} visits")]
            result = await self.review(decide)
            self.assertEqual(result["status"], "applied")
            self.assertEqual(self.visible(), [f"{n} visits"])
            self.assertTrue(self.m.facts.get_by_id(added).archived)
        allowed = visibility.authorized(self.m,history=True)
        with self.m.facts.transaction() as db:
            did = db.execute("SELECT id FROM topic_digest WHERE NOT stale").fetchone()[0]
            self.assertEqual(len(topics.coverage(db,did)),5)
            undo.undo_job(db,result["review_id"],allowed=allowed)
        self.assertEqual(self.visible(), ["4 visits"])
        self.assertTrue(self.m.facts.get_by_id(added).is_active())

    async def test_invalid_group_cannot_archive_an_unseen_record(self):
        result = await self.review(lambda d: [dict(members=[1,9],keep=[],content="Invalid")])
        self.assertEqual(result["status"], "failed")
        self.assertFalse(self.visible())
        self.assertEqual(len(visibility.authorized(self.m,active=True)),2)

    def test_distinct_turns_get_candidates_before_repeated_matches(self):
        for n in range(10):
            self.add(f"More swifts near pier {n}")
        target = self.seed("Materials", "Linen fabric")
        ranked, _ = decision.write_candidates(self.m, visibility.authorized(self.m,active=True),
                                              ["More swifts near pier", "Linen"])
        self.assertIn(target.id,[f.id for f in ranked[:2]])

    async def test_legacy_message_ids_and_withdrawal(self):
        with self.m.facts.transaction() as db:
            records = store.load_facts(db)
            for n, f in enumerate(records, 1):
                f.timeline = {}
                f.event_date = f"2026-06-0{n}"
                for k in ("quote_hash","start_char","end_char"):
                    f.evidence[0].pop(k)
            store.save_facts(db, records)
        result = await self.review(lambda d: [dict(members=[1,2],keep=[2],content="Two outings")])
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.visible(), ["Two outings"])
        path = "maintenance/history/" + result["review_id"]
        detail = await fixture.CenterTests.call(self, path)
        self.assertEqual([d["content"] for d in detail["summaries"]], ["Two outings"])
        self.assertEqual({i["applied_action"] for i in detail["items"]}, {"consolidate", "keep"})
        SourcePolicy.for_session(self.session).restrict("single", records[0].evidence[0]["id"], "deny_model")
        self.assertFalse(self.visible())
        self.assertEqual((await fixture.CenterTests.call(self, path))["summaries"], [])

    async def test_keep_both_and_reverse_without_editing_them(self):
        old = {f.id: visibility.revision(f) for f in visibility.authorized(self.m)}
        result = await self.review(lambda d: [dict(members=[1,2],keep=[1,2],content="Shared hobby")])
        self.assertEqual(self.visible(), ["Shared hobby"])
        allowed = visibility.authorized(self.m, history=True)
        with self.m.facts.transaction() as db:
            undo.undo_job(db, result["review_id"], allowed=allowed)
        self.assertFalse(self.visible())
        self.assertEqual(old,{f.id: visibility.revision(f) for f in visibility.authorized(self.m)})

    async def test_review_can_use_other_evidence_to_refresh_a_stable_fact(self):
        target = self.seed("Supplies", "Preferred size is small")
        peer = self.seed("Supplies", "Preferred size is now large")
        async def answer(*args, prompt, **kwargs):
            rows = json.loads(prompt)["records"]
            ref = next(r["id"] for r in rows if r["subject"]["content"] == peer.content)
            out = []
            for row in rows:
                item = dict(id=row["id"],action="keep",reason="valid")
                if row["subject"]["content"] == target.content:
                    item.update(action="update",support=ref,content="Now large, previously small")
                out.append(item)
            return json.dumps(dict(items=out))
        with patch.object(specialist, "generate", side_effect=answer):
            result = await batch_review.run(self.app,self.session,self.m,now=self.when)
        self.assertEqual(result["status"], "applied")
        updated = self.m.facts.get_by_id(target.id)
        self.assertEqual(updated.content, "Now large, previously small")
        self.assertEqual(len(updated.evidence), 2)
        self.assertTrue(self.m.facts.get_by_id(peer.id).is_active())

    def test_previously_reviewed_neighbour_joins_new_event_not_unrelated_record(self):
        self.seed("Travel", "Swifts seen from a moving train")
        facts = list(visibility.authorized(self.m, active=True))
        seed = next(f for f in facts if f.id == self.second)
        chosen, _ = episodes.select(self.m,facts,[seed],2)
        self.assertEqual([f.id for f in chosen], [self.second,self.first])
