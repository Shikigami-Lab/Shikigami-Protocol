import tempfile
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

    async def propose(self):
        run = self.start()
        await self.rt._publish(run, dict(type="tool_call", tool_name="write", arguments="{}"))
        (self.folder/"labels.txt").write_text("sample")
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
        self.assertEqual(row["state"], "candidate")
        self.assertEqual(self.rt.skills.directory("another"), [])
        await self.rt.close()
        self.start_runtime()
        run = self.start()
        self.assertNotIn(row["steps"], str(run.envelope))
        args = dict(skill_id=row["id"], version=1, target="index.csv")
        lookup = await self.rt.execute_tool(run.id, "skill_view", args, "lookup")
        self.assertEqual(lookup["method"]["steps"], row["steps"])
        (self.folder/"index.csv").write_text("blue,short")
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
        args = dict(skill_id=row["id"], version=1, target="index.csv")
        await self.rt.execute_tool(run.id, "skill_view", args, "lookup")
        await self.rt._publish(run, dict(type="failed"))
        self.assertEqual(self.rt.skills.list(self.pid)[0]["state"], "candidate")
        self.opts["skills_enabled"] = False
        self.assertEqual(self.rt.skills.directory(self.pid), [])
        self.assertTrue(self.rt.projects.enabled(self.pid))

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
        p = projects.create(self.session, Decision(op="create", title="Gallery",
            intent="Organize the gallery", step="Start an index"))
        run = self.start()
        run.project = (p["id"], 1, 0)
        (self.folder/"index.txt").write_text("existing")
        await self.rt._publish(run, dict(type="failed"))
        row, = projects.list(self.pid)
        self.assertEqual(row["state"],"paused")
        self.assertIn("index.txt", row["files"])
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

    async def test_progress_is_optional_revalidated_and_consumed(self):
        from src.core.topics import get_source, TopicSourceContext
        source = get_source("project")
        project = self.rt.projects.create(self.session,Decision(op="create",title="Illustrations",
            intent="Sketch plants",step="Start a page"))
        run = self.start()
        run.project = self.rt.projects.reserve(run,(project["id"],1,0))
        self.assertNotIn("todo_update", self.rt._business_tools(run))
        file = self.folder/"chart.txt"
        file.write_text("new")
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
        (self.folder/"vase.txt").write_text("lines")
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
