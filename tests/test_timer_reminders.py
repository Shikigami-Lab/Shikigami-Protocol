"""Offline tests of the dated reminder store, scheduler and timer REST API."""
import asyncio
from datetime import datetime
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from src.core.broadcast import BroadcastManager
from src.tools.timer.api import router
from src.tools.timer.manager import TimerManager


class ReminderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "reminders.sqlite3"
        self.now = 1_800_000_000_000_000

    def store(self):
        from src.tools.timer.reminders import ReminderStore
        return ReminderStore(self.path, clock=lambda: self.now)

    def test_rejects_invalid_and_past_timestamps(self):
        store = self.store()
        for due_at in (None, "2028-01-01", "2028-01-01T19:00", "2028-02-30T19:00:00+08:00",
                       "2028-01-01T19:00:00+08:99", "2028-01-01T19:00:00+24:00", "2020-01-01T19:00:00Z"):
            with self.subTest(due_at=due_at), self.assertRaises(ValueError):
                store.schedule("a", due_at, "bring materials")
        self.assertEqual(store.list_for("a"), [])

    def test_local_time_uses_host_offset_for_the_target_date(self):
        row = self.store().schedule("a", "2028-07-01T19:00:00", "materials")
        self.assertEqual(row["end_timestamp"], datetime(2028, 7, 1, 19).timestamp())
        self.assertIsNotNone(datetime.fromisoformat(row["due_at"]).utcoffset())

    async def test_online_notice_is_scoped_and_dispatched_once_across_restart(self):
        from functools import partial
        from src.tools.timer.expire_handler import publish_reminder_expiry
        store = self.store()
        app = SimpleNamespace(name="synthetic-app")
        publish = partial(publish_reminder_expiry, app)
        due_at = "2027-01-15T17:00:01.1234+08:00"
        row = store.schedule("a", due_at, "bring materials")
        bus = BroadcastManager()
        owner, other_device, other_profile = bus.subscribe("a"), bus.subscribe("a"), bus.subscribe("b")
        with patch("src.tools.timer.expire_handler.broadcast", bus), \
             patch("src.tools.timer.expire_handler._on_expire", new_callable=AsyncMock) as deliver:
            async with store.running(publish):
                self.assertEqual(store.list_for("a")[0]["status"], "scheduled")
                await asyncio.sleep(0)
                self.now += 3_602_000_000
                # A host tool runs in a worker thread and wakes the waiting scheduler.
                await asyncio.to_thread(store.schedule, "a", "2028-01-01T19:00:00+08:00", "later")
                event = await asyncio.wait_for(owner.get(), 2)
                self.assertEqual(event, {"type": "timer_expired", "kind": "reminder", "session_id": "a",
                                         "label": "bring materials", "timer_id": row["id"]})
                self.assertEqual(await asyncio.wait_for(other_device.get(), 2), event)
                self.assertEqual(await asyncio.wait_for(other_profile.get(), 2), event)
            reopened = self.store()
            async with reopened.running(publish):
                await asyncio.sleep(0)
                saved = reopened.list_for("a")[0]
                self.assertEqual((saved["due_at"], saved["status"]), (due_at, "due"))
                self.assertTrue(owner.empty() and other_device.empty() and other_profile.empty())
        deliver.assert_awaited_once_with(app, {**row, "status": "due"})

    async def test_online_notice_also_requests_role_message_delivery(self):
        from src.tools.timer.expire_handler import publish_reminder_expiry
        app = SimpleNamespace(name="synthetic-app")
        row = self.store().schedule("a", "2027-01-15T17:00:01+08:00", "bring materials")
        with patch("src.tools.timer.expire_handler.broadcast.push_all", new_callable=AsyncMock) as notify, \
             patch("src.tools.timer.expire_handler._on_expire", new_callable=AsyncMock) as deliver:
            await publish_reminder_expiry(app, row)
        self.assertEqual(notify.await_args.args[0]["timer_id"], row["id"])
        deliver.assert_awaited_once_with(app, row)

    def test_todo_reminders_replace_by_identity_and_migrate_legacy_rows(self):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE reminders (
                id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, label TEXT NOT NULL,
                due_at TEXT NOT NULL, due_us INTEGER NOT NULL, status TEXT NOT NULL)""")
            db.execute("INSERT INTO reminders VALUES ('legacy', 'a', 'old', '2027-01-15T08:00:01+00:00', 1, 'due')")
        store = self.store()
        self.assertIsNone(store.list_for("a")[0]["todo_id"])
        first = store.schedule_todo("a", "todo-1", "2027-01-15T08:00:01Z", "first")
        second = store.schedule_todo("a", "todo-1", "2027-01-15T09:00:01Z", "updated")
        scheduled = [row for row in store.list_for("a") if row["status"] == "scheduled"]
        self.assertEqual([(row["id"], row["todo_id"], row["label"]) for row in scheduled],
                         [(second["id"], "todo-1", "updated")])
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(store.cancel_todo("a", "todo-1"), 1)
        self.assertEqual(store.cancel_todo("a", "todo-1"), 0)

    async def test_offline_expiry_survives_restart_and_can_be_dismissed_by_owner(self):
        row = self.store().schedule("a", "2027-01-15T08:00:01Z", "offline")
        self.now += 2_000_000
        reopened = self.store()
        app = FastAPI()
        app.state.agent_runtime = SimpleNamespace(reminders=reopened, timers=TimerManager(reopened))
        app.include_router(router)
        events = asyncio.Queue()
        async with reopened.running(events.put):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
                for params in ({}, {"session_id": "b"}):
                    self.assertEqual((await http.get("/timers", params=params)).json(), {"timers": []})
                saved = (await http.get("/timers", params={"session_id": "a"})).json()["timers"][0]
                self.assertEqual((saved["id"], saved["status"]), (row["id"], "missed"))
                path = "/timers/" + row["id"]
                foreign_origin = {"Origin": "http://another-site.test"}
                self.assertEqual((await http.get("/timers", params={"session_id": "a"},
                                                 headers=foreign_origin)).status_code, 403)
                self.assertEqual((await http.delete(path, params={"session_id": "a"},
                                                    headers=foreign_origin)).status_code, 403)
                self.assertEqual((await http.delete(path, params={"session_id": "b"})).status_code, 404)
                self.assertEqual((await http.delete(path, params={"session_id": "a"})).status_code, 200)
                self.assertTrue(events.empty())
        self.assertEqual(self.store().list_for("a"), [])

    async def test_cancelled_future_reminder_never_expires(self):
        store = self.store()
        events = asyncio.Queue()
        async with store.running(events.put):
            row = store.schedule("a", "2027-01-15T08:00:01Z", "cancel me")
            self.assertIsNone(store.cancel("b", row["id"]))
            self.assertEqual(store.cancel("a", row["id"])["label"], "cancel me")
            self.now += 2_000_000
            await asyncio.sleep(0)
            self.assertTrue(events.empty())
        self.assertEqual(self.store().list_for("a"), [])

    async def test_countdown_restart_preserves_deadline_then_delivers_once(self):
        store = self.store()
        events = asyncio.Queue()
        async with store.running(events.put):
            timer_id = store.start_countdown("a", 60, "tea")
            cancelled = store.start_countdown("a", 30, "cancel")
            self.assertIsNone(store.stop_countdown(cancelled, "b"))
            self.assertIsNotNone(store.stop_countdown(cancelled, "a"))
        self.now += 40_000_000
        reopened = self.store()
        async with reopened.running(events.put):
            timer, = reopened.active_countdowns()
            self.assertEqual(timer["id"], timer_id)
            self.assertEqual(timer["end_timestamp"] - self.now / 1e6, 20)
            self.assertEqual(reopened.list_for("a"), [])
            self.now += 20_000_000
            reopened._notify_scheduler()
            event = await asyncio.wait_for(events.get(), 1)
            self.assertEqual((event["kind"], event["session_id"], event["id"]), ("timer", "a", timer_id))
        final = self.store()
        async with final.running(events.put):
            self.assertEqual(final.active_countdowns(), [])
            self.assertEqual(final.list_for("a"), [])
            self.assertTrue(events.empty())

    async def test_countdown_api_offline_expiry_is_silent_scoped_and_dismissible(self):
        app = FastAPI()
        app.include_router(router)
        store = self.store()
        app.state.agent_runtime = SimpleNamespace(reminders=store, timers=TimerManager(store))
        events = asyncio.Queue()
        with patch("src.tools.timer.manager.log_timer"), patch("src.tools.timer.manager.log_tool_timer"):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
                created = await http.post("/timers", json={"label": "tea", "seconds": 10, "session_id": "a"})
                path = "/timers/" + created.json()["timer_id"]
                self.assertEqual((await http.get("/timers?session_id=b")).json()["timers"], [])
                self.assertEqual((await http.delete(path + "?session_id=b")).status_code, 404)
                self.now += 11_000_000
                reopened = self.store()
                app.state.agent_runtime = SimpleNamespace(reminders=reopened, timers=TimerManager(reopened))
                async with reopened.running(events.put):
                    row, = (await http.get("/timers?session_id=a")).json()["timers"]
                    self.assertEqual((row["status"], row["seconds"]), ("missed", 10))
                    self.assertEqual((await http.delete(path + "?session_id=a")).status_code, 200)
                    self.assertTrue(events.empty())
                self.assertEqual(self.store().list_for("a"), [])

    async def test_slow_reminder_does_not_delay_countdowns(self):
        store = self.store()
        seen = asyncio.Queue()

        async def deliver(item):
            await seen.put(item["label"])
            await asyncio.Event().wait()

        async with store.running(deliver):
            store.start_countdown("a", 2, "first")
            store.start_countdown("a", 3, "second")
            self.now += 4_000_000
            self.assertEqual(await asyncio.wait_for(seen.get(), 1), "first")
            self.assertEqual(await asyncio.wait_for(seen.get(), 1), "second")
