"""Offline, generation-local review in the existing decision request."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from src.memory.engine import EngineRegistry
from src.memory.extraction_batches import message_hash
from src.memory.long_term_store import LongTermFact, fact_action_revision
from src.memory.v3 import decision, maintenance, operations, queries, runner, store, topics, visibility
from src.memory.v3.budget import BudgetLedger, Limits


def topic_timeline(manager, name, **kwargs):
    # Resolve fixture labels locally. Runtime reads use opaque IDs only.
    facts = visibility.authorized(manager, history=kwargs.get("history", False))
    with manager.facts._connection(write=False) as db:
        catalog = topics.directory(db, facts=facts)
    tid = next((t["id"] for t in catalog if t["name"] == name), "absent-id")
    return queries.timeline(manager, tid, **kwargs)


def sample(n, text="Chalk stencil", topic="Signage", **fields):
    return LongTermFact(text, id=f"f_{n}", updated_at=float(n), source="auto", is_manual=False,
                        kind=fields.pop("kind", "stable"), timeline=dict(topic=topic, id=f"event_{n}"),
                        evidence=[dict(source="single", id=n, speaker_role="user")], **fields)


def target(op, fact):
    return dict(op=op, id=fact.id, expected_revision=fact_action_revision(fact))


class Maintenance(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        control = EngineRegistry(root, "synthetic")
        version = control.activate(control.ensure(), "v3", "a" * 32)
        self.store = store.V3Store(control, version)
        manager = SimpleNamespace(engine_version=version, engine_registry=control, facts=self.store, _cfg={"enabled": True},
                                  _global_memory_cfg={}, _storage_root=root, _profile_id="synthetic")
        self.manager = manager
        cfg = SimpleNamespace(user_name="Tester", get_active_llm_preset=lambda: dict(
            model="fixture", base_url="https://fixture.invalid/v1", api_key="fixture"))
        self.inputs = []
        self.hidden = set()
        self.reply = {}
        self.profile = dict(profile_id="synthetic",display_name="Fixture")

        def capture(request):
            messages = json.loads(request.content)["messages"]
            self.inputs.append(json.loads(messages[-1]["content"]))
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(self.reply)}}],
                                             "usage": {"prompt_tokens": 50, "completion_tokens": 20}})

        def allowed(m, *, active=False, **kw):
            return [f for f in self.store.get_all() if f.id not in self.hidden and
                    (f.is_active() or not active and f.archive_reason == "consolidated")]

        self.enterContext(patch.object(visibility, "authorized", allowed))
        self.decide = decision.make_decider(manager, self.profile, SimpleNamespace(state=SimpleNamespace(config=cfg)),
                                            BudgetLedger(root / "meter.db", Limits(), strict=False),
                                            transport=httpx.MockTransport(capture))

    def seed(self, *facts):
        with self.store.transaction() as db:
            store.save_facts(db, list(facts))
            for fact in facts:
                topics.assign(db, fact, fact.timeline["topic"], [])

    async def page(self, *ops, text="Cloudless", mid=9000, **kw):
        self.reply = dict(operations=list(ops))
        rows = {"R": dict(id=mid, source="single", role="user", content=text, timestamp=1893456000,
                          reference="R", content_hash=message_hash(text))} if text else {}
        work = dict(key=str(len(self.inputs)), locale="en", rows=rows, mandates=[], _admit_send=lambda: True, **kw)
        reply = await self.decide(work, {})
        with self.store.transaction() as db:
            return operations.apply(db, reply["operations"], rows)

    async def test_review_links_without_an_invented_message(self):
        a, b = sample(1), sample(2)
        self.seed(a,b)
        op = dict(target("link", a), target_id=b.id, target_revision=fact_action_revision(b),
                  relation="related_to")
        receipt = (await self.page(op))[0]
        self.assertEqual(receipt["status"], "applied", receipt)
        self.assertEqual(self.store.get_all(), [a,b])
        with self.store.transaction() as db:
            edge, = topics.edges(db, a.id)
            self.assertTrue(all(ref.startswith("record:") for ref in edge["evidence"]))
        self.hidden.add(b.id)
        rejected = (await self.page(op, review_all=True))[0]
        self.assertEqual(rejected["status"], "blocked")

    async def test_reassessment_is_read_only_and_binds_exact_versions(self):
        row = sample(1)
        self.seed(row)
        issue = dict(id=row.id, operation_id="issue", op="keep", reason="missing_target_or_revision")
        targets = decision._recheck_targets(self.manager, {"unresolved":[issue]}, {"R1":"issue"})
        raw = json.dumps({"checks":[dict(ref="R1", decision="keep", reason="unchanged")]})
        reply = decision._recheck_reply(raw, {"R1":"issue"}, targets)
        self.assertEqual(reply["operations"][0]["expected_revision"], fact_action_revision(row))
        self.assertEqual(reply["operations"][0]["id"], row.id)
        for invalid in (raw.replace("R1","R2"), raw.replace("keep","archive"), "{}"):
            with self.assertRaises(ValueError):
                decision._recheck_reply(invalid, {"R1":"issue"}, targets)
        self.hidden.add(row.id)
        self.assertFalse(decision._recheck_targets(self.manager, {"unresolved":[issue]}, {"R1":"issue"}))

    async def test_delta_coverage_and_explicit_refresh(self):
        a, b = sample(1), sample(2, "Brass latch", "Fittings")
        self.seed(a, b)
        await self.page()
        self.assertIn("maintenance", self.inputs[0])
        self.assertEqual(len(self.inputs), 1)
        await self.page()
        self.assertFalse(self.inputs[-1].get("maintenance"))
        self.assertFalse(self.store.get_all()[0].versions)
        b.evidence[0]["id"] = 42
        self.seed(a, b)
        await self.page()
        self.assertEqual(self.inputs[-1]["maintenance"]["pending_ids"], [b.id])
        await self.page(text="")
        self.assertEqual(len(self.inputs), 3)
        await self.page(review_all=True)
        self.assertCountEqual(self.inputs[-1]["maintenance"]["pending_ids"], [a.id, b.id])

    async def test_cross_page_neighbors_bounded_and_authorized(self):
        old = sample(1, "Azure stencil")
        self.seed(old, *(sample(i, f"Pattern {i}") for i in range(2, 503)),
                  sample(503, "Azure stencil"), sample(504, "Hidden ink"))
        self.hidden.add("f_504")
        await self.page(text="Azure stencil")
        prompt = self.inputs[-1]
        self.assertIn("maintenance", prompt)
        ids = [c["id"] for c in prompt["candidates"]]
        self.assertIn("f_1", ids)
        self.assertIn("f_503", ids)
        self.assertNotIn("f_504", ids)
        self.assertLessEqual(len(ids), 12)
        self.assertNotIn("Hidden ink", str(prompt))
        self.assertEqual(list(prompt["rows"]), ["R"])

    async def test_independent_archive_no_spurious_evidence_and_undo(self):
        a = sample(1)
        self.seed(a)
        receipt = (await self.page(target("archive", a)))[0]
        self.assertEqual(receipt["status"], "applied", receipt)
        archived, = self.store.get_all()
        self.assertEqual(archived.archive_reason, "archived")
        self.assertEqual(archived.evidence, a.evidence)
        with self.store.transaction() as db:
            self.assertEqual(json.loads(db.execute("SELECT evidence FROM v3_changes").fetchone()[0]), [])
            operations.undo(db, receipt["change_id"], allowed=[archived])
        restored, = self.store.get_active()
        self.assertTrue(restored.curation_protected)

    async def test_merge_replay_and_reversible_source_union(self):
        a, b = sample(1), sample(2)
        self.seed(a, b)
        op = dict(target("merge", a), target_id=b.id, target_revision=fact_action_revision(b), content=b.content)
        receipts = await self.page(op, op)
        self.assertEqual([r["status"] for r in receipts[:2]], ["applied", "unchanged"])
        old, merged = self.store.get_all()
        self.assertEqual(old.merged_into, b.id)
        self.assertCountEqual(merged.evidence, a.evidence + b.evidence)
        with self.store.transaction() as db:
            operations.undo(db, receipts[0]["change_id"], allowed=[merged])
        self.assertEqual([f.evidence for f in self.store.get_active()], [a.evidence, b.evidence])

    async def test_paraphrase_merge_keeps_history_and_checks_revision(self):
        dest = sample(7, "Prefers linen", "Cloth")
        other = sample(1, "Linen is my first choice", "Materials", tags=["winter"])
        self.seed(other, dest)
        merge = dict(target("merge", other), target_id=dest.id, content="Prefers linen in winter")
        stale = (await self.page(dict(merge, target_revision="old")))[0]
        self.assertEqual(stale["status"], "blocked")
        receipt = (await self.page(dict(merge, target_revision=fact_action_revision(dest))))[0]
        self.assertEqual(receipt["status"], "applied")
        old, current = self.store.get_all()
        self.assertEqual(old.tags, ["winter"])
        self.assertTrue(old.archived)
        self.assertEqual(current.content, merge["content"])
        self.assertEqual(current.versions[-1]["content"], dest.content)

    async def test_merge_keeps_target_kind_and_expiry(self):
        a = sample(1, "Only for now", kind="temporary", expires_at=4102444800)
        b = sample(2, "Short term")
        self.seed(a, b)
        op = dict(target("merge", a), target_id=b.id, target_revision=fact_action_revision(b))
        self.assertEqual((await self.page(op))[0]["status"], "applied")
        dest, = self.store.get_active()
        self.assertEqual((dest.kind, dest.expires_at), ("stable", None))

    async def test_uncited_review_checks_scope_and_preserves_absence_of_quotes(self):
        a, b, c = [sample(i) for i in (1, 2, 3)]
        for f in (a, b, c):
            f.evidence = []
        self.seed(a, b, c)
        op = dict(target("merge", a), target_id=b.id, target_revision=fact_action_revision(b))
        self.hidden.add(b.id)
        self.assertEqual((await self.page(op))[0]["status"], "blocked")
        self.hidden.clear()
        receipts = await self.page(op, target("archive", c))
        self.assertEqual([r["status"] for r in receipts[:2]], ["applied", "applied"])
        dest, = self.store.get_active()
        self.assertEqual((dest.id, dest.evidence), (b.id, []))

    async def test_only_whitespace_differs_in_duplicate_text(self):
        a, b = sample(1, "Blue   linen"), sample(2, "Blue linen")
        self.seed(a, b)
        op = dict(target("merge", a), target_id=b.id, target_revision=fact_action_revision(b), content=b.content)
        self.assertEqual((await self.page(op))[0]["status"], "applied")
        current, = self.store.get_active()
        self.assertEqual(current.content, b.content)
        self.assertCountEqual(current.evidence, a.evidence + b.evidence)

    async def test_model_can_merge_using_existing_quote(self):
        for mid, text in enumerate(("Prefers linen", "Likes linen best"), 1):
            await self.page(dict(op="add", content=text, topic="Cloth", evidence=["R"], quote=text),
                            mid=mid, text=text)
        a, b = self.store.get_active()
        op = dict(target("merge", a), target_id=b.id, target_revision=fact_action_revision(b),
                  content=b.content, evidence=["R"], quote=b.content)
        receipt = (await self.page(op, mid=2, text=b.content))[0]
        self.assertEqual(receipt["status"], "applied", receipt)
        self.assertEqual(self.store.get_active()[0].content, b.content)

    async def test_events_are_distinct_and_cannot_bypass_protection(self):
        a, b = (sample(i, kind="event", event_status="completed", event_date="2024-01-01") for i in (1, 2))
        lock, other = sample(3, pinned=True), sample(4, subject="self")
        self.seed(a, b, lock, other)
        merge = dict(target("merge", a), target_id=b.id, target_revision=fact_action_revision(b), content=b.content)
        receipts = await self.page(dict(merge, target_revision="old"), target("archive", lock), dict(target("archive", other), expected_revision="old"))
        self.assertTrue(all(r["status"] == "blocked" for r in receipts[:3]), receipts)
        self.assertEqual(len(self.store.get_active()), 4)
        op = dict(op="consolidate", member_ids=[b.id, a.id], content="Two stencil sessions",
                  member_revisions={f.id: fact_action_revision(f) for f in (a, b)})
        receipt = (await self.page(op))[0]
        self.assertEqual(receipt["status"], "applied", receipt)
        with self.store.transaction() as db:
            self.assertEqual(len(topics.coverage(db, receipt["id"])), 2)

    async def test_no_unsigned_old_commands_or_forged_authority(self):
        a = sample(1)
        self.seed(a)
        with self.store.transaction() as db:
            self.assertEqual(operations.apply(db, [target("archive", a)], {})[0]["status"], "invalid")
        with self.assertRaises(ValueError):
            await self.page(dict(target("archive", a), _review={a.id: fact_action_revision(a)}))
        self.hidden.add(a.id)
        self.assertNotEqual((await self.page(target("archive", a)))[0]["status"], "applied")

    async def test_migration_refresh_rotates_without_new_requests(self):
        self.seed(*(sample(i) for i in range(1, 15)))
        for cycle in range(2):
            seen = []
            for _ in range(3):
                await self.page()
                seen.extend(self.inputs[-1]["maintenance"]["pending_ids"])
            self.assertCountEqual(seen, [f"f_{i}" for i in range(1, 15)])
            await self.page()
            self.assertFalse(self.inputs[-1]["maintenance"])
            if not cycle:
                with self.store.transaction() as db:
                    self.assertEqual(maintenance.refresh(db), 14)
        self.assertEqual(len(self.inputs), 8)

    async def test_old_conflict_requires_authorized_edge_evidence(self):
        a, b = sample(1), sample(2)
        a.evidence[0].update(start_char=0, end_char=5, quote_hash="test")
        self.seed(a, b)
        with self.store.transaction() as db:
            topics.link(db, a.id, b.id, "contradicts", evidence=["single:77#0-5"])
        await self.page()
        self.assertFalse(self.inputs[-1]["maintenance"]["links"])
        with self.store.transaction() as db:
            topics.unlink(db, a.id, b.id, "contradicts")
            topics.link(db, a.id, b.id, "contradicts", evidence=["single:1#0-5"])
        await self.page()
        self.assertEqual(self.inputs[-1]["maintenance"]["links"], [[a.id, b.id, "contradicts"]])
        self.profile["memory_config"] = {"v3_prompts": {"maintenance": "Preserve all samples"}}
        await self.page()
        self.assertCountEqual(self.inputs[-1]["maintenance"]["pending_ids"], [a.id, b.id])

    async def test_failed_group_not_covered_and_stale_undo_blocked(self):
        a, b = sample(1, retention_reason="preserve"), sample(2, curation_protected=True)
        self.seed(a, b)
        results = await self.page(*(dict(target("archive", f), group="both") for f in (a, b)))
        self.assertEqual([r["status"] for r in results[:2]], ["blocked", "blocked"])
        self.assertEqual(len(self.store.get_active()), 2)
        receipt = (await self.page(target("archive", a)))[0]
        self.assertEqual(receipt["status"], "applied")
        archived, other = self.store.get_all()
        with self.store.transaction() as db, self.assertRaises(operations.Blocked):
            operations.undo(db, receipt["change_id"], allowed=[])
        archived.pinned = True
        self.seed(archived, other)
        with self.store.transaction() as db, self.assertRaises(operations.Blocked):
            operations.undo(db, receipt["change_id"], allowed=[archived])
        self.assertTrue(self.store.get_all()[0].archived)

    async def test_runner_redacted_revision_single_call_and_retry(self):
        a = sample(1, versions=[{"content": "superseded"}])
        self.seed(a)
        projected = visibility._project(a, {a.id})
        self.assertNotEqual(fact_action_revision(projected), fact_action_revision(a))
        self.reply = {"operations": [target("archive", a)]}
        row = dict(id=9000, source="single", role="user", content="Cloudless", timestamp=1893456000,
                   reference="R", content_hash=message_hash("Cloudless"))
        work = dict(key="sealed", locale="en", rows={"R": row}, mandates=[])
        with patch.object(visibility, "authorized", return_value=[projected]), patch(
                "src.memory.v3.scheduler.ack", return_value=True):
            for expected in (1, 0):
                result = await runner.run(self.manager, work, decide=self.decide, read=None, validate=lambda: True)
                self.assertEqual(result["status"], "completed", result)
                self.assertEqual(result["requests"], expected)
                self.assertEqual(result["progress_count"], 1)
                self.assertEqual(result["results"][0]["changed_ids"], [a.id])
        self.assertEqual(len(self.inputs), 1)
        self.assertNotIn("superseded", str(self.inputs))
        self.assertEqual(self.inputs[0]["candidates"][0]["revision"], fact_action_revision(a))

    async def test_quoted_measurements_reach_timeline_and_correction_replaces_values(self):
        text = "2025-03-02 灌装12.50 ml，封口3次。"
        volume = dict(name="volume", value=12.5, unit="ml")
        seals = dict(name="seals", value=3, unit="次")
        op = dict(op="add", topic="Vials", activity="fill", kind="event", event_status="completed",
                  content="一次灌装", event_date="2025-03-02", metrics=[volume, seals], evidence=["R"], quote=text)
        result = (await self.page(op, text=text))[0]
        self.assertEqual(result["status"], "applied", result)
        first, = self.store.get_active()
        self.assertNotIn("invalid_metrics", first.timeline)
        self.assertCountEqual(topic_timeline(self.manager, "Vials")["measurement_sums"], [volume, seals])

        corrected = dict(volume, value=8, unit="毫升")
        edit = dict(target("update", first), metrics=[corrected], evidence=["R"], quote="改为8毫升")
        self.assertEqual((await self.page(edit, text=edit["quote"], mid=9001))[0]["status"], "applied")
        current, = self.store.get_active()
        self.assertEqual(current.timeline["id"], first.timeline["id"])
        self.assertEqual(current.evidence[0]["id"], 9001)
        self.assertEqual(current.versions[-1]["timeline"], first.timeline)
        self.assertNotIn("invalid_metrics", current.timeline)
        data = topic_timeline(self.manager, "Vials")
        self.assertEqual((data["total"], data["measurement_sums"]), (1, [corrected]))
        edit = dict(target("update", current), content="容量未确定", evidence=["R"], quote="容量未确定")
        await self.page(edit, text=edit["quote"], mid=9002)
        self.assertFalse(topic_timeline(self.manager, "Vials")["measurement_sums"])

    async def test_non_numeric_metric_is_invalid(self):
        op = dict(op="add", kind="experience", content="Dispensed", topic="Vials",
                  metrics=[dict(name="mass", unit="g", value=True)], evidence=["R"], quote="sample")
        receipt = (await self.page(op, text="sample"))[0]
        self.assertEqual(receipt["status"], "invalid")
        self.assertFalse(self.store.get_active())

    def test_prompt_explains_measurements(self):
        from src.config.prompt_loader import get_prompt
        for language in ("zh", "en"):
            self.assertIn("metrics", get_prompt("memory_v3.protocol", locale=language))


class CorrectionWithdrawal(unittest.TestCase):
    def setUp(self):
        from src.memory.conversation_store import ConversationStore

        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "profiles" / "synthetic"
        chat = ConversationStore(root)
        self.addCleanup(chat.close)
        registry = EngineRegistry(root, "synthetic")
        version = registry.activate(registry.ensure(), "v3", "a" * 32)
        facts = store.V3Store(registry, version)
        m = SimpleNamespace(facts=facts, engine_version=version, _profile_id="synthetic",
                            _storage_root=root, _cfg={"enabled": True})

        def write(text, op, expected="applied"):
            mid = chat.append("user", text)
            row = dict(id=mid, content=text, source="single", role="user", reference="R",
                       timestamp=chat.get_all()[-1].timestamp, content_hash=message_hash(text))
            with facts.transaction() as db:
                receipt, = operations.apply(db, [dict(op, quote=text, evidence=["R"])], {"R": row})
            self.assertEqual(receipt["status"], expected, receipt)
            return mid

        self.write, self.chat, self.manager = write, chat, m

    def materials(self):
        from datetime import datetime
        return decision._materials(self.manager, {}, {"rows": {}}, {}, datetime.now(), "UTC")

    def test_legacy_merge_carries_revision_but_not_revoked_grant(self):
        from src.memory.source_guard import epoch
        m = self.manager
        v = m.engine_version
        a, b = sample(1), sample(2)
        a.evidence, b.evidence = [], []
        with m.facts.transaction() as db:
            store.save_facts(db, [a, b])
            db.execute("CREATE TABLE v3_legacy_inheritance(fact_id,revision,policy_version,"
                       "source_epoch,instance,generation,epoch)")
            for f in (a, b):
                db.execute("INSERT INTO v3_legacy_inheritance VALUES(?,?,?,?,?,?,?)",
                           (f.id, visibility.revision(f), 0, epoch(m._storage_root),
                            v.profile_instance, v.generation, m.facts.registry.generation_epoch(v)))
        scope = {f.id: visibility.revision(f) for f in visibility.authorized(m)}
        op = dict(target("merge", a), target_id=b.id, target_revision=scope[b.id], _review=scope)
        with m.facts.transaction() as db:
            self.assertEqual(operations.apply(db, [op], {})[0]["status"], "applied")
        merged, = visibility.authorized(m)
        self.assertTrue(visibility.is_legacy_inherited(merged))
        self.assertFalse(merged.evidence)
        with m.facts.transaction() as db:
            db.execute("UPDATE v3_legacy_inheritance SET source_epoch='revoked'")
        self.assertFalse(visibility.authorized(m))

    def test_withdraw_each_metadata_source(self):
        m = self.manager
        for field, value in (("topic", "Indigo"), ("related_topics", ["Indigo"]),
                             ("keywords", ["Indigo"]), ("emotional_note", "Indigo")):
            with self.subTest(field=field):
                original = self.write("Plain sample", dict(op="add", content="Plain sample", topic="Dyes",
                                                           related_topics=["Pigments"], keywords=["plain"]))
                first = m.facts.get_active()[-1]
                source = self.write("Indigo", dict(target("update", first), **{field: value}))
                changed = visibility.authorized(m)[-1]
                self.assertEqual(changed.versions, [{"archived": False}])
                self.assertEqual([r["id"] for r in changed.evidence], [original, source])
                self.assertEqual(m.facts.get_by_id(first.id).versions[0], first.snapshot())
                self.chat._read_scope()[0].restrict("single", source, "deny_model")
                self.chat.delete_by_id(source)
                restored = next((f for f in visibility.authorized(m) if f.id == first.id), None)
                self.assertIsNotNone(restored)
                self.assertEqual(restored.content, first.content)
                self.assertEqual(restored.tags, first.tags)
                self.assertEqual(restored.emotional_note, first.emotional_note)
                self.assertEqual(restored.evidence, first.evidence)
                self.assertEqual(restored.timeline, first.timeline)
                self.assertGreater(restored.record_version, changed.record_version)
                with m.facts.transaction() as db:
                    self.assertEqual(topics.for_fact(db, first.id), ["Dyes", "Pigments"])
                self.assertIn(first.id, topic_timeline(m, "Pigments")["visible_ids"])
                self.assertNotIn("Indigo", str(self.materials()))
                self.assertFalse(topic_timeline(m, "Indigo", history=True)["items"])
                self.chat._read_scope()[0].restrict("single", original, "deny_model")
                self.chat.delete_by_id(original)
                self.assertNotIn(first.id, [f.id for f in visibility.authorized(m, history=True)])

    def test_metadata_rollback_stops_at_latest_correction(self):
        m = self.manager
        base = dict(kind="event", event_status="completed", topic="Filling", event_date="2025-02-04")
        old = dict(name="volume", value=0.5, unit="ml")
        new = dict(old, value=0.3)
        self.write("2025-02-04 .5 ml", dict(base, op="add", content="Sample .5 ml", metrics=[old]))
        first, = m.facts.get_active()
        self.assertEqual(first.timeline["metrics"], [old])
        edit = dict(target("update", first), **base, metrics=[new])
        correction = self.write("2025-02-04 .3 ml", dict(edit, content="Sample .3 ml"))
        corrected, = m.facts.get_active()
        relabel = self.write("New tray", dict(target("update", corrected), topic="New tray"))
        moved, = m.facts.get_active()
        note = self.write("New label", dict(target("update", moved), keywords=["New label"]))
        self.chat._read_scope()[0].restrict("single", note, "deny_model")
        self.chat.delete_by_id(note)
        self.assertEqual(topic_timeline(m, "New tray")["measurement_sums"], [new])
        self.chat._read_scope()[0].restrict("single", relabel, "deny_model")
        self.chat.delete_by_id(relabel)
        self.assertEqual(topic_timeline(m, "Filling")["measurement_sums"], [new])
        self.assertNotIn(".5 ml", str(self.materials()))
        self.chat._read_scope()[0].restrict("single", correction, "deny_model")
        self.chat.delete_by_id(correction)
        self.assertFalse(visibility.authorized(m, history=True))

    def test_withdraw_earlier_metadata_and_scheduler_revalidation(self):
        m = self.manager
        self.write("Original", dict(op="add", content="Original", topic="Base"))
        first, = m.facts.get_active()
        mid = self.write("Temporary", dict(target("update", first), topic="Temporary"))
        edited, = m.facts.get_active()
        self.write("Derived", dict(target("update", edited), emotional_note="Derived"))
        with m.facts.transaction() as db:
            operations.revalidate_source(db, dict(source="single", id=mid), None)
        restored = visibility.authorized(m)
        self.assertEqual([f.content for f in restored], ["Original"])
        self.assertEqual(restored[0].emotional_note, "")
        self.assertEqual(topic_timeline(m, "Base")["total"], 1)
        self.assertFalse(topic_timeline(m, "Temporary")["items"])

    def test_metric_conflict_atomic_rewrite_and_source_withdrawal(self):
        m = self.manager
        old = dict(name="volume", value=30, unit="ml")
        new = dict(old, value=20)
        base = dict(kind="event", event_status="completed", topic="Pipette", activity="fill", event_date="2025-02-04")
        self.write("2025-02-04 dispensed 30ml", dict(base, op="add", content="Dispensed 30ml", metrics=[old]))
        first, = m.facts.get_active()
        change = dict(target("update", first), metrics=[new])
        quote = "2025-02-04 corrected to 20ml"
        correction = self.write(quote, dict(change, **base, content="Dispensed 20ml"))
        updated, = m.facts.get_active()
        self.assertEqual(updated.versions, [first.snapshot()])
        self.assertEqual(updated.timeline["id"], first.timeline["id"])
        page = topic_timeline(m, "Pipette")
        self.assertEqual(page["measurement_sums"], [new])
        self.assertEqual(page["items"][0]["content"], "Dispensed 20ml")
        prompt = self.materials()
        self.assertEqual(prompt["candidates"][0]["content"], page["items"][0]["content"])
        self.assertNotIn("30ml", str(prompt))
        self.chat._read_scope()[0].restrict("single", correction, "deny_model")
        self.chat.delete_by_id(correction)
        self.assertFalse(topic_timeline(m, "Pipette", history=True)["measurement_sums"])
        self.assertFalse(self.materials()["candidates"])

    def test_deleted_original_cannot_supply_current_fields_or_topic_membership(self):
        from src.memory.memory_manager import _vector_document_for_fact
        write, chat, m = self.write, self.chat, self.manager
        facts = m.facts

        old = write("2025-01-02 saffron 9 ml", dict(
            op="add", content="saffron", topic="saffron mix", related_topics=["saffron batch"],
            keywords=["saffron"], category="saffron", emotional_note="saffron", retention_reason="saffron",
            metrics=[dict(name="saffron", value=9, unit="ml")],
            kind="event", activity="saffron", event_status="completed"))
        write("Independent", dict(op="add", content="Independent", topic="Control"))
        first, other = facts.get_all()
        self.assertEqual(first.timeline["metrics"][0]["value"], 9)
        first.related_ids = [other.id]
        with facts.transaction() as db:
            store.save_facts(db, [first, other])
            topics.link(db, first.id, other.id, "related_to")
        write("2025-01-04 cobalt", dict(target("update", first), content="cobalt", topic="Control", related_topics=[], event_status="completed", event_date="2025-01-04"))
        chat.delete_by_id(old)
        current, _ = visibility.authorized(m)
        self.assertEqual(current.content, "cobalt")
        self.assertFalse(current.related_ids)
        self.assertEqual(current.event_date, "2025-01-04")
        self.assertNotIn("saffron", repr(current.to_dict()))
        self.assertNotIn("saffron", _vector_document_for_fact(current))
        with facts.transaction() as db:
            self.assertFalse(topics.edges(db, first.id))
            self.assertNotIn("saffron", str(topics.for_fact(db, first.id)))
            self.assertNotIn("saffron", str(topics.directory(db, facts=[current])))
        self.assertEqual(topic_timeline(m, "saffron mix")["total"], 0)
        self.assertFalse(queries.timeline(m, current.id)["measurement_sums"])
        self.assertNotIn("saffron", str(self.materials()))
