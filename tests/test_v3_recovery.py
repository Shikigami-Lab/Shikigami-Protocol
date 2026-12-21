"""R14. Local synthetic SQLite stores, no runtime, model, or server."""
from contextlib import closing, contextmanager
from dataclasses import replace
import errno
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from src.agent.growth_store import Journal
from src.agent.link_store import LinkStore
from src.agent.workspace import WorkspaceStore
from src.memory.engine import EngineRegistry
from src.memory.long_term_store import LongTermStore
from src.memory.recovery import FrozenSources, RecoveryError, RecoveryStore
from src.memory.v3.budget import BudgetDenied, BudgetLedger, Call, Limits, Rates


class LegacyVectorIntegrity(unittest.TestCase):
    def test_old_chroma_reference_requires_matching_collection_and_no_other_errors(self):
        from src.memory.recovery import _inspect
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE collections(id TEXT PRIMARY KEY);
                CREATE TABLE segments(collection TEXT REFERENCES collection(id));
                CREATE TABLE other(owner TEXT REFERENCES collections(id));
                INSERT INTO segments VALUES ('a');
            """)
            with self.assertRaises(RecoveryError):
                _inspect(db, 'vectors')
            db.execute("INSERT INTO collections VALUES ('a')")
            self.assertEqual(_inspect(db, 'vectors')['rows']['segments'], 1)
            with self.assertRaises(RecoveryError):
                _inspect(db, 'history')
            db.execute("INSERT INTO other VALUES ('b')")
            with self.assertRaises(RecoveryError):
                _inspect(db, 'vectors')


def rows(path, query):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        return db.execute(query).fetchall()


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.vault = self.root / 'vault'
        self.vault.mkdir(mode=0o700)
        self.live = self.root / 'live'
        self.live.mkdir()
        self.registry = EngineRegistry(self.live, 'p1', legacy_v2=True)
        chat = self.live / 'chat_records.db'
        self.writer = sqlite3.connect(chat)
        self.addCleanup(self.writer.close)
        self.writer.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA wal_autocheckpoint=0;
            CREATE TABLE messages(id INTEGER PRIMARY KEY, allowed INTEGER);
            PRAGMA wal_checkpoint(TRUNCATE);
            INSERT INTO messages VALUES(11,1),(12,0);
        """)
        self.version = self.registry.ensure()
        self.dbs = dict(control=self.registry.path, chat=chat,
                         links=self.live / 'links.sqlite3', growth=self.live / 'growth.sqlite3',
                         versions=self.live / 'workspaces' / 'versions.sqlite3',
                         budget=self.live / 'budget.db')
        with closing(sqlite3.connect(self.dbs['budget'])) as db, db:
            db.executescript("""
                CREATE TABLE attempts(profile_id TEXT, state TEXT, reserved_cost INT);
                INSERT INTO attempts VALUES('p1','unknown',3),('p2','sending',2);
            """)
        self.files = {}
        for role in ('config card avatar overrides portrait persona changelog facts vectors timeline '
                     'diary commitments todos reminders tasks permissions withdrawals receipts').split():
            self.files[role] = self.live / (role + '.json')
            ids = [12] if role == 'withdrawals' else [11]
            self.files[role].write_text(json.dumps({role: ids}), encoding='utf8')
        self.card = dict(profile_id='p1', display_name='P1', base_prompt='', style_constraint='',
                         memory_config={'enabled': True}, user_portrait={'content': ''},
                         persona_evolved={'enabled': False}, engine_overrides={})
        self.files['card'].write_text(json.dumps(self.card), encoding='utf8')
        self.files['todos'].write_bytes(b'[{"id":"t1","content":"Sort tiles"}]')
        self.files['changelog'].write_bytes(b'[]')
        LongTermStore(str(self.live)).add('The tile is blue.')
        self.files['facts'] = self.live / 'long_term_facts.json'
        self.ws = WorkspaceStore(self.dbs['versions'].parent)
        self.projects = Journal(self.dbs['growth'], 'project')
        with closing(LinkStore(self.dbs['links'])) as links:
            for pid in ('p1', 'p2'):
                run = 'r' + pid
                links.begin_run(run, pid, 's' + pid)
                links.finish_run(run, 'completed')
                self.projects.save(pid, dict(state='paused', id='task'))
                Journal(self.dbs['growth'], 'skill').save(pid, dict(
                    state='verified', uses=[dict(applied=True, run=run)]))
                with closing(sqlite3.connect(self.dbs['links'])) as db, db:
                    db.execute("INSERT INTO events VALUES(?,1,NULL,'{}')", (run,))
                with closing(sqlite3.connect(self.dbs['versions'])) as db, db:
                    db.execute("INSERT INTO snapshots VALUES(?,?,?,1,2,'{}')", (pid, pid, run))
                    db.execute("INSERT INTO files VALUES(?,'a',1,2,?)", (pid, pid.encode()))
        self.grant = self.ws.policy.create('p1', self.version.profile_instance, 'job', {'n': 1})
        self.managed = 'managed.' + self.grant.file_id
        self.files[self.managed] = self.ws.policy.root / (self.grant.file_id + '.json')
        self.lock = threading.Lock()
        self.revision = 'rev1'
        self.key = secrets.token_bytes(32)
        self.store = RecoveryStore(self.vault, self.key, freeze=self.freeze, verify=self.verify)

    @contextmanager
    def freeze(self, expected):
        with self.lock:
            yield FrozenSources(self.dbs, self.files, lambda: self.revision, 'profile', True)

    def verify(self, paths, expected):
        self.assertEqual(self.version, expected)
        self.assertTrue(all(self.vault in path.parents for path in paths.values()))
        journal = rows(paths['growth'], 'SELECT kind,payload FROM journal')
        data = {kind: json.loads(body) for kind, body in journal}
        denied = json.loads(paths['withdrawals'].read_bytes())['withdrawals']
        permitted = json.loads(paths['permissions'].read_bytes())['permissions']
        messages = rows(paths['chat'], 'SELECT id,allowed FROM messages ORDER BY id')
        visible = [mid for mid, allowed in messages if allowed and mid in permitted and mid not in denied]
        return dict(
            known_query=visible == [11],
            denied=(12, 0) in messages and 12 in denied and 12 not in visible,
            applied_skills=data['skill']['uses'][0]['applied'],
            paused_projects=data['project']['state'] == 'paused',
            file_versions=rows(paths['versions'], 'SELECT data FROM files') == [(b'p1',)],
            visible_vectors=json.loads(paths['vectors'].read_bytes()) == {'vectors': visible},
        )

    def test_restore_does_not_replace_live_profile_retirement_fences(self):
        with closing(sqlite3.connect(self.dbs["versions"])) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS retired_workspace_instances(key TEXT PRIMARY KEY)")
            db.execute("INSERT INTO retired_workspace_instances VALUES('retired')")
        point = self.store.create(self.version)
        copy = self.store.rehearse(point, self.version)
        query = "SELECT key FROM retired_workspace_instances"
        self.assertEqual(rows(copy["versions"], query), [])
        self.assertEqual(rows(self.dbs["versions"], query), [("retired",)])

    def test_switch_waits_for_interrupted_file_transfer(self):
        from src.memory.v3.commitments import Commitments
        Commitments(self.live, self.ws)
        with closing(sqlite3.connect(self.dbs["versions"])) as db, db:
            db.execute("INSERT INTO commitment_transfers VALUES(?,?,?,?,?,?,?,?,?)",
                       ("task","p1",self.version.profile_instance,"file","path","digest","{}",0,1))
        with self.assertRaisesRegex(RecoveryError, "Pending commitment transfer"):
            self.store.create(self.version)

    def test_new_receipts_and_mandates_never_include_other_profile(self):
        from src.memory.v3.commitments import Commitments
        service = Commitments(self.live, self.ws)
        with closing(sqlite3.connect(self.dbs["links"])) as links, links, \
                closing(sqlite3.connect(self.dbs["growth"])) as growth, growth:
            for pid in ("p1", "p2"):
                links.execute("INSERT INTO discovery_clock VALUES(?,?)", ("r" + pid, 900))
                growth.execute("INSERT INTO skill_receipt VALUES(?,?,?,?)", (pid,"s","r","{}"))
                growth.execute("INSERT INTO project_output VALUES(?,?,?,?,?)", (pid,"p","item.md","r","d"))
                service.apply(pid,self.version.profile_instance,
                    dict(op="propose_tracking", title="Patterns",topic="Tiles",instruction="Record tiles",
                         fields=["label"], quote="Catalog notes", evidence=["r1"],
                         operation_id="proposal-"+pid,source_id="source-"+pid))
        point = self.store.create(self.version)
        copy = self.store.rehearse(point, self.version)
        self.assertEqual(rows(copy["links"],"SELECT run_id FROM discovery_clock"), [("rp1",)])
        self.assertEqual(rows(copy["growth"],"SELECT profile FROM skill_receipt"), [("p1",)])
        self.assertEqual(rows(copy["growth"],"SELECT profile FROM project_output"), [("p1",)])
        self.assertEqual(rows(copy["versions"],"SELECT profile FROM commitments"), [("p1",)])

    def test_wal_and_scoped_restore(self):
        self.assertGreater(Path(str(self.dbs['chat']) + '-wal').stat().st_size, 32)
        point = self.store.create(self.version)
        package = self.vault / point.point_id
        manifest = json.loads((package / 'manifest.json').read_bytes())
        self.assertEqual(manifest['version'], self.version.token())
        self.assertTrue(manifest['verified_at'])
        self.assertEqual(manifest['components']['chat']['rows']['messages'], 2)
        self.assertEqual(manifest['components']['growth']['rows']['journal'], 2)
        self.assertNotIn(str(self.live), str(manifest))
        paths = self.store.rehearse(point, self.version)
        self.assertEqual(paths['instance'], paths['control'].with_name('.memory-instance'))
        self.assertEqual(paths['epoch'], paths['control'].with_name('.memory-epoch.sqlite3'))
        self.assertEqual(EngineRegistry(paths['control'].parent, 'p1').inspect(), self.version)
        self.assertEqual(manifest['components']['epoch']['rows']['epoch_guard'], 1)
        self.assertEqual(paths['facts'].read_bytes(), self.files['facts'].read_bytes())
        self.assertEqual(rows(paths['links'], 'SELECT run_id FROM events'), [('rp1',)])
        self.assertEqual(rows(paths['links'], 'SELECT profile_id FROM profiles'), [('p1',)])
        self.assertEqual(rows(paths['budget'], 'SELECT * FROM attempts'), [('p1', 'unknown', 3)])
        self.assertEqual(paths[self.managed].read_bytes(), self.files[self.managed].read_bytes())
        self.assertNotEqual(paths, self.store.rehearse(point, self.version))
        with self.store.switch_guard(point, self.version):
            self.assertTrue(self.lock.locked())
        self.assertFalse(self.lock.locked())

    def test_new_other_profile_and_current_barriers_are_never_replaced(self):
        point = self.store.create(self.version)
        self.projects.save('p2', dict(state='active', id='new'))
        self.ws.policy.revoke(self.grant)
        self.files['withdrawals'].write_bytes(b'{"withdrawals":[11,12]}')
        with closing(sqlite3.connect(self.dbs['budget'])) as db, db:
            db.execute("INSERT INTO attempts VALUES('p1','reserved',7)")
        self.store.rehearse(point, self.version)
        self.assertBlocked(point)
        self.assertEqual(self.projects.get('p2', 'new')['state'], 'active')
        self.assertEqual(rows(self.dbs['budget'], 'SELECT sum(reserved_cost) FROM attempts'), [(12,)])
        self.assertEqual(rows(self.dbs['versions'], 'SELECT revoked FROM managed_files'), [(1,)])
        self.assertEqual(json.loads(self.files['withdrawals'].read_bytes())['withdrawals'], [11, 12])

    def _ledger(self):
        self.dbs['budget'] = self.live / 'costs.sqlite3'
        return BudgetLedger(self.dbs['budget'], Limits(global_calls=3), day=lambda: '2031-01-01')

    def test_embedding_batch_keys_are_scoped_in_recovery(self):
        ledger = self._ledger()
        for pid in ('p1','p2'):
            call = Call(pid, 'example', 'vector_index', 'offline', 3, 0, Rates(2,0),
                        vector_key='probe')
            ledger.reserve(call, 'synthetic', vector=True)
            ledger.start(call.attempt_id)
            ledger.unknown(call.attempt_id, 'missing_usage', 1)
        point = self.store.create(self.version)
        restored = self.store.rehearse(point, self.version)
        self.assertEqual(rows(restored["budget"],"SELECT profile_id FROM vector_attempts"),[("p1",)])

    def test_budget_ledger_scoped_drill_keeps_current_reservations(self):
        ledger = self._ledger()
        first = Call('p1', 'j', 'probe', 'offline', 5, 2, Rates(2, 3))
        ledger.reserve(first, 'synthetic')
        ledger.start(first.attempt_id)
        ledger.unknown(first.attempt_id, 'timeout', 1)
        ledger.reserve(replace(first, profile_id='p2', attempt_id='second'), 'synthetic')
        ledger.start('second')
        point = self.store.create(self.version)
        frozen_marker = ledger.marker.read_bytes()
        self.assertEqual(int(frozen_marker[16:32], 16), 2)
        with self.store.switch_guard(point, self.version):
            self.assertTrue(self.lock.locked())
        ledger.reserve(replace(first, attempt_id='third'), 'synthetic')
        ledger.start('third')
        before = ledger.rows()
        paths = self.store.rehearse(point, self.version)
        self.assertEqual(paths['budget_marker'].read_bytes(), frozen_marker)
        self.assertEqual(int(ledger.marker.read_bytes()[16:32], 16), 3)
        restored = BudgetLedger(paths['budget'], Limits())
        self.assertEqual(restored.rows(), [before[0]])
        self.assertEqual((before[0]['state'], before[0]['reserved_cost']), ('unknown', 16))
        self.assertBlocked(point)
        self.assertEqual(ledger.rows(), before)
        with self.assertRaises(BudgetDenied):
            ledger.reserve(replace(first, attempt_id='fourth'), 'synthetic')

    def test_budget_marker_missing_mismatched_or_used_empty(self):
        ledger = self._ledger()
        marker = ledger.marker.read_bytes()
        point = self.store.create(self.version)
        paths = self.store.rehearse(point, self.version)
        self.assertEqual(BudgetLedger(paths['budget'], Limits()).rows(), [])
        ledger.marker.unlink()
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)
        self.assertFalse(ledger.marker.exists())
        for bad in (marker + b'+', marker + b'?'):
            with self.subTest(length=len(bad)):
                ledger.marker.write_bytes(bad)
                with self.assertRaises(RecoveryError):
                    self.store.create(self.version)
                self.assertBlocked(point)
        ledger.marker.write_bytes(marker)
        (self.vault / point.point_id / 'budget.db.initialized').unlink()
        self.assertBlocked(point)
        ledger.reserve(Call('p1', 'j', 'probe', 'offline', 5, 2, Rates(2, 3)), 'synthetic')
        ledger.marker.write_bytes(b'0' * 32)
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)

    def test_budget_identity_table_requires_matching_marker(self):
        marker = self.live / 'budget.db.initialized'
        marker.write_bytes(b'a' * 32 + b'+')
        with closing(sqlite3.connect(self.dbs['budget'])) as db, db:
            db.execute('CREATE TABLE ledger_identity(id BLOB PRIMARY KEY)')
            db.execute('INSERT INTO ledger_identity VALUES(?)', (b'a' * 32,))
        point = self.store.create(self.version)
        paths = self.store.rehearse(point, self.version)
        self.assertEqual(rows(paths['budget'], 'SELECT id FROM ledger_identity'), [(b'a' * 32,)])
        self.assertEqual(paths['budget_marker'].read_bytes(), marker.read_bytes())
        marker.write_bytes(b'b' * 32 + b'+')
        self.assertBlocked(point)
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)

    def test_budget_rejects_older_nonempty_ledger_at_new_dispatch_watermark(self):
        ledger = self._ledger()
        first = Call('p1', 'j', 'probe', 'offline', 5, 2, Rates(2, 3))
        ledger.reserve(first, 'synthetic')
        ledger.start(first.attempt_id)
        ledger.unknown(first.attempt_id, 'timeout', 1)
        old = self.live / 'older.sqlite3'
        with closing(sqlite3.connect(ledger.path)) as src, closing(sqlite3.connect(old)) as dst:
            src.backup(dst)
        ledger.reserve(replace(first, attempt_id='second'), 'synthetic')
        ledger.start('second')
        old.with_name(old.name + '.initialized').write_bytes(ledger.marker.read_bytes())
        with patch.dict(self.dbs, {'budget': old}), self.assertRaises(RecoveryError):
            self.store.create(self.version)
        self.assertEqual(len(ledger.rows()), 2)

    def test_budget_dispatch_flag_must_agree_with_sequence_even_when_nonempty(self):
        ledger = self._ledger()
        request = Call('p1', 'j', 'probe', 'offline', 5, 2, Rates(2, 3))
        ledger.reserve(request, 'synthetic')
        for sent in (False, True):
            if sent:
                ledger.start(request.attempt_id)
            raw = ledger.marker.read_bytes()
            ledger.marker.write_bytes(raw[:-1] if sent else raw + b'+')
            with self.subTest(sent=sent), self.assertRaises(RecoveryError):
                self.store.create(self.version)
            ledger.marker.write_bytes(raw)

    def test_budget_only_other_profile_sent_preserves_scoped_empty_evidence(self):
        ledger = self._ledger()
        request = Call('p2', 'j', 'probe', 'offline', 5, 2, Rates(2, 3))
        ledger.reserve(request, 'synthetic')
        ledger.start(request.attempt_id)
        ledger.unknown(request.attempt_id, 'timeout', 1)
        current = ledger.marker.read_bytes()
        self.assertTrue(current.endswith(b'+'))
        point = self.store.create(self.version)
        paths = self.store.rehearse(point, self.version)
        self.assertEqual(rows(paths['budget'], 'SELECT * FROM attempts'), [])
        self.assertEqual(rows(paths['budget'], 'SELECT id FROM ledger_identity'), [(current[:32],)])
        self.assertEqual(paths['budget_marker'].read_bytes(), current)
        with self.assertRaises(BudgetDenied):
            BudgetLedger(paths['budget'], Limits())
        with self.store.switch_guard(point, self.version):
            self.assertTrue(self.lock.locked())
        self.assertEqual([r['profile_id'] for r in ledger.rows()], ['p2'])
        ledger.marker.write_bytes(current[:-1])
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)
        self.assertBlocked(point)
        ledger.marker.write_bytes(current)
        with closing(sqlite3.connect(ledger.path)) as db, db:
            db.execute('DELETE FROM attempts')
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)

    def test_legacy_budget_rejects_orphan_marker(self):
        self.dbs['budget'].with_name('budget.db.initialized').write_bytes(b'1' * 32)
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)

    def assertBlocked(self, point):
        with self.assertRaises(RecoveryError):
            with self.store.switch_guard(point, self.version):
                self.fail('invalid recovery point admitted')
        self.assertFalse(self.lock.locked())
        self.assertEqual(self.registry.inspect(), self.version)

    def test_required_inventory_and_missing_shared_database(self):
        for role in ('links', 'growth', 'versions', 'budget', 'withdrawals', self.managed):
            with self.subTest(role=role):
                mapping = self.dbs if role in self.dbs else self.files
                with patch.dict(mapping):
                    del mapping[role]
                    with self.assertRaises(RecoveryError):
                        self.store.create(self.version)
        self.dbs['growth'].unlink()
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)
        self.assertFalse(self.dbs['growth'].exists())

    def test_broken_input_and_wrong_file_version(self):
        original = self.files[self.managed].read_bytes()
        self.files[self.managed].write_bytes(b'{}')
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)
        self.files[self.managed].write_bytes(original)
        self.dbs['growth'].write_bytes(b'broken')
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)

    def test_tamper_and_binding(self):
        point = self.store.create(self.version)
        package = self.vault / point.point_id
        for invalid in (replace(point, signature='0' * 64), replace(point, point_id='../live')):
            self.assertBlocked(invalid)
        with self.assertRaises(RecoveryError):
            self.store.rehearse(point, replace(self.version, epoch=9))
        for name in ('growth.db', 'config.bin', 'manifest.json'):
            with self.subTest(name=name):
                item = package / name
                original = item.read_bytes()
                item.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                self.assertBlocked(point)
                item.write_bytes(original)
        (package / 'chat_records.db-wal').write_bytes(b'injected')
        self.assertBlocked(point)

    def test_path_alias_and_unknown_shared_schema_fail_closed(self):
        alias = self.live / 'alias'
        os.link(self.files['avatar'], alias)
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)
        alias.unlink()
        with closing(sqlite3.connect(self.dbs['growth'])) as db:
            db.execute('CREATE TABLE unexpected(other_profile TEXT)')
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)

    def test_failed_writes_and_unverified_drill_never_issue_a_manifest(self):
        with patch('src.memory.recovery.os.fsync', side_effect=OSError(errno.ENOSPC, 'full')):
            with self.assertRaises(RecoveryError):
                self.store.create(self.version)
        self.files['vectors'].write_bytes(b'{"vectors":[12]}')
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)
        self.assertFalse(list(self.vault.glob('*/manifest.json')))
        self.assertFalse(self.lock.locked())

    def test_uncooperative_writer_and_expired_fence(self):
        def mutate(paths, expected):
            with self.writer:
                self.writer.execute('INSERT INTO messages VALUES(13,1)')
            return self.verify(paths, expected)

        bad = RecoveryStore(self.vault, self.key, freeze=self.freeze, verify=mutate)
        with self.assertRaises(RecoveryError):
            bad.create(self.version)
        with self.writer:
            self.writer.execute('DELETE FROM messages WHERE id=13')
        point = self.store.create(self.version)
        self.revision = 'rev2'
        self.assertBlocked(point)

    def test_interrupted_pointer_transaction_and_retry(self):
        point = self.store.create(self.version)
        with self.assertRaises(InterruptedError):
            with self.store.switch_guard(point, self.version):
                with self.registry.transaction(self.version) as db:
                    db.execute('UPDATE engine_pointer SET epoch=epoch+1')
                    raise InterruptedError
        self.assertEqual(EngineRegistry(self.live, 'p1').inspect(), self.version)
        self.assertFalse(self.lock.locked())
        with self.store.switch_guard(point, self.version):
            updated = self.registry.activate(self.version, 'v3', 'a' * 32)
        self.assertEqual(self.registry.inspect(), updated)
        self.assertEqual(updated.epoch, self.version.epoch + 1)
        self.version = updated
        self.assertBlocked(point)
        fresh = self.store.create(updated)
        with self.store.switch_guard(fresh, updated):
            back = self.registry.activate(updated, 'v2', 'legacy')
        self.assertEqual((back.engine, back.epoch), ('v2', 2))
        self.assertEqual(self.registry.inspect(), back)
        self.assertEqual(rows(self.registry.fence, 'SELECT epoch FROM epoch_guard'), [(2,)])

    def test_cross_profile_parent_is_not_a_valid_dependency(self):
        with closing(sqlite3.connect(self.dbs['links'])) as db, db:
            db.execute("UPDATE runs SET parent_run_id='rp2' WHERE run_id='rp1'")
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)

    def test_package_changed_during_switch_probe(self):
        point = self.store.create(self.version)

        def inject(paths, expected):
            (self.vault / point.point_id / 'config.bin').write_bytes(b'changed')
            return self.verify(paths, expected)

        self.store = RecoveryStore(self.vault, self.key, freeze=self.freeze, verify=inject)
        self.assertBlocked(point)

    def test_wal_only_commit_after_verification_blocks_switch(self):
        point = self.store.create(self.version)
        with self.writer:
            self.writer.execute('INSERT INTO messages VALUES(14,0)')
        self.assertBlocked(point)

    def test_wrong_inventory_and_incomplete_probes(self):
        other = self.live / 'other.bin'
        with closing(sqlite3.connect(other)) as db:
            db.execute('CREATE TABLE extra(id)')
        with patch.dict(self.files, {'extra': other}):
            with self.assertRaises(RecoveryError):
                self.store.create(self.version)
        with patch.dict(self.files, {'../unsafe': self.files['config']}):
            with self.assertRaises(RecoveryError):
                self.store.create(self.version)
        incomplete = RecoveryStore(self.vault, self.key, freeze=self.freeze,
                                   verify=lambda *_: {'known_query': True})
        with self.assertRaises(RecoveryError):
            incomplete.create(self.version)

    def test_mismatched_legacy_setting_and_mislabeled_database(self):
        @contextmanager
        def freeze(expected):
            with self.freeze(expected) as source:
                yield replace(source, memory_v2_enabled=False)

        inconsistent = RecoveryStore(self.vault, self.key, freeze=freeze, verify=self.verify)
        with self.assertRaises(RecoveryError):
            inconsistent.create(self.version)
        with patch.dict(self.files, {'config': self.dbs['budget']}):
            with self.assertRaises(RecoveryError):
                self.store.create(self.version)

    def test_truncated_structured_inputs_rejected_before_signing(self):
        for role in ('facts', 'card', 'config', 'todos', 'changelog', 'permissions'):
            with self.subTest(role=role):
                path = self.files[role]
                original = path.read_bytes()
                path.write_bytes(original[:-1])
                with self.assertRaises(RecoveryError):
                    self.store.create(self.version)
                path.write_bytes(original)
        self.assertFalse(list(self.vault.glob('*/manifest.json')))

    def test_valid_json_with_invalid_card_or_fact_shape(self):
        row = dict(id='f1', content='Blue.')
        invalid = [
            ('card', dict(self.card, profile_id='p2')),
            ('card', dict(self.card, user_portrait=[])),
            ('card', dict(self.card, base_prompt=1)),
            ('facts', {}),
            ('facts', dict(facts=[row, row])),
            ('facts', dict(facts=[dict(row, content=[])])),
            ('facts', dict(facts=[], source_cursors={'s': -1})),
            ('facts', dict(facts=[], source_offsets={'s': {}})),
            ('facts', dict(facts=[], curation={'extraction': {'pending': []}})),
        ]
        for role, value in invalid:
            with self.subTest(role=role, value=value):
                path = self.files[role]
                original = path.read_bytes()
                path.write_text(json.dumps(value), encoding='utf8')
                with self.assertRaises(RecoveryError):
                    self.store.create(self.version)
                path.write_bytes(original)

    def _write_pending(self, refs):
        data = json.loads(self.files['facts'].read_bytes())
        data['curation'] = {'extraction': {'pending': {'q': {'sources': refs}}}}
        self.files['facts'].write_text(json.dumps(data), encoding='utf8')

    def test_unlocated_pending_gap_never_signed(self):
        self._write_pending([])
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)
        self.assertFalse(list(self.vault.glob('*/manifest.json')))

    def test_unlocated_pending_gap_previously_signed_fails_recheck(self):
        self._write_pending([])
        # Simulate a recovery point issued before per-reference validation.
        with patch('src.memory.recovery._structured'):
            old = self.store.create(self.version)
        self.assertBlocked(old)
        with self.assertRaises(RecoveryError):
            self.store.rehearse(old, self.version)

    def test_pending_gap_validates_every_reference(self):
        ref = dict(source='single', id=11)
        for bad in (dict(ref, id=999), dict(ref, source=' '), dict(ref, id=True), {'source': 'single'},
                    dict(ref, start_char=4, end_char=2)):
            with self.subTest(bad=bad):
                self._write_pending([ref, bad])
                with self.assertRaises(RecoveryError):
                    self.store.create(self.version)
        self._write_pending([ref])
        point = self.store.create(self.version)
        with self.store.switch_guard(point, self.version):
            self.assertTrue(self.lock.locked())

    def test_single_pending_gap_must_exist_in_restored_chat(self):
        self._write_pending([{'source': 'single', 'id': 999}])
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)
        self.assertFalse(list(self.vault.glob('*/manifest.json')))

    def test_external_pending_gaps_require_explicit_coverage_of_each_reference(self):
        self._write_pending([dict(source='group:g', id=11), dict(source='reflection', id=12)])
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)
        self.files['streams'] = self.live / 'streams.json'
        self.files['streams'].write_bytes(b'{"group:g":[11],"reflection":[12]}')
        checked = []

        def covers(paths, expected, source, ref):
            self.assertEqual(expected, self.version)
            self.assertIn(self.vault, paths['streams'].parents)
            checked.append((source, ref['id']))
            return ref['id'] in json.loads(paths['streams'].read_bytes())[source]

        store = RecoveryStore(self.vault, self.key, freeze=self.freeze, verify=self.verify,
                              verify_source=covers)
        point = store.create(self.version)
        self.assertCountEqual(checked, [('group:g', 11), ('reflection', 12)])
        self.assertBlocked(point)  # The guard must still require the external probe.
        self.files['streams'].write_bytes(b'{"group:g":[11],"reflection":[]}')
        with self.assertRaises(RecoveryError):
            store.create(self.version)

    def test_instance_marker_missing_wrong_or_replaced(self):
        store = self.store
        point = store.create(self.version)
        marker = self.registry.marker
        marker.unlink()
        with self.assertRaises(RecoveryError):
            store.create(self.version)
        self.assertFalse(marker.exists())
        marker.write_bytes(b'0' * 32)
        with self.assertRaises(RecoveryError):
            store.create(self.version)
        with self.assertRaises(RecoveryError):
            with store.switch_guard(point, self.version):
                self.fail('changed instance admitted')
        marker.write_bytes(self.version.profile_instance.encode('ascii'))
        (self.vault / point.point_id / '.memory-instance').write_bytes(b'0' * 32)
        with self.assertRaises(RecoveryError):
            store.rehearse(point, self.version)

    def test_epoch_guard_restores_only_in_isolation_and_blocks_same_instance_rollback(self):
        point = self.store.create(self.version)
        barrier = self.live / '.memory-epoch.sqlite3'
        with patch.dict(self.dbs, {'extra': barrier}):
            with self.assertRaises(RecoveryError):
                self.store.create(self.version)
        with closing(sqlite3.connect(barrier)) as db, db:
            db.execute('UPDATE epoch_guard SET epoch=epoch+1')
        before = barrier.read_bytes()
        paths = self.store.rehearse(point, self.version)
        self.assertEqual(rows(paths['epoch'], 'SELECT epoch FROM epoch_guard'), [(0,)])
        self.assertEqual(rows(barrier, 'SELECT epoch FROM epoch_guard'), [(1,)])
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)
        with self.assertRaises(RecoveryError):
            with self.store.switch_guard(point, self.version):
                self.fail('live epoch mismatch admitted')
        self.assertEqual(barrier.read_bytes(), before)
        barrier.unlink()
        with self.assertRaises(RecoveryError):
            self.store.create(self.version)
        self.assertFalse(barrier.exists())
        restored = self.store.rehearse(point, self.version)
        self.assertEqual(EngineRegistry(restored['control'].parent, 'p1').inspect(), self.version)
        self.assertFalse(barrier.exists())
        (self.vault / point.point_id / '.memory-epoch.sqlite3').unlink()
        with self.assertRaises(RecoveryError):
            self.store.rehearse(point, self.version)

    def test_yaml_embedded_card_and_empty_fact_collection(self):
        for name in ('portrait', 'persona', 'overrides'):
            del self.files[name]
        self.files['config'] = self.live / 'app.yaml'
        self.files['config'].write_bytes(b'memory:\n  enabled: true\n')
        self.files['facts'].write_bytes(b'{"facts":[],"source_cursors":{}}')
        self.files['vectors'].write_bytes(b'{"vectors":[]}')

        def verify_empty(paths, expected):
            checks = self.verify(paths, expected)
            checks['visible_vectors'] = (json.loads(paths['facts'].read_bytes())['facts']
                                         == json.loads(paths['vectors'].read_bytes())['vectors'] == [])
            return checks

        store = RecoveryStore(self.vault, self.key, freeze=self.freeze, verify=verify_empty)
        point = store.create(self.version)
        paths = store.rehearse(point, self.version)
        self.assertEqual(json.loads(paths['card'].read_bytes()), self.card)
        self.assertEqual(paths['config'].read_bytes(), self.files['config'].read_bytes())
        self.assertEqual(LongTermStore(str(paths['control'].parent)).count(), 0)
