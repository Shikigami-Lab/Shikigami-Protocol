"""Exercise the shared schedule against actual per-role state files, without real waits."""
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.config.app_config import AppConfig
from src.core.session import Session
from src.core.session_manager import SessionManager
from src.engines import energy_refresh_task
from src.engines.emotion_engine import EmotionEngine


class RecoveryScheduleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.epoch = 1700000000
        self.elapsed = 0
        self.clock = SimpleNamespace(time=lambda: self.epoch + self.elapsed)
        self.config = AppConfig(engines={
            "energy": {"enabled": True, "refresh_interval": 3600, "recovery_skip_if_active_secs": 0,
                       "recovery_gain_per_300s": 5},
            "emotion": {"enabled": False},
        })
        self.manager = SessionManager(self.config)
        self.manager._profile_order = []
        self.app = SimpleNamespace(state=SimpleNamespace(config=self.config, session_manager=self.manager))
        self.engine = EmotionEngine()
        self.cards = {}
        self.enterContext(patch("src.config.effective_config._load_profile_card", self.cards.get))
        self.enterContext(patch.object(energy_refresh_task, "time", self.clock))
        self.enterContext(patch("src.engines.emotion_engine.time", self.clock))

    def role(self, key, **options):
        folder = self.root / key
        folder.mkdir()
        session = Session(key, key, key, str(folder), created_at=self.epoch, last_user_message_time=self.epoch)
        self.manager._sessions[key] = session
        self.cards[key] = {"engine_overrides": {"energy": options}}
        return session

    async def run_until(self, advance):
        async def wait_for(event, timeout):
            event.close()
            if not advance(timeout):
                raise asyncio.CancelledError
        with patch.object(energy_refresh_task, "asyncio",
                          SimpleNamespace(wait_for=wait_for, TimeoutError=asyncio.TimeoutError)):
            with self.assertRaises(asyncio.CancelledError):
                await energy_refresh_task.start_energy_refresh(self.manager, self.engine, self.app)

    async def test_each_role_recovers_at_its_own_deadline(self):
        roles = (self.role("a", refresh_interval=60), self.role("b", refresh_interval=300),
                 self.role("c", enabled=False, refresh_interval=60), self.role("d"))
        history = {}
        def advance(timeout):
            history[self.elapsed] = [self.engine.load_state(s)["energy_level"] for s in roles]
            if self.elapsed >= 300:
                return False
            self.assertEqual(timeout, 60)
            self.elapsed += timeout
            return True
        await self.run_until(advance)
        self.assertEqual(history[60], [81, 80, 80, 80])
        self.assertEqual(history[300], [85, 85, 80, 80])

    async def test_mixed_intervals_active_period_and_disabled_energy(self):
        a = self.role("a", refresh_interval=90)
        b = self.role("b", refresh_interval=140, recovery_skip_if_active_secs=170)
        self.role("c", enabled=False)
        waits = []
        def advance(timeout):
            if self.elapsed >= 180:
                return False
            waits.append(timeout)
            self.elapsed += timeout
            return True
        await self.run_until(advance)
        self.assertEqual(waits, [90, 80, 10])
        self.assertEqual(self.engine.load_state(a)["last_energy_recalc"], self.epoch + 180)
        self.assertEqual(self.engine.load_state(b)["last_energy_recalc"], self.epoch + 170)

    async def test_emotion_decay_still_runs_with_energy_off(self):
        role = self.role("rest", enabled=False, refresh_interval=90)
        self.config.engines["emotion"] = {"enabled": True, "decay_full_secs": 90,
                                          "decay_skip_if_active_secs": 0}
        self.engine.save_state(role, dict(self.engine.load_state(role), primary_emotion="joy"))
        def advance(timeout):
            if self.elapsed:
                return False
            self.elapsed += timeout
            return True
        await self.run_until(advance)
        state = self.engine.load_state(role)
        self.assertEqual(state["primary_emotion"], "calm")
        self.assertEqual(state["energy_level"], 80)

    async def test_newly_enabled_and_retimed_roles_wake_a_sleeping_loop(self):
        role = self.role("a", enabled=False)
        changes = self.manager.engine_schedule_changed
        task = asyncio.create_task(energy_refresh_task.start_energy_refresh(self.manager, self.engine, self.app))
        try:
            await asyncio.sleep(0)
            self.elapsed = 90
            self.cards["a"]["engine_overrides"]["energy"] = {"refresh_interval": 60}
            changes.set()
            await asyncio.sleep(0)
            self.assertEqual(self.engine.load_state(role)["energy_level"], 81.5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
