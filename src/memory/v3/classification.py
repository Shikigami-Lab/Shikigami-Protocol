"""Owner topic assignments and an isolated, resumable all-active draft."""
from contextlib import closing
import json
import sqlite3

from . import host, management as mg, organize, topics, visibility
from .operations import Blocked
from .queries import read_stamp


def _exists(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def locks(db):
    return {r[0] for r in db.execute("SELECT fact_id FROM v3_topic_locks")} if _exists(db, "v3_topic_locks") else set()


def revision(db):
    return mg.digest(list(map(tuple, db.execute("SELECT id,version,redirect FROM topic ORDER BY id"))),
                     list(map(tuple, db.execute("SELECT * FROM topic_member ORDER BY fact_id,position"))),
                     sorted(locks(db)))


def _init(db):
    db.execute("CREATE TABLE IF NOT EXISTS v3_topic_locks(fact_id TEXT PRIMARY KEY)")
    db.execute("CREATE TABLE IF NOT EXISTS v3_topic_batches(id INTEGER PRIMARY KEY, before_json TEXT, after_key TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS v3_topic_draft(id INTEGER PRIMARY KEY, scope TEXT, choices TEXT)")


def _raw(db, key):
    return [r[0] for r in db.execute("SELECT topic_id FROM topic_member WHERE fact_id=? ORDER BY position", (key,))]


def _guard(db, facts, keys, authority):
    return mg.digest(authority, revision(db), [(k, visibility.revision(facts[k])) for k in sorted(keys)])


def _validate(db, facts, choices):
    entries, roots, _ = topics._catalog(db, list(facts.values()))
    known = dict(db.execute("SELECT key,topic_id FROM topic_name"))
    all_roots = topics._roots(db)
    for key, labels in choices.items():
        if key not in facts or not labels:
            raise Blocked("source_denied")
        for tid in _raw(db, key):
            if roots.get(tid) != all_roots[tid]:
                raise Blocked("source_denied")
        seen = set()
        for name in labels:
            folded = topics._clean(name).casefold()
            if len(name) > 256 or "\0" in name:
                raise ValueError("Invalid topic")
            tid = known.get(folded)
            if tid and (tid not in roots or all_roots[tid] not in entries):
                raise Blocked("source_denied")
            target = roots[tid] if tid else folded
            if target in seen:
                raise ValueError("Duplicate topic")
            seen.add(target)
    return entries


def _invalidate(db, keys):
    db.executemany("""UPDATE topic_digest SET stale=1 WHERE id IN
                   (SELECT digest_id FROM topic_coverage WHERE fact_id=?)""", [(k,) for k in keys])
    db.execute("UPDATE v3_fact_state SET revision=revision+1")


def assign(db, facts, choices, *, authority, manual=False):
    _validate(db, facts, choices)
    _init(db)
    locked = locks(db)
    before = {}
    original_ids = {row[0] for row in db.execute("SELECT id FROM topic")}
    for key, labels in choices.items():
        if not manual and key in locked:
            raise Blocked("stale_revision")
        old = _raw(db, key)
        topics.assign(db, facts[key], labels[0], labels[1:])
        if manual:
            db.execute("INSERT OR IGNORE INTO v3_topic_locks VALUES(?)", (key,))
        if old != _raw(db, key) or manual and key not in locked:
            before[key] = [old, key in locked]
    if before:
        _invalidate(db, before)
        created = [row[0] for row in db.execute("SELECT id FROM topic") if row[0] not in original_ids]
        db.execute("INSERT INTO v3_topic_batches(before_json,after_key) VALUES(?,?)",
                   (json.dumps([before, created]), _guard(db, facts, before, authority)))
    return dict(status="applied", changed_ids=list(before))


def _latest(db, facts, authority):
    if _exists(db, "v3_topic_batches"):
        row = db.execute("SELECT * FROM v3_topic_batches ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            before, created = json.loads(row["before_json"])
            if before.keys() <= facts.keys() and row["after_key"] == _guard(db, facts, before, authority):
                return row["id"], before, created
    return None


def undo(db, facts, authority):
    latest = _latest(db, facts, authority)
    if not latest:
        raise Blocked("stale_revision")
    number, before, created = latest
    for key, (original, locked) in before.items():
        touched = set(original + _raw(db, key))
        db.execute("DELETE FROM topic_member WHERE fact_id=?", (key,))
        db.executemany("INSERT INTO topic_member VALUES(?,?,?)", [(key, i, t) for i, t in enumerate(original)])
        db.executemany("UPDATE topic SET version=version+1 WHERE id=?", [(t,) for t in touched])
        if not locked:
            db.execute("DELETE FROM v3_topic_locks WHERE fact_id=?", (key,))
    # Remove only this batch's new, now empty labels. A retained digest or
    # redirect is a dependency, so fail closed instead of deleting it.
    for tid in created:
        if db.execute("SELECT 1 FROM topic_digest WHERE topic_id=?", (tid,)).fetchone():
            raise Blocked("stale_revision")
        db.execute("DELETE FROM topic_name WHERE topic_id=?", (tid,))
        db.execute("DELETE FROM topic WHERE id=?", (tid,))
    _invalidate(db, before)
    db.execute("DELETE FROM v3_topic_batches WHERE id=?", (number,))
    return dict(status="applied", changed_ids=list(before))


def _draft(db):
    if _exists(db, "v3_topic_draft"):
        row = db.execute("SELECT scope, choices FROM v3_topic_draft WHERE id=1").fetchone()
        if row:
            return row[0], json.loads(row[1])
    return None, {}


class Draft:
    def __init__(self, app, session, m):
        self.app, self.session, self.m = app, session, m
        self.stamp = read_stamp(m)
        self.facts = {f.id: f for f in visibility.authorized(m, active=True)}
        self.settings = organize._settings(app, session, m)
        with m.facts._connection(write=False) as db:
            self.membership = revision(db)
            self.locked = locks(db) & self.facts.keys()
            self.scope = mg.digest(self.stamp, self.settings, self.membership,
                                   [(k, visibility.revision(f)) for k, f in self.facts.items()])
            self.saved, self.choices = _draft(db)
            self.authority = self.stamp[:1] + self.stamp[2:]
            self.latest = _latest(db, self.facts, self.authority)
        self.stale = self.saved is not None and self.saved != self.scope
        self.key = mg.digest(self.scope, self.saved, self.choices, self.latest)
        self.todo = [f for k, f in self.facts.items() if k not in self.locked and k not in self.choices]
        if read_stamp(m) != self.stamp:
            raise Blocked("stale_revision")

    def check(self, db):
        if (self.membership != revision(db) or _draft(db) != (self.saved, self.choices)
                or read_stamp(self.m) != self.stamp):
            raise Blocked("stale_revision")

    def view(self):
        if self.stale:
            raise Blocked("stale_revision")
        facts = list(self.facts.values())
        with self.m.facts._connection(write=False) as db:
            self.check(db)
            names = organize._catalog(db, facts)
        for key, labels in self.choices.items():
            for label in labels:
                names.setdefault(label, self.facts[key].content[:64])
        counts = dict(total=len(facts), pending=len(self.todo), covered=len(facts)-len(self.todo),
                      topics=len(names), legacy_index_missing=False)
        return counts, self.todo, names, self.stamp, facts

    def describe(self):
        result = dict(revision=self.key, total=len(self.facts), pending=len(self.todo), locked=len(self.locked),
                      saved=self.saved is not None, stale=self.stale, ready=False, can_undo=bool(self.latest))
        if self.stale:
            return result
        _, todo, names, _, facts = self.view()
        quote = organize.estimate(self.app, self.session, self.m, todo, names,
                                  settings=self.settings, include_vectors=False)
        with self.m.facts._connection(write=False) as db:
            self.check(db)
            entries, roots, _ = topics._catalog(db, facts)
            rows = []
            existing = {name.casefold() for t in entries.values() for name in [t["name"], *t["aliases"]]}
            added, moved, kept, links = set(), 0, 0, 0
            origins = {}
            memberships = {}
            for fid, tid in db.execute("SELECT fact_id,topic_id FROM topic_member ORDER BY fact_id,position"):
                if fid in self.facts:
                    memberships.setdefault(fid, {})[roots[tid]] = None
            for key, fact in self.facts.items():
                ids = memberships.get(key, ())
                old = [entries[t]["name"] for t in ids]
                after = self.choices.get(key, old if key in self.locked else [])
                if after:
                    added.update(name.casefold() for name in after if name.casefold() not in existing)
                    moved += bool(old and old[0] != after[0])
                    if old:
                        origins.setdefault(after[0], set()).add(old[0])
                    kept += old == after
                    links += len(after) - 1
                rows.append(dict(id=key, content=fact.content, before=old, after=after,
                                 aliases=[a for t in ids for a in entries[t]["aliases"]], locked=key in self.locked))
        combined = [dict(destination=name, sources=sorted(sources))
                    for name, sources in origins.items() if len(sources) > 1]
        result.update(ready=bool(self.choices and not todo), combined=combined,
                      added=len(added), moved=moved,
                      kept=kept, primary=len(rows)-len(todo), related=links)
        return dict(result, items=rows, topics=len(entries), model=quote["model"], pages=quote["pages"],
                    cost=quote["topic_cost"], limit=quote["limit"], budget=host.budget_snapshot(self.m),
                    daily_calls=self.m._cfg.get("v3_daily_calls"), global_calls=self.m._global_memory_cfg.get("v3_total_calls"),
                    can_generate=bool(todo and quote["organize"] and self.settings[-1]),
                    reason="page_capacity" if todo and quote["model"] and quote["pages"] is None else "")

    def save(self, db, page, raw, names):
        self.check(db)
        # Run the same parser and evidence checks without touching legacy checkpoints.
        with closing(sqlite3.connect(":memory:")) as scratch:
            scratch.row_factory = sqlite3.Row
            topics.init(scratch)
            organize._claim(scratch, "draft")
            missing = organize._apply(scratch, page, raw, names)
            additions = {key: topics.for_fact(scratch, key) for key in page if key not in missing}
        entries = _validate(db, self.facts, additions)
        # Show the actual destination, including aliases and earlier pages'
        # spelling. Never compare model output against hidden catalog labels.
        canonical = {label.casefold(): item["name"] for item in entries.values()
                     for label in [item["name"], *item["aliases"]]}
        for labels in self.choices.values():
            for label in labels:
                canonical.setdefault(label.casefold(), label)
        for key, labels in additions.items():
            additions[key] = [canonical.setdefault(label.casefold(), label) for label in labels]
        _init(db)
        self.choices.update(additions)
        self.saved = self.scope
        self.todo = [f for f in self.todo if f.id not in additions]
        db.execute("INSERT OR REPLACE INTO v3_topic_draft VALUES(1,?,?)", (self.scope, json.dumps(self.choices)))
        return missing


def cancel(db):
    if _exists(db, "v3_topic_draft"):
        db.execute("DELETE FROM v3_topic_draft")
