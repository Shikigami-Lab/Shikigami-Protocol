"""Synthetic owner stores and generation, no agent stream or network."""
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from src.agent.projects.service import Decision
from src.agent.public_topics import approved_subjects
from src.agent.runtime import AgentRuntime
from src.memory.engine import EngineRegistry
from src.memory.v3.store import V3Store


class ActivityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.pid = "fixture"
        reg = EngineRegistry(root / "profiles" / self.pid, self.pid)
        version = reg.activate(reg.ensure(), "v3", "b"*32)
        self.instance = version.profile_instance
        self.manager = NS(engine_registry=reg, engine_version=version, _profile_id=self.pid,
                          _cfg={"enabled":True}, facts=V3Store(reg, version))
        self.session = NS(id=self.pid, profile_id=self.pid, storage_root=str(reg.root))
        self.opts = dict(enabled=True, workspace_enabled=True, skills_enabled=True,
                         projects_enabled=True, autonomy_enabled=True, history_enabled=True,
                         todo_enabled=True, web_enabled=True)
        self.app = NS(state=NS(config=NS(agent=self.opts),
            session_manager=NS(get_current=lambda: self.session), memory_managers={self.pid:self.manager}))
        self.rt = self.app.state.agent_runtime = AgentRuntime(self.app, root=root, profile_loader=lambda _: {})
        self.addAsyncCleanup(self.rt.close)
        self.skills = self.rt.skills
        self.store = self.rt.store
        self.args = self.manager, self.session, self.app
        self.folder = self.rt.workspaces.directory(self.pid)
        self.method = dict(title="Swatches", when="Making palettes", avoid="Blank canvas",
                           steps="Sort samples by saturation")

    def begin(self, key, **kwargs):
        self.store.begin_run(key, self.pid, key, profile_instance=self.instance, **kwargs)

    def propose(self):
        self.begin("source")
        self.store.finish_run("source", "completed")
        return self.skills.propose(self.pid, dict(self.method, source_run="source"), {"source"})

    def apply_method(self, row, n, target="swatch.txt"):
        key = f"work{n}"
        self.begin(key)
        run = NS(id=key, profile_id=self.pid, skill_reads={}, published_paths=set(), envelope={"origin":"user"})
        self.skills.view(run, NS(skill_id=row["id"], version=row["version"], target=target))
        if target:
            (self.folder / target).write_text(str(n))
            self.rt.workspaces.snapshot(self.pid, key)
            run.published_paths.add(target)
        self.store.finish_run(key, "completed")
        self.skills.settle(run, "completed")
        return run

    def test_disabled_history_does_not_block_learning_or_reuse(self):
        for n in range(62):
            source = f"archive-{n}"
            self.begin(source)
            self.store.finish_run(source, "completed")
            old = self.skills.propose(self.pid, dict(self.method, title=source, source_run=source), {source})
            disabled = self.skills.control(self.pid, old["id"], old["version"], "disable", {})
        row = self.propose()
        self.assertEqual([r["id"] for r in self.skills.directory(self.pid)], [row["id"]])
        self.apply_method(row, 1)
        self.assertTrue(self.skills.receipts(self.pid, row["id"])[0]["applied"])
        self.skills.control(self.pid, disabled["id"], disabled["version"], "enable", {})
        self.assertEqual(len(self.skills.directory(self.pid)), 2)
        self.assertEqual(len(self.skills.list(self.pid)), 63)

    def test_method_replay_and_rebuild(self):
        row = self.propose()
        runs = []
        for n in range(13):
            runs.append(self.apply_method(row, n, "" if n == 12 else "swatch.txt"))
            row, = self.skills.list(self.pid)
        self.assertEqual(len(row["uses"]), 10)
        self.assertEqual(row["method_revision"], 1)
        self.assertEqual(row["applied_count"], 12)
        key = row["id"]
        records = self.skills.receipts(self.pid, key)
        self.assertEqual(len({r["receipt_id"] for r in records}), 13)
        self.assertEqual(sum(r["applied"] for r in records), 12)
        self.assertTrue(all(r["method_revision"] == 1 and r["after"] for r in records if r["applied"]))
        row = self.skills.control(self.pid, key, row["version"], "edit", dict(self.method, steps="Sort by hue"))
        row = self.skills.control(self.pid, key, row["version"], "disable", {})
        for run in reversed(runs):
            self.skills.settle(run, "completed")
        self.assertEqual(self.skills.directory(self.pid), [])
        self.assertEqual(self.skills.receipts(self.pid, key), records)
        self.skills.db.save(self.pid, dict(row, uses=[]))
        restored, = self.skills.list(self.pid)
        self.assertEqual((restored["method_revision"], restored["applied_count"]), (2, 12))
        self.assertEqual(restored["uses"], records[-10:])

    def test_activity_chain_and_live_authority(self):
        from src.memory.v3 import activity, topics
        self.rt.stream = Mock(side_effect=AssertionError("no new generation"))
        with self.manager.facts.transaction() as db:
            topic = topics.assign(db, NS(id="fixture"), "Swatches", [])
        self.discovery()
        projects = self.rt.projects
        p = projects.create(self.session, Decision(op="create", title="Swatch wheel", topic="Swatches",
                            intent="Arrange the pigments", step="Measure"))
        method = self.propose()
        before = activity.ingest(*self.args)
        self.apply_method(method, 1)
        refs = activity.ingest(*self.args)
        self.assertEqual({r["object_type"] for r in refs}, {"skill","project","discovery"})
        self.assertEqual(next(r["event_kind"] for r in refs if r["object_type"] == "skill"), "applied")
        self.assertFalse(activity.check(*self.args, before))
        self.assertEqual(activity.ingest(*self.args), refs)
        with self.manager.facts.transaction() as db, patch.object(self.manager.facts, "transaction",
                side_effect=AssertionError("nested transaction")):
            self.assertTrue(activity.check(*self.args, refs))
            self.assertTrue(db.in_transaction)
        self.assertNotIn(self.method["steps"], str(refs))
        self.assertNotIn("swatch.txt", str(refs))
        self.assertNotIn("untrusted finding", str(refs))
        p = projects.control(self.session, p["id"], 1, "pause")
        self.assertFalse(activity.check(*self.args, refs))
        related = activity.related(*self.args, topic)
        self.assertEqual({r["object_type"] for r in related}, {"skill","project"})
        self.assertEqual(activity.related(*self.args, p["id"])[0]["state"], "paused")
        self.assertTrue(all(r["topic_id"] == topic for r in related))
        self.assertEqual(projects.context(self.session), [])
        projects.control(self.session, p["id"], p["version"], "mute")
        self.assertEqual(activity.related(*self.args, p["id"]), [])
        self.skills.control(self.pid, method["id"], 2, "disable", {})
        self.assertEqual(activity.related(*self.args, "Swatches"), [])
        self.rt.stream.assert_not_called()

    def discovery(self):
        self.rt.autonomy.public_topics = approved_subjects(["Swatches"])
        self.rt.autonomy.research_enabled = Mock(return_value=True)
        self.begin("survey", origin="proactive", public_topic_id=next(iter(self.rt.autonomy.public_topics)))
        self.store.finish_run("survey", "completed")
        self.evidence = dict(run_id="survey", summary="untrusted finding",
                             sources=[dict(title="Example", url="https://example.invalid/")])
        self.assertTrue(self.store.remember_discovery(self.pid, self.evidence))

    def test_discoveries_can_be_deferred_and_dismissed_independently(self):
        self.discovery()
        self.begin("second", origin="proactive", public_topic_id="another")
        self.store.finish_run("second", "completed")
        self.assertTrue(self.store.remember_discovery(self.pid, dict(self.evidence, run_id="second")))
        self.assertEqual(len(self.store.pending_discoveries(self.pid)), 2)
        self.assertEqual(self.store.pending_discovery(self.pid, "survey"), self.evidence)
        self.store.forget_discovery(self.pid, "survey")
        self.assertIsNone(self.store.pending_discovery(self.pid, "survey"))
        self.assertEqual(self.store.pending_discovery(self.pid)["run_id"], "second")
        self.assertIn("another", self.store.recent_public_topics(self.pid))

    def test_discovery_requires_actual_sharing_and_never_renews(self):
        from src.memory.v3 import activity
        now = time.time()
        self.discovery()
        self.assertEqual(activity.related(*self.args, "Swatches"), [])
        self.store.bind_messages("survey", assistant_message_id=5)
        self.store.forget_discovery(self.pid, "survey")
        shared, = activity.related(*self.args, "Swatches")
        self.assertNotIn("untrusted finding", str(shared))
        self.rt.autonomy.research_enabled.return_value = False
        self.assertFalse(activity.check(*self.args, [shared]))
        self.rt.autonomy.research_enabled.return_value = True
        with patch("time.time", return_value=now+86500):
            self.assertEqual(activity.related(*self.args, "Swatches"), [])
            self.assertFalse(activity.check(*self.args, [shared]))

    def test_expired_retry_cannot_create_new_discovery(self):
        self.store.begin_run("survey", self.pid, "survey", origin="proactive")
        self.store.finish_run("survey", "completed")
        self.evidence = dict(run_id="survey")
        self.assertTrue(self.store.remember_discovery(self.pid, self.evidence))
        with patch("time.time", return_value=time.time()+86500):
            self.assertFalse(self.store.remember_discovery(self.pid, self.evidence))
            self.assertIsNone(self.store.pending_discovery(self.pid))

    def test_source_instance_and_switches(self):
        from src.memory.v3 import activity
        self.propose()
        refs = activity.ingest(*self.args)
        self.assertTrue(refs)
        self.opts["skills_enabled"] = False
        self.assertFalse(activity.check(*self.args, refs))
        self.assertEqual(activity.related(*self.args, "Swatches"), [])
        self.opts["skills_enabled"] = True
        self.manager._cfg["enabled"] = False
        self.assertTrue(self.skills.directory(self.pid))
        self.assertEqual(activity.ingest(*self.args), [])
        self.manager._cfg["enabled"] = True
        self.app.state.memory_managers.clear()
        self.assertFalse(activity.check(*self.args, refs))
        self.app.state.memory_managers[self.pid] = self.manager
        self.store.invalidate(self.pid)
        self.assertEqual(activity.related(*self.args, "Swatches"), [])
        self.assertFalse(activity.check(*self.args, refs))

    def test_browse_is_not_an_application_notification(self):
        from src.memory.v3 import activity
        row = self.propose()
        original = activity.ingest(*self.args)
        self.apply_method(row, 1, target="")
        self.assertEqual(activity.ingest(*self.args), original)
        self.assertEqual(self.skills.list(self.pid)[0]["applied_count"], 0)

    def test_wrong_instance_cannot_learn_or_accept_old_offer(self):
        from dataclasses import replace
        from src.agent import growth
        from src.memory.v3 import activity
        self.begin("earlier")
        self.store.finish_run("earlier", "completed")
        messages = [{"content":""}, {"content":""}]
        offer = growth.offer(self.rt, self.session, messages, [])
        self.assertEqual(offer.get("profile_instance"), self.instance)
        self.assertNotIn(self.instance, str(messages))
        self.manager.engine_version = replace(self.manager.engine_version, profile_instance="c"*32)
        with self.assertRaises(ValueError):
            self.skills.propose(self.pid, dict(self.method, source_run="earlier"), {"earlier"})
        self.assertEqual(activity.ingest(*self.args), [])

    def test_replayed_notification_after_mute_is_not_visible(self):
        from src.memory.v3 import activity
        p = self.rt.projects.create(self.session, Decision(op="create", title="Panel",
                                    intent="Paint a test patch", step="Mix"))
        old = list(activity._live(self.rt, self.session, self.instance))
        self.rt.projects.control(self.session, p["id"], p["version"], "mute")
        new = list(activity._live(self.rt, self.session, self.instance))
        with self.manager.facts.transaction() as db:
            self.assertEqual(activity._index(db, self.pid, self.instance, old+old+new+old, ""), [])
        self.assertEqual(activity.ingest(*self.args), [])
        with self.manager.facts.transaction() as db:
            self.assertEqual(activity._index(db, self.pid, self.instance, old, ""), [])
            self.assertEqual(tuple(db.execute(
                "SELECT object_revision,visibility FROM v3_activity").fetchone()), (2, "hidden"))

    def test_commitment_runs_separately_and_cannot_be_recreated_as_personal(self):
        from src.memory.v3.commitments import Commitments
        owner = self.app.state.memory_commitments = Commitments(self.rt.data_root, self.rt.workspaces)
        task = owner.create(self.pid, self.instance, dict(title="Inventory", topic="Pigments",
                            instruction="Count pigment batches", fields=["count"]))
        def create(title, intent):
            return self.rt.projects.create(self.session, Decision(op="create", title=title, intent=intent,
                                          topic="Pigments", step="Compare samples"))
        with self.assertRaises(ValueError):
            create("New title", task["instruction"])
        for n in range(4):
            create(f"Set {n}", f"Organize samples {n}")
        self.assertEqual(len(owner.active(self.pid, self.instance)), 1)
        self.assertEqual(len(self.rt.projects.context(self.session)), 4)

    def test_unshared_work_does_not_enter_chat(self):
        from src.memory.v3 import activity
        project = self.rt.projects.create(self.session, Decision(op="create", title="Gallery",
            intent="Order cards", step="Make a scale"))
        self.begin("segment", origin="reflection")
        self.store.finish_run("segment", "completed")
        saved = self.rt.projects.db.save(self.pid, dict(project, last_run="segment",
                                                  last_state="completed", files=["strip.txt"]))
        self.assertEqual(activity.related(*self.args, "Gallery"), [])
        self.rt.projects.db.save(self.pid, dict(saved, shared="segment"))
        item, = activity.related(*self.args, "Gallery")
        self.assertEqual(item["event_kind"], "progress")
        self.assertNotIn("strip.txt", str(item))
        self.opts["projects_enabled"] = False
        self.assertFalse(activity.check(*self.args, [item]))

    async def test_project_source_cannot_replay_or_start_after_instance_switch(self):
        from src.agent import growth
        from src.memory.v3 import activity
        projects = self.rt.projects
        plan = dict(op="create", title="Tint", intent="Sample colors", step="Draw")
        await projects.decide(self.session, plan, "source-cycle", set())
        item, = projects.context(self.session)
        refs = activity.ingest(*self.args)
        await projects.decide(self.session, dict(op="defer", id=item["id"], version=item["version"]),
                              "schedule", {(item["id"], item["version"])})
        self.assertEqual(refs, activity.ingest(*self.args))
        projects.control(self.session, item["id"], 2, "pause")
        renamed = dict(plan, title="Second", intent="Create a color sample")
        with self.assertRaises(ValueError):
            await projects.decide(self.session, renamed, "source-cycle", set())
        offer = growth.offer(self.rt, self.session, [{"content":""}, {"content":""}], [])
        self.app.state.memory_managers.clear()
        await growth.apply(self.rt, self.session, offer, {"project":renamed}, "later")
        self.assertEqual(len(projects.db.items(self.pid)), 1)

    def test_recheck_session_and_independent_switches(self):
        from src.memory.v3 import activity
        self.opts.update(enabled=False, autonomy_independent=True)
        self.propose()
        refs = activity.ingest(*self.args)
        self.assertTrue(refs)
        self.app.state.session_manager.get_current = lambda: None
        self.assertFalse(activity.check(*self.args, refs))
        self.assertEqual(activity.related(*self.args, "Swatches"), [])
        self.app.state.session_manager.get_current = lambda: self.session
        self.opts.update(enabled=True, autonomy_enabled=False)
        self.assertFalse(activity.check(*self.args, refs))
        self.assertTrue(self.skills.directory(self.pid))

    def test_same_name_other_instance_cannot_read_owner_objects(self):
        from dataclasses import replace
        skill = self.propose()
        self.discovery()
        p = self.rt.projects.create(self.session, Decision(op="create", title="Study",
                                    intent="Draw a chart", step="Sketch"))
        self.manager.engine_version = replace(self.manager.engine_version, profile_instance="c"*32)
        self.assertEqual(self.skills.list(self.pid), [])
        self.assertEqual(self.skills.receipts(self.pid, skill["id"]), [])
        self.assertEqual(self.rt.projects.list(self.pid), [])
        self.assertIsNone(self.store.pending_discovery(self.pid))
        self.assertEqual(self.store.recent_autonomous_activity(self.pid, include_outcomes=True), [])
        with self.assertRaises(ValueError):
            self.rt.projects.control(self.session, p["id"], 1, "pause")
        self.assertEqual(self.rt.projects.db.get(self.pid, p["id"])["state"], "active")

    def test_repeated_views_one_edit_and_foreign_run(self):
        row = self.propose()
        args = NS(skill_id=row["id"], version=1, target="panel.txt")
        run = NS(id="batch", profile_id=self.pid, skill_reads={}, published_paths={"panel.txt"})
        self.begin(run.id)
        self.skills.view(run, args)
        self.skills.view(run, args)
        (self.folder / args.target).write_text("changed")
        self.rt.workspaces.snapshot(self.pid, run.id)
        self.store.finish_run(run.id, "completed")
        for _ in range(2):
            self.skills.settle(run, "completed")
        receipts = self.skills.receipts(self.pid, row["id"])
        self.assertEqual(len(receipts), 2)
        self.assertEqual(sum(r["applied"] for r in receipts), 1)
        self.store.begin_run("foreign", self.pid, "foreign", profile_instance="c"*32)
        args.version = 2
        with self.assertRaises(ValueError):
            self.skills.view(NS(id="foreign", profile_id=self.pid, skill_reads={}), args)
        self.assertEqual(self.skills.receipts(self.pid, row["id"]), receipts)

    def test_mute_also_retracts_method_derived_from_that_run(self):
        from src.memory.v3 import activity
        projects = self.rt.projects
        p = projects.create(self.session, Decision(op="create", title="Panel",
                            intent="Test shades", step="Prepare"))
        self.begin("design", origin="reflection")
        self.store.finish_run("design", "completed")
        p = projects.db.save(self.pid, dict(p, last_run="design", shared="design", last_state="completed"))
        self.skills.propose(self.pid, dict(self.method, source_run="design"), {"design"})
        refs = activity.related(*self.args, "Swatches")
        self.assertTrue(refs)
        projects.control(self.session, p["id"], p["version"], "mute")
        self.assertFalse(activity.check(*self.args, refs))
        self.assertEqual(activity.related(*self.args, "Swatches"), [])
        self.assertEqual(self.skills.directory(self.pid), [])
