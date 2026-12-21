"""Explicit switch and stale-tab barriers with a real registry and session."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
import httpx
from src.api import memory, trial
from src.config.app_config import AppConfig
from src.core.session import Session
from src.memory.engine import EngineRegistry


class Trial(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home=Path(self.enterContext(TemporaryDirectory()))
        root=self.home/'profiles'/'demo'
        self.s=Session('demo','demo','Demo',str(root))
        self.addCleanup(self.s.shutdown)
        self.s.conversation_store.append("user","An earlier message.")
        self.reg=EngineRegistry(root,"demo")
        self.app=app=FastAPI()
        app.include_router(memory.router)
        app.include_router(trial.router)
        app.state.config=AppConfig(memory={"enabled":True,"vector_enabled":False})
        app.state.session_manager=NS(get_by_id=lambda pid:self.s if pid=='demo' else None)
        app.state.memory_managers={}
        app.state.memory_snapshot_root=self.home/'points'
        app.state.memory_snapshot_key=b'X'*32
        self.enterContext(patch("src.config.profile_loader.ProfileLoader.load",
                          return_value={"profile_id":"demo","display_name":"Fixture"}))
        self.http=await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),base_url="http://test"))
        self.base="/memory/demo/v3/"
        self.token=(await self.http.get("/memory/demo/version")).headers["X-Memory-Version"]
        self.point=None
        self.revision='source-1'
        def create(*args):
            self.point=dict(point_id='point',signature='signed',verified=False)
            return self.point
        def verify(*args):
            self.point.update(verified=True,verified_at=1)
            return self.point
        from contextlib import nullcontext
        self.snapshot=NS(create=create,rehearse=verify,latest=lambda *a:self.point,
                         guard=lambda *a:nullcontext())
        self.importer=NS(preview=lambda *a:dict(digest=self.revision,counts={},blockers=[],ready=True),
                         stage=lambda *a:dict(digest=self.revision,ready=True,blockers=[]))
        if not getattr(self, "real", False):
            self.enterContext(patch.object(trial,"modules",return_value=(self.snapshot,self.importer,NS(capture=lambda *a:{}))))

    async def op(self,path,code=200,**body):
        if path!='migration/preview':
            body.setdefault("request_id",uuid4().hex)
        r=await self.http.post(self.base+path,json=body,headers={"X-Memory-Version":self.token})
        self.assertEqual(r.status_code,code,r.text)
        return r.json()

    async def test_preview_never_enrolls_and_signature_binds_source(self):
        info=await self.op("migration/preview",mode="migrate")
        self.assertFalse(info["can_apply"])
        self.assertFalse(self.reg.path.exists())
        original=self.token
        create=await self.op("recovery-points/create")
        self.assertTrue(create["switched"])
        await self.op("migration/preview",409,mode="migrate")
        self.token=create["version_key"]
        self.assertFalse((await self.op("migration/preview",mode="migrate"))["can_apply"])
        await self.op("recovery-points/verify",point_id="point")
        info=await self.op("migration/preview",mode="migrate")
        self.assertTrue(info["can_apply"])
        await self.op("migration/apply",409,signature=info["signature"],confirm=True,
                      legacy_vector_authoritative=True)
        self.assertNotEqual(self.reg.inspect().engine,"v3")
        self.revision='source-2'
        await self.op("migration/apply",409,signature=info["signature"],confirm=True)
        self.assertNotEqual(self.reg.inspect().engine,"v3")
        info=await self.op("migration/preview",mode="migrate")
        result=await self.op("migration/apply",signature=info["signature"],confirm=True)
        self.assertTrue(result["switched"])
        self.assertEqual(self.reg.inspect().engine,"v3")
        self.assertEqual(self.s.conversation_store.count_all(),1)
        await self.op("migration/apply",409,signature=info["signature"],confirm=True)
        self.token=original
        await self.op("migration/preview",409,mode="migrate")

    async def test_active_job_refuses_switch_before_binding(self):
        self.app.state.memory_api_active={"demo":1}
        await self.op("recovery-points/create",409)
        self.assertFalse(self.reg.path.exists())

    async def test_other_persona_queue_does_not_block_preview(self):
        import asyncio
        async def auto_extract(self, started, done):
            started.set()
            await done.wait()
        for pid,code in (("another",200),("demo",409)):
            started,done=asyncio.Event(),asyncio.Event()
            task=asyncio.create_task(auto_extract(NS(_profile_id=pid),started,done))
            self.app.state.memory_v3_tasks={("another",1,"daily"):task}
            await started.wait()
            try:
                await self.op("migration/preview",code,mode="migrate")
            finally:
                done.set()
                await task


class RoundTrip(IsolatedAsyncioTestCase):
    real=True
    op=Trial.op

    async def asyncSetUp(self):
        from src.agent.runtime import AgentRuntime
        from src.memory.v3.commitments import Commitments
        from src.memory.long_term_store import LongTermFact
        await Trial.asyncSetUp(self)
        self.enterContext(patch("src.utils.paths.get_project_root",return_value=str(self.home)))
        (self.home/"config").mkdir()
        (self.home/"config"/"app.yaml").write_text("memory: {enabled: true, vector_enabled: false}")
        self.card=self.home/"profiles/demo.json"
        self.card.write_text(json.dumps(dict(profile_id="demo",base_prompt="A visitor.")))
        state=self.app.state
        rt=state.agent_runtime=AgentRuntime(self.app,root=self.home,profile_loader=lambda _: {})
        self.addAsyncCleanup(rt.close)
        self.addCleanup(lambda: [m.shutdown() for m in state.memory_managers.values()])
        state.memory_commitments=Commitments(rt.data_root,rt.workspaces)
        self.facts=Path(self.s.storage_root)/"long_term_facts.json"
        self.facts.write_text(json.dumps(dict(facts=[LongTermFact("Copper ink",id="ink").to_dict()],
                                            source_cursors={"single":1})))
        self.initial=self.facts.read_bytes()

    async def flip(self,mode):
        preview=await self.op("migration/preview",mode=mode)
        result=await self.op("recovery-points/create")
        if result.get("switched"):
            self.token=result["version_key"]
        point=result["restore_point"]["id"]
        checked=await self.op("recovery-points/verify",point_id=point)
        self.assertTrue(checked["restore_point"]["verified"])
        preview=await self.op("migration/preview",mode=mode)
        self.assertTrue(preview["can_apply"],preview)
        switched=await self.op("migration/"+("apply" if mode=="migrate" else "rollback"),
                               signature=preview["signature"],confirm=True)
        self.assertTrue(switched["switched"])
        self.token=switched["version_key"]
        self.assertEqual(self.facts.read_bytes(),self.initial)
        return self.app.state.memory_managers["demo"]

    async def test_failed_return_can_be_retried_with_a_new_epoch(self):
        m=await self.flip("migrate")
        original=m.engine_version
        real=trial.get_or_create_manager_for_session
        def start(app, session):
            if self.reg.inspect().engine=="classic":
                raise ValueError("injected startup failure")
            return real(app,session)
        with patch.object(trial,"get_or_create_manager_for_session",start):
            with self.assertRaisesRegex(AssertionError,"409"):
                await self.flip("rollback")
        self.assertGreater(self.reg.inspect().epoch,original.epoch)
        self.token=(await self.http.get("/memory/demo/version")).headers["X-Memory-Version"]
        self.assertEqual(self.reg.generation_epoch(self.reg.inspect()),original.epoch)
        again=await self.flip("rollback")
        self.assertEqual(again.engine_version.engine,"classic")

    async def test_trial_commitments_pause_on_return(self):
        m=await self.flip("migrate")
        service=self.app.state.memory_commitments
        owner=("demo",m.engine_version.profile_instance)
        service.create(*owner,dict(title="Sample",topic="Color",instruction="Record colors",fields=["name"]))
        self.assertEqual(len(service.active(*owner)),1)
        await self.flip("rollback")
        self.assertFalse(service.active(*owner))
        self.assertEqual(service.list_tasks(*owner)[0]["status"],"paused")

    async def test_legacy_to_trial_and_back_preserves_new_speech_and_original(self):
        m=await self.flip("migrate")
        self.assertEqual(self.reg.inspect().engine,"v3")
        self.assertIn("ink",[f.id for f in m.facts.get_all()])
        self.s.conversation_store.append("user","Second visit.")
        trial._reset(self.app,self.s)
        current=memory.get_or_create_manager_for_session(self.app,self.s)
        self.assertEqual(current.engine_version,self.reg.inspect())
        original=await self.flip("rollback")
        self.assertEqual(original.engine_version.engine,"classic")
        self.assertEqual(self.s.conversation_store.count_all(),2)
        self.assertIn("ink",[f.id for f in original.facts.get_all()])
