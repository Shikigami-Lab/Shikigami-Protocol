"""Versioned host metadata. No file bodies, credentials or executable plugins."""
from contextlib import closing, contextmanager
import json
import os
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
        if self.kind == "skill":
            db.execute("""CREATE TABLE IF NOT EXISTS skill_receipt(
                profile TEXT, item TEXT, receipt_id TEXT, payload TEXT,
                PRIMARY KEY(profile,item,receipt_id))""")
        if self.kind == "project":
            db.execute("""CREATE TABLE IF NOT EXISTS project_output(
                profile TEXT, item TEXT, path TEXT, run TEXT, digest TEXT,
                PRIMARY KEY(profile,item,path))""")
        return db

    @contextmanager
    def write(self):
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def remove_profile(self, profile):
        if self.path.exists():
            with closing(self._open()) as db, db:
                db.execute("DELETE FROM journal WHERE profile=? AND kind=?", (profile, self.kind))
                if self.kind == "skill":
                    db.execute("DELETE FROM skill_receipt WHERE profile=?", (profile,))
                if self.kind == "project":
                    db.execute("DELETE FROM project_output WHERE profile=?", (profile,))

    def record_outputs(self, profile, item, run, hashes):
        with self.write() as db:
            db.executemany("""INSERT INTO project_output VALUES(?,?,?,?,?)
                ON CONFLICT(profile,item,path) DO UPDATE SET run=excluded.run,digest=excluded.digest
                WHERE run<>excluded.run""",
                [(profile, item, path, run, digest) for path, digest in hashes.items()])

    def outputs(self, profile):
        if not self.path.exists():
            return {}
        with closing(sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            # Pre-upgrade paths lack trustworthy content versions. Never infer a
            # grant from a current pin or the project's twelve most recent paths.
            paths = {(item, os.path.normcase(path)):("", "") for item, path in db.execute("""
                SELECT DISTINCT j.item, f.value FROM journal j, json_each(j.payload,'$.files') f
                WHERE j.profile=? AND j.kind='project'""", (profile,))}
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='project_output'").fetchone():
                for item, path, run, digest in db.execute(
                        "SELECT item,path,run,digest FROM project_output WHERE profile=?", (profile,)):
                    paths[item, path] = run, digest
            return paths

    def items(self, profile, db=None):
        if not self.path.exists():
            return []
        if db is None:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
                return self.items(profile, conn)
        rows = db.execute("""SELECT payload FROM journal j WHERE profile=? AND kind=?
            AND version=(SELECT max(version) FROM journal WHERE profile=j.profile
                AND kind=j.kind AND item=j.item) ORDER BY updated DESC""", (profile, self.kind))
        return [json.loads(r[0]) for r in rows]

    def project_runs(self, profile, runs):
        """Include historical and interrupted steps, including pre-binding journals."""
        if not runs or not self.path.exists():
            return {}
        with closing(sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            return dict(db.execute("""WITH steps AS (
                SELECT item, json_extract(payload,'$.last_run') AS run FROM journal
                    WHERE profile=? AND kind='project'
                UNION ALL
                SELECT item, json_extract(payload,'$.inflight') FROM journal
                    WHERE profile=? AND kind='project')
                SELECT DISTINCT run,item FROM steps WHERE run IN (SELECT value FROM json_each(?))""",
                (profile, profile, json.dumps(list(runs)))))

    def get(self, profile, item, version=None, *, db=None):
        if db is None:
            with closing(self._open()) as conn:
                return self.get(profile, item, version, db=conn)
        row = db.execute("""SELECT payload FROM journal WHERE profile=? AND kind=? AND item=?
            AND (? IS NULL OR version=?) ORDER BY version DESC LIMIT 1""",
            (profile, self.kind, item, version, version)).fetchone()
        if row is None:
            raise ValueError("Unknown record")
        return json.loads(row[0])

    def save(self, profile, record, *, db=None, notify=True):
        if db is None:
            with self.write() as conn:
                return self.save(profile, record, db=conn, notify=notify)
        item = record.get("id") or uuid.uuid4().hex
        version = record.get("version", 0)
        current = db.execute("SELECT max(version) FROM journal WHERE profile=? AND kind=? AND item=?",
                             (profile, self.kind, item)).fetchone()[0]
        if version != (current or 0):
            raise ValueError("Record changed; refresh first")
        result = dict(record, id=item, version=version + 1, updated=time.time())
        # A reminder reschedule needs a new edit token but is not a new experience.
        if notify:
            result.update(event_revision=result["version"], occurred_at=result["updated"])
        db.execute("INSERT INTO journal VALUES(?,?,?,?,?,?)",
                   (profile, self.kind, item, version+1, result["updated"], _json(result)))
        return result

    def receipts(self, profile, item, db=None):
        if db is None:
            with closing(self._open()) as conn:
                return self.receipts(profile, item, conn)
        return [json.loads(r[0]) for r in db.execute(
            "SELECT payload FROM skill_receipt WHERE profile=? AND item=? ORDER BY rowid", (profile, item))]

    def receipt(self, db, profile, item, data):
        # A terminal replay cannot replace or increment an already settled receipt.
        return db.execute("""INSERT INTO skill_receipt VALUES(?,?,?,?)
            ON CONFLICT(profile,item,receipt_id) DO UPDATE SET payload=excluded.payload
            WHERE json_extract(skill_receipt.payload,'$.status')='read'""",
            (profile, item, data["receipt_id"], _json(data))).rowcount
