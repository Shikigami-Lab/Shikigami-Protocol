"""Host-only R14 recovery drills. No restore-to-live or arbitrary destination API.

freeze(expected) must stop scheduling, drain leases/receipts, flush caches and
exclude ALL writers (including shared stores and path changes) until exit.
It yields a fresh FrozenSources under that lock. fence() reads a durable,
monotonic change token and must fail if the lease is lost. SQLite alone does
not provide a common transaction across these stores.

Use a pre-provisioned, host-only vault outside live roots and worker mounts,
a persistent secret outside the vault, and trusted, read-only business probes.
Drill output is historical evidence only. Never route workers to it or import
its pointer, epoch guard, budget, receipts, permissions or withdrawals over live data.
"""
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from typing import Callable, Mapping
import uuid

from src.agent.workspace import _directory, _open_file, _regular
from src.memory.engine import EngineRegistry, EngineVersion, inspect_legacy
from src.memory.event_storage import decode
from src.memory.long_term_store import LongTermFact, _valid_source_offsets
from src.memory.v3.replay import legacy_pending_gaps
from src.tools.todo.store import TodoItem


class RecoveryError(RuntimeError):
    """Incomplete, stale or untrusted recovery point. Do not switch."""


@dataclass(frozen=True)
class RecoveryPoint:
    point_id: str
    signature: str


@dataclass(frozen=True)
class FrozenSources:
    """Logical role -> absolute file. Only the four named shared DBs may be shared.

    Supply the complete profile inventory, including managed.<file_id> for
    each managed original, extra artifacts and any vector index. No inferred
    defaults for missing data. The host must attest coverage and ownership.
    Discover the instance marker and epoch database beside control and
    .initialized beside budget. Portrait, persona and overrides may reside
    inside the original card. Pass config as JSON or .yaml/.yml.
    """
    databases: Mapping[str, Path]
    files: Mapping[str, Path]
    fence: Callable[[], str]
    config_source: str
    memory_v2_enabled: bool
    vectors_rebuildable: bool = False


_TOOL = 'memory-recovery/1'
_DATABASES = {'control', 'epoch', 'chat', 'links', 'growth', 'versions', 'budget'}
_REQUIRED = set(('config card avatar changelog facts vectors timeline '
                 'diary commitments todos reminders tasks permissions withdrawals receipts').split())
_CARD_FIELDS = {'overrides': 'engine_overrides', 'portrait': 'user_portrait', 'persona': 'persona_evolved'}
_NAMES = {'instance': '.memory-instance', 'control': 'memory_control.sqlite3', 'epoch': '.memory-epoch.sqlite3',
          'chat': 'chat_records.db', 'facts': 'long_term_facts.json', 'budget_marker': 'budget.db.initialized'}
_CHECKS = {'known_query', 'denied', 'applied_skills', 'paused_projects',
           'file_versions', 'visible_vectors'}
_SHARED = {
    'links': {'profiles', 'runs', 'events', 'actions', 'discoveries', 'outbox', 'autonomy_admissions'},
    'growth': {'journal'},
    'versions': {'snapshots', 'files'},
    'budget': {'attempts'},
}


def _require(ok, reason):
    if not ok:
        raise RecoveryError(reason)


@contextmanager
def _errors():
    try:
        yield
    except RecoveryError:
        raise
    except Exception as exc:
        raise RecoveryError('Recovery verification failed: ' + type(exc).__name__) from exc


def _now():
    return datetime.now(timezone.utc).isoformat()


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def _digest(path):
    with _open_file(path, check_size=False) as (stream, info):
        return dict(size=info.st_size, sha256=hashlib.file_digest(stream, 'sha256').hexdigest())


def _materialize(source, target, info):
    """Only sealed components or checked non-database artifacts, never a live DB."""
    with _open_file(source, check_size=False) as (reader, status), target.open('xb') as stream:
        _require(status.st_size == info['size'], 'Wrong component size')
        shutil.copyfileobj(reader, stream)
        stream.flush()
        os.fsync(stream.fileno())
    _require(_digest(target).items() <= info.items(), 'Corrupt component')


