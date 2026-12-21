"""Production organization, topic summaries and remote recall wiring."""
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace as NS
from test_v3_api import CenterTests as _Owner
from unittest import IsolatedAsyncioTestCase
from src.memory.v3 import topics, visibility, vectors, recall
from src.memory.v3.store import load_facts, save_facts
from src.memory.recall_service import fact_context
from src.memory.v3.read_guard import ReadGuard


class Integration(IsolatedAsyncioTestCase):
    asyncSetUp = _Owner.asyncSetUp
    seed = _Owner.seed
    call = _Owner.call
    write = _Owner.write

    async def test_remote_repair_cannot_reuse_a_confirmation_after_endpoint_change(self):
        from src.memory import embedding
        from src.memory.v3 import remote_vectors
        self.seed("Kiln","Dark glaze")
        self.m._cfg.update(vector_enabled=True,embedding=dict(
            provider="openai_compat",model="test",base_url="https://first.invalid/v1",api_key="one"))
        cfg=self.m._cfg["embedding"]
        embedding.bind_legacy_embedding_config(cfg)
        remote_vectors.bind(self.m)
        before=await self.call("advanced")
        self.assertTrue(before["can_repair"])
        with patch.object(self.m,"repair_v3_index",AsyncMock(return_value=dict(status="ready"))) as repair:
            for key,change in (("base_url","https://next.invalid/v1"),("model","test2"),("api_key","two")):
                cfg[key]=change
                embedding.bind_legacy_embedding_config(cfg)
                remote_vectors.bind(self.m)
                await self.call("advanced/repair",self.write(before),409)
                repair.assert_not_awaited()
                before=await self.call("advanced")

    async def test_background_sync_is_scoped_to_this_page(self):
        from src.memory.v3 import host
        from src.memory.v3.turns import TurnLedger
        old=self.seed("Tools","An old file.")
        chat=self.session.conversation_store
        turns=TurnLedger(chat)
        attempt=turns.accept("single",[turns.instance],None,{"message":"I collect stamps."})
        chat.append("user","I collect stamps.",turn=attempt)
        chat.append("assistant","Okay",turn=attempt,speaker="fixture",final_status="completed")
        self.m._cfg.update(vector_enabled=True,v3_max_requests=2)
        async def decide(page, ctx):
            ref=next(k for k,r in page["rows"].items() if r["content"]=="I collect stamps.")
            return {"operations":[dict(op="add",content="Collects stamps",evidence=[ref],
                                      quote="I collect stamps.",topic="Hobbies")]}
        with patch.object(host,"_profile",return_value=dict(profile_id="fixture")),patch.object(
                vectors,"sync",return_value=dict(status="pending",requests=1,facts_indexed=1)) as sync:
            result=await host.process(self.app,self.session,reason="manual",decide=decide)
        self.assertEqual(result["requests"],2,result)
        self.assertTrue(sync.call_args.kwargs["allow_remote"])
        self.assertEqual(sync.call_args.kwargs["max_requests"],1)
        self.assertEqual(set(sync.call_args.kwargs["changed_ids"]),{f.id for f in self.m.facts.get_all()}-{old.id})

    async def test_changing_model_after_confirmation_rejects_organization(self):
        from src.config.app_config import AppConfig
        from src.memory.v3 import host
        self.app.state.config=AppConfig(default_llm="sample",llm_presets={
            "sample":dict(model="fixture",base_url="https://fixture.invalid/v1",api_key="test")})
        f=self.seed("Kiln","Dark glaze")
        with self.m.facts.transaction() as db:
            db.execute("CREATE TABLE v3_legacy_ids(fact_id TEXT PRIMARY KEY)")
            db.execute("INSERT INTO v3_legacy_ids VALUES(?)",(f.id,))
        with patch.object(host,"_profile",return_value=dict(profile_id="fixture",base_prompt="Potter")):
            info=await self.call("overview")
            self.app.state.config.llm_presets["sample"]["model"]="alternate"
            with patch("src.memory.v3.organize.process", AsyncMock(return_value=dict(
                    total=1,covered=1,pending=0,topics=1,status="completed",requests=1))) as dispatch:
                await self.call("organize",self.write(info),409)
                dispatch.assert_not_awaited()

    def test_gemini_omitted_zero_only(self):
        from src.memory.v3.transport import _output
        sample=[dict(embedding=[0.5]),dict(index=1,embedding=[0.1]),dict(index=2,embedding=[0.2])]
        self.assertEqual(_output(dict(data=sample),False,3)[1],[[0.5],[0.1],[0.2]])
        for index in (None,0,2,4,True):
            invalid=[sample[0],dict(sample[1],index=index),sample[2]]
            with self.assertRaises((KeyError,ValueError,TypeError)):
                _output(dict(data=invalid),False,3)
        with self.assertRaises((ValueError,KeyError)):
            _output(dict(data=[sample[0],sample[0]]),False,2)

    def test_directory_leaves_space_for_facts(self):
        from src.memory.recall_service import _names
        entries=[(str(i),f'Unrelated headings {i}') for i in range(45)]
        trace=dict(budget=384,estimated_tokens=0)
        _names(entries,trace,"en",None,self.session)
        self.assertGreater(trace['directory']['shown'],0)
        self.assertLessEqual(trace['estimated_tokens'],128)

    def test_non_destructive_summary(self):
        f=self.seed("Kiln","Blue glaze")
        before=visibility.revision(f)
        allowed=visibility.authorized(self.m,active=True)
        with self.m.facts.transaction() as db:
            key=db.execute("SELECT topic_id FROM topic_member WHERE fact_id=?", (f.id,)).fetchone()[0]
            result=topics.summarize(db,allowed,key,[f.id],"Blue finish")
            self.assertEqual(result,topics.summarize(db,allowed,key,[f.id],"Blue finish"))
            self.assertEqual(topics.directory(db,facts=allowed)[0]["summary"],"Blue finish")
            self.assertEqual(visibility.revision(load_facts(db)[0]),before)
            self.assertEqual(topics.directory(db,facts=[]),[])
            with self.assertRaises(ValueError):
                topics.summarize(db,allowed,key,["unknown"],"Not a member")
            changed=load_facts(db)
            changed[0].content="New color"
            self.assertEqual(topics.directory(db,facts=changed)[0]["summary"],"")

    async def test_backfill_after_restart_opens_existing_vault_read_only(self):
        from pathlib import Path
        from src.memory.v3 import legacy_topics
        base=Path(self.session.storage_root).parent.parent
        vault=base/"data"/"memory-recovery"
        vault.mkdir(parents=True)
        (vault/"recovery.key").write_bytes(b"x"*32)
        with patch("src.api.trial.get_project_root",return_value=str(base)), patch.object(
                legacy_topics,"can_backfill",side_effect=lambda app,*a: hasattr(app.state,"memory_snapshot_key")):
            data=await self.call("overview")
        self.assertTrue(data["organization"]["can_backfill"])

    async def test_organize_receipt_and_replay(self):
        self.seed("Kiln","Blue finish")
        info=await self.call("overview")
        self.assertIn("organization",info)
        body=self.write(info)
        result=dict(status='completed',total=1,covered=1,pending=0,topics=1,requests=1)
        with patch("src.memory.v3.organize.process",AsyncMock(return_value=result)) as process:
            receipt=await self.call("organize",body)
            self.assertEqual(receipt["requests"],1)
            self.assertEqual(receipt["organization"]["pending"],0)
            self.assertEqual(receipt,await self.call("organize",body))
            process.assert_awaited_once()

    async def test_preview_never_uses_remote_and_chat_uses_it(self):
        f=self.seed("Kiln","Blue finish")
        self.m._cfg["vector_enabled"]=True
        self.m.v3_vector_policy=lambda **kw:None
        extras=dict(app=self.app,read_guard=ReadGuard(self.app,self.session,self.m))
        def run(**kw):
            ctx=NS(session=self.session,extras=dict(extras,**kw),user_msg="pigment")
            return fact_context(ctx,self.m,10)
        with patch.object(vectors,"recall_hits",return_value=([f.id],[])) as query:
            run(local_preview=True)
            query.assert_not_called()
            self.assertIn("Blue finish",run(agent_origin="user",allow_remote_memory=True))
            self.assertTrue(query.call_args.kwargs.get("allow_remote"))
            run()
            self.assertFalse(query.call_args.kwargs.get("allow_remote"))
        with patch.object(vectors,"status",return_value=dict(vector_provider="gemini",vector_pending=2,vector_status="pending")), patch.object(vectors,"sync",return_value=dict(status="ready",facts_indexed=1)) as sync:
            await self.m.repair_v3_index()
            sync.assert_not_called()
            await self.m.repair_v3_index(allow_remote=True)
            self.assertTrue(sync.call_args.kwargs["allow_remote"])

del _Owner
