from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import test_v3_api as api


class HistoryTests(IsolatedAsyncioTestCase):
    seed = api.CenterTests.seed
    call = api.CenterTests.call

    async def asyncSetUp(self):
        await api.CenterTests.asyncSetUp(self)
        from src.api import v3_history
        self.app.include_router(v3_history.router)
        self.chat = self.session.conversation_store
        self.enterContext(patch("src.api.sessions._queue_reset_memory"))
        self.enterContext(patch("src.core.broadcast.broadcast.push"))

    async def act(self, action, page, code=200, **kw):
        return await self.call("history", dict(action=action, expected_revision=page["revision"], **kw), code)

    async def test_search_interval_paging_and_independent_memory(self):
        f = self.seed("tiles", "tile 50%")
        self.chat.append("user", "tile 500")
        self.chat.append("assistant", "tile 50%")
        with self.chat._conn as db:
            db.execute("UPDATE messages SET timestamp=id*10 WHERE id>1")
        page = await self.call("history?q=50%25&start=20&end=31")
        self.assertEqual([r["id"] for r in page["items"]], [3])
        self.assertEqual((await self.call("history?start=20&end=30"))["total"], 1)
        await self.call("history?start=30&end=20", code=422)
        page = await self.call("history?limit=1")
        await self.call("history?limit=1&offset=1&snapshot=" + page["snapshot"])
        await self.act("delete", page, message_id=1)
        self.assertEqual(self.chat.count_messages(), 2)
        self.assertIn(f.id, str(await self.call("facts")))
        self.assertFalse(self.chat.contains_message(1))
        await self.call("history?limit=1&offset=1&snapshot=" + page["snapshot"], code=409)
        await self.act("delete", page, 409, message_id=2)

    async def test_clear_requires_fresh_version_and_full_scope(self):
        self.chat.append("user", "circle")
        old = await self.call("history")
        self.chat.append("assistant", "square")
        await self.act("clear", old, 409)
        page = await self.call("history")
        await self.call("history", dict(action="clear", expected_revision=page["revision"]), 409,
                        headers={api.HEADER: "stale"})
        self.assertEqual(self.chat.count_messages(), 2)
        await self.act("clear", page, 409)
        preview = await self.call("history/cleanup")
        await self.act("clear", {"revision": preview["chat_revision"]})
        self.assertEqual(self.chat.count_messages(), 0)

    async def test_reset_keeps_raw_and_later_speech(self):
        self.chat.append("user", "circle")
        async def compress(*args, **kwargs):
            self.chat.append("user", "triangle")
            return True
        with patch.object(self.m, "rolling_compaction_enabled", return_value=True), \
             patch.object(self.m, "maybe_update_rolling_summary", side_effect=compress), \
             patch.object(self.m, "rolling_covers", side_effect=[False, True]):
            await self.act("reset", await self.call("history"))
        self.assertEqual([r["id"] for r in self.chat.get_recent()], [2])
        self.assertEqual(self.chat.count_messages(), 2)

    async def test_failed_or_racing_reset_keeps_context(self):
        self.chat.append("user", "circle")
        async def race(*args, **kwargs):
            self.chat.delete_by_id(2)
            return True
        with patch.object(self.m, "rolling_compaction_enabled", return_value=True), \
             patch.object(self.m, "rolling_covers", return_value=False), \
             patch.object(self.m, "maybe_update_rolling_summary", side_effect=RuntimeError):
            await self.act("reset", await self.call("history"), 502)
        self.chat.append("user", "square")
        with patch.object(self.m, "rolling_compaction_enabled", return_value=True), \
             patch.object(self.m, "rolling_covers", return_value=False), \
             patch.object(self.m, "maybe_update_rolling_summary", side_effect=race):
            await self.act("reset", await self.call("history"), 409)
        self.assertEqual(len(self.chat.get_recent()), 1)

    async def test_selective_cleanup_and_recovery(self):
        from src.memory.v3 import diary
        f = self.seed("tiles", "tile count")
        with self.m.facts.transaction() as db:
            diary._init(db)
            db.execute("INSERT INTO v3_days(date,status,parts,refs) VALUES('2030-03-01','completed','[]','[]')")
            db.execute("CREATE TABLE IF NOT EXISTS v3_vectors(kind,id,stamp,value)")
            db.execute("INSERT INTO v3_vectors(kind,id,stamp,value) VALUES('fact','a',X'FF77',X'01')")
        for action in ("vectors", "days", "facts"):
            page = await self.call("history/cleanup")
            self.assertEqual(page[action], 1)
            await self.act(action, page)
            await self.act(action, page, 409)
        self.assertEqual(self.chat.count_messages(), 1)
        row, = (await self.call("recovery"))["items"]
        self.assertEqual(row["id"], f.id)
        path = "recovery/" + f.id + "/restore"
        preview = await self.call(path + "/preview", {"expected_revision": row["revision"]})
        await self.call(path, api.CenterTests.write(self, row, signature=preview["signature"]))
        self.assertEqual((await self.call("facts"))["items"][0]["id"], f.id)
        with self.m.facts._connection(write=False) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM v3_vectors").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT status FROM v3_days").fetchone()[0], "deleted")
        self.assertIn("2030-03-01", self.m.facts.excluded_diary_dates())

    async def test_day_draft_blocks_clear_and_pinned_survives(self):
        from src.memory.v3 import diary
        self.seed("tiles", "triangle")
        with self.m.facts.transaction() as db:
            facts = api.load_facts(db)
            facts[0].pinned = True
            api.save_facts(db, facts)
            diary._init(db)
            db.execute("INSERT INTO v3_days(date,status) VALUES('2030-03-01','completed')")
        preview = await self.call("history/cleanup")
        self.assertEqual(preview["facts"], 0)
        with self.m.facts.transaction() as db:
            db.execute("INSERT INTO v3_day_drafts(date,status) VALUES('2030-03-01','running')")
        await self.act("days", preview, 409)
        self.assertEqual((await self.call("history/cleanup"))["days"], 0)

    async def test_real_rolling_store_with_fake_model(self):
        self.chat.append("user", "triangle")
        with patch.object(self.m, "rolling_compaction_enabled", return_value=True), \
             patch.object(self.m, "_summarize_block", return_value="shape"):
            await self.act("reset", await self.call("history"))
        self.assertEqual(self.chat.get_recent(), [])
        self.assertEqual(self.m.rolling_data_for(self.chat)["summary"], "shape")
        page = await self.call("history")
        self.assertEqual(page["rolling_summary"], "shape")
        self.assertTrue(page["context_since_ts"])
        await self.act("delete", await self.call("history"), message_id=1)
        self.assertNotIn("shape", str(self.m.rolling_data_for(self.chat)))
        self.assertFalse((await self.call("history"))["rolling_summary"])

    async def test_reset_disabled_and_empty_reset(self):
        with patch.object(self.m, "rolling_compaction_enabled", return_value=False):
            await self.act("reset", await self.call("history"), 409)
            self.chat.append("user", "tile")
            result = await self.act("reset", await self.call("history"))
            self.assertFalse(result["compacted"])
            self.assertEqual(self.chat.get_recent(), [])
            self.assertEqual(self.chat.count_messages(), 1)

    async def test_revoked_source_cannot_be_recovered(self):
        self.seed("tiles", "square")
        await self.act("facts", await self.call("history/cleanup"))
        row, = (await self.call("recovery"))["items"]
        path = "recovery/" + row["id"] + "/restore"
        preview = await self.call(path + "/preview", {"expected_revision": row["revision"]})
        await self.act("delete", await self.call("history"), message_id=1)
        self.assertEqual((await self.call("recovery"))["total"], 0)
        r = await self.client.post("v3/" + path, json=api.CenterTests.write(
            self, row, signature=preview["signature"]))
        self.assertIn(r.status_code, (403, 404, 409))

    async def test_switch_during_compression_fences_reset_and_cleanup(self):
        self.chat.append("user", "tile")
        preview = await self.call("history/cleanup")

        async def switch(*args, **kwargs):
            old = self.registry.activate(self.version, "classic", "legacy")
            self.registry.activate(old, "v3", self.version.generation)
            return True

        with patch.object(self.m, "rolling_compaction_enabled", return_value=True), \
             patch.object(self.m, "rolling_covers", return_value=False), \
             patch.object(self.m, "maybe_update_rolling_summary", side_effect=switch):
            await self.act("reset", await self.call("history"), 409)
        await self.act("clear", {"revision": preview["chat_revision"]}, 409)
        await self.call("history", code=409)
        self.assertEqual(len(self.chat.get_recent()), 1)
