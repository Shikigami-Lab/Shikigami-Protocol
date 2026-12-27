from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from types import SimpleNamespace as NS
from pathlib import Path
import tempfile
from fastapi import FastAPI, APIRouter, Depends
import httpx

from src.api import cognition, memory
from src.core.session import Session
from src.memory.engine import EngineRegistry
from src.memory.memory_manager import MemoryManager


class Editor(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = home / "demo"
        self.session = Session("demo","demo","Demo",str(root))
        self.addCleanup(self.session.shutdown)
        reg = EngineRegistry(root,"demo")
        reg.activate(reg.ensure(),"v3","d"*32)
        m = MemoryManager("demo",str(root),{"enabled":True})
        self.addCleanup(m.shutdown)
        self.m = m
        app = FastAPI()
        app.include_router(memory.router)
        app.include_router(cognition.router)
        old = APIRouter()
        old.post("/profiles/{profile_id}/user_portrait/edit")(lambda profile_id: {"status":"unexpected"})
        from src.api.settings_ext import delete_user_portrait_address_form
        old.post("/profiles/{profile_id}/user_portrait/address_forms/delete")(delete_user_portrait_address_form)
        app.include_router(old, dependencies=[Depends(cognition.legacy_access)])
        app.state.session_manager = NS(get_by_id=lambda pid:self.session,get_current=lambda:self.session)
        app.state.memory_managers = {"demo":m}
        self.card = dict(profile_id="demo", base_prompt="Guest")
        self.enterContext(patch("src.memory.v3.host._profile", return_value=self.card))
        self.http = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test"))
        version = await self.http.get("/memory/demo/version")
        self.token = version.headers["X-Memory-Version"]

    async def test_directional_stop_requires_bound_revision_and_cannot_cross_engines(self):
        path = "/memory/demo/v3/cognition/portrait"
        legacy = "/profiles/demo/user_portrait/address_forms/delete"
        self.card["user_portrait"] = {"content": "Keeps a kite.", "address_forms": {"forms": [
            {"form": "Fin"}, {"form": "Fin", "direction": "character_to_user", "context": "racing"}]}}
        item = {"form": "Fin", "direction": "character_to_user"}
        self.assertEqual((await self.http.post(legacy, json=item)).status_code, 409)
        self.http.headers["X-Memory-Version"] = self.token
        self.assertEqual((await self.http.post(legacy, json=item)).status_code, 409)
        before = (await self.http.get(path)).json()
        request = dict(expected_revision=before["revision"], changes={"remove_address": item})
        for bad in ({"form": "Fin"}, dict(item, direction="both"), dict(item, extra=True)):
            result = await self.http.post(path, json=dict(request, changes={"remove_address": bad}))
            self.assertEqual(result.status_code, 422)
        self.card["user_portrait_config"] = {"address_forms_enabled": False}
        self.assertIn("address_forms", (await self.http.get(path)).json()["current"])
        self.assertEqual((await self.http.post(path, json=request)).status_code, 200)
        self.assertEqual((await self.http.post(path, json=request)).status_code, 409)
        after = (await self.http.get(path)).json()
        self.assertEqual(after["current"]["address_forms"]["forms"], [{"form": "Fin"}])
        self.assertEqual(after["current"]["content"], "Keeps a kite.")
        self.assertEqual(len(self.card["user_portrait"]["address_forms"]["forms"]), 2)
        undo = dict(expected_revision=after["revision"], version=after["entries"][0]["version"])
        self.assertEqual((await self.http.post(path, json=undo)).status_code, 200)
        self.assertEqual((await self.http.get(path)).json()["current"]["address_forms"], after["current"]["address_forms"])

    async def test_editor_can_open_and_save_without_loading_historical_text(self):
        self.http.headers["X-Memory-Version"] = self.token
        self.m._cfg["v3_self_evolution_enabled"] = True
        for kind, key in (("portrait", "content"), ("evolution/self", "self")):
            path = "/memory/demo/v3/cognition/" + kind
            revision = (await self.http.get(path)).json()["revision"]
            for text in ("Earlier text", "Current text"):
                changes = {key:text}
                if key == "self":
                    changes["anchor"] = "Use plain language."
                result = (await self.http.post(path, json={"expected_revision":revision, "changes":changes})).json()
                revision = result["revision"]
            view = (await self.http.get(path + "?current_only=true")).json()
            self.assertEqual(view["revision"], revision)
            self.assertEqual(view["current"][key], "Current text")
            self.assertNotIn("Earlier text", str(view))
            self.assertEqual(view["latest"], result["latest"])
            self.assertEqual(view["latest"]["version"], 2)
            history = (await self.http.get(path)).json()
            self.assertEqual(history["revision"], revision)
            self.assertEqual(len(history["entries"]), 2)
            self.assertIn("Earlier text", str(history))

    async def test_intro_and_rollback_do_not_replace_the_latest_address_list(self):
        self.card["user_portrait"] = dict(content="Original", refresh_count=3,
            recent_context={"content":"Unused"}, contextual_details=[{"summary":"Unused"}],
            address_forms={"forms":[dict(form="Amber")]})
        path = "/memory/demo/v3/cognition/portrait"
        self.http.headers["X-Memory-Version"] = self.token
        async def write(**values):
            state = (await self.http.get(path)).json()
            r = await self.http.post(path, json=dict(expected_revision=state["revision"], **values))
            self.assertEqual(r.status_code, 200)
            return (await self.http.get(path)).json()
        first = await write(changes={"content":"New"})
        self.card["user_persona"] = {"introduction":"Changed."}
        self.assertEqual((await self.http.get(path)).json()["current"]["content"], "New")
        await write(changes={"remove_address":{"direction":"user_to_character","form":"Amber"}})
        restored = await write(version=first["entries"][0]["version"])
        self.assertEqual(restored["current"]["content"], "Original")
        self.assertEqual(restored["current"]["address_forms"]["forms"], [])
        cleared = await write(changes={"content":""})
        self.assertEqual(cleared["current"]["refresh_count"], 3)
        self.assertEqual(cleared["entries"][0]["triggered_by"], "clear")
        self.assertFalse({"recent_context","contextual_details"} & cleared["current"].keys())

    async def test_preview_matches_both_prompt_segments_and_contains_fixed_rules_once(self):
        from src.memory.v3 import cognition as state
        from src.prompt.base import BuildContext, ReflectionBuildContext
        from src.prompt.segments.persona import PersonaSegment
        from src.prompt.segments.reflection.persona import ReflectionPersonaSegment
        self.m._cfg["v3_self_evolution_enabled"] = True
        self.http.headers["X-Memory-Version"] = self.token
        path = "/memory/demo/v3/cognition/evolution"
        current = (await self.http.get(path + "/self")).json()
        anchor, body = "Use the visitor's language.", "Guide the visitor around the mill."
        response = await self.http.post(path + "/self", json={
            "expected_revision": current["revision"], "changes": {"anchor":anchor, "self":body}})
        self.assertEqual(response.status_code, 200, response.text)
        info = (await self.http.get(path + "?preview=true")).json()
        self.assertTrue(info["self_active"])
        self.assertNotIn("entries", info)
        active = state.effective(self.m, self.card)
        self.assertEqual(active["persona_self"]["self"], body)
        chat = BuildContext(self.session, active, self.session.conversation_store, "", extras={})
        reflection = ReflectionBuildContext("demo", active, [], None, None, None, "Demo",
                                            "", None, None, [], None, None, memory_manager=self.m,
                                            store=self.session.conversation_store)
        for segment, context in [(PersonaSegment(), chat), (ReflectionPersonaSegment(), reflection)]:
            system = segment.build(context).messages[0]["content"]
            self.assertIn(info["prompt"], system)
            self.assertEqual(system.count(anchor), 1)
            self.assertLess(info["prompt"].index(anchor), info["prompt"].index(body))

    async def test_persona_preview_resolves_names_and_keeps_the_authored_template(self):
        self.http.headers["X-Memory-Version"] = self.token
        self.card.update(base_prompt="{{char}} helps {{user}}.", user_persona={"name": "River"})
        path = "/memory/demo/v3/cognition/evolution"
        shown = (await self.http.get(path + "?preview=true")).json()
        self.assertEqual(shown["prompt"], "Demo helps River.")
        self.assertEqual((await self.http.get(path)).json()["original"], "{{char}} helps {{user}}.")

    async def test_memory_off_preserves_existing_draft(self):
        path = "/memory/demo/v3/cognition/portrait"
        self.http.headers["X-Memory-Version"]=self.token
        self.m._cfg['enabled']=False
        info = (await self.http.get(path)).json()
        self.assertFalse(info["editable"])
        result = await self.http.post(path,json=dict(expected_revision=info["revision"],changes={"content":"Changed"}))
        self.assertEqual(result.status_code,409)

    async def test_stale_forms_and_legacy_edits_cannot_overwrite_current(self):
        path = "/memory/demo/v3/cognition/portrait"
        self.assertEqual((await self.http.get(path)).status_code,409)
        self.http.headers["X-Memory-Version"]=self.token
        info = (await self.http.get(path)).json()
        edit = dict(expected_revision=info["revision"],changes={"content":"Likes ink."})
        result = await self.http.post(path,json=edit)
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual((await self.http.post(path,json=edit)).status_code,409)
        self.assertEqual((await self.http.post("/profiles/demo/user_portrait/edit",json={})).status_code,409)
        data = (await self.http.get(path)).json()
        self.assertEqual(data["current"]["content"],"Likes ink.")
        self.assertEqual(len(data["entries"]),1)
        restore = dict(expected_revision=data["revision"],version=data["entries"][0]["version"])
        self.assertEqual((await self.http.post(path,json=restore)).status_code,200)
        self.assertFalse((await self.http.get(path)).json()["current"].get("content"))

    async def test_self_directed_texts_need_the_seen_revision(self):
        path = "/memory/demo/v3/cognition/evolution/self"
        self.http.headers["X-Memory-Version"] = self.token
        info = (await self.http.get(path)).json()
        self.assertFalse(info["enabled"] or info["active"])
        edit = dict(expected_revision=info["revision"], changes={"anchor": "Guest", "self": "I visit."})
        self.assertEqual((await self.http.post(path, json=edit)).status_code, 409)
        self.m._cfg["v3_self_evolution_enabled"] = True
        self.assertEqual((await self.http.post(path, json=edit)).status_code, 200)
        self.assertEqual((await self.http.post(path, json=edit)).status_code, 409)
        info = (await self.http.get(path)).json()
        self.assertTrue(info["active"])
        self.assertEqual(info["current"]["self"], "I visit.")
        for body in ({"changes": {"mood": "x"}}, {"changes": {"anchor": ""}}, {"reset": False}, {}):
            result = await self.http.post(path, json=dict(body, expected_revision=info["revision"]))
            self.assertEqual(result.status_code, 422, body)
        self.assertEqual((await self.http.post(path, json=dict(expected_revision=info["revision"], reset=True))).status_code, 200)
        self.assertFalse((await self.http.get(path)).json()["active"])
        self.assertEqual((await self.http.post(path + "/split", json={})).status_code, 404)

    async def test_memory_center_loads_a_character_that_has_not_spoken_yet(self):
        from src.api import memory_v3
        app = self.http._transport.app
        app.include_router(memory_v3.router)
        self.http.headers["X-Memory-Version"] = self.token
        app.state.memory_managers.clear()
        app.state.config = NS(get_memory_config=lambda: {"enabled": True}, get_llm_preset=lambda name: {},
                              get_active_llm_preset=lambda: {})
        with patch("src.api.memory._profile_memory_config", return_value={}):
            result = await self.http.get("/memory/demo/v3/overview")
        self.assertEqual(result.status_code, 200, result.text)
        self.addCleanup(app.state.memory_managers["demo"].shutdown)
        app.state.memory_managers.clear()
        app.state.session_manager = NS(get_by_id=lambda pid: None, get_current=lambda: None)
        self.assertNotEqual((await self.http.get("/memory/demo/v3/overview")).status_code, 200)