def _read_db(path, *, sealed=False):
    uri = path.as_uri() + '?mode=ro' + ('&immutable=1' if sealed else '')
    db = sqlite3.connect(uri, uri=True, timeout=1)
    db.execute('PRAGMA trusted_schema=OFF')
    return db


def _tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            if not r[0].startswith('sqlite_')}


def _inspect(db, role=None):
    _require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'Invalid database')
    tables = _tables(db)
    errors = iter(db.execute('PRAGMA foreign_key_check'))
    first = next(errors, None)
    if first:
        # Old Chroma declared segments.collection against singular "collection".
        # Verify the real parent for every segment without altering the snapshot.
        _require(role == 'vectors' and 'collection' not in tables and 'collections' in tables
                 and db.execute('PRAGMA foreign_key_list(segments)').fetchall() ==
                 [(0, 0, 'collection', 'collection', 'id', 'NO ACTION', 'NO ACTION', 'NONE')]
                 and first[0] == 'segments' and first[2:] == ('collection', 0)
                 and all(e[0] == 'segments' and e[2:] == ('collection', 0) for e in errors)
                 and not db.execute('SELECT 1 FROM segments s WHERE NOT EXISTS '
                                    '(SELECT 1 FROM collections c WHERE c.id=s.collection) LIMIT 1').fetchone(),
                 'Invalid database')
    _require(tables, 'Empty database schema')
    rows = {}
    for table in tables:
        name = table.replace('"', '""')
        rows[table] = db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
    return dict(rows=rows, integrity='ok', user_version=db.execute('PRAGMA user_version').fetchone()[0])


