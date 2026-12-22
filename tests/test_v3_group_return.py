"""Cross-engine group permission checks using disposable stores and a fake final model."""
import asyncio
from contextlib import closing
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import test_v3_return_path as fixture
from src.core.group_manager import GroupManager
from src.memory.merged_history import memory_extraction_sources
from src.memory.v3 import importer, return_path
from src.memory.v3.turns import TurnLedger


class GroupReturn(unittest.TestCase):
    def setUp(self):
        t = self.t = fixture.ReturnTest()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.manager = GroupManager(storage_root=t.root.parents[1])
        t.app.state.group_manager = self.manager
        self.members = [{"profile_id": "unit"}, {"profile_id": "other"}]
        self.instance = t.old.profile_instance

    def create(self, members=None):
        self.gid = self.manager.create_group("Studio", members or self.members)["group_id"]
        self.stream = "group:" + self.gid
        self.folder = self.t.root.parents[1] / "groups" / self.gid

    def open_group(self):
        self.group = self.manager.get_conversation_store(self.gid)
        self.addCleanup(self.group.close)
        self.ledger = TurnLedger(self.group)

    def speak(self, label, admitted=True):
        turn = self.ledger.accept(self.stream, [self.instance if admitted else "e"*32], label, {})
        self.group.append("user", label, turn=turn)
        self.group.append("assistant", label + "-reply", turn=turn, speaker="other")
        turn.finish("completed")

    def stage(self):
        plan = return_path.preview(*self.t.args)
        self.assertTrue(plan["ready"], plan)
        result = return_path.stage(*self.t.args, "b"*32, plan)
        self.assertTrue(result["ready"], result)

    def sources(self, instance):
        session = SimpleNamespace(profile_id="unit", profile_instance=instance,
                                  storage_root=str(self.t.root), conversation_store=self.t.chat)
        return memory_extraction_sources(session, self.t.app, {})

    def test_trial_audience_at_legacy_model_after_restart(self):
        t = self.t
        t.enter()
        self.create(self.members[1:])
        self.open_group()
        self.speak("before", False)
        self.manager.update_group(self.gid, {"participants": self.members})
        self.speak("allowed")
        self.manager.update_group(self.gid, {"participants": [dict(self.members[0], muted=True), self.members[1]]})
        self.speak("muted", False)
        self.manager.update_group(self.gid, {"participants": self.members})
        self.speak("later")
        self.stage()
        t.m.engine_registry.activate(t.m.engine_version, "v2", "b"*32)
        self.group.close()
        self.manager = GroupManager(storage_root=t.root.parents[1])
        t.app.state.group_manager = self.manager
        self.open_group()
        m = fixture.MemoryManager("unit", str(t.root), dict(enabled=True, vector_enabled=False,
                                                            extraction_frequency=1))
        self.addCleanup(m.shutdown)
        m._extract_facts_llm = AsyncMock(return_value=[])
        sources = self.sources(None)
        self.assertEqual(m.facts.source_cursors()[self.stream], 0)
        asyncio.run(m.auto_extract(sources, {}, t.app, first_message=(self.stream, 7)))
        sent = [r["content"] for call in m._extract_facts_llm.call_args_list
                for r in call.args[0] if r["source"] == self.stream]
        self.assertEqual(sent, ["allowed", "allowed-reply", "later", "later-reply"])
        self.assertEqual(self.sources("d"*32)[self.stream].get_recent(), [])
        self.assertEqual(len(self.group.get_all()), 8)

    def test_recheck_before_send(self):
        t = self.t
        self.create()
        self.open_group()
        self.speak("visible")
        m = fixture.MemoryManager("unit", str(t.root), dict(enabled=True, vector_enabled=False,
                                                            extraction_frequency=1))
        self.addCleanup(m.shutdown)
        m._extract_facts_llm = AsyncMock(return_value=[])

        async def withdraw(*args):
            with self.group._conn as db:
                db.execute("DELETE FROM v3_audience")
            return []

        m.choose_extraction_candidates = AsyncMock(side_effect=withdraw)
        asyncio.run(m.auto_extract(self.sources(self.instance), {}, t.app, first_message=(self.stream, 1)))
        m.choose_extraction_candidates.assert_awaited_once()
        m._extract_facts_llm.assert_not_awaited()

    def test_leave_and_rejoin(self):
        self.create()
        self.open_group()
        self.speak("old")
        self.t.enter()
        self.manager.update_group(self.gid, {"participants": self.members[1:]})
        plan = return_path.preview(*self.t.args)
        self.assertTrue(plan["ready"], plan)
        self.manager.update_group(self.gid, {"participants": self.members})
        self.speak("new")
        self.stage()
        self.assertEqual([r["content"] for r in self.sources(self.instance)[self.stream].get_recent()],
                         ["new", "new-reply"])

    def test_delete_with_prior_rules(self):
        self.create(self.members[1:])
        self.open_group()
        self.manager.update_group(self.gid, {"participants": self.members})
        self.speak("old")
        self.t.enter()
        self.assertTrue(self.manager.delete_group(self.gid))
        self.stage()
        restored = fixture.LongTermStore(str(self.t.target))
        self.assertNotIn(self.stream, restored.source_cursors())

    def test_empty_snapshot(self):
        import test_v3_snapshot
        host = test_v3_snapshot.SnapshotTests()
        self.addCleanup(host.doCleanups)
        host.setUp()
        manager = GroupManager(storage_root=host.root)
        gid = manager.create_group("Studio", [{"profile_id": "sample"}])["group_id"]
        host.verified()
        self.assertFalse((host.root / "groups" / gid / "chat_records.db").exists())

    def test_empty_then_first_turn(self):
        self.create()
        importer._frontiers(self.t.m, self.instance)
        self.t.enter()
        self.assertFalse((self.folder / "chat_records.db").exists())
        self.open_group()
        self.speak("first")
        self.stage()

    def test_missing_database_is_not_empty(self):
        self.create()
        self.open_group()
        self.speak("old")
        self.t.enter()
        self.group.close()
        Path(self.group._db_path).unlink()
        with self.assertRaises(importer.StaleEngine):
            importer._frontiers(self.t.m, self.instance)
        self.assertFalse(return_path.preview(*self.t.args)["ready"])

    def test_unlinked_messages_are_not_legacy(self):
        self.t.enter()
        self.create()
        self.group = self.manager.get_conversation_store(self.gid)
        self.group.append("user", "pre-ledger")
        self.open_group()
        self.speak("excluded", False)
        self.speak("allowed")
        with self.group._conn as db:
            db.execute("DELETE FROM v3_replies WHERE message_id=3")
            db.execute("DELETE FROM v3_turns WHERE user_id=2")
        reader = self.sources(self.instance)[self.stream]
        self.assertEqual([row["content"] for row in reader.get_recent()],
                         ["pre-ledger", "allowed", "allowed-reply"])
        self.assertFalse(return_path.preview(*self.t.args)["ready"])

    def test_trial_only_group_disappears(self):
        self.t.enter()
        self.create()
        self.open_group()
        self.speak("pending")
        self.assertTrue(return_path.preview(*self.t.args)["ready"])
        self.group.close()
        self.folder.rename(self.t.root.parents[1] / "offline")
        self.assertIn("source_gap", return_path.preview(*self.t.args)["blockers"])

    def test_legacy_group_before_and_after_ledger_install(self):
        self.create()
        group = self.manager.get_conversation_store(self.gid)
        self.addCleanup(group.close)
        group.append("user", "original")
        reader = self.sources(self.instance)[self.stream]
        self.assertEqual([row["content"] for row in reader.get_recent()], ["original"])
        self.group = group
        self.ledger = TurnLedger(group)
        self.speak("not-admitted", False)
        self.speak("admitted")
        # Simulate an older installation without either new metadata table.
        with group._conn as db:
            db.execute("DROP TABLE v3_group_boundary")
        with self.manager.source_policy._write() as db:
            db.execute("DROP TABLE group_sources")
        self.t.enter()
        self.assertEqual([row["content"] for row in reader.get_recent()],
                         ["original", "admitted", "admitted-reply"])
        self.assertTrue(return_path.preview(*self.t.args)["ready"])
        with group._conn as db:
            db.execute("DELETE FROM v3_replies WHERE message_id=3")
        self.assertEqual([row["content"] for row in reader.get_recent()],
                         ["original", "admitted", "admitted-reply"])
        self.assertFalse(return_path.preview(*self.t.args)["ready"])

    def test_trial_only_group_replaced_with_same_name(self):
        self.t.enter()
        self.create()
        self.open_group()
        self.speak("pending")
        self.group.close()
        self.folder.rename(self.t.root.parents[1] / "original")
        self.folder.mkdir()
        card = self.t.root.parents[1] / "original" / "group_config.json"
        (self.folder / card.name).write_bytes(card.read_bytes())
        self.manager = GroupManager(storage_root=self.t.root.parents[1])
        self.t.app.state.group_manager = self.manager
        self.open_group()
        self.speak("replacement")
        self.assertIn("source_gap", return_path.preview(*self.t.args)["blockers"])

    def test_trial_only_group_revoked_or_unrelated(self):
        self.t.enter()
        self.create()
        self.open_group()
        self.speak("pending")
        self.manager.update_group(self.gid, {"participants": self.members[1:]})
        self.assertTrue(return_path.preview(*self.t.args)["ready"])
        self.create(self.members[1:])
        self.open_group()
        self.speak("different audience", False)
        self.group.close()
        self.folder.rename(self.t.root.parents[1] / "unavailable")
        self.stage()

    def test_snapshot_receipts_are_instance_scoped(self):
        import test_v3_snapshot
        host = test_v3_snapshot.SnapshotTests()
        self.addCleanup(host.doCleanups)
        host.setUp()
        manager = GroupManager(storage_root=host.root)
        gid = manager.create_group("Studio", [{"profile_id": "sample"}])["group_id"]
        group = manager.get_conversation_store(gid)
        self.addCleanup(group.close)
        ledger = TurnLedger(group)
        admitted = host.registry.inspect().profile_instance
        turn = ledger.accept("group:" + gid, [admitted, "d"*32], "start", {})
        group.append("user", "first", turn=turn)
        turn.finish("completed")
        host.verified()
        sealed = next(host.vault.rglob(".source-policy.sqlite3"))
        with closing(sqlite3.connect(sealed.as_uri()+"?immutable=1", uri=True)) as db:
            self.assertEqual(db.execute("SELECT * FROM group_sources").fetchall(),
                             [(admitted, "group:" + gid, ledger.instance)])

    def test_missing_without_receipt(self):
        self.create()
        self.open_group()
        self.speak("old")
        self.t.enter()
        (self.folder / "group_config.json").write_text('{"participants":[]}', encoding="utf8")
        self.assertIn("source_gap", return_path.preview(*self.t.args)["blockers"])
