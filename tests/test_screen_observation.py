"""Synthetic frames only. Never inspect the desktop or contact a model."""
import asyncio
import base64
from io import BytesIO
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

from src.core.screen_observation import ScreenObserver, as_context, fingerprint, changed
from src.core.screen_window import eligible


def frame(value):
    buffer = BytesIO()
    Image.new("RGB", (320, 180), (value,) * 3).save(buffer, "PNG")
    return base64.b64encode(buffer.getvalue()).decode()


class ObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1
        self.cfg = dict(enabled=True, for_reflection=True, for_ase=True, ase_wait_seconds=1)
        self.preset = {"api_key": "fixture", "model": "mock"}
        self.session = NS(id="a", profile_id="a")
        self.current = self.session
        self.manager = NS(get_current=lambda: self.current, view_revision=0)
        self.app = NS(state=NS(config=NS(get_vlm_config=lambda: self.cfg,
            get_vlm_model_preset=lambda: self.preset), session_manager=self.manager))
        self.window = eligible(16, "Editor", "private heading", "")
        self.service = ScreenObserver(self.app, clock=lambda: self.now, focus=lambda _: self.window)
        self.send = self.enterContext(patch("src.api.vlm._call_vlm", new_callable=AsyncMock, return_value="Editing"))
        self.service.capture = AsyncMock(return_value=frame(25))

    async def observe(self):
        return await self.service.observe(self.session)

    async def test_unavailable_disabled_excluded_and_group_skip(self):
        self.assertIsNone(eligible(1, "Editor.exe", "document", "other,editor"))
        self.assertIsNone(eligible(1, "Editor.exe", "Sensitive form", "other\nSENSITIVE"))
        self.assertNotIn("private heading", repr(self.window))
        self.cfg["for_reflection"] = False
        self.assertIsNone(await self.observe())
        self.cfg["for_reflection"] = True
        self.app.state.agent_runtime = NS(autonomy=NS(group_view=True))
        self.assertIsNone(await self.observe())
        self.app.state.agent_runtime.autonomy.group_view = False
        self.window = None
        self.assertIsNone(await self.observe())
        self.service.capture.assert_not_awaited()
        self.send.assert_not_awaited()

    async def test_same_image_ttl_and_short_reuse(self):
        a, b = await asyncio.gather(self.observe(), self.observe())
        self.assertEqual(a["status"], "confirmed")
        self.assertEqual(b["status"], "cached")
        self.assertEqual(a["description"], b["description"])
        self.assertIn("captured_at", b)
        self.assertIn("earlier description", as_context(b))
        self.service.capture.assert_awaited_once()
        self.assertNotIn("private heading", as_context(a))
        self.now += 600
        self.assertEqual((await self.observe())["age_seconds"], 600)
        self.send.assert_awaited_once()
        self.now += 600
        self.assertEqual((await self.observe())["age_seconds"], 0)
        self.assertEqual(self.send.await_count, 2)
        self.assertTrue(self.send.await_args.kwargs["automatic"])

    async def test_reflection_reuse_obeys_both_lifetimes_and_view_identity(self):
        import time
        self.app.state.config.get_reflection_config = lambda: {"enabled": True}
        scene = await self.observe()
        state = self.session.reflection_state = {"updated_at": time.time()}
        self.service.reflected = state, self.service.seen, scene
        def read():
            return self.service.reflection_context(self.session, state["updated_at"])
        self.assertIn("Editing", read())
        self.service.last = "Different screen"
        self.assertEqual(read(), "")
        self.service.last = scene["description"]
        self.manager.view_revision = 1
        self.assertEqual(read(), "")
        self.manager.view_revision = 0
        self.cfg["enabled"] = False
        self.assertEqual(read(), "")
        self.cfg["enabled"] = True
        self.session.reflection_state = dict(state)
        self.assertEqual(read(), "")
        self.session.reflection_state = state
        state["updated_at"] -= 700
        self.assertEqual(read(), "")
        state["updated_at"] += 700
        self.cfg["screen_ttl_minutes"] = 1
        self.now += 60
        self.assertEqual(read(), "")
        self.service.capture.assert_awaited_once()
        self.send.assert_awaited_once()

    async def test_local_changes_across_window_regions_share_the_existing_limits(self):
        def overlay(x, y, width, height):
            image = Image.new("RGB", (800, 450), (25, 25, 25))
            image.paste("white", (x, y, x + width, y + height))
            data = BytesIO()
            image.save(data, "PNG")
            return base64.b64encode(data.getvalue()).decode()

        original = fingerprint(frame(25))
        for x, y in ((0, 0), (320, 180), (640, 360)):
            self.assertTrue(changed(original, fingerprint(overlay(x, y, 160, 90))))
        self.assertFalse(changed(original, fingerprint(overlay(300, 200, 5, 18))))
        await self.observe()
        self.service.capture.return_value = overlay(320, 180, 160, 90)
        self.now += 60
        waiting = await self.observe()
        self.assertEqual(waiting["status"], "unconfirmed")
        self.assertNotIn("description", waiting)
        self.send.assert_awaited_once()
        self.now += 240
        self.send.return_value = "A dialog appeared"
        fresh = await self.observe()
        self.assertEqual(fresh["status"], "confirmed")
        self.assertEqual(fresh["description"], "A dialog appeared")
        self.now += 60
        cached = await self.observe()
        self.assertEqual(cached["status"], "cached")
        self.assertEqual(cached["age_seconds"], 60)
        self.assertEqual(self.send.await_count, 2)

    async def test_change_during_cooldown_drops_old_caption(self):
        await self.observe()
        self.now += 20
        self.service.capture.return_value = frame(170)
        stale = await self.observe()
        self.assertEqual(stale["status"], "unconfirmed")
        self.assertNotIn("Editing", as_context(stale))
        self.now += 280
        self.send.return_value = "New activity"
        self.assertEqual((await self.observe())["description"], "New activity")
        self.now += 2
        self.window = eligible(16, "Editor", "different document", "")
        self.assertNotIn("description", await self.observe())
        self.window = eligible(19, "Music", "player", "")
        self.assertEqual((await self.observe())["previous_app"], "Editor")
        self.assertEqual(self.send.await_count, 2)

    async def test_shared_rate_limits_survive_switch_failures_and_reset(self):
        self.send.side_effect = TimeoutError()
        self.assertIsNone(await self.observe())
        self.service.reset()
        self.current = self.session = NS(id="b", profile_id="b")
        self.send.side_effect = None
        self.assertEqual((await self.observe())["status"], "unconfirmed")
        for i in range(1, 12):
            self.now += 300
            self.service.capture.return_value = frame((i % 2) * 240)
            result = await self.observe()
            if i >= 8:
                self.assertNotIn("description", result)
        self.assertEqual(self.send.await_count, 8)
        self.now += 300
        self.assertEqual((await self.observe())["status"], "confirmed")
        self.assertEqual(self.send.await_count, 9)

    async def test_focus_and_permission_race_before_and_after_recognition(self):
        async def switch(*_):
            self.manager.view_revision += 1
            return frame(2)
        self.service.capture.side_effect = switch
        self.assertIsNone(await self.observe())
        self.send.assert_not_awaited()
        self.service.capture.side_effect = None
        async def disable(*args, **kwargs):
            self.cfg["for_reflection"] = False
            return "Discard this"
        self.send.side_effect = disable
        self.assertIsNone(await self.observe())
        self.assertIsNone(self.service.last)

    async def test_distinguish_missing_frame_and_focus_change_during_recognition(self):
        self.service.capture.return_value = None
        self.assertIsNone(await self.observe())
        self.assertEqual(self.service.status(self.session)["state"], "no_frame")
        self.service.capture.return_value = frame(8)
        async def focus_changed(*args, **kw):
            self.window = eligible(32, "Sample", "other", "")
            return "Previous document"
        self.send.side_effect = focus_changed
        result = await self.observe()
        self.assertTrue(result["historical"])
        self.assertEqual(result["app"], "Editor")
        self.assertIn("earlier window", as_context(result))
        self.assertEqual(self.service.status(self.session)["state"], "earlier")
        self.assertEqual(self.service.status(self.session, True)["description"], "Previous document")
        self.assertNotIn("description", await self.observe())

    async def test_focus_change_before_send_and_exclusion_after_send(self):
        async def switched(*_):
            self.window = eligible(39, "Reader", "document", "")
            return frame(3)
        self.service.capture.side_effect = switched
        self.assertIsNone(await self.observe())
        self.send.assert_not_awaited()
        self.service.capture.side_effect = None
        async def protected(*args, **kwargs):
            self.window = None
            return "Not available"
        self.send.side_effect = protected
        self.assertIsNone(await self.observe())
        self.assertIsNone(self.service.last)

    async def test_capture_id_rejects_unbound_wrong_late_and_duplicate(self):
        del self.service.capture
        async def respond(pid, data):
            token = data["capture_id"]
            self.assertFalse(self.service.accept(self.session, "stale", frame(9)))
            self.assertFalse(self.service.accept(NS(id="a", profile_id="a"), token, frame(9)))
            self.assertTrue(self.service.accept(self.session, token, frame(3)))
            self.assertFalse(self.service.accept(self.session, token, frame(9)))
        with patch("src.core.broadcast.broadcast.push", side_effect=respond):
            self.assertEqual((await self.observe())["status"], "confirmed")
        self.assertFalse(self.service.accept(self.session, "stale", frame(9)))
        self.assertIsNone(self.service.pending)
        self.assertEqual(len(self.service.sample), 160 * 90)

    def test_small_noise_does_not_hide_cumulative_change(self):
        ref = fingerprint(frame(10))
        self.assertFalse(changed(ref, fingerprint(frame(25))))
        self.assertTrue(changed(ref, fingerprint(frame(45))))
        with self.assertRaises(ValueError):
            fingerprint("not-an-image")


    async def test_hour_of_reflections_and_proactive_turns(self):
        for changing, expected in [(False, 3), (True, 8)]:
            self.now += 3600
            self.send.reset_mock()
            self.service.reset()
            for i in range(20):
                self.service.capture.return_value = frame((i % 2) * 240 if changing else 12)
                first = await self.observe()
                await self.observe()
                if not changing:
                    self.assertEqual(first["status"], "confirmed" if first["age_seconds"] == 0 else "cached")
                    self.assertEqual(first["description"], "Editing")
                self.now += 180
            self.assertEqual(self.send.await_count, expected)

    async def test_upload_contract_and_revocation_during_capture(self):
        from src.api.vlm import ScreenshotUploadRequest, upload_screenshot
        del self.service.capture
        self.manager.get_by_id = lambda _: self.current
        self.app.state.screen_observer = self.service
        local = NS(app=self.app, client=NS(host="127.0.0.1"))
        remote = NS(app=self.app, client=NS(host="192.0.2.2"))

        async def respond(pid, data):
            payload = ScreenshotUploadRequest(image_b64=frame(80), capture_id=data['capture_id'],
                                             triggered_by="foreground")
            self.assertEqual((await upload_screenshot(pid, payload, remote)).status_code, 409)
            self.assertEqual(await upload_screenshot(pid, payload, local), {"ok": True})
            self.assertFalse(hasattr(self.session, "last_screenshot_b64"))
            self.service.reset()
        with patch("src.core.broadcast.broadcast.push", side_effect=respond):
            self.assertIsNone(await self.observe())
        self.send.assert_not_awaited()

    async def test_global_policy_never_reads_character_card(self):
        from src.core.screen_observation import screen_mode
        from unittest.mock import Mock
        loader = Mock(return_value={"tool_configs": {"agent": {"screen_sensing": True}}})
        self.app.state.agent_runtime = NS(profile_loader=loader)
        for smart, policy, expected in [(True, "never", "smart"), (False, "always", "legacy"),
                                        (False, "never", "off")]:
            self.cfg["for_reflection"] = smart
            self.app.state.config.get_ase_config = lambda: {"vlm_mode": policy}
            self.assertEqual(screen_mode(self.app), expected)
        self.assertIsNone(await self.observe())
        self.service.capture.assert_not_awaited()
        loader.assert_not_called()

    async def test_observation_status_is_local_scoped_passive_and_details_opt_in(self):
        import json
        from src.api.vlm import screen_status
        self.app.state.screen_observer = self.service
        local = NS(app=self.app, client=NS(host="127.0.0.1"))
        remote = NS(app=self.app, client=NS(host="192.0.2.1"))
        async def status(request=local, profile="a", details=False):
            response = await screen_status(profile, request, details)
            self.assertEqual(response.headers["cache-control"], "no-store")
            return json.loads(response.body)
        self.assertEqual((await status())["state"], "idle")
        self.service.capture.assert_not_awaited()
        await self.observe()
        self.now += 12
        first = await status()
        self.assertEqual((first["app"], first["calls"], first["age"]), ("Editor", 1, 12))
        self.assertNotIn("description", first)
        self.assertEqual((await status(details=True))["description"], "Editing")
        self.assertEqual(await status(remote, details=True), {"state": "local_only"})
        self.assertEqual(await status(profile="b", details=True), {"state": "inactive"})
        self.service.capture.assert_awaited_once()
        await self.observe()
        self.assertEqual((await status())["state"], "cached")
        self.manager.view_revision += 1
        self.assertNotIn("description", await status(details=True))
        self.send.assert_awaited_once()

    async def test_stale_description_unavailable_and_reason_visible(self):
        await self.observe()
        self.now += 12
        self.service.capture.return_value = frame(230)
        await self.observe()
        result = self.service.status(self.session, details=True)
        self.assertEqual(result["state"], "cooldown")
        self.assertNotIn("description", result)
        self.service.capture.return_value = ""
        await self.observe()
        self.assertEqual(self.service.status(self.session)["state"], "no_frame")
