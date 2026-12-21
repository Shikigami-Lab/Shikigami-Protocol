"""Independent fixtures for relationship recall, compact rendering and exposure feedback."""

import os
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from src.agent.business_tools import call_business_tool
from src.memory.curation import curation_for
from src.memory.fact_operations import apply_operations
from src.memory.memory_manager import MemoryManager
from src.prompt.segments.long_term_facts import LongTermFactsSegment
from src.prompt.segments.mid_term_memory import MidTermMemorySegment


class RecallTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, SHIKIGAMI_MEMORY_V2="1"))
        self.root = self.enterContext(TemporaryDirectory())
        self.m = MemoryManager(
            "studio",
            self.root,
            {"enabled": True, "day_summary_enabled": True, "recall_budget": 192, "memory_v2_enabled": True},
        )
        self.app = NS(state=NS(memory_managers={"studio": self.m}))
        self.session = NS(id="studio", profile_id="studio")
        self.n = 0

    def put(self, content, topic="orchard", activity="inspection", **kw):
        self.n += 1
        rev, cursors, facts = self.m.facts.extraction_snapshot()
        ref = f"single:{self.n}"
        source = {"role": "user", "id": self.n, "source": "single", "timestamp": self.n, "content": content}
        op = {
            "op": "add",
            "content": content,
            "kind": "event",
            "topic": topic,
            "activity": activity,
            "evidence": [ref],
            "event_date": f"2025-01-{self.n:02d}",
            "event_status": "completed",
            "event_ref": "new:1",
        }
        op.update(kw)
        apply_operations(facts, [op], {ref: source}, facts[:], 0.5)
        self.assertTrue(self.m.facts.apply_extraction(rev, facts, cursors))
        return facts[-1]

    def build(self, query):
        extras = {"app": self.app}
        ctx = NS(user_msg=query, session=self.session, extras=extras)
        text = "\n".join(
            msg["content"]
            for seg in [LongTermFactsSegment(), MidTermMemorySegment()]
            for msg in seg.build(ctx).messages or []
        )
        return text, extras

    async def test_bad_optional_measurement_retains_valid_siblings(self):
        fact = self.put(
            "Pruned seven trees in two rows",
            metrics=[
                {"value": 7, "name": "trees", "unit": "pcs"},
                {"value": "2x3", "name": "rows", "unit": "rows"},
            ],
        )
        self.assertEqual(fact.timeline["metrics"], [{"value": 7, "name": "trees", "unit": "pcs"}])
        self.assertEqual(fact.timeline["invalid_metrics"], 1)

    async def test_related_event_without_exact_topic_and_unrelated_decoy(self):
        self.put("Pear blight at east gate", topic="pear grove")
        self.put("Replanted saplings", topic="pear grove")
        self.put("Polished a brass bell", topic="instruments")
        text, extras = self.build("What followed the blight?")
        self.assertIn("Replanted", text)
        self.assertNotIn("brass bell", text)
        self.assertTrue(extras["memory_trace"]["links"])
        self.assertNotIn("Replanted", self.build("What happened to a volcano?")[0])

    async def test_count_limited_prompt_and_preview_ignore_legacy_budget(self):
        from src.api.memory import RecallQuery, preview_recall

        self.app.state.session_manager = NS(get_by_id=lambda i: self.session)
        self.m._cfg.update(max_facts_in_prompt=1, recall_budget=96)
        first = self.put("Cedar 417 " + "cone " * 100 + "amber")
        second = self.put("Cedar 803 silver")
        for day in range(1, 5):
            self.m.day_store.add_summary(
                f"2025-02-{day:02d}", "Cedar " + "leaf " * 200 + f"sample{day}", 1
            )

        async def check(expected):
            text, extras = self.build("Cedar 417")
            result = await preview_recall("studio", RecallQuery(query="Cedar 417"), NS(app=self.app))
            self.assertEqual(result["text"], text)
            self.assertIn(expected.content, text)
            self.assertIn("sample4", text)
            for trace in (extras["memory_trace"], result["trace"]):
                self.assertEqual([row["id"] for row in trace["chosen"]], [expected.id])
                self.assertEqual(trace["journals"], ["2025-02-04", "2025-02-03", "2025-02-02"])
                self.assertGreater(trace["estimated_tokens"], 384)
                self.assertNotIn("budget", trace)
            return text

        self.assertNotIn("silver", await check(first))
        self.m.facts.invalidate_single_sources([1])
        self.assertNotIn("amber", await check(second))

    async def test_direct_hit_precedes_other_facts_with_relevant_old_diary(self):
        self.put("Cedar parcel number 417")
        for i in range(6):
            self.put(f"Cedar parcel number {800 + i}")
        self.m.day_store.add_summary("2025-01-01", "Cedar 417 arrived with moss.", 1)
        for d in range(2, 6):
            self.m.day_store.add_summary(f"2025-01-0{d}", "Finished lunch. " * 50, 1)
        text, info = self.build("Cedar 417?")
        self.assertIn("417", text.splitlines()[1])
        self.assertIn("moss", text)
        self.assertEqual(len(info["memory_trace"]["chosen"]), 7)
        self.assertNotIn("Finished lunch", text)

    async def test_retired_unmeasured_event_still_enumerable_then_withdrawn(self):
        f = self.put("Examined the sprout")

        async def decide(batch):
            return {"items": [{"id": 1, "action": "archive", "reason": "ordinary observation"}]}

        await curation_for(self.m).run_daily("2026-01-01", decide, review_limit=1)

        async def ask():
            return await call_business_tool(
                self.app, self.session, "memory_search", {"query": "orchard", "activity": "inspection"}
            )

        self.assertEqual((await ask())["completed"], 1)
        self.assertNotIn(f.content, self.build("sprout")[0])
        self.m.facts.invalidate_single_sources([1])
        self.assertEqual((await ask())["completed"], 0)

    async def test_profile_can_disable_and_preview_does_not_train(self):
        self.put("Pear blight")
        self.put("Replanted saplings")
        self.m._cfg["memory_v2_enabled"] = False
        self.assertNotIn("Replanted", self.build("Pear blight")[0])
        self.assertNotIn("memory_trace", self.build("Pear blight")[1])
        self.m._cfg["memory_v2_enabled"] = True
        a, trace = self.build("Pear blight")
        self.assertEqual(a, self.build("Pear blight")[0])
        from src.memory.activation import commit_usage, history

        self.assertFalse(history(self.m))
        commit_usage(self.m, trace, 1, "saplings", "Pear blight")
        first = history(self.m)
        self.assertTrue(first)
        commit_usage(self.m, trace, 1, "saplings", "Pear blight")
        self.assertEqual(first, history(self.m))

    async def test_config_and_preview_are_scoped(self):
        from src.api.memory import RecallQuery, preview_recall
        from src.api.settings_ext import MemoryConfigBody, ProfileMemoryConfigBody
        from src.memory.activation import history

        self.assertTrue(MemoryConfigBody(memory_v2_enabled=True).memory_v2_enabled)
        self.assertIsNone(ProfileMemoryConfigBody().memory_v2_enabled)
        with self.assertRaises(ValueError):
            ProfileMemoryConfigBody(recall_budget=0)
        self.app.state.session_manager = NS(get_by_id=lambda i: self.session)
        self.put("Night orchard")
        request = NS(app=self.app)
        from unittest.mock import MagicMock

        self.m.vectors = MagicMock()
        result = await preview_recall("studio", RecallQuery(query="orchard"), request)
        self.assertIn("Night orchard", result["text"])
        self.assertFalse(history(self.m))
        self.m.vectors.search.assert_not_called()
        self.m._cfg["memory_v2_enabled"] = False
        with self.assertRaises(Exception) as error:
            await preview_recall("studio", RecallQuery(query="orchard"), request)
        self.assertEqual(error.exception.status_code, 409)

    async def test_relation_scoped_to_current_target_and_identity(self):
        a = self.put("Satin nozzle failed", topic="printer repair", entity="east lab")
        b = self.put("Changed the regulator", topic="hardware", topic_ref=a.id, entity="east lab")
        self.put("Other job", topic="printer repair", entity="west lab")
        self.assertEqual(b.timeline["topic"], "printer repair")
        words, _ = self.build("east lab nozzle")
        self.assertIn("regulator", words)
        self.assertNotIn("Other job", words)
        with self.assertRaises(ValueError):
            self.put("Out of scope", topic_ref="foreign-id")
        self.m.facts.invalidate_single_sources([2])
        self.assertNotIn("regulator", self.build("east lab nozzle")[0])

    async def test_offline_catalog_uses_only_eligible_history(self):
        from src.memory.topic_catalog import catalog

        first = self.put("The old elm")
        self.put("East plot")
        self.m.facts.invalidate_single_sources([1])
        view = catalog(self.m)
        self.assertNotIn(first.content, str(view))
        self.assertEqual(view["topics"][0]["event_count"], 1)

    async def test_relabel_is_atomic_and_reversible(self):
        from src.memory.topic_catalog import catalog, relabel

        a = self.put("Pear blight")
        self.put("Second observation", event_ref=a.timeline["id"])
        event = catalog(self.m)["topics"][0]["events"][0]
        relabel(self.m, event["event_id"], event["revision"], "garden", False)
        topic = catalog(self.m)["topics"][0]
        self.assertEqual(topic["name"], "garden")
        self.assertEqual(len(topic["events"][0]["details"]), 2)
        with self.assertRaises(ValueError):
            relabel(self.m, event["event_id"], event["revision"], "old", False)
        relabel(self.m, event["event_id"], topic["events"][0]["revision"], "", True)
        self.assertEqual(catalog(self.m)["topics"][0]["name"], "orchard")

    async def test_partial_archive_and_event_migration(self):
        from src.memory.long_term_store import LongTermFact
        from src.memory.topic_catalog import catalog, migrate

        rev, cursors, _ = self.m.facts.extraction_snapshot()
        old = [
            LongTermFact(
                "Workshop entry",
                kind="event",
                event_status="completed",
                category="art",
                event_date="2026-05-01",
                is_manual=False,
                source="auto",
                evidence=[{"source": "single", "id": i, "speaker_role": "user", "timestamp": i}],
            )
            for i in (1, 2)
        ]
        old[1].archived = True
        old[1].archive_reason = "legacy_forgotten"
        self.assertTrue(self.m.facts.apply_extraction(rev, old, cursors))
        raw = self.m.facts.curation_snapshot()
        plan = migrate(self.m)
        self.assertEqual(raw, self.m.facts.curation_snapshot())
        self.assertEqual(plan["count"], 1)
        migrate(self.m, expected=plan["revision"])
        self.assertEqual(catalog(self.m)["topics"][0]["event_count"], 1)
        self.assertFalse(self.m.facts.get_by_id(old[1].id).timeline)
        self.assertFalse(migrate(self.m)["count"])
        migrate(self.m, expected=migrate(self.m, undo=True)["revision"], undo=True)
        self.assertEqual(raw[2], self.m.facts.get_all())

    async def test_lookup_alias_survives_many_unrelated_updates(self):
        self.put("The gate cracked", entity="citrus grove", aliases=["tangerine field"])
        target = self.put("Rebuilt the hinges", entity="citrus grove")
        for i in range(20):
            self.put(f"Fountain {i}", topic="fountains", activity="flow")
        rows = [{"role": "user", "content": "Tangerine field, what changed?"}]
        hits = await self.m.choose_extraction_candidates(self.m.facts.get_all(), rows)
        self.assertIn(target.id, [f.id for f in hits])
        self.assertIn("hinges", self.build("Tangerine field")[0])

    async def test_cancelled_event_unrelated_number_and_day(self):
        self.put("There were 29 seeds", event_status="cancelled")
        f = self.put("Stored 29 labels in the greenhouse", topic="catalogue", activity="count")
        text, _ = self.build("How many labels? 29?")
        self.assertIn(f.content, text)
        self.assertNotIn("seeds", text)

    async def test_group_scope_toggle_concurrent(self):
        import asyncio

        async def one(flag):
            from src.memory.timeline_query import enabled, scoped

            class Job:
                def __init__(self):
                    self._cfg = {"memory_v2_enabled": flag}

                @scoped
                async def apply(self):
                    await asyncio.sleep(0)
                    return await asyncio.to_thread(enabled)

            return await Job().apply()

        self.assertEqual(await asyncio.gather(one(True), one(False)), [True, False])

    async def test_exact_reference_beats_similar_numeric_fragment(self):
        self.put("North plot held 18 trays")
        self.put("North plot held 18.5 trays")
        self.put("North plot held 8 trays")
        self.assertIn("18.5", self.build("North plot 18.5")[0].splitlines()[1])

    async def test_relevant_journal_never_loses_all_space_to_generic_facts(self):
        for i in range(8):
            self.put(f"The cellar inventory included shelf {i} with painted wooden boxes", topic="cellar")
        self.m.day_store.add_summary("2025-01-01", "The cellar key was hidden under an ivory tile.", 1)
        text, trace = self.build("Where is the cellar key?")
        self.assertIn("ivory tile", text)
        self.assertEqual(len(trace["memory_trace"]["chosen"]), 8)
        self.assertGreater(trace["memory_trace"]["estimated_tokens"], 192)

    async def test_no_weak_journal_match_for_specific_question(self):
        self.m.day_store.add_summary("2025-01-03", "Ordered flowers for the balcony.", 1)
        self.assertNotIn("balcony", self.build("orbital mechanics")[0])

    async def test_proactive_avoids_past_plans_and_operator_input(self):
        self.put("Window cleaning", event_status="planned", event_date="2020-01-02")
        self.put("Repaired the old shed", event_date="2025-01-10")
        facts = self.m.get_reflection_context_facts(user_life_only=True)
        self.assertNotIn("Window cleaning", str(facts))
        self.assertIn("shed", str(facts))

    async def test_archive_revival_no_unprompted_history(self):
        a = self.put("Sealed the west hatch")
        self.m.facts.invalidate_single_sources([1])
        self.assertNotIn("west hatch", self.build("hatch")[0])
        self.assertNotIn(a.id, self.build("hatch")[1]["memory_trace"]["links"])

    async def test_preview_apply_uses_profile_setting_without_environment(self):
        with patch.dict(os.environ, SHIKIGAMI_MEMORY_V2="0"):
            manager = curation_for(self.m)
            with patch.dict(os.environ, SHIKIGAMI_MEMORY_V2="1"):
                a = self.put("First pass")
                self.put("Second pass", event_ref=a.timeline["id"], event_date=a.event_date)

            async def model(batch):
                return {
                    "items": [{"id": i, "action": "consolidate", "reason": "parts of one"} for i in (1, 2)]
                }

            preview = await manager.preview_batch(
                model, limit=500, batch_size=30, comparison=None, review_is_current=lambda: True
            )
            manager.apply(preview["preview_id"])
            self.assertEqual(len(self.m.facts.get_active()), 1)

    async def test_historical_change_does_not_turn_report_day_into_event_day(self):
        first = self.put("Unconfirmed delivery", event_status="planned")
        op = {
            "op": "update",
            "fact_id": first.id,
            "change_type": "progress",
            "kind": "event",
            "content": "Delivery confirmed later",
            "event_status": "completed",
            "event_date": first.event_date,
            "evidence": ["single:2"],
        }
        row = {
            "source": "single",
            "id": 2,
            "role": "user",
            "timestamp": 1750000000,
            "content": "Delivery is complete.",
        }
        facts = [first]
        apply_operations(facts, [op], {"single:2": row}, facts[:], 0.5)
        self.assertIsNone(first.event_date)
        self.assertEqual(first.versions[0]["event_date"], "2025-01-01")
        self.assertEqual(first.status_on(), "completed")

    async def test_exact_numeric_anchor_even_when_unit_spelling_changes(self):
        self.put("Storehouse recorded 782L in the oak vat")
        self.put("Another test of the liquid gauge")
        text, _ = self.build("Which gauge held 782 litres?")
        self.assertIn("782", text.splitlines()[1])

    async def test_review_key_after_link_evidence_change(self):
        from src.memory.batch_curation import batch_review_key, select_review_subjects

        a = self.put("North wheel")
        reviewed = {a.id: {"key": batch_review_key(a), "over_limit": False}}
        self.put("Wheel repaired", event_ref=a.timeline["id"], event_date=a.event_date)
        pending, _ = select_review_subjects(self.m.facts.get_all(), reviewed, 500)
        self.assertEqual(len(pending), 2)

    async def test_no_automatic_diary_revival_after_archive_or_delete(self):
        from datetime import datetime

        day = datetime.fromtimestamp(1).date().isoformat()
        fact = self.put("Copper baffle")
        self.m.day_store.add_summary(day, "The copper baffle was installed.", 1)
        self.assertIn("installed", self.build("baffle")[0])

        async def decide(_):
            return {"items": [{"id": 1, "action": "archive", "reason": "Routine"}]}

        await curation_for(self.m).run_daily("2026-04-11", decide, review_limit=1)
        self.assertNotIn("baffle", self.build("baffle")[0])
        self.assertTrue(self.m.facts.delete(fact.id))
        self.assertNotIn("baffle", self.build("baffle")[0])
        self.assertTrue(self.m.day_store.has_summary_for(day))

    async def test_non_numeric_query_does_not_fill_with_unrelated_siblings(self):
        self.put("West gate opened")
        for i in range(12):
            self.put(f"Bench {i} moved")
        _, extras = self.build("West gate")
        related = [r for r in extras["memory_trace"]["chosen"] if r["reason"] == "linked"]
        self.assertLessEqual(len(related), 2)
