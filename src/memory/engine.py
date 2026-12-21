"""Profile-scoped engine selector. Reading a legacy profile never upgrades it."""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
import re
import sqlite3
import uuid


class StaleEngine(RuntimeError):
    """The caller must re-read the current profile before trying another write."""


@dataclass(frozen=True)
class EngineVersion:
    profile_id: str
    profile_instance: str
    engine: str
    generation: str
    epoch: int

    def __post_init__(self):
        if self.engine not in ('classic', 'v2', 'v3'):
            raise ValueError('Unknown engine')
        if self.engine == 'v3':
            if not re.fullmatch('[0-9a-f]{32}', self.generation):
                raise ValueError('Invalid generation')
        elif self.generation != 'legacy':
            raise ValueError('Invalid legacy generation')

    def validate(self, expected):
        if not self.profile_instance or expected != self:
            raise StaleEngine('Memory version changed')

    def token(self):
        return asdict(self)


class EngineRegistry:
    """Transactions are short. Never hold a write lock across an await."""

    def __init__(self, root, profile_id, *, legacy_v2=False):
        self.root = Path(root).absolute()
        self.profile_id = profile_id
        self.legacy = 'v2' if legacy_v2 else 'classic'
        self.path = self.root / 'memory_control.sqlite3'
        self.marker = self.root / '.memory-instance'
        self.fence = self.root / '.memory-epoch.sqlite3'

    def _connect(self, mode):
        if self.path.is_symlink() or self.fence.is_symlink():
            raise StaleEngine('Invalid engine registry')
        if mode != 'rwc' and not self.fence.is_file():
            raise StaleEngine('Engine epoch missing')
        db = sqlite3.connect(self.path.as_uri() + '?mode=' + mode, timeout=5, uri=True)
        try:
            db.execute('ATTACH DATABASE ? AS barrier', (self.fence.as_uri() + '?mode=' + mode,))
            if mode != 'ro':
                # The two persistent files need SQLite's atomic multi-file commit.
                for schema in ('main', 'barrier'):
                    if db.execute(f'PRAGMA {schema}.journal_mode').fetchone()[0] != 'delete':
                        raise StaleEngine("Engine controls require rollback journals")
                    db.execute(f'PRAGMA {schema}.synchronous=FULL')
            return db
        except BaseException:
            db.close()
            raise

    def _read(self, db, *, initializing=False):
        row = db.execute('SELECT profile_id, profile_instance, engine, generation, epoch '
                         'FROM engine_pointer WHERE singleton=1').fetchone()
        if not row or row[0] != self.profile_id or not row[1]:
            raise StaleEngine('Invalid profile binding')
        current = EngineVersion(*row)
        if initializing:
            db.execute('CREATE TABLE IF NOT EXISTS barrier.epoch_guard '
                       '(singleton INTEGER PRIMARY KEY CHECK(singleton=1), instance TEXT, epoch INTEGER)')
            db.execute('INSERT OR IGNORE INTO barrier.epoch_guard VALUES(1,?,0)',
                       (current.profile_instance,))
        try:
            stamp = db.execute('SELECT instance,epoch FROM barrier.epoch_guard WHERE singleton=1').fetchone()
        except sqlite3.Error as exc:
            raise StaleEngine("Engine barrier unreadable") from exc
        if stamp != (current.profile_instance, current.epoch):
            raise StaleEngine("Engine epoch mismatch")
        if self.marker.is_symlink():
            raise StaleEngine("Invalid profile marker")
        if initializing and not self.marker.exists():
            # Persist before the first commit. An interrupted setup fails closed.
            with self.marker.open('xb') as stream:
                stream.write(current.profile_instance.encode('ascii'))
                stream.flush()
                os.fsync(stream.fileno())
        try:
            with self.marker.open("rb") as stream:
                if stream.read(33) != current.profile_instance.encode("ascii"):
                    raise StaleEngine("Profile instance mismatch")
        except OSError as exc:
            raise StaleEngine("Missing profile marker") from exc
        return current

    def _never_initialized(self):
        if self.path.is_symlink() or self.marker.is_symlink():
            raise StaleEngine("Invalid memory control location")
        if self.path.exists():
            return False
        if self.marker.exists() or self.fence.exists() or (self.root / 'memory_v3').exists():
            raise StaleEngine("Memory control missing; restore a verified snapshot")
        return True

    def inspect(self):
        if self._never_initialized():
            return EngineVersion(self.profile_id, '', self.legacy, 'legacy', 0)
        with closing(self._connect('ro')) as db:
            db.execute("BEGIN")
            return self._read(db)

    def _instance(self):
        # Adopt the pre-migration audience ID, not a new identity for old turns.
        chat = self.root / 'chat_records.db'
        if chat.is_symlink():
            raise StaleEngine('Invalid turn ledger')
        if chat.is_file():
            with closing(sqlite3.connect(chat.as_uri() + '?mode=rw', uri=True)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS v3_identity '
                           '(singleton INTEGER PRIMARY KEY, instance TEXT NOT NULL)')
                db.execute('INSERT OR IGNORE INTO v3_identity VALUES(1,?)', (uuid.uuid4().hex,))
                row = db.execute("SELECT instance FROM v3_identity WHERE singleton=1").fetchone()
                if not row or not re.fullmatch('[0-9a-f]{32}', row[0]):
                    raise StaleEngine('Invalid turn identity')
                return row[0]
        return uuid.uuid4().hex

    def ensure(self):
        """Explicit initialization only, from the host after checking profile existence."""
        self.root.mkdir(parents=True, exist_ok=True)
        creating = self._never_initialized()
        with closing(self._connect('rwc' if creating else 'rw')) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE IF NOT EXISTS engine_pointer(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), profile_id TEXT NOT NULL,
                profile_instance TEXT NOT NULL, engine TEXT NOT NULL,
                generation TEXT NOT NULL, epoch INTEGER NOT NULL)''')
            if not db.execute('SELECT 1 FROM engine_pointer WHERE singleton=1').fetchone():
                if not creating:
                    raise StaleEngine('Missing engine pointer')
                db.execute("INSERT INTO engine_pointer VALUES(1,?,?,?,'legacy',0)",
                           (self.profile_id, self._instance(), self.legacy))
            return self._read(db, initializing=creating)

    @contextmanager
    def transaction(self, expected):
        if not self.path.is_file():
            raise StaleEngine('Missing profile registry')
        with closing(self._connect('rw')) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self._read(db).validate(expected)
            yield db

    def activate(self, expected, engine, generation):
        """Internal CAS primitive. The migration service verifies the recovery point first."""
        with self.transaction(expected) as db:
            updated = EngineVersion(self.profile_id, expected.profile_instance,
                                    engine, generation, expected.epoch + 1)
            db.execute('UPDATE engine_pointer SET engine=?, generation=?, epoch=? WHERE singleton=1',
                       (engine, generation, updated.epoch))
            db.execute('UPDATE barrier.epoch_guard SET epoch=? WHERE singleton=1', (updated.epoch,))
            return updated


def inspect_legacy(registry):
    """Preview only the fact source. No store constructors, reindex or implicit recovery."""
    token = registry.inspect()
    path = registry.root / 'long_term_facts.json'
    if path.is_symlink():
        raise ValueError('Indirect fact source')
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = None
    data = {} if raw is None else json.loads(raw.decode('utf-8'))
    if not isinstance(data, dict) or not isinstance(data.get('facts', []), list):
        raise ValueError('Unreadable fact source')
    facts = data.get('facts', [])
    ids = set()
    for row in facts:
        if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                or not row['id'] or row['id'] in ids or not isinstance(row.get('content'), str)):
            raise ValueError('Invalid fact identity or content')
        ids.add(row['id'])
    state = data.get('curation', {})
    if not isinstance(state, dict):
        raise ValueError('Invalid maintenance state')
    offsets = data.get('source_offsets', {})
    extraction = state.get('extraction', {})
    if (not isinstance(offsets, dict) or not isinstance(extraction, dict)
            or not isinstance(extraction.get('pending', {}), dict)):
        raise ValueError('Invalid source progress')
    return dict(version=token.token(), fact_count=len(facts),
                digest=None if raw is None else hashlib.sha256(raw).hexdigest(),
                archived=sum(bool(f.get('archived')) for f in facts),
                protected=sum(bool(f.get('pinned') or f.get('curation_protected')
                                   or f.get('is_manual', True)) for f in facts),
                unattributed=sum(not f.get('evidence') for f in facts),
                partial_streams=len(offsets), pending=len(extraction.get('pending', {})))
