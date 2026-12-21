"""Map absolute source anchors to occurrences in a profile's transaction."""
from dataclasses import dataclass, astuple
from hashlib import sha256
import json
import re
import uuid

from src.memory.extraction_batches import is_memory_turn, message_hash


class Conflict(ValueError):
    pass


def _digest(value):
    return sha256(json.dumps(value, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class Anchor:
    stream: str
    message_id: int
    fingerprint: str
    start: int
    end: int

    @classmethod
    def at(cls, row, start, end):
        """row is a trusted host slice, bounds are relative Unicode offsets."""
        offset = row.get('start_char', 0)
        text = row['content']
        if (not is_memory_turn(row) or not row['source'] or
                type(row['id']) is not int or row['id'] <= 0 or
                any(type(n) is not int for n in (start, end, offset)) or
                not 0 <= start < end <= len(text) or offset < 0 or
                row.get('end_char', offset + len(text)) != offset + len(text)):
            raise ValueError('Invalid source interval')
        digest = row.get('content_hash')
        if digest is None and not offset and 'end_char' not in row:
            digest = message_hash(text)
        if not digest or not re.fullmatch('[0-9a-f]{64}', digest):
            raise ValueError('Missing source fingerprint')
        return cls(row['source'], row['id'], digest, offset + start, offset + end)


class EventMap:
    """One per database. The host owns transaction, version and evidence checks."""

    def __init__(self, db):
        self.db = db
        db.execute('CREATE TABLE IF NOT EXISTS event_anchors('
                   'anchor TEXT PRIMARY KEY, event_id TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS operation_keys('
                   'operation_id TEXT PRIMARY KEY, event_id TEXT NOT NULL)')

    def resolve(self, anchor, event_id=None):
        key = _digest(astuple(anchor))
        proposed = event_id or 'e_' + uuid.uuid4().hex
        self.db.execute('INSERT OR IGNORE INTO event_anchors VALUES(?,?)', (key, proposed))
        current = self.db.execute('SELECT event_id FROM event_anchors WHERE anchor=?', (key,)).fetchone()[0]
        if event_id is not None and event_id != current:
            raise Conflict('Source already belongs to another event')
        return current

    @staticmethod
    def operation_id(action, target, version, anchor):
        return _digest((action, target, version, astuple(anchor)))

    def claim(self, action, target, version, anchor):
        """Claim together with the change and its outbox row; errors must roll back all three."""
        if action in ('add', 'correct', 'update'):
            self.resolve(anchor, target)
        op = self.operation_id(action, target, version, anchor)
        return self.db.execute('INSERT OR IGNORE INTO operation_keys VALUES(?,?)',
                               (op, target)).rowcount == 1
