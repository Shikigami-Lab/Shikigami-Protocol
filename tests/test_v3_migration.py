"""Offline migration through the real legacy directory, scheduler and lexical recall."""
import json
import sqlite3
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from src.core.session import Session
from src.memory.engine import EngineRegistry, StaleEngine
from src.memory.extraction_batches import message_hash
from src.memory.long_term_store import LongTermFact
from src.memory.memory_manager import MemoryManager
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import cognition, importer, queries, recall, scheduler, visibility
from src.memory.v3.turns import TurnLedger


class Migration(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = base / "profiles" / "fixture"
        self.session = Session("fixture", "fixture", "Fixture", str(self.root))
        self.addCleanup(self.session.shutdown)
        self.chat = self.session.conversation_store
        self.turns = TurnLedger(self.chat)
        self.reg = EngineRegistry(self.root, "fixture")
        self.old = self.reg.ensure()
        self.m = self.manager()
        self.app = NS(state=NS(memory_snapshot_root=base / "vault", memory_snapshot_key=b"x"*32))
        self.args = (self.app, self.session, self.m)
        self.gen = "b"*32
        self.target = self.root / "memory_v3" / self.gen
        self.path = self.root / "long_term_facts.json"
        self.policy = SourcePolicy(self.root, self.old.profile_instance, profile_id="fixture")

    def manager(self):
        m = MemoryManager("fixture", str(self.root), dict(enabled=True, vector_enabled=False))
        self.addCleanup(m.shutdown)
        return m

    def fact(self, key, **kw):
        turn = self.turns.accept("single", [self.turns.instance], key, {"text": key})
        mid = self.chat.append("user", key, turn=turn)
        turn.finish("completed")
        ref = dict(source="single", id=mid, speaker_role="user", content_hash=message_hash(key),
                   timestamp=self.chat.get_memory_source_message(mid)["timestamp"])
        return LongTermFact(key, id=key, source="auto", is_manual=False, evidence=[ref], **kw).to_dict()

    def write(self, *rows):
        self.path.write_text(json.dumps(dict(facts=rows, source_cursors={"single": 1})), encoding="utf8")

    def activate(self):
        self.reg.activate(self.old, "v3", self.gen)
        return self.manager()

    def index(self):
        folder = self.root / "chroma_db"
        folder.mkdir()
        path = folder / "chroma.sqlite3"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE collections(id TEXT, name TEXT);
            CREATE TABLE segments(id TEXT, collection TEXT, scope TEXT);
            CREATE TABLE embeddings(id INTEGER, segment_id TEXT, embedding_id TEXT);
            CREATE TABLE embedding_metadata(id INTEGER, key TEXT, string_value TEXT);
            INSERT INTO collections VALUES('c','memories'),('other','other');
            INSERT INTO segments VALUES('s','c','METADATA'),('bad','other','METADATA');
            INSERT INTO embeddings VALUES(1,'s','random'),(2,'bad','old'),(3,'s','staged_abc');
            INSERT INTO embedding_metadata VALUES(1,'fact_id','kept'),(2,'fact_id','old'),(3,'fact_id','staged');
            INSERT INTO embedding_metadata VALUES(1,'chroma:document','kept'),(2,'chroma:document','old'),
                                                 (3,'chroma:document','staged');
        """)
        return db

    def test_explicit_vector_authority_and_changed_inventory(self):
        db = self.index()
        self.m._cfg["legacy_vector_authoritative"] = True
        log = [dict(run_id=str(i), rollback_data={}) for i in range(20)]
        (self.root / "memory_changelog.json").write_text(json.dumps(log), encoding="utf8")
        self.write(*(LongTermFact(key, id=key, source="auto", is_manual=False).to_dict()
                     for key in ("kept", "old", "staged")), self.fact("cited"))
        before = importer.preview(*self.args)
        self.assertEqual(before["counts"]["eligible"], 1)
        with db:
            db.execute("INSERT INTO embeddings VALUES(4,'s','new')")
            db.execute("INSERT INTO embedding_metadata VALUES(4,'fact_id','cited')")
            db.execute("INSERT INTO embedding_metadata VALUES(4,'chroma:document','cited')")
        result = importer.stage(*self.args, self.gen)
        self.assertNotEqual(before["digest"], result["digest"])
        m = self.activate()
        self.assertEqual({f.id for f in visibility.authorized(m, active=True)}, {"kept", "cited"})
        self.assertFalse(recall.select(m, "old"))

    def test_disabled_consolidation_after_twenty_new_runs(self):
        from src.memory.memory_changelog import record_run
        self.index()
        self.m._cfg.update(vector_enabled=True, daily_consolidation_enabled=True)
        self.write(*(LongTermFact(k, id=k, source="auto", is_manual=False).to_dict() for k in ("kept", "old")))
        record_run(str(self.root), dict(run_id="initial", rollback_data=dict(
            consolidation=dict(vectors_removed=["old"]))))
        self.m._cfg.update(daily_consolidation_enabled=False, vector_enabled=False)
        for i in range(20):
            record_run(str(self.root), dict(run_id=str(i), rollback_data={}))
        log = json.loads((self.root / "memory_changelog.json").read_bytes())
        self.assertEqual(len(log), 20)
        self.assertNotIn("initial", str(log))
        view = importer.preview(*self.args)
        self.assertFalse(self.app.state.memory_snapshot_root.exists())
        self.assertEqual(view["counts"]["inherited"], 2)
        self.assertEqual(view["counts"]["vector_mismatch"], 1)
        self.assertEqual(importer.stage(*self.args, self.gen)["digest"], view["digest"])
        m = self.activate()
        self.assertTrue(visibility.is_legacy_inherited(recall.select(m, "kept")[0]))
        self.assertTrue(recall.select(m, "old"))

    def test_authority_is_strictly_per_request(self):
        self.index()
        self.write(*(LongTermFact(k, id=k, source="auto", is_manual=False).to_dict() for k in ("old", "kept")))
        self.m._cfg.update(vector_enabled=True, daily_consolidation_enabled=True)
        default = importer.preview(*self.args)
        self.assertEqual(default["counts"]["inherited"], 2)
        for value in (False, 1, "true"):
            self.m._cfg["legacy_vector_authoritative"] = value
            self.assertEqual(importer.preview(*self.args), default)
        self.m._cfg["legacy_vector_authoritative"] = True
        chosen = importer.stage(*self.args, self.gen)
        self.assertNotEqual(chosen["digest"], default["digest"])
        self.assertEqual(chosen["counts"]["inherited"], 1)
        self.assertEqual(chosen["counts"]["vector_mismatch"], 1)
        self.assertFalse((self.app.state.memory_snapshot_root / "transfer-policy").exists())
        del self.m._cfg["legacy_vector_authoritative"]
        self.assertEqual(importer.preview(*self.args), default)
        with self.assertRaises(StaleEngine):
            importer.stage(*self.args, self.gen)
        importer.stage(*self.args, "c"*32)
        self.reg.activate(self.old, "v3", "c"*32)
        self.assertEqual({x.id for x in visibility.authorized(self.manager())}, {"kept", "old"})

    def test_full_log_without_any_vector_use_still_inherits(self):
        self.write(LongTermFact("old", id="old", source="auto", is_manual=False).to_dict())
        (self.root / "memory_changelog.json").write_text(json.dumps([{}]*20), encoding="utf8")
        importer.stage(*self.args, self.gen)
        self.assertTrue(recall.select(self.activate(), "old"))

    def test_archive_trace_does_not_change_default(self):
        self.index()
        self.write(LongTermFact("archive", id="archive", archived=True).to_dict(),
                   LongTermFact("kept", id="kept", source="auto", is_manual=False).to_dict(),
                   LongTermFact("old", id="old", source="auto", is_manual=False).to_dict())
        plan = importer.stage(*self.args, self.gen)
        self.assertEqual(plan["counts"]["inherited"], 2)
        self.assertEqual(plan["counts"]["vector_mismatch"], 1)
        self.assertEqual({f.id for f in visibility.authorized(self.activate())}, {"kept", "old"})

    def test_decay_and_partial_index_are_not_removal_evidence(self):
        self.index()
        self.m._cfg.update(vector_enabled=True, daily_forgetting_enabled=True)
        self.write(LongTermFact("old", id="old", source="auto", is_manual=False).to_dict())
        importer.stage(*self.args, self.gen)
        self.assertTrue(recall.select(self.activate(), "old"))

    def test_past_removal_policy_and_stale_vector(self):
        db = self.index()
        with db:
            db.execute("UPDATE embedding_metadata SET string_value='prior' WHERE id=1 AND key='chroma:document'")
        log = [dict(rollback_data=dict(consolidation=dict(vectors_removed=["explicit"])))]
        (self.root / "memory_changelog.json").write_text(json.dumps(log), encoding="utf8")
        self.write(self.fact("kept"), self.fact("explicit"), self.fact("old"))
        plan = importer.stage(*self.args, self.gen)
        self.assertEqual(plan["counts"]["vector_mismatch"], 2)
        self.assertEqual(plan["counts"]["removed"], 1)
        self.assertEqual({f.id for f in visibility.authorized(self.activate())}, {"kept", "old"})

    def test_broken_required_inventory_blocks_instead_of_guessing(self):
        self.write(self.fact("opal"))
        db = self.index()
        db.execute("DROP TABLE embeddings")
        plan = importer.preview(*self.args)
        self.assertTrue(plan["ready"])
        self.assertIsNone(plan["counts"]["vector_mismatch"])
        self.m._cfg["legacy_vector_authoritative"] = True
        self.assertFalse(importer.preview(*self.args)["ready"])
        with self.assertRaises(StaleEngine):
            importer.stage(*self.args, self.gen)
        self.assertFalse(self.target.exists())

    def test_pending_delete_and_summary_only_history(self):
        db = self.index()
        db.executescript("""
            CREATE TABLE embeddings_queue(seq_id INTEGER, topic TEXT, id TEXT, operation INTEGER);
            INSERT INTO embeddings_queue VALUES(1,'persistent://default/default/c','random',0),
                                               (2,'persistent://default/default/c','random',3);
        """)
        self.write(self.fact("kept"))
        log = [dict(summary=dict(consolidation=dict(vectors_removed_count=1)))]
        (self.root / "memory_changelog.json").write_text(json.dumps(log), encoding="utf8")
        self.assertEqual(importer.preview(*self.args)["counts"]["eligible"], 1)
        self.m._cfg["legacy_vector_authoritative"] = True
        self.assertEqual(importer.preview(*self.args)["counts"]["eligible"], 0)
        with db:
            db.execute("INSERT INTO embeddings_queue VALUES(3,'persistent://default/default/c','random',2)")
        self.assertEqual(importer.preview(*self.args)["counts"]["eligible"], 1)

    def test_rolled_back_removal_does_not_establish_policy(self):
        self.index()
        self.write(self.fact("old"))
        log = [dict(rolled_back=True, summary=dict(consolidation=dict(vectors_removed_count=1)),
                    rollback_data=dict(consolidation=dict(vectors_removed=["old"])))]
        (self.root / "memory_changelog.json").write_text(json.dumps(log), encoding="utf8")
        self.assertEqual(importer.stage(*self.args, self.gen)["counts"]["eligible"], 1)
        self.assertTrue(recall.select(self.activate(), "old"))

    def test_shadow_recall_and_withdrawal(self):
        good = self.fact("cobalt", pinned=True)
        lost = self.fact("ochre")
        lost["evidence"] = []
        self.write(good, lost, self.fact("pearl", archived=True), self.fact("lilac"),
                   LongTermFact("magenta", id="manual").to_dict())
        self.m.day_store.add_summary("2091-01-01", "Unsplit draft")
        log = [dict(rollback_data=dict(consolidation=dict(vectors_removed=["lilac"])))]
        (self.root / "memory_changelog.json").write_text(json.dumps(log), encoding="utf8")
        before = self.path.read_bytes()
        plan = importer.preview(*self.args)
        self.assertFalse(self.target.exists())
        result = importer.stage(*self.args, self.gen)
        self.assertEqual(result["digest"], plan["digest"])
        self.assertTrue(result["ready"])
        self.assertEqual(result["counts"]["eligible"], 3)
        again = importer.stage(*self.args, self.gen)
        self.assertTrue(again["reused"])
        self.assertEqual(result["staged_digest"], again["staged_digest"])
        self.assertEqual(self.reg.inspect(), self.old)
        self.assertEqual(before, self.path.read_bytes())
        m = self.activate()
        self.assertEqual({f.id for f in visibility.authorized(m, active=True)}, {"cobalt", "manual", "ochre"})
        self.assertEqual(m.day_store.get_all()[0]["summary"], "Unsplit draft")
        f, = recall.select(m, "cobalt")
        self.assertTrue(f.pinned)
        self.assertEqual(f.evidence, good["evidence"])
        self.assertFalse(m.facts.get_by_id("ochre").evidence)
        self.assertTrue(m.facts.get_by_id("lilac").archived)
        self.policy.restrict("single", good["evidence"][0]["id"], "no_record")
        self.assertFalse(recall.select(m, "cobalt"))
        self.assertFalse(recall.select(m, "ochre"))
        with self.assertRaises(StaleEngine):
            importer.stage(*self.args, self.gen)

    def test_denial_and_source_drift(self):
        row = self.fact("marble")
        self.write(row)
        preview = importer.preview(*self.args)
        self.policy.restrict("single", row["evidence"][0]["id"], "no_record")
        self.write(row)
        staged = importer.stage(*self.args, self.gen)
        self.assertNotEqual(preview["digest"], staged["digest"])
        self.assertEqual(staged["counts"]["denied"], 1)
        self.assertFalse(recall.select(self.activate(), "marble"))

    def test_inherit_without_chat_lookup_only_active_legacy_facts(self):
        def old(key, **kw):
            return LongTermFact(key, id=key, source="auto", is_manual=False, **kw).to_dict()

        row = old("talc", curation_protected=True)
        self.write(row, old("limestone", archived=True, archive_reason="archived"),
                   old("mica", expires_at=1), old("beryl", evidence=[{}]),
                   old("flint", archived=True, archive_reason="source_changed"),
                   old("salt", versions=[dict(source_changed=True)]), old("chalk"))
        log = [dict(rollback_data=dict(consolidation=dict(vectors_removed=["chalk"])))]
        (self.root / "memory_changelog.json").write_text(json.dumps(log), encoding="utf8")
        with patch.object(visibility, "_verify_stream", side_effect=AssertionError):
            report = importer.stage(*self.args, self.gen)
            self.assertEqual(report["counts"]["inherited"], 1)
            m = self.activate()
            self.assertEqual(m.facts.get_by_id("chalk").archive_reason, "forgotten")
            f, = recall.select(m, "talc")
            self.assertTrue(visibility.is_legacy_inherited(f))
            self.assertEqual(f.to_dict(), row)
            self.assertEqual([x.id for x in visibility.authorized(m, history=True)], ["talc"])
            self.assertEqual(queries.timeline(m, "talc")["visible_ids"], ["talc"])
        self.assertFalse(visibility.is_legacy_inherited(m.facts.get_by_id("talc")))
        self.assertTrue(m.facts.update("talc", content="rewritten"))
        self.assertFalse(recall.select(m, "rewritten"))

    def test_inheritance_bound_to_generation_and_policy_version(self):
        self.write(LongTermFact("onyx", id="onyx", source="auto", is_manual=False).to_dict())
        importer.stage(*self.args, self.gen)
        m = self.activate()
        self.assertTrue(recall.select(m, "onyx"))
        with m.facts.transaction() as db:
            db.execute("UPDATE v3_legacy_inheritance SET generation=?", ("a"*32,))
        self.assertFalse(recall.select(m, "onyx"))
        with m.facts.transaction() as db:
            db.execute("UPDATE v3_legacy_inheritance SET generation=?", (self.gen,))
        self.assertTrue(recall.select(m, "onyx"))
        with patch.object(self.policy, "_withdraw"):
            self.policy.restrict("single", 9, "no_record")
        self.assertFalse(recall.select(m, "onyx"))

    def test_corrupt_evidence_and_epoch_change(self):
        from src.memory.source_guard import revoke
        row = LongTermFact("calcite", id="calcite", source="auto", is_manual=False).to_dict()
        self.write(row, dict(row, id="broken", evidence=42), dict(row, id="null", evidence=None),
                   dict(row, id="empty", evidence=[None]), dict(row, id="invalid", expires_at="invalid"))
        importer.stage(*self.args, self.gen)
        m = self.activate()
        self.assertEqual([f.id for f in visibility.authorized(m)], ["calcite"])
        revoke(self.root)
        self.assertFalse(recall.select(m, "calcite"))

    def test_legacy_slice_and_missing_message(self):
        row = self.fact("amber quartz")
        row["evidence"][0].update(start_char=0, end_char=5)
        missing = self.fact("mica")
        missing["evidence"][0]["id"] = 999
        forged = self.fact("slate")
        forged["evidence"][0].update(start_char=0, end_char=5, content_hash=message_hash("other"))
        self.write(row, missing, forged)
        importer.stage(*self.args, self.gen)
        m = self.activate()
        self.assertEqual(queries.timeline(m, "amber")["visible_ids"], [])
        self.assertEqual(queries.timeline(m, "amber quartz")["visible_ids"], ["amber quartz"])
        self.assertEqual(m.facts.get_by_id("amber quartz").evidence[0]["quote_hash"], message_hash("amber"))
        self.assertEqual(m.facts.get_by_id("mica").evidence, missing["evidence"])
        self.assertFalse(recall.select(m, "mica"))
        self.assertFalse(recall.select(m, "slate"))

    def test_returned_generation_and_card_baseline(self):
        self.write(self.fact("original"))
        generation = "a"*32
        root = self.root / "memory_legacy" / generation
        root.mkdir(parents=True)
        (root / ".legacy-instance").write_bytes(self.old.profile_instance.encode())
        (root / self.path.name).write_text(json.dumps({"facts": [self.fact("returned")]}), encoding="utf8")
        self.reg.activate(self.old, "classic", generation)
        m = self.manager()
        light = NS(engine_registry=self.reg, engine_version=m.engine_version, _profile_id="fixture",
                   _storage_root=str(self.root), _cfg=m._cfg)
        card = dict(user_portrait=dict(content="Pattern draft"), persona_evolved=dict(base_prompt="Draft"))
        path = self.root.with_suffix(".json")
        before = importer.preview(self.app, self.session, light)
        path.write_text(json.dumps(card), encoding="utf8")
        after = importer.preview(self.app, self.session, light)
        self.assertNotEqual(before["digest"], after["digest"])
        self.assertEqual(importer.stage(self.app, self.session, m, self.gen)["digest"], after["digest"])
        self.reg.activate(m.engine_version, "v3", self.gen)
        active = self.manager()
        self.assertEqual([f.id for f in active.facts.get_all()], ["returned"])
        self.assertEqual(cognition.effective(active, card)["user_portrait"]["content"], "Pattern draft")
        self.assertEqual(cognition.effective(active, card)["persona_evolved"]["base_prompt"], "Draft")
        self.assertEqual(json.loads(path.read_bytes()), card)

    def test_stale_draft_and_receipt_tamper(self):
        self.m.day_store.add_summary("2092-01-01", "Draft")
        self.write()
        self.policy.restrict("single", 7, "no_record")
        importer.stage(*self.args, self.gen)
        receipt, = (self.app.state.memory_snapshot_root / "transfer").iterdir()
        receipt.write_bytes(b"invalid")
        with self.assertRaises(StaleEngine):
            importer.stage(*self.args, self.gen)
        self.assertFalse(self.activate().day_store.get_all())

    def test_old_turns_sealed_new_turn_scheduled(self):
        self.write(self.fact("ochre"))
        importer.stage(*self.args, self.gen)
        m = self.activate()
        def prepare():
            with m.facts.transaction() as db:
                return scheduler.prepare(db, self.session, self.app, {}, config={}, reason="manual", now=100)
        self.assertIsNone(prepare())
        self.fact("azure")
        work = prepare()
        self.assertIn("azure", str(work))
        self.assertNotIn("ochre", str(work))

    def test_group_audience_and_later_revocation(self):
        from src.core.group_manager import GroupManager
        groups = GroupManager(storage_root=self.root.parents[1])
        gid = groups.create_group("Minerals", [dict(profile_id=k, name=k)
                                               for k in ("fixture", "second")])["group_id"]
        chat = groups.get_conversation_store(gid)
        self.addCleanup(chat.close)
        ledger = TurnLedger(chat)
        stream = "group:" + gid
        facts = []
        for audience, text in ((self.turns.instance, "basalt"), ("d"*32, "granite")):
            turn = ledger.accept(stream, [audience], text, {"text": text})
            mid = chat.append("user", text, turn=turn)
            turn.finish("completed")
            ref = dict(source=stream, id=mid, speaker_role="user", content_hash=message_hash(text),
                       timestamp=chat.get_memory_source_message(mid)["timestamp"])
            facts.append(LongTermFact(text, id=text, source="auto", is_manual=False, evidence=[ref]).to_dict())
        self.write(*facts)
        importer.stage(*self.args, self.gen)
        m = self.activate()
        self.assertEqual([f.id for f in visibility.authorized(m)], ["basalt"])
        self.policy.revoke_group(gid)
        self.assertFalse(recall.select(m, "basalt"))

    def test_role_change_during_write_rejects_shadow(self):
        self.write(self.fact("zircon"))
        write = importer._write

        def changed(*args):
            write(*args)
            self.write()

        with patch.object(importer, "_write", changed):
            with self.assertRaises(StaleEngine):
                importer.stage(*self.args, self.gen)
        self.assertFalse(self.target.exists())

    def test_ambiguous_manual_and_malformed_removal_never_grant_access(self):
        self.write(dict(id="unknown", content="jasper"), self.fact("jade"))
        log = [dict(rolled_back="false", rollback_data=dict(consolidation=dict(vectors_removed=["jade"])))]
        path = self.root / "memory_changelog.json"
        path.write_text(json.dumps(log), encoding="utf8")
        with self.assertRaises(ValueError):
            importer.stage(*self.args, self.gen)
        log[0]["rolled_back"] = True
        path.write_text(json.dumps(log), encoding="utf8")
        importer.stage(*self.args, self.gen)
        m = self.activate()
        self.assertEqual([f.id for f in visibility.authorized(m)], ["jade"])
        self.assertNotEqual(m.facts.get_by_id("unknown").source, "manual")

    def test_failure_never_publishes_and_duplicate_ids_rejected(self):
        row = self.fact("copper")
        self.write(row, row)
        with self.assertRaises(ValueError):
            importer.stage(*self.args, self.gen)
        self.write(row)
        with patch.object(importer.store, "save_facts", side_effect=OSError):
            with self.assertRaises(OSError):
                importer.stage(*self.args, self.gen)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.reg.inspect(), self.old)
        importer.stage(*self.args, self.gen)
        self.write()
        with self.assertRaises(StaleEngine):
            importer.stage(*self.args, self.gen)
