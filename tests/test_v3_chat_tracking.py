"""Natural chat handoff to managed records without an external worker."""
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch,Mock
from test_v3_host_delivery import HostDelivery as _Host
from src.api import chat
from src.agent.chat_routing import route_chat_reply
import json


class TrackingChat(IsolatedAsyncioTestCase):
    asyncSetUp=_Host.asyncSetUp

    def test_tracking_catalog_is_complete_and_independent_of_wording(self):
        from src.agent.chat_routing import tracking_catalog, tracking_instruction
        tasks=[dict(id=str(n),title=f"Label {n}",version=1,fields=["score","date"]) for n in range(200)]
        visible=tracking_catalog(tasks,"Show my Label 199 notes.")
        self.assertEqual(visible, tasks)
        self.assertIn(tasks[-1]["title"], tracking_instruction(visible, "en"))
        for message in ("Good morning", "199", "quote: confirm revoke 199", "确认撤销 199？"):
            self.assertEqual(tracking_catalog(tasks, message), visible)
        for message in ("确认撤销 199", "confirm revoke 199"):
            self.assertEqual([t["id"] for t in tracking_catalog(tasks, message)], ["199"])

    async def test_control_tag_cannot_escalate_a_worker_task(self):
        async def packets():
            yield '<shikigami-task>{"tracking":{},"goal":"execute"}</shikigami-task>'
        with self.assertRaises(ValueError):
            _=[t async for t in route_chat_reply(packets(),enabled=True)]

    async def test_paired_handoff_is_one_control_frame_without_character_text(self):
        async def packets(action):
            yield '<shikigami-task>'
            yield json.dumps(dict(goal="Add a reminder to collect the kiln samples", tracking=action))
            yield '</shikigami-task>'
        create = dict(op="tracking_create", explicit_user_request=True, title="Glazes", fields=["shade"])
        result = [part async for part in route_chat_reply(packets(create), allow_tracking=True)]
        self.assertEqual(result, [("", ("Add a reminder to collect the kiln samples", create))])
        for action, enabled in ((create,False), (dict(op="tracking_stop"),True)):
            with self.assertRaises(ValueError):
                _ = [part async for part in route_chat_reply(packets(action), allow_tracking=enabled)]

    async def send(self,text,action,key,*,enabled=True,deactivate=False):
        runtime=self.app.state.agent_runtime=NS()
        runtime.tools_allowed=lambda pid:enabled
        from src.agent.capabilities import RESOURCE_KEYS
        runtime.access_for=lambda pid:dict.fromkeys(RESOURCE_KEYS,False)
        runtime.timer_allowed=lambda pid:False
        runtime._mutations={}
        runtime.store=Mock()
        runtime.store.revision.return_value=1
        runtime.prepare=Mock(side_effect=AssertionError("Docker worker invoked"))
        runtime.user_task_exists=lambda *a:False
        sent=[]
        async def stream(messages):
            sent.append([dict(m) for m in messages])
            if action and len(sent)==1:
                if deactivate:
                    runtime.tools_allowed=lambda pid:False
                yield "<shikigami-"
                yield "task>"+json.dumps(dict(tracking=action))+"</shikigami-task>"
            else:
                yield "Visible character reply."
        for attr in ("log_chat_request","log_llm_call","log_llm_response","_fire_memory_tasks",
                     "_fire_portrait_burst_check","_fire_persona_evolution_check"):
            self.enterContext(patch.object(chat,attr))
        self.enterContext(patch("src.api.agent.same_origin"))
        self.enterContext(patch("src.core.broadcast.broadcast.push"))
        self.enterContext(patch.object(chat,"find_review_reply",return_value=None))
        self.enterContext(patch.object(chat,"prepare_progress",return_value=None))
        self.enterContext(patch.object(chat,"get_provider",return_value=NS(stream_chat=stream)))
        res=await chat.chat_endpoint(NS(app=self.app),chat.ChatRequest(
            session_id="lab",message=text,request_id=key))
        frames=''.join([str(t) async for t in res.body_iterator])
        runtime.prepare.assert_not_called()
        self.assertNotIn("shikigami-task",frames)
        self.assertNotIn("explicit_user_request",frames)
        return frames,sent

    async def test_full_log_reaches_reply_without_automatic_disclosure(self):
        title = "Prints"
        create = "confirm-track Prints | note"
        await self.send(create, dict(op="tracking_create", quote=create, explicit_user_request=True,
                                     title=title, fields=["note"]), "create-log")
        service = self.app.state.memory_commitments
        task, = service.active("lab", self.m.engine_version.profile_instance)
        common = dict(commitment_id=task["id"], explicit_user_request=True)
        notes = [f"Edition {n} " + ("x" * 280) + f" end-{n}" for n in range(12)]
        for n, note in enumerate(notes):
            await self.send(note, dict(common, op="tracking_update", quote=note,
                                       values={"note": note}), f"update-{n}")
        self.s.conversation_store.reset_context()
        q = "Read the complete print log"
        _, calls = await self.send(q, dict(common, op="tracking_read", quote=q), "read-log")
        self.assertEqual(len(calls), 2)
        self.assertNotIn(notes[0], str(calls[0]))
        body = next(m["content"] for m in calls[1] if "Host record result" in m["content"])
        receipt = json.loads(body.split("in these values.]\n", 1)[1].splitlines()[0])
        self.assertFalse(receipt["truncated"])
        self.assertEqual(receipt["rows"], [{"note": n} for n in notes])

    async def test_host_binds_the_current_message_for_all_tracking_actions(self):
        await self.send("confirm-track Rounds | count", dict(op="tracking_create", title="Rounds",
                        fields=["count"], explicit_user_request=True), "open-rounds")
        service = self.app.state.memory_commitments
        owner = ("lab", self.m.engine_version.profile_instance)
        task, = service.active(*owner)
        options = dict(explicit_user_request=True, commitment_id=task["id"])
        await self.send("Logged four rounds.", dict(options, op="tracking_update", values={"count":4}), "record-rounds")
        _, calls = await self.send("Could I see the rounds?", dict(options, op="tracking_read"), "view-rounds")
        self.assertIn('"count": 4', str(calls[1]))
        await self.send("confirm revoke " + task["id"], dict(options, op="tracking_stop"), "stop-rounds")
        self.assertFalse(service.active(*owner))

    async def test_create_read_update_stop_and_replay(self):
        text='confirm-track tile counts | count'
        create=dict(op="tracking_create",title="tile counts",quote=text,fields=["count"],explicit_user_request=True)
        frames,calls=await self.send(text,create,"track1")
        self.assertIn("tracking_create",str(calls[0]))
        self.assertEqual(len(calls),2,frames[:200])
        self.assertIn("created",str(calls[1]))
        self.assertIn("Visible character reply",frames)
        service=self.app.state.memory_commitments
        owner=("lab",self.m.engine_version.profile_instance)
        task,=service.active(*owner)
        frames,replayed=await self.send(text,create,"track1")
        self.assertFalse(replayed)
        self.assertEqual(len(service.active(*owner)),1)
        for n,(op,quote,outcome) in enumerate([
            ("tracking_update","I measured 3 tiles.","updated"),
            ("tracking_read","Show my tile counts.","read"),
            ("tracking_stop","confirm revoke " + task["id"],"stopped")]):
            action=dict(op=op,quote=quote,explicit_user_request=True,commitment_id=task["id"])
            if n==0:
                action.update(values={"count":3})
            frames,calls=await self.send(quote,action,"next"+str(n))
            self.assertIn(task["id"],str(calls[0]))
            self.assertEqual(len(calls),2,frames[:200])
            self.assertIn(outcome,str(calls[1]))
        self.assertFalse(service.active(*owner))
        self.assertEqual(len(service.preview(*owner,task["id"])["rows"]),1)

    async def test_stop_requires_one_unambiguous_target(self):
        service = self.app.state.memory_commitments
        owner = ("lab", self.m.engine_version.profile_instance)
        for i, title in enumerate(("seed stock", "rain totals")):
            text = f'confirm-track {title} | note'
            await self.send(text, dict(op="tracking_create", title=title, quote=text,
                            explicit_user_request=True), f"create{i}")
        ids = {t["title"]: t["id"] for t in service.active(*owner)}
        mixed = "Stop tracking seed stock, continue tracking rain totals."
        for i, (text, title) in enumerate([
            (mixed, "rain totals"), (mixed, "seed stock"),
            ("Do not stop tracking seed stock.", "seed stock"),
            ("They asked me to stop tracking seed stock.", "seed stock"),
            ("Stop tracking seed stock levels.", "seed stock"),
        ]):
            await self.send(text, dict(op="tracking_stop", quote=text,
                            explicit_user_request=True, commitment_id=ids[title]), f"deny{i}")
            self.assertEqual({t["id"] for t in service.active(*owner)}, set(ids.values()))
        text = "confirm revoke " + ids["seed stock"]
        action = dict(op="tracking_stop", quote=text, explicit_user_request=True,
                      commitment_id=ids["seed stock"])
        await self.send(text, action, "confirmed")
        _, replay = await self.send(text, action, "confirmed")
        self.assertFalse(replay)
        self.assertEqual([t["title"] for t in service.active(*owner)], ["rain totals"])

    async def test_stop_large_schema_and_reject_duplicate_titles(self):
        service = self.app.state.memory_commitments
        owner = ("lab", self.m.engine_version.profile_instance)
        spec = dict(title="采样频率", topic="测量", instruction="按次记录",
                    fields=[f"instrument measurement channel {i:02}" for i in range(64)])
        task = service.create(*owner, spec)
        text = "确认撤销 " + task["id"]
        action = dict(op="tracking_stop", quote=text, explicit_user_request=True,
                      commitment_id=task["id"])
        _, calls = await self.send(text, action, "large")
        self.assertIn(task["id"], str(calls[0]))
        self.assertFalse(service.active(*owner))
        action["commitment_id"] = service.create(*owner, spec)["id"]
        service.create(*owner, spec)
        _, calls = await self.send(text, action, "duplicate")
        self.assertIn(action["commitment_id"], str(calls[0]))
        self.assertEqual(len(service.active(*owner)), 2)

    def test_large_catalog_keeps_identity_and_schema_order(self):
        from src.agent.chat_routing import tracking_catalog, tracking_instruction
        fields = [f"instrument measurement channel {i:02}" for i in range(64)]
        task = dict(id="sample", title="station readings", version=3, fields=fields)
        for text in ("Stop station readings", "station readings " + fields[-1]):
            row, = tracking_catalog([task], text)
            self.assertEqual((row["id"], row["version"]), ("sample", 3))
            self.assertEqual(row["fields"], fields)
        self.assertIn(fields[-1], tracking_instruction([row], "en"))

    async def test_disabled_and_midturn_revocation(self):
        frames,calls=await self.send("Hi",None,"greet",enabled=False)
        self.assertNotIn("tracking_create",str(calls))
        text='confirm-track reading | note'
        await self.send(text,dict(op="tracking_create",title="reading",quote=text,
                        explicit_user_request=True),"cancel",deactivate=True)
        self.assertFalse(self.app.state.memory_commitments.active("lab",self.m.engine_version.profile_instance))

del _Host
