"""Offline recovery of real host stores in a disposable project."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI

from src.agent.runtime import AgentRuntime
from src.config.app_config import AppConfig
from src.core.session import Session
from src.memory.engine import EngineRegistry
from src.memory.memory_manager import MemoryManager
from src.memory.recovery import RecoveryError
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import return_path, snapshot
from src.memory.v3.budget import BudgetLedger, Limits
from src.memory.v3.commitments import Commitments


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("src.utils.paths.get_project_root", return_value=str(self.root)))
        self.home = self.root / "profiles" / "sample"
        self.home.mkdir(parents=True)
        self.card = self.home.with_suffix(".json")
        self.card.write_text('{"profile_id":"sample","base_prompt":"Describe squares."}')
        (self.root / "config").mkdir()
        (self.root / "config/app.yaml").write_text("memory: {}")
        self.app = FastAPI()
        state = self.app.state
        state.config = AppConfig()
        state.agent_runtime = AgentRuntime(self.app, root=self.root, profile_loader=lambda _: {})
        self.addCleanup(state.agent_runtime.store.close)
        self.vault = state.memory_snapshot_root = self.root / "data" / "recovery"
        state.memory_snapshot_key = bytes(range(32))
        self.session = Session("thread", "sample", "Sample", str(self.home))
        self.addCleanup(self.session.shutdown)
        self.chat = self.session.conversation_store
        self.registry = EngineRegistry(self.home, "sample")
        self.registry.ensure()
        self.open_manager()

    def open_manager(self):
        m = MemoryManager("sample", str(self.home), {"enabled": True, "vector_enabled": False})
        self.addCleanup(m.shutdown)
        self.app.state.memory_managers = {"sample": m}
        self.args = self.app, self.session, m

    def verified(self):
        point = snapshot.create(*self.args)
        self.assertFalse(point["verified"])
        with self.assertRaises(RecoveryError), snapshot.guard(*self.args, dict(point, verified=True)):
            self.fail()
        receipt = snapshot.rehearse(*self.args, point)
        self.assertTrue(receipt["verified"])
        self.assertGreater(receipt["verified_at"], 0)
        self.assertEqual(snapshot.latest(*self.args)["signature"], point["signature"])
        with snapshot.guard(*self.args, point):
            pass
        return receipt

    def test_lazy_components_and_shadow_generation(self):
        self.assertIsNone(snapshot.latest(*self.args))
        point = self.verified()
        self.assertEqual(point["components"]["facts"], "never_initialized")
        self.assertEqual(point["components"]["vectors"], "disabled")
        self.assertFalse((self.home / "long_term_facts.json").exists())
        for folder in ("memory_v3", "memory_legacy"):
            shadow = self.home / folder / ("f" * 32)
            shadow.mkdir(parents=True)
            (shadow / "memory.sqlite3").write_bytes(b"partial")
        with snapshot.guard(*self.args, point):
            pass
        self.card.write_text("{}")
        with self.assertRaises(RecoveryError), snapshot.guard(*self.args, point):
            self.fail()

    def test_invalid_ticket_missing_shared_and_corrupt_package(self):
        point = self.verified()
        with self.assertRaises(RecoveryError):
            snapshot.rehearse(*self.args, dict(point, signature="0"*64))
        next(self.vault.rglob("manifest.json")).write_text("{}")
        with self.assertRaises(RecoveryError), snapshot.guard(*self.args, point):
            self.fail()
        (self.root / "data/agent/workspaces/versions.sqlite3").unlink()
        with self.assertRaises(RecoveryError):
            snapshot.create(*self.args)

    def test_wal_and_post_drill_change(self):
        with closing(sqlite3.connect(self.home / "chat_records.db")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("INSERT INTO messages(role,content,timestamp) VALUES('user','triangle',1)")
            db.commit()
            point = self.verified()
            sealed = next(self.vault.rglob("chat_records.db"))
            with closing(sqlite3.connect(sealed.as_uri()+"?immutable=1", uri=True)) as copy:
                self.assertEqual(copy.execute("SELECT content FROM messages").fetchall(), [("triangle",)])
            db.execute("UPDATE messages SET content='circle'")
            db.commit()
            with self.assertRaises(RecoveryError), snapshot.guard(*self.args, point):
                self.fail()

    def test_v3_separate_generation(self):
        old = self.verified()
        rt = self.app.state.agent_runtime
        self.app.state.memory_commitments = Commitments(rt.data_root, rt.workspaces)
        return_path.capture(*self.args, "a"*32)
        self.registry.activate(self.registry.inspect(), "v3", "a"*32)
        with self.assertRaises(RecoveryError), snapshot.guard(*self.args, old):
            self.fail()
        self.open_manager()
        self.assertIsNone(snapshot.latest(*self.args))
        self.args[-1].facts.add("oval")
        point = self.verified()
        self.assertEqual(point["components"]["v3"], "present")
        self.assertEqual(point["checks"]["visible_facts"], 1)
        self.assertEqual(point["components"]["return_facts"], "never_initialized")
        self.assertTrue(point["checks"]["rollback"])
        (self.home / "rolling_summary.json").write_text("inactive")
        with snapshot.guard(*self.args, point):
            pass

        copy = self.home / "memory_legacy" / ("b"*32)
        copy.mkdir(parents=True)
        (copy / ".legacy-instance").write_text(self.registry.inspect().profile_instance)
        (copy / "long_term_facts.json").write_text(json.dumps({"facts": [{"id": "f", "content": "hexagon"}]}))
        self.registry.activate(self.registry.inspect(), "classic", copy.name)
        self.open_manager()
        back = self.verified()
        self.assertEqual(back["checks"]["facts"], 1)
        (copy / "long_term_facts.json").write_text('{"facts":[]}')
        with self.assertRaises(RecoveryError), snapshot.guard(*self.args, back):
            self.fail()

    def test_return_from_restored_package_only(self):
        rt = self.app.state.agent_runtime
        self.app.state.memory_commitments = Commitments(rt.data_root, rt.workspaces)
        for index, generation in enumerate(("c"*32, "d"*32)):
            with self.subTest(generation=generation):
                old = self.registry.inspect()
                origin = self.home if not index else self.home/"memory_legacy"/old.generation
                self.args[-1].facts.add("shape " + str(index))
                self.args[-1].day_store.add_summary("2091-01-01", "Geometry")
                (origin/"memory_changelog.json").write_text("[]")
                facts = origin/"long_term_facts.json"
                original = facts.read_bytes()
                return_path.capture(*self.args, generation)
                baseline = self.vault/"return"/old.profile_instance/(generation+".bin")
                self.registry.activate(old, "v3", generation)
                self.open_manager()
                self.args[-1].facts.add("triangle")
                before = set(self.home.glob("memory_legacy/*"))
                point = self.verified()
                package = next(self.vault.rglob(point["point_id"]))/"content"
                self.assertEqual((package/facts.relative_to(self.root)).read_bytes(), original)
                diary = origin/"day_summaries.json"
                self.assertEqual((package/diary.relative_to(self.root)).read_bytes(), diary.read_bytes())
                self.assertEqual((package/origin.relative_to(self.root)/"memory_changelog.json").read_bytes(), b"[]")
                self.assertEqual((package/"recovery"/baseline.relative_to(self.vault)).read_bytes(),
                                 baseline.read_bytes())
                self.assertTrue(point["checks"]["rollback"])
                self.assertEqual(self.registry.inspect().engine, "v3")
                self.assertEqual(set(self.home.glob("memory_legacy/*")), before)
                facts.write_text("{}")
                with self.assertRaises(RecoveryError), snapshot.guard(*self.args, point):
                    self.fail()
                facts.write_bytes(original)
                if index:
                    baseline.write_bytes(b"broken")
                    with self.assertRaises(RecoveryError):
                        snapshot.create(*self.args)
                else:
                    plan = return_path.preview(*self.args)
                    self.assertTrue(return_path.stage(*self.args, "e"*32, plan)["ready"])
                    self.registry.activate(self.registry.inspect(), "classic", "e"*32)
                    self.open_manager()

    def test_new_card_snapshot_does_not_require_a_legacy_version(self):
        from src.api.new_profile import create_card
        parent = self.home.parent
        create_card(parent, "fresh", {"profile_id":"fresh","display_name":"Fresh"})
        self.session = Session("second", "fresh", "Fresh", str(parent / "fresh"))
        self.addCleanup(self.session.shutdown)
        m = MemoryManager("fresh", str(parent / "fresh"), {"enabled":True, "vector_enabled":False})
        self.addCleanup(m.shutdown)
        self.app.state.memory_managers = {"fresh":m}
        self.args = self.app, self.session, m
        self.assertEqual(m.engine_version.engine, "v3")
        self.assertEqual(m.engine_version.epoch, 0)
        self.verified()

    def test_v3_without_baseline_cannot_be_sealed(self):
        self.registry.activate(self.registry.inspect(), "v3", "a"*32)
        self.open_manager()
        with self.assertRaises(RecoveryError):
            snapshot.create(*self.args)

    def test_compensated_generation_keeps_original_baseline_epoch(self):
        rt = self.app.state.agent_runtime
        self.app.state.memory_commitments = Commitments(rt.data_root, rt.workspaces)
        old = self.registry.inspect()
        return_path.capture(*self.args, "a"*32)
        trial = self.registry.activate(old, "v3", "a"*32)
        failed = self.registry.activate(trial, old.engine, old.generation)
        resumed = self.registry.activate(failed, trial.engine, trial.generation, restoring_epoch=trial.epoch)
        self.open_manager()
        self.assertGreater(resumed.epoch, trial.epoch)
        self.assertTrue(self.verified()["checks"]["rollback"])
        other = self.registry.activate(resumed, old.engine, old.generation)
        self.registry.activate(other, trial.engine, trial.generation)
        self.open_manager()
        with self.assertRaises(RecoveryError):
            snapshot.create(*self.args)

    def test_scoped_shared_data_and_managed_blob(self):
        state = self.app.state
        rt = state.agent_runtime
        ws = rt.workspaces
        state.memory_commitments = Commitments(rt.data_root, ws)
        instance = self.registry.inspect().profile_instance
        grant = ws.policy.create("sample", instance, "entry", {"count": 1}, write_fields=["count"])
        ws.policy.update(grant, {"count": 2})
        ws.write_file("sample", "form.txt", b"square")
        ws.snapshot("sample", "run")
        rt.skills.db.save("sample", dict(state="verified"))
        rt.projects.db.save("sample", dict(state="paused"))
        rt.projects.db.save("other", dict(state="active"))
        self.chat.append("user", "circle")
        self.chat.append("user", "square")
        policy = SourcePolicy(self.home, instance)
        policy.restrict("single", 1, "no_record")
        budget = self.root / "data/memory/usage.sqlite3"
        budget.parent.mkdir()
        BudgetLedger(budget, Limits())
        point = self.verified()
        for key in ("file_versions", "applied_skills", "paused_projects", "denied", "known_query"):
            self.assertEqual(point["checks"][key], 1, key)
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder)
            _, manifest = snapshot._check(snapshot._context(*self.args), self.args[2], state,
                                          snapshot.latest(*self.args), dest)
            copy_store = type(ws)((dest / manifest["entries"]["versions"]["path"]).parent)
            self.assertEqual(copy_store.policy.export("sample", instance, grant.file_id), {"count": 2})
            self.assertEqual(ws.policy.export("sample", instance, grant.file_id), {"count": 2})
        sealed = next(self.vault.rglob("growth.sqlite3"))
        with closing(sqlite3.connect(sealed.as_uri()+"?immutable=1", uri=True)) as copy:
            self.assertEqual(copy.execute("SELECT DISTINCT profile FROM journal").fetchall(), [("sample",)])
        self.assertEqual(len(rt.projects.db.items("other")), 1)
        policy.restrict("single", 2, "deleted")
        with self.assertRaises(RecoveryError), snapshot.guard(*self.args, point):
            self.fail()
        budget.unlink()
        with self.assertRaises(RecoveryError):
            snapshot.create(*self.args)

    def test_edited_chat_origins_belong_only_to_the_selected_profile(self):
        peer = self.home.parent / "peer"
        peer.mkdir()
        EngineRegistry(peer, "peer").ensure()
        other = Session("second", "peer", "Peer", str(peer))
        self.addCleanup(other.shutdown)
        for chat, text in [(self.chat, "amber"), (other.conversation_store, "violet")]:
            chat.append("user", text)
            rows = chat.get_all()
            rows[0].content += " updated"
            chat.save_all(rows)
        original = SourcePolicy(self.home).path
        with closing(sqlite3.connect(original)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM chat_origins").fetchone()[0], 2)
            expected = db.execute("SELECT o.version,o.hash FROM chat_origins o JOIN rules r USING(version) "
                                  "WHERE r.profile='sample'").fetchall()
        self.assertEqual(len(expected), 1)
        self.verified()
        sealed = next(self.vault.rglob(original.name))
        with closing(sqlite3.connect(sealed.as_uri() + "?immutable=1", uri=True)) as db:
            self.assertEqual(db.execute("SELECT version,hash FROM chat_origins").fetchall(), expected)
            self.assertEqual(db.execute("SELECT DISTINCT profile FROM rules").fetchall(), [("sample",)])
        with closing(sqlite3.connect(original)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM chat_origins").fetchone()[0], 2)

    def test_shared_tombstones_follow_the_authorized_group_audience(self):
        policy = SourcePolicy(self.home, self.registry.inspect().profile_instance)
        for stream, member in [("group:studio", policy.instance), ("group:desk", "different")]:
            policy.remember_group(stream, "source", [member])
            policy.changed(stream, [12], {}, set())
        self.verified()
        sealed = next(self.vault.rglob(policy.path.name))
        with closing(sqlite3.connect(sealed.as_uri() + "?immutable=1", uri=True)) as db:
            shared = db.execute("SELECT stream FROM rules WHERE profile IS NULL").fetchall()
            self.assertEqual(shared, [("group:studio",)])

    def test_missing_initialized_data_and_failed_publication(self):
        m = self.args[-1]
        m.facts.add("pentagon")
        point = self.verified()
        with patch.object(snapshot.r, "_materialize", side_effect=OSError("full")):
            with self.assertRaises(RecoveryError):
                snapshot.create(*self.args)
        self.assertEqual(snapshot.latest(*self.args)["point_id"], point["point_id"])
        (self.home / "long_term_facts.json").unlink()
        with self.assertRaises(RecoveryError):
            snapshot.create(*self.args)

    def test_receipt_and_current_settings_are_bound(self):
        point = self.verified()
        updated = snapshot.rehearse(*self.args, point)
        with self.assertRaises(RecoveryError), snapshot.guard(*self.args, point):
            self.fail()
        self.app.state.config.memory["enabled"] = False
        with self.assertRaises(RecoveryError), snapshot.guard(*self.args, updated):
            self.fail()

    def test_unreadable_diary_and_receipt_tampering(self):
        diary = self.home / "day_summaries.json"
        diary.write_text('{"summaries":[42]}')
        point = snapshot.create(*self.args)
        with self.assertRaises(RecoveryError):
            snapshot.rehearse(*self.args, point)
        diary.write_text('{"summaries":[]}')
        point = self.verified()
        path = next(self.vault.rglob("verified.json"))
        data = json.loads(path.read_bytes())
        data["verified_at"] += 1
        path.write_text(json.dumps(data))
        with self.assertRaises(RecoveryError), snapshot.guard(*self.args, point):
            self.fail()

    def test_was_initialized_even_after_restart(self):
        self.args[-1].facts.add("oval")
        self.verified()
        (self.home / "long_term_facts.json").unlink()
        self.open_manager()
        with self.assertRaises(RecoveryError):
            snapshot.create(*self.args)
