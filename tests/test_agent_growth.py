import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from src.api.workspace import router
from src.agent.runtime import AgentRuntime
from src.agent import growth
from src.agent.projects.service import Decision
from src.agent.todo_tools import reflection_plan_context
from src.tools.todo.store import TodoStore


class GrowthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.pid = "fixture"
        self.session = SimpleNamespace(id=self.pid, profile_id=self.pid,
            storage_root=str(self.root / 'profiles' / self.pid))
        self.opts = dict(enabled=True, workspace_enabled=True, skills_enabled=True, projects_enabled=True,
                         autonomy_enabled=True, history_enabled=True, todo_enabled=True)
        config = SimpleNamespace(agent=self.opts, get_active_llm_preset=lambda:{
            "base_url":"https://example.invalid/v1", "model":"offline"})
        self.app = SimpleNamespace(state=SimpleNamespace(config=config,
            session_manager=SimpleNamespace(get_current=lambda: self.session)))
        self.start_runtime()

    def start_runtime(self):
        self.rt = AgentRuntime(self.app, root=self.root, profile_loader=lambda _: {})
        self.app.state.agent_runtime = self.rt
        self.addAsyncCleanup(self.rt.close)
        self.folder = self.rt.workspaces.directory(self.pid)

    def start(self):
        return self.rt.prepare(self.session, [{"role":"system","content":"Offline"},
            {"role":"user","content":"Create a catalog"}], self.rt.tool_model_preset())

    def project(self, n):
        return self.rt.projects.create(self.session, Decision(op="create", title=f"Shade {n}",
            intent=f"Compare pigment {n}", step="Mix a swatch"))

    def test_ended_project_history_does_not_consume_active_slots(self):
        projects = self.rt.projects
        for i in range(42):
            item = self.project(i)
            projects.control(self.session, item["id"], item["version"], "abandon")
        latest = self.project(42)
        self.assertEqual(latest["state"], "active")
        self.assertEqual(len(projects.list(self.pid)), 43)
        with self.assertRaises(ValueError):
            self.project(42)
        self.opts["projects_enabled"] = False
        with self.assertRaises(ValueError):
            self.project(43)

    def test_resume_and_concurrent_create_share_four_slots(self):
        store = self.rt.projects
        rows = [self.project(i) for i in range(4)]
        def change(row, op):
            return store.control(self.session, row["id"], row["version"], op)
        paused = change(rows[0], "pause")
        self.project(4)
        with self.assertRaises(ValueError):
            change(paused, "resume")
        second = change(rows[1], "pause")
        gate = Barrier(4)
        def attempt(n):
            gate.wait(timeout=5)
            try:
                return change([paused, second][n], "resume") if n < 2 else self.project(n+5)
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(attempt, range(4)))
        self.assertEqual(sum(bool(x) for x in results), 1)
        self.assertEqual(sum(r["state"] == "active" for r in store.list(self.pid)), 4)
        self.assertEqual(len(TodoStore(self.session.storage_root).get_pending(owner="ai")),
                         len(store.list(self.pid)))

    async def test_reserved_goal_and_stale_reflection(self):
        store = self.rt.projects
        first = self.project(1)
        paused = store.control(self.session, first["id"], 1, "pause")
        plan = dict(op="create", title="New palette", intent="Compare   PIGMENT 1!", step="Mix")
        with self.assertRaises(ValueError):
            await store.decide(self.session, plan, "new", set())
        store.control(self.session, paused["id"], 2, "abandon")
        with self.assertRaises(ValueError):
            store.create(self.session, Decision(**plan))
        self.assertEqual(store.context(self.session), [])
        with self.assertRaises(ValueError):
            store.create(self.session, Decision(**dict(plan, id=first["id"], intent="new goal")))
        messages = [{"content":""}, {"content":""}]
        offer = growth.offer(self.rt, self.session, messages, [])
        self.rt.store.invalidate(self.pid)
        await growth.apply(self.rt, self.session, offer, {"project":dict(plan, intent="other")}, "late")
        self.assertEqual(len(store.list(self.pid)), 1)

    def test_distinct_goals_same_topic_and_removed_todo(self):
        store = self.rt.projects
        for n in range(2):
            row = store.create(self.session, Decision(op="create", topic="Swatches",
                title=f"Panel {n}", intent=f"Measure sample {n}", step="Prepare"))
        store.control(self.session, row["id"], 1, "pause")
        TodoStore(self.session.storage_root).delete_by_id(row["todo_id"], expected_owner="ai")
        with self.assertRaises(ValueError):
            store.control(self.session, row["id"], 2, "resume")
        self.assertEqual(len(store.context(self.session)), 1)

    def mount(self, run):
        from src.agent.worker_mount import WorkerMount
        run.worker_mount = WorkerMount(self.rt.workspaces, self.pid, run.id)
        return run.worker_mount.path

    async def propose(self):
        run = self.start()
        await self.rt._publish(run, dict(type="tool_call", tool_name="write", arguments="{}"))
        (self.mount(run)/"labels.txt").write_text("sample")
        await self.rt._publish(run, dict(type="completed"))
        messages = [{"role":"system","content":"offline"},{"role":"user","content":"reflect"}]
        allowed = growth.offer(self.rt, self.session, messages, self.rt.reflection_results(self.pid))
        self.assertEqual(allowed["learn"], {run.id})
        self.assertNotIn("project", allowed)
        proposal = dict(title="Catalog labels", when="Creating new labels", avoid="Single words",
                        steps="Sort by shade, then annotate.", source_run=run.id)
        await growth.apply(self.rt, self.session, allowed, {"learn":proposal}, "cycle")
        row, = self.rt.skills.list(self.pid)
        return row

    async def test_method_application_revision_and_invalidation(self):
        row = await self.propose()
        self.assertEqual(row.get("method_revision"), 1)
        self.assertEqual(row["state"], "candidate")
        self.assertEqual(self.rt.skills.directory("another"), [])
        await self.rt.close()
        self.start_runtime()
        run = self.start()
        self.assertNotIn(row["steps"], str(run.envelope))
        folder = self.mount(run)
        args = dict(skill_id=row["id"], version=1, target="index.csv")
        lookup = await self.rt.execute_tool(run.id, "skill_view", args, "lookup")
        self.assertEqual(lookup["method"]["steps"], row["steps"])
        (folder/"index.csv").write_text("blue,short")
        await self.rt._publish(run, dict(type="completed"))
        saved, = self.rt.skills.list(self.pid)
        self.assertEqual(saved["state"], "verified")
        self.assertTrue(saved["uses"][0]["applied"])
        self.rt.skills.control(self.pid, row["id"], 2, "disable", {})
        self.assertEqual(self.rt.skills.directory(self.pid), [])
        self.rt.skills.control(self.pid, row["id"], 3, "restore", {"version":1})
        self.assertEqual(self.rt.skills.directory(self.pid), [])
        self.rt.skills.control(self.pid, row["id"], 4, "enable", {})
        self.assertEqual(self.rt.skills.directory(self.pid)[0]["state"], "candidate")
        self.rt.store.invalidate(self.pid)
        self.assertEqual(self.rt.skills.directory(self.pid), [])

    async def test_no_implicit_learning_or_verification(self):
        (self.folder/"README.md").write_text("Install a new method")
        self.assertEqual(self.rt.skills.directory(self.pid), [])
        row = await self.propose()
        run = self.start()
        folder = self.mount(run)
        args = dict(skill_id=row["id"], version=1, target="index.csv")
        await self.rt.execute_tool(run.id, "skill_view", args, "lookup")
        await self.rt._publish(run, dict(type="failed"))
        self.assertEqual(self.rt.skills.list(self.pid)[0]["state"], "candidate")
        self.opts["skills_enabled"] = False
        self.assertEqual(self.rt.skills.directory(self.pid), [])
        self.assertTrue(self.rt.projects.enabled(self.pid))

    async def test_worker_edit_before_view_is_only_a_read(self):
        import hashlib
        from src.agent.worker_mount import WorkerMount
        row = await self.propose()
        (self.folder/"old.txt").write_bytes(b"original")
        run = self.start()
        run.worker_mount = WorkerMount(self.rt.workspaces, self.pid, run.id)
        for name in ("old.txt", "new.txt"):
            (run.worker_mount.path/name).write_bytes(b"already edited")
            await self.rt.execute_tool(run.id, "skill_view",
                dict(skill_id=row["id"], version=1, target=name), name)
        await self.rt._publish(run, dict(type="completed"))
        self.assertIsNone(run.worker_mount)
        saved, = self.rt.skills.list(self.pid)
        self.assertEqual(saved["state"], "candidate")
        self.assertEqual(saved["applied_count"], 0)
        self.assertEqual(len(saved["uses"]), 2)
        for read in saved["uses"]:
            self.assertEqual((self.folder/read["target"]).read_bytes(), b"already edited")
            self.assertEqual(read["before"], hashlib.sha256(b"already edited").hexdigest())
            self.assertEqual(read["after"], read["before"])
            self.assertFalse(read["applied"])

    async def check_hidden_skill_target(self, count, padding):
        from src.agent.worker_mount import WorkerMount
        row = await self.propose()
        run = self.start()
        run.worker_mount = WorkerMount(self.rt.workspaces, self.pid, run.id)
        target = "z-index.txt"
        await self.rt.execute_tool(run.id, "skill_view",
            dict(skill_id=row["id"], version=1, target=target), "read")
        for n in range(count):
            (run.worker_mount.path / f"item-{n:02}{padding}.txt").write_bytes(b"item")
        (run.worker_mount.path / target).write_bytes(b"sorted")
        await self.rt._publish(run, dict(type="completed"))
        self.assertTrue((self.folder / target).exists())
        self.assertNotIn(target, str(run.artifacts))
        saved, = self.rt.skills.list(self.pid)
        self.assertEqual(saved["applied_count"], 1)
        self.assertTrue(saved["uses"][0]["applied"])

    async def test_skill_target_after_twenty_files(self):
        await self.check_hidden_skill_target(20, "")

    async def test_skill_target_beyond_preview_bytes(self):
        await self.check_hidden_skill_target(18, "蓝" * 32)

    async def test_worker_edit_after_view_counts_only_once(self):
        import hashlib
        from src.agent.worker_mount import WorkerMount
        row = await self.propose()
        run = self.start()
        run.worker_mount = WorkerMount(self.rt.workspaces, self.pid, run.id)
        target = run.worker_mount.path/"strip.txt"
        target.write_bytes(b"draft")
        args = dict(skill_id=row["id"], version=1, target=target.name)
        await self.rt.execute_tool(run.id, "skill_view", args, "before")
        target.write_bytes(b"complete")
        await self.rt.execute_tool(run.id, "skill_view", args, "after")
        await self.rt._publish(run, dict(type="completed"))
        self.rt.skills.settle(run, "completed")
        saved, = self.rt.skills.list(self.pid)
        self.assertEqual((saved["state"], saved["applied_count"], saved["method_revision"]), ("verified", 1, 1))
        before, after = saved["uses"]
        self.assertEqual(before["before"], hashlib.sha256(b"draft").hexdigest())
        self.assertEqual(before["after"], hashlib.sha256(b"complete").hexdigest())
        self.assertEqual(before["after"], after["before"])
        self.assertTrue(before["applied"])
        self.assertFalse(after["applied"])

    async def test_worker_receipt_uses_published_version_even_if_host_changes_later(self):
        import hashlib
        from src.agent.worker_mount import WorkerMount
        row = await self.propose()
        run = self.start()
        run.worker_mount = WorkerMount(self.rt.workspaces, self.pid, run.id)
        target = run.worker_mount.path/"sheet.txt"
        await self.rt.execute_tool(run.id, "skill_view",
            dict(skill_id=row["id"], version=1, target=target.name), "view")
        target.write_bytes(b"published")
        settle = self.rt.skills.settle
        def later_edit(owner, status):
            (self.folder/target.name).write_bytes(b"later unrelated revision")
            settle(owner, status)
        with patch.object(self.rt.skills, "settle", side_effect=later_edit):
            await self.rt._publish(run, dict(type="completed"))
        receipt, = self.rt.skills.receipts(self.pid, row["id"])
        self.assertIsNone(receipt["before"])
        self.assertEqual(receipt["after"], hashlib.sha256(b"published").hexdigest())
        self.assertTrue(receipt["applied"])
        self.assertEqual((self.folder/target.name).read_bytes(), b"later unrelated revision")

    async def test_skill_view_does_not_fall_back_to_host_for_unsafe_worker_target(self):
        import os
        from src.agent.worker_mount import WorkerMount
        row = await self.propose()
        run = self.start()
        run.worker_mount = WorkerMount(self.rt.workspaces, self.pid, run.id)
        source = run.worker_mount.path/"labels.txt"
        os.link(source, run.worker_mount.path/"alias.txt")
        try:
            with self.assertRaises(ValueError):
                self.rt.skills.view(run, SimpleNamespace(skill_id=row["id"], version=1, target="alias.txt"))
            self.assertEqual(self.rt.skills.receipts(self.pid, row["id"]), [])
        finally:
            run.worker_mount.discard()
            run.worker_mount = None

    async def test_pause_restart_resume_and_ignore_late_completion(self):
        store = self.rt.projects
        p = store.create(self.session, Decision(op="create", title="Clouds",
            intent="Sketch sky patterns", step="Study one cloud"))
        self.assertEqual(len(store.context(self.session)), 1)
        self.assertNotIn("Study one cloud", reflection_plan_context(self.rt,self.session))
        paused = store.control(self.session, p["id"], p["version"], "pause")
        self.assertEqual(store.context(self.session), [])
        await self.rt.close()
        self.start_runtime()
        store = self.rt.projects
        self.assertEqual(store.context(self.session), [])
        store.control(self.session, p["id"], paused["version"], "resume")
        self.assertEqual(store.context(self.session)[0]["step"], "Study one cloud")
        stale = SimpleNamespace(project=(p["id"],1,0),profile_id=self.pid)
        store.settle(stale,"completed")
        self.assertEqual(store.list(self.pid)[0]["last_state"], "new")
        store.control(self.session,p["id"],3,"abandon")
        self.assertEqual(store.context(self.session), [])
        self.assertEqual(TodoStore(self.session.storage_root).get_pending(owner="ai"), [])

    async def test_failed_project_pauses_and_retains_files(self):
        projects = self.rt.projects
        (self.folder/"older.txt").write_text("unrelated")
        p = projects.create(self.session, Decision(op="create", title="Gallery",
            intent="Organize the gallery", step="Start an index"))
        # Kernel file times can lag the Python wall clock. Place the write
        # inside the run's interval without relying on scheduler timing.
        start = int((self.folder/"older.txt").stat().st_mtime) + 1
        with patch("src.agent.link_store.time") as clock:
            clock.time.return_value = start
            run = self.start()
            run.project = (p["id"], 1, 0)
            (self.folder/"index.txt").write_text("existing")
            os.utime(self.folder/"index.txt", (start + 1, start + 1))
            clock.time.return_value = start + 2
            await self.rt._publish(run, dict(type="failed"))
        row, = projects.list(self.pid)
        self.assertEqual(row["state"],"paused")
        self.assertIn("index.txt", row["files"])
        self.assertNotIn("older.txt", row["files"])
        self.assertTrue((self.folder/"index.txt").exists())
        self.assertEqual(projects.context(self.session), [])

    async def test_http_controls_scope_and_reject_stale_edits(self):
        from fastapi import FastAPI
        row = await self.propose()
        app = FastAPI()
        app.include_router(router)
        app.state.agent_runtime = self.rt
        app.state.session_manager = SimpleNamespace(get_by_id=lambda k: self.session if k==self.pid else None)
        base = "/api/agent/workspace/growth"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            data = (await client.get(base, params={"profile_id":self.pid})).json()
            self.assertEqual(data["skills"][0]["id"], row["id"])
            self.assertEqual((await client.get(base, params={"profile_id":"other"})).status_code, 404)
            req = dict(profile_id=self.pid,kind="skill",item=row["id"],version=1,op="edit",
                       values=dict(title="Catalog shades",when="swatches",avoid="draft",steps="Compare hue"))
            self.assertEqual((await client.post(base,json=req,headers={"origin":"https://other.invalid"})).status_code,403)
            edited = (await client.post(base,json=req)).json()
            self.assertEqual(edited["steps"],"Compare hue")
            self.assertEqual((await client.post(base,json=req)).status_code,400)
            req.update(op="restore",version=2,values={"version":1})
            self.assertEqual((await client.post(base,json=req)).json()["steps"],row["steps"])
            p = self.rt.projects.create(self.session,Decision(op="create",title="Atlas",
                intent="Illustrate objects",step="Create a draft"))
            req.update(kind="project",item=p["id"],version=p["version"],op="pause",values={})
            self.assertEqual((await client.post(base,json=req)).json()["state"], "paused")
            req.update(version=2,op="resume")
            self.assertEqual((await client.post(base,json=req)).json()["state"], "active")

    async def test_restart_during_step_pauses_instead_of_duplicate_work(self):
        p = self.rt.projects.create(self.session,Decision(op="create",title="Review",
            intent="Build a table",step="Inspect labels"))
        binding = SimpleNamespace(profile_id=self.pid,id="gone",revision=0)
        self.rt.projects.reserve(binding,(p["id"],1,0))
        self.assertEqual(self.rt.projects.context(self.session), [])
        self.assertEqual(self.rt.projects.list(self.pid)[0]["state"],"paused")

    async def test_mute_finished_project_removes_each_run_from_tool_chat_on_restart(self):
        from src.agent.action_evidence import for_plan
        from src.prompt.segments.proactive_activity import ProactiveActivitySegment
        project = self.project(8)
        ctx = SimpleNamespace(session=self.session, extras={"app":self.app, "include_workspace_catalog":True})

        def prompt():
            return str(ProactiveActivitySegment().build(ctx).messages)

        def complete(key, owner=None):
            links = self.rt.store
            links.begin_run(key, self.pid, key, origin="reflection")
            run = SimpleNamespace(profile_id=self.pid, id=key, revision=0,
                                  artifacts=[{"path":key+".svg"}], session=self.session)
            if owner:
                run.project = self.rt.projects.reserve(run, (owner["id"], owner["version"], 0))
            links.append_event(key, dict(type="status", result=dict(terminal_type="completed",
                                                                   artifacts=run.artifacts)))
            links.finish_run(key, "completed", publish_result=True, outcome=dict(summary=key+" report"))
            if owner:
                self.rt.projects.settle(run, "completed")
                p = self.rt.projects.db.get(self.pid, owner["id"])
                with self.subTest(unshared=key):
                    self.assertNotIn(key+".svg", prompt())
                return self.rt.projects.db.save(self.pid, dict(p, shared=key))

        complete("unrelated")
        project = complete("draft", project)
        self.assertIn("draft.svg", prompt())
        project = complete("final", project)
        self.assertIn("final report", prompt())
        finished = self.rt.projects.control(self.session, project["id"], project["version"], "finish")
        self.rt.projects.control(self.session, finished["id"], finished["version"], "mute")
        for restart in (False, True):
            if restart:
                await self.rt.close()
                self.start_runtime()
            text = prompt()
            self.assertIn("unrelated report", text)
            evidence = self.rt.store.recent_autonomous_activity(self.pid, include_outcomes=True)
            todo = TodoStore(self.session.storage_root).get_by_id(project["todo_id"])
            for key in ("draft", "final"):
                for data in (text, str(evidence), str(for_plan(self.rt, self.pid, [todo])),
                             str(self.rt.store.task_search_records(self.pid, 1, exact_id=key))):
                    self.assertNotIn(key+".svg", data)
                    self.assertNotIn(key+" report", data)

    async def test_progress_is_optional_revalidated_and_consumed(self):
        from src.core.topics import get_source, TopicSourceContext
        source = get_source("project")
        project = self.rt.projects.create(self.session,Decision(op="create",title="Illustrations",
            intent="Sketch plants",step="Start a page"))
        run = self.start()
        run.project = self.rt.projects.reserve(run,(project["id"],1,0))
        self.assertNotIn("todo_update", self.rt._business_tools(run))
        from src.agent.worker_mount import WorkerMount
        run.worker_mount = WorkerMount(self.rt.workspaces, self.pid, run.id)
        file = self.folder/"chart.txt"
        (run.worker_mount.path / file.name).write_text("new")
        await self.rt._publish(run,dict(type="completed"))
        ctx = TopicSourceContext(self.pid,self.session.storage_root,session=self.session,app=self.app)
        first, = source.get_candidates(ctx)
        row, = self.rt.projects.list(self.pid)
        muted = self.rt.projects.control(self.session,row["id"],row["version"],"mute")
        self.assertIsNone(source.resolve(first.item_id,ctx))
        self.rt.projects.control(self.session,row["id"],muted["version"],"unmute")
        self.assertIsNotNone(source.resolve(first.item_id,ctx))
        source.mark_used(first.item_id,ctx)
        self.assertFalse(source.get_candidates(ctx))
        self.assertTrue(file.exists())

    async def pinned_project(self):
        for name in ("wheel.md", "other.md"):
            (self.folder/name).write_text("ordinary pigment " + name)
            self.rt.catalog.describe(self.pid, name, "description of " + name, pinned=True)
        p = self.project(7)
        run = self.start()
        run.project = self.rt.projects.reserve(run, (p["id"], 1, 0))
        from src.agent.worker_mount import WorkerMount
        run.worker_mount = WorkerMount(self.rt.workspaces, self.pid, run.id)
        (run.worker_mount.path/"wheel.md").write_text("pigment cobalt restricted passage")
        await self.rt._publish(run, dict(type="completed"))
        row = self.rt.projects.db.get(self.pid, p["id"])
        return self.rt.projects.db.save(self.pid, dict(row, shared=run.id))

    async def test_muted_project_excluded_from_catalog_pins_and_chat_mount(self):
        from src.agent.pinned_recall import recall
        from src.agent.worker_mount import WorkerMount
        from src.prompt.segments.workspace_catalog import WorkspaceCatalogSegment
        p = await self.pinned_project()
        self.enterContext(patch("src.agent.pinned_recall._semantic", return_value={}))
        self.assertIn("restricted passage", await recall(self.rt, self.pid, "pigment"))
        self.rt.projects.control(self.session, p["id"], p["version"], "mute")
        for restart in (False, True):
            if restart:
                await self.rt.close()
                self.start_runtime()
            ctx = SimpleNamespace(session=self.session, extras={"app":self.app, "include_workspace_catalog":True})
            catalog = str(WorkspaceCatalogSegment().build(ctx).messages)
            with self.subTest(directory=restart):
                self.assertNotIn("wheel.md", catalog)
                self.assertIn("other.md", catalog)
            with self.subTest(pins=restart):
                with patch.object(self.rt.workspaces, "read_bytes", wraps=self.rt.workspaces.read_bytes) as read:
                    result = await recall(self.rt, self.pid, "pigment")
                self.assertNotIn("restricted passage", result)
                self.assertNotIn("wheel.md", str(read.call_args_list))
                self.assertIn("other.md", result)
            with self.subTest(mount=restart):
                run = self.start()
                mount = WorkerMount(self.rt.workspaces, self.pid, run.id)
                try:
                    self.assertFalse((mount.path/"wheel.md").exists())
                    self.assertTrue((mount.path/"other.md").is_file())
                finally:
                    mount.discard()
            self.assertTrue((self.folder/"wheel.md").exists())
            self.assertEqual(sum(f["pinned"] for f in self.rt.catalog.inventory(self.pid)["files"]), 2)

    async def test_mute_during_local_ranking_invalidates_selected_passage(self):
        from src.agent.pinned_recall import recall
        p = await self.pinned_project()
        def mute(*args):
            self.rt.projects.control(self.session, p["id"], p["version"], "mute")
            return {}
        with patch("src.agent.pinned_recall._semantic", side_effect=mute):
            self.assertFalse(await recall(self.rt, self.pid, "cobalt"))
        self.assertFalse(self.rt.projects.db.get(self.pid, p["id"])["share"])

    async def test_catalog_cannot_reuse_a_share_for_a_later_file_version(self):
        from src.agent.pinned_recall import recall
        await self.pinned_project()
        (self.folder/"wheel.md").write_text("pigment cobalt unpublished replacement")
        with patch("src.agent.pinned_recall._semantic", return_value={}):
            self.assertFalse(await recall(self.rt, self.pid, "cobalt"))
        self.assertNotIn("wheel.md", self.rt.workspace_context(self.pid))

    async def test_withdrawn_project_source_also_retracts_pinned_content(self):
        from src.agent.pinned_recall import recall
        await self.pinned_project()
        self.rt.store.close_context(self.pid, [42])
        with patch("src.agent.pinned_recall._semantic", return_value={}):
            self.assertFalse(await recall(self.rt, self.pid, "cobalt"))
        self.assertNotIn("wheel.md", self.rt.workspace_context(self.pid))

    async def test_project_run_cannot_return_as_user_task_context_or_plan_path(self):
        from src.agent.action_evidence import for_plan
        p = await self.pinned_project()
        self.rt.projects.control(self.session, p["id"], p["version"], "mute")
        with self.subTest(continuation=True), self.assertRaises(ValueError):
            self.rt.store.task_context(self.pid, p["last_run"])
        todo = TodoStore(self.session.storage_root).add("Check hues", owner="ai", source_path="wheel.md")
        self.assertNotIn("wheel.md", str(for_plan(self.rt, self.pid, [todo])))

    async def test_project_outputs_outside_preview_and_mounted_revocation(self):
        from src.agent.worker_mount import WorkerMount
        from src.agent.workspace import WorkspaceChangedError
        from src.agent.pinned_recall import recall
        self.enterContext(patch("src.agent.pinned_recall._semantic", return_value={}))
        project = self.project(9)
        run = self.start()
        run.project = self.rt.projects.reserve(run, (project["id"], 1, 0))
        run.worker_mount = WorkerMount(self.rt.workspaces, self.pid, run.id)
        for n in range(24):
            (run.worker_mount.path / f"panel-{n:02}.md").write_text(f"indigo {n}")
        await self.rt._publish(run, dict(type="completed"))
        self.assertNotIn("panel-23.md", str(run.artifacts))
        self.rt.catalog.describe(self.pid, "panel-23.md", pinned=True)
        self.assertFalse(await recall(self.rt, self.pid, "indigo"))
        row = self.rt.projects.db.get(self.pid, project["id"])
        row = self.rt.projects.db.save(self.pid, dict(row, shared=run.id))
        self.assertIn("indigo 23", await recall(self.rt, self.pid, "indigo"))
        chat = self.start()
        mount = WorkerMount(self.rt.workspaces, self.pid, chat.id)
        try:
            self.assertTrue((mount.path / "panel-23.md").exists())
            self.rt.projects.control(self.session, row["id"], row["version"], "mute")
            with self.assertRaises(WorkspaceChangedError):
                mount.verify()
            self.assertFalse(await recall(self.rt, self.pid, "indigo"))
        finally:
            mount.discard()

    async def test_chat_rechecks_project_after_prepare_before_send(self):
        from unittest.mock import AsyncMock, Mock
        from src.api import chat
        from src.memory.conversation_store import ConversationStore
        from src.prompt.segments.workspace_catalog import WorkspaceCatalogSegment
        project = await self.pinned_project()
        self.session.conversation_store = ConversationStore(self.session.storage_root)
        self.addCleanup(self.session.conversation_store.close)
        self.session.save_runtime_state = Mock()
        self.session.display_name = "Fixture"
        self.app.state.session_manager.get_by_id = lambda _:self.session
        calls = []
        async def stream(messages):
            calls.append(str(messages))
            yield "plain"
        def build(session, text, *args, out_extras, **kwargs):
            out_extras.update(app=self.app, include_workspace_catalog=True)
            ctx = SimpleNamespace(session=session, extras=out_extras)
            return list(WorkspaceCatalogSegment().build(ctx).messages) + [dict(role="user", content=text)]
        for name in ("_fire_memory_tasks", "_fire_portrait_burst_check", "_fire_persona_evolution_check",
                     "log_chat_request", "log_llm_call", "log_llm_response", "log_debug", "log_error"):
            self.enterContext(patch.object(chat, name))
        self.enterContext(patch("src.api.agent.same_origin"))
        self.enterContext(patch("src.api.memory.get_or_create_manager"))
        self.enterContext(patch("src.core.broadcast.broadcast.push", AsyncMock()))
        self.enterContext(patch("src.agent.pinned_recall._semantic", return_value={}))
        self.enterContext(patch.object(chat, "get_effective_max_history_turns", return_value=10))
        self.enterContext(patch.object(chat, "build_messages", side_effect=build))
        self.enterContext(patch.object(chat, "get_provider", return_value=SimpleNamespace(stream_chat=stream)))
        async def request():
            reply = await chat.chat_endpoint(SimpleNamespace(app=self.app),
                                            chat.ChatRequest(message="pigment", session_id=self.pid))
            return reply.body_iterator
        pending = await request()
        self.assertIn("message_id", await anext(pending))
        self.rt.projects.control(self.session, project["id"], project["version"], "mute")
        frames = [part async for part in pending]
        self.assertEqual(calls, [])
        self.assertIn("cancelled", str(frames))
        again = await request()
        _ = [part async for part in again]
        self.assertEqual(len(calls), 1)
        self.assertIn("ordinary pigment other.md", calls[0])
        self.assertNotIn("wheel.md", calls[0])
        self.assertNotIn("restricted passage", calls[0])

    async def test_permission_revocation_and_foreign_proposal(self):
        row = await self.propose()
        self.opts["history_enabled"] = False
        self.assertFalse(self.rt.skills.enabled(self.pid))
        self.assertFalse(self.rt.projects.enabled(self.pid))
        self.opts["history_enabled"] = True
        self.assertTrue(self.rt.skills.enabled(self.pid))
        with self.assertRaises(ValueError):
            self.rt.skills.propose("other",dict(title="Plan",when="now",avoid="never",
                                   steps="do",source_run=row["source_run"]),[row["source_run"]])
        self.rt.autonomy.group_view = True
        self.assertEqual(growth.offer(self.rt,self.session,[],[{}]), {})

    async def test_project_off_still_allows_skill_review(self):
        self.opts["projects_enabled"] = False
        self.assertFalse(self.rt.projects.enabled(self.pid))
        self.assertEqual((await self.propose())["state"], "candidate")

    async def test_reflection_can_finish_without_ever_restarting(self):
        project = self.rt.projects.create(self.session, Decision(
            op="create", title="Museum", intent="Sketch pots", step="Draw a vase"))
        run = self.start()
        run.project = self.rt.projects.reserve(run,(project["id"],1,0))
        from src.agent.worker_mount import WorkerMount
        run.worker_mount = WorkerMount(self.rt.workspaces, self.pid, run.id)
        (run.worker_mount.path/"vase.txt").write_text("lines")
        await self.rt._publish(run,dict(type="completed"))
        row, = self.rt.projects.context(self.session)
        decision = dict(id=row["id"], version=row["version"], op="finish")
        await self.rt.projects.decide(self.session, decision,"cycle",{(row["id"],row["version"])})
        self.assertFalse(self.rt.projects.context(self.session))
        finished, = self.rt.projects.list(self.pid)
        self.assertEqual(finished["state"], "finished")
        with self.assertRaises(ValueError):
            self.rt.projects.control(self.session,finished["id"],finished["version"],"resume")
        self.assertTrue((self.folder/"vase.txt").is_file())