def _scope(db, role, version):
    """Filter only the in-memory backup. Child rows follow their owner keys."""
    required = _SHARED[role]
    optional = {'versions': {'managed_files', 'managed_staging', 'commitments', 'commitment_backups',
                             'commitment_transfers', 'retired_workspace_instances'},
                'links': {'discovery_clock'}, 'growth': {'skill_receipt', 'project_output'},
                'budget': {'ledger_identity', 'vector_attempts', 'response_shapes'}}.get(role, set())
    tables = _tables(db)
    _require(required <= tables <= required | optional, 'Unknown or missing shared tables')
    _require(not db.execute("SELECT 1 FROM sqlite_schema WHERE type IN ('trigger','view') "
                            "OR upper(sql) LIKE 'CREATE VIRTUAL%'").fetchone(), 'Unsafe shared schema')
    pid = version.profile_id
    db.execute('PRAGMA secure_delete=ON')
    if role == 'links':
        for table in ('profiles', 'runs', 'discoveries', 'outbox', 'autonomy_admissions'):
            db.execute(f'DELETE FROM {table} WHERE profile_id COLLATE BINARY IS NOT ?', (pid,))
        for table in ('actions', 'events'):
            db.execute(f'DELETE FROM {table} WHERE NOT EXISTS '
                       f'(SELECT 1 FROM runs WHERE runs.run_id={table}.run_id)')
        if "discovery_clock" in tables:
            db.execute("DELETE FROM discovery_clock WHERE NOT EXISTS "
                       "(SELECT 1 FROM runs WHERE runs.run_id=discovery_clock.run_id)")
        _require(not db.execute("SELECT 1 FROM runs WHERE state='running'").fetchone(),
                 'Unfinished run')
        # This relation has no SQLite foreign key.
        _require(not db.execute('SELECT 1 FROM runs WHERE parent_run_id IS NOT NULL '
                                'AND parent_run_id NOT IN (SELECT run_id FROM runs)').fetchone(),
                 'Missing or cross-profile parent')
    elif role == 'versions':
        if 'retired_workspace_instances' in tables:
            # Never import or replace live deletion fences from a profile snapshot.
            db.execute('DELETE FROM retired_workspace_instances')
        db.execute('DELETE FROM snapshots WHERE profile COLLATE BINARY IS NOT ?', (pid,))
        db.execute('DELETE FROM files WHERE NOT EXISTS '
                   '(SELECT 1 FROM snapshots WHERE snapshots.id=files.snapshot)')
        if 'managed_staging' in tables:
            _require(not db.execute('SELECT 1 FROM managed_staging').fetchone(), 'Pending managed write')
        if 'commitment_transfers' in tables:
            _require(not db.execute('SELECT 1 FROM commitment_transfers').fetchone(),
                     'Pending commitment transfer')
        if 'managed_files' in tables:
            db.execute('DELETE FROM managed_files WHERE profile COLLATE BINARY IS NOT ? '
                       'OR instance COLLATE BINARY IS NOT ?', (pid, version.profile_instance))
        if "commitments" in tables:
            db.execute('DELETE FROM commitments WHERE profile COLLATE BINARY IS NOT ? '
                       'OR instance COLLATE BINARY IS NOT ?', (pid, version.profile_instance))
            if db.execute("SELECT 1 FROM commitments WHERE file_id IS NOT NULL").fetchone():
                _require(not db.execute("""SELECT 1 FROM commitments c WHERE c.file_id IS NOT NULL
                    AND NOT EXISTS(SELECT 1 FROM managed_files m WHERE m.file_id=c.file_id
                    AND m.commitment=c.id)""").fetchone(), "Missing commitment file")
        if "commitment_backups" in tables:
            _require("commitments" in tables, "Missing task owners")
            db.execute("DELETE FROM commitment_backups WHERE NOT EXISTS "
                       "(SELECT 1 FROM commitments WHERE commitments.id=commitment_backups.task)")
            for digest, content in db.execute("SELECT digest,content FROM commitment_backups"):
                _require(hashlib.sha256(content).hexdigest() == digest, "Damaged original log")
    elif role == 'growth':
        db.execute('DELETE FROM journal WHERE profile COLLATE BINARY IS NOT ?', (pid,))
        if "skill_receipt" in tables:
            db.execute('DELETE FROM skill_receipt WHERE profile COLLATE BINARY IS NOT ?', (pid,))
        if "project_output" in tables:
            db.execute('DELETE FROM project_output WHERE profile COLLATE BINARY IS NOT ?', (pid,))
    elif role == 'budget':
        if 'response_shapes' in tables:
            db.execute("DELETE FROM response_shapes WHERE NOT EXISTS "
                       "(SELECT 1 FROM attempts a WHERE a.attempt_id=response_shapes.attempt_id "
                       "AND a.profile_id COLLATE BINARY IS ?)", (pid,))
        db.execute('DELETE FROM attempts WHERE profile_id COLLATE BINARY IS NOT ?', (pid,))
        if 'vector_attempts' in tables:
            db.execute('DELETE FROM vector_attempts WHERE profile_id COLLATE BINARY IS NOT ?', (pid,))
            _require(not db.execute('SELECT 1 FROM vector_attempts AS v WHERE NOT EXISTS '
                       '(SELECT 1 FROM attempts a WHERE a.attempt_id=v.attempt_id '
                       'AND a.profile_id=v.profile_id AND a.vector=1)').fetchone(),
                     'Invalid embedding attempt reference')
    db.commit()
    db.execute('VACUUM')  # Do not persist free pages from other profiles.


def _snapshot(db, role, expected, target):
    # Only the SQLite backup API reads live database contents, including WAL.
    def progress(status, remaining, total):
        _require(status not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED), 'Busy source')

    with closing(sqlite3.connect(':memory:')) as image:
        image.execute('PRAGMA trusted_schema=OFF')
        db.backup(image, pages=256, progress=progress)
        info = _inspect(image, role)
        source_hash = hashlib.sha256(image.serialize()).hexdigest()
        if target is None:
            return source_hash
        if role in _SHARED:
            _scope(image, role, expected)
            info = _inspect(image)
        with target.open('xb'):
            pass
        with closing(sqlite3.connect(target)) as out:
            image.backup(out)
            out.execute('PRAGMA journal_mode=DELETE')
        return dict(_digest(target), **info, source_hash=source_hash, kind='db')


