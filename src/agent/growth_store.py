"""Versioned host metadata. No file bodies, credentials or executable plugins."""
from contextlib import closing
import json
import sqlite3
import time
import uuid

from src.agent.link_store import _json


class Journal:
    def __init__(self, path, kind):
        self.path, self.kind = path, kind

    def _open(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS journal(
            profile TEXT, kind TEXT, item TEXT, version INTEGER, updated REAL, payload TEXT,
            PRIMARY KEY(profile,kind,item,version))""")
        return db

    def remove_profile(self, profile):
        if self.path.exists():
            with closing(self._open()) as db, db:
                db.execute("DELETE FROM journal WHERE profile=? AND kind=?", (profile, self.kind))

    def items(self, profile):
        if not self.path.exists():
            return []
        with closing(self._open()) as db:
            rows = db.execute("""SELECT payload FROM journal j WHERE profile=? AND kind=?
                AND version=(SELECT max(version) FROM journal WHERE profile=j.profile
                    AND kind=j.kind AND item=j.item) ORDER BY updated DESC""", (profile, self.kind))
            return [json.loads(r[0]) for r in rows]

    def get(self, profile, item, version=None):
        with closing(self._open()) as db:
            row = db.execute("""SELECT payload FROM journal WHERE profile=? AND kind=? AND item=?
                AND (? IS NULL OR version=?) ORDER BY version DESC LIMIT 1""",
                (profile, self.kind, item, version, version)).fetchone()
            if row is None:
                raise ValueError("Unknown record")
            return json.loads(row[0])

    def save(self, profile, record):
        item = record.get("id") or uuid.uuid4().hex
        version = record.get("version", 0)
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT max(version) FROM journal WHERE profile=? AND kind=? AND item=?",
                                 (profile, self.kind, item)).fetchone()[0]
            if version != (current or 0):
                raise ValueError("Record changed; refresh first")
            result = dict(record, id=item, version=version + 1, updated=time.time())
            db.execute("INSERT INTO journal VALUES(?,?,?,?,?,?)",
                       (profile, self.kind, item, version+1, result["updated"], _json(result)))
            return result