def _validate_roles(dbs, files):
    roles = set(dbs) | set(files)
    _require(_DATABASES <= set(dbs) and _REQUIRED <= roles and not set(dbs) & set(files)
             and {'card', 'facts', 'instance'} <= set(files),
             'Incomplete inventory')
    for role in roles:
        _require(re.fullmatch(r'[a-z][a-z0-9_.-]{0,95}', role)
                 and not Path(role).is_reserved(), 'Invalid component name')


def _with_controls(sources):
    control = sources.databases['control']
    marker = control.with_name(_NAMES['instance'])
    epoch = control.with_name(_NAMES['epoch'])
    _require(sources.files.get('instance', marker) == marker, 'Wrong marker location')
    _require(sources.databases.get('epoch', epoch) == epoch, 'Wrong epoch location')
    budget = sources.databases['budget']
    initialized = budget.with_name(budget.name + '.initialized')
    files = {**sources.files, 'instance': marker}
    _require(files.get('budget_marker', initialized) == initialized, 'Wrong ledger marker location')
    if os.path.lexists(initialized):
        files['budget_marker'] = initialized
    return replace(sources, files=files,
                   databases={**sources.databases, 'epoch': epoch})


def _check_budget(db, marker, *, scoped=False):
    # Older ledgers predate both identity formats. A half-present pair
    # must never be accepted as that legacy format.
    identity_table = 'ledger_identity' in _tables(db)
    row_identity = any(row[1] == 'ledger_id' for row in db.execute('PRAGMA table_info(attempts)'))
    _require((identity_table or row_identity) == (marker is not None), 'Incomplete budget identity')
    if marker is None:
        return
    with _open_file(marker) as (stream, _):
        raw = stream.read(34)
    _require(re.fullmatch(rb'[0-9a-f]{32}\+?', raw), 'Invalid ledger marker')
    if identity_table:
        # The low 16 hex digits count dispatches across all profiles, so
        # filtering attempts must never recompute this value from row counts.
        _require((int(raw[16:32], 16) != 0) == raw.endswith(b'+'), 'Inconsistent dispatch marker')
        _require(db.execute('SELECT id FROM ledger_identity LIMIT 2').fetchall() == [(raw[:32],)],
                 'Ledger identity or dispatch sequence mismatch')
    if row_identity:
        _require(not db.execute('SELECT 1 FROM attempts WHERE ledger_id IS NOT ? LIMIT 1',
                                (raw[:32].decode('ascii'),)).fetchone(), 'Attempt identity mismatch')
    # The live host must have an attempt after dispatch. A profile projection
    # may legitimately contain none. Preserve '+' so BudgetLedger still
    # rejects that empty projection as a replacement host ledger.
    if raw.endswith(b'+') and not scoped:
        _require(db.execute('SELECT 1 FROM attempts LIMIT 1').fetchone(), 'Used ledger is empty')


def _file_format(role, path):
    if role == 'config' and path.suffix.lower() in ('.yaml', '.yml'):
        return 'yaml'
    if role == 'diary' and path.suffix.lower() in ('.md', '.txt'):
        return 'text'
    if (role in _REQUIRED - {'avatar'} or role in _CARD_FIELDS or role.startswith('managed.')
            or path.suffix.lower() == '.json'):
        return 'json'
    return 'binary'


@contextmanager
def _sources(frozen, vault, expected):
    sources = _with_controls(frozen)
    _validate_roles(sources.databases, sources.files)
    _require(expected.profile_instance and sources.config_source.strip()
             and type(sources.memory_v2_enabled) is bool and type(sources.vectors_rebuildable) is bool,
             'Missing configuration provenance')
    token = sources.fence()
    _require(expected.engine == 'v3' or sources.memory_v2_enabled == (expected.engine == 'v2'),
             'Legacy configuration disagrees with pointer')
    _require(isinstance(token, str) and token, 'Invalid freeze token')
    paths = {**sources.databases, **sources.files}
    _require(len(set(paths.values())) == len(paths), 'Aliased inventory')
    with ExitStack() as stack:
        dbs, versions, identities, files = {}, {}, {}, {}
        for path in paths.values():
            _require(path.is_absolute() and '..' not in path.parts and vault not in path.parents
                     and path.parent not in vault.parents and ':' not in path.name,
                     'Unsafe source path')
        for parent in {path.parent for path in paths.values()}:
            stack.enter_context(_directory(parent))
        for role, path in paths.items():
            info = path.lstat()
            _regular(info, check_size=False)
            identities[path] = info
            if role in sources.databases:
                for suffix in ('-journal', '-wal', '-shm'):
                    try:
                        sidecar = path.with_name(path.name + suffix).lstat()
                    except FileNotFoundError:
                        continue
                    _regular(sidecar, check_size=False)
                db = stack.enter_context(closing(_read_db(path)))
                dbs[role] = db
                versions[role] = db.execute('PRAGMA data_version').fetchone()
            else:
                with _open_file(path, check_size=False) as (stream, _):
                    _require(stream.read(16) != b'SQLite format 3\0'
                             and not path.name.lower().endswith(('-wal', '-shm', '-journal', '.db', '.sqlite', '.sqlite3')),
                             'Database requires consistent backup')
                info = dict(_digest(path), format=_file_format(role, path))
                files[role] = path, info
                if role == 'instance':
                    _require(re.fullmatch('[0-9a-f]{32}', expected.profile_instance)
                             and info['sha256'] == hashlib.sha256(expected.profile_instance.encode()).hexdigest(),
                             'Invalid profile instance marker')
        _check_budget(dbs['budget'], paths.get('budget_marker'))
        yield dbs, files, dict(fence=token, config_source=sources.config_source,
                               vectors_rebuildable=sources.vectors_rebuildable,
                               memory_v2_enabled=sources.memory_v2_enabled)
        _require(sources == _with_controls(frozen), 'Inventory changed')
        for path, info in identities.items():
            _require(os.path.samestat(info, path.lstat()), 'Source replaced')
        for role, db in dbs.items():
            _require(versions[role] == db.execute('PRAGMA data_version').fetchone(), 'Concurrent database write')
        for path, info in files.values():
            _require(_digest(path).items() <= info.items(), 'Concurrent file write')
        _require(token == sources.fence(), 'Freeze boundary changed')


def _unique_keys(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), 'Duplicate JSON keys')
    return result


def _check_pending(curation, paths, expected, verify_source):
    gaps = legacy_pending_gaps(curation)
    if 'single' in gaps:
        with closing(_read_db(paths['chat'], sealed=True)) as chat:
            for ref in gaps.pop('single'):
                _require(chat.execute('SELECT 1 FROM messages WHERE id=?', (ref['id'],)).fetchone(),
                         'Missing pending chat message')
    for source, refs in gaps.items():
        _require(verify_source is not None, 'Missing source coverage probe')
        for ref in refs:
            _require(verify_source(dict(paths), expected, source, ref) is True, 'Uncovered pending source')


def _structured(role, fmt, paths, expected, verify_source):
    if fmt == 'binary':
        return
    with _open_file(paths[role], check_size=False) as (stream, _):
        text = stream.read().decode('utf-8')
    if fmt == 'text':
        return
    if fmt == 'yaml':
        import yaml
        data = yaml.safe_load(text)
    else:
        data = json.loads(text, object_pairs_hook=_unique_keys,
                          parse_constant=lambda _: _require(False, 'Invalid JSON number'))
    _require(isinstance(data, (dict, list)), 'Invalid structured component')
    if role == 'card':
        _require(isinstance(data, dict) and data.get('profile_id') == expected.profile_id
                 and all(isinstance(data.get(k), str) for k in ('display_name', 'base_prompt'))
                 and isinstance(data.get('style_constraint', ''), str), 'Invalid profile card')
        for name, field in _CARD_FIELDS.items():
            _require(name in paths or field in data, 'Missing profile component')
        for field in (*_CARD_FIELDS.values(), 'memory_config', 'user_persona', 'user_portrait_config'):
            _require(isinstance(data.get(field, {}), dict), 'Invalid profile section')
        _require(isinstance(data.get('user_portrait', {}).get('content', ''), str)
                 and isinstance(data.get('persona_evolved', {}).get('base_prompt', ''), str),
                 'Invalid profile text')
    elif role == 'facts':
        _check_pending(data.get('curation', {}), paths, expected, verify_source)
        cursors, offsets = data.get('source_cursors', {}), data.get('source_offsets', {})
        _require(isinstance(data.get('facts'), list) and isinstance(cursors, dict)
                 and all(k and type(v) is int and v >= 0 for k, v in cursors.items())
                 and offsets == _valid_source_offsets(offsets), 'Invalid fact progress')
        decode(data['facts'], data.get('curation', {}))
        for row in data['facts']:
            _require(all(isinstance(row.get(k, []), list) for k in ('versions', 'tags', 'evidence')),
                     'Invalid fact metadata')
            LongTermFact.from_dict(row)
    elif role in ('changelog', 'todos'):
        _require(isinstance(data, list) and all(isinstance(r, dict) for r in data), 'Invalid record list')
        if role == 'todos':
            ids = [TodoItem.from_dict(r).id for r in data]
            _require(all(isinstance(i, str) and i.strip() for i in ids) and len(set(ids)) == len(ids),
                     'Invalid todo identity')
    elif role == 'config' or role in _CARD_FIELDS or role.startswith('managed.'):
        _require(isinstance(data, dict), 'Invalid object')


def _business_state(paths, expected):
    registry = EngineRegistry(paths['control'].parent, expected.profile_id)
    _require(inspect_legacy(registry)['version'] == expected.token(), 'Wrong engine pointer')
    with closing(_read_db(paths['budget'], sealed=True)) as db:
        _check_budget(db, paths.get('budget_marker'), scoped=True)
    with closing(_read_db(paths['chat'], sealed=True)) as db:
        if 'v3_identity' in _tables(db):
            _require(db.execute('SELECT instance FROM v3_identity WHERE singleton=1').fetchone()
                     == (expected.profile_instance,), 'Wrong chat identity')
    managed = {}
    with closing(_read_db(paths['versions'], sealed=True)) as db:
        if 'managed_files' in _tables(db):
            for file_id, version, digest in db.execute('SELECT file_id,version,digest FROM managed_files'):
                _require(version > 0, 'Invalid managed version')
                managed['managed.' + file_id] = digest
    _require(managed == {r: _digest(p)['sha256'] for r, p in paths.items() if r.startswith('managed.')},
             'Managed file/version mismatch')


class RecoveryStore:
    """verify(paths, expected) must return True for each named check in _CHECKS.

    The probe must use trusted expected results for the frozen profile, check
    visibility and denials against the restored artifacts, and close readers.
    For each pending non-chat stream (group or reflection), supply
    verify_source(paths, expected, source, ref) returning True only for a
    matching source instance and message in the isolated evidence.
    """

    def __init__(self, vault, key, *, freeze, verify, verify_source=None):
        self.vault = Path(vault)
        _require(self.vault.is_absolute() and '..' not in self.vault.parts, 'Invalid vault')
        _require(isinstance(key, bytes) and len(key) >= 32, 'Missing host key')
        self._key, self._freeze, self._verify = key, freeze, verify
        self._verify_source = verify_source

    def _sign(self, raw):
        return hmac.digest(self._key, raw, 'sha256').hex()

    def create(self, expected: EngineVersion) -> RecoveryPoint:
        """Issue an ID and detached MAC only after an isolated restore and final fence check."""
        point_id = uuid.uuid4().hex
        package = self.vault / point_id
        with _errors(), _directory(self.vault), self._freeze(expected) as frozen:
            with _sources(frozen, self.vault, expected) as (dbs, files, boundary):
                package.mkdir(mode=0o700)
                components = {}
                manifest = dict(tool=_TOOL, point_id=point_id, version=expected.token(),
                                created_at=_now(), boundary=boundary, components=components)
                for role, db in dbs.items():
                    target = package / _NAMES.get(role, role + '.db')
                    components[role] = _snapshot(db, role, expected, target)
                for role, (path, info) in files.items():
                    _materialize(path, package / _NAMES.get(role, role + '.bin'), info)
                    components[role] = dict(info, kind='bin')
                with tempfile.TemporaryDirectory(dir=self.vault) as empty:
                    self._drill(package, manifest, expected, Path(empty))
            manifest['verified_at'] = _now()
            raw = _encode(manifest)
            with (package / 'manifest.json').open('xb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            return RecoveryPoint(point_id, self._sign(raw))

    def _load(self, point, expected):
        _require(re.fullmatch('[0-9a-f]{32}', point.point_id), 'Invalid point ID')
        package = self.vault / point.point_id
        with _open_file(package / 'manifest.json') as (stream, _):
            raw = stream.read()
        _require(hmac.compare_digest(point.signature, self._sign(raw)), 'Invalid manifest signature')
        manifest = json.loads(raw)
        _require(manifest['tool'] == _TOOL and manifest['point_id'] == point.point_id
                 and manifest['version'] == expected.token() and manifest['verified_at'],
                 'Wrong or unverified recovery point')
        return package, manifest

    def _drill(self, package, manifest, expected, empty):
        components = manifest['components']
        _validate_roles({r for r, c in components.items() if c['kind'] == 'db'},
                        {r for r, c in components.items() if c['kind'] == 'bin'})
        names = {r: _NAMES.get(r, r + '.' + c['kind']) for r, c in components.items()}
        required = set(names.values())
        if 'verified_at' in manifest:
            required.add('manifest.json')
        _require(set(os.listdir(package)) == required and not os.listdir(empty), 'Unexpected files')
        paths = {}
        for role, name in names.items():
            item = components[role]
            path = paths[role] = empty / name
            _materialize(package / name, path, item)
            if item['kind'] == 'db':
                with closing(_read_db(path, sealed=True)) as db:
                    _require(_inspect(db, role).items() <= item.items(), 'Database inventory mismatch')
        _business_state(paths, expected)
        for role, item in components.items():
            if item['kind'] == 'bin':
                _structured(role, item['format'], paths, expected, self._verify_source)
        checks = self._verify(dict(paths), expected)
        _require(_CHECKS <= checks.keys() and all(v is True for v in checks.values()),
                 'Failed business checks')
        _require(set(os.listdir(empty)) == set(names.values()) and set(os.listdir(package)) == required,
                 'Unexpected drill files')
        if 'verified_at' in manifest:
            with _open_file(package / 'manifest.json') as (stream, _):
                _require(stream.read() == _encode(manifest), 'Manifest changed during drill')
        for role, path in paths.items():
            _require(_digest(path) == _digest(package / names[role])
                     == {k: components[role][k] for k in ('size', 'sha256')}, 'Drill content changed')
        return paths

    def rehearse(self, point: RecoveryPoint, expected: EngineVersion) -> dict[str, Path]:
        """Offline inspection only. Always creates a fresh host-only directory."""
        with _errors(), _directory(self.vault):
            package, manifest = self._load(point, expected)
            return self._drill(package, manifest, expected, Path(tempfile.mkdtemp(dir=self.vault)))

    @contextmanager
    def switch_guard(self, point: RecoveryPoint, expected: EngineVersion):
        """Perform only the expected-version pointer CAS in this block, never await.

        The host freeze spans verification through commit. Caller exceptions
        (including interrupted transactions) propagate unchanged.
        """
        with ExitStack() as locks:
            with _errors():
                locks.enter_context(_directory(self.vault))
                sources = locks.enter_context(self._freeze(expected))
                package, manifest = self._load(point, expected)
                components = manifest['components']
                with _sources(sources, self.vault, expected) as (dbs, files, boundary):
                    _require(boundary == manifest['boundary'] and set(dbs) | set(files) == set(components),
                             'Stale recovery boundary')
                    for role, (_, info) in files.items():
                        _require(dict(info, kind='bin') == components[role], 'File changed since recovery')
                    for role, db in dbs.items():
                        _require(_snapshot(db, role, expected, None) == components[role]['source_hash'],
                                 'Database changed since recovery')
                    with tempfile.TemporaryDirectory(dir=self.vault) as empty:
                        self._drill(package, manifest, expected, Path(empty))
            yield
