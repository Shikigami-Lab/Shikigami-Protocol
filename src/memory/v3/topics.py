"""Generation-local topic index. The caller owns the transaction and source authorization."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
from math import log1p
import re
import unicodedata

from ..bm25_retriever import _tokenize
from ..recall import _rrf_merge


def init(db):
    # executescript would commit a pending batch.
    for ddl in (
        """topic(id TEXT PRIMARY KEY, name TEXT NOT NULL, scope TEXT NOT NULL,
                 version INTEGER DEFAULT 1, redirect TEXT REFERENCES topic(id))""",
        """topic_name(key TEXT PRIMARY KEY, label TEXT NOT NULL, topic_id TEXT REFERENCES topic(id))""",
        """topic_member(fact_id TEXT, position INTEGER, topic_id TEXT REFERENCES topic(id),
                        PRIMARY KEY(fact_id,position), UNIQUE(fact_id,topic_id))""",
        """topic_edge(src TEXT, dst TEXT, relation TEXT, evidence TEXT, version INTEGER DEFAULT 1,
                      active INTEGER DEFAULT 1, PRIMARY KEY(src,dst,relation))""",
        """topic_digest(id TEXT PRIMARY KEY, topic_id TEXT REFERENCES topic(id),
                        body TEXT NOT NULL, stale INTEGER DEFAULT 0)""",
        """topic_coverage(digest_id TEXT REFERENCES topic_digest(id), fact_id TEXT, version INTEGER,
                          event_id TEXT, event_date TEXT, revision TEXT, PRIMARY KEY(digest_id,fact_id))""",
    ):
        db.execute("CREATE TABLE IF NOT EXISTS " + ddl)
    db.execute("CREATE INDEX IF NOT EXISTS by_covered_fact ON topic_coverage(fact_id)")
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_changes'").fetchone():
        # Receipts are append-only. Losing one must not turn a command into
        # a summary derived solely from its members.
        db.execute("""CREATE INDEX IF NOT EXISTS by_consolidation ON v3_changes(result_id)
                      WHERE action='consolidate'""")
        for event in ("DELETE", "UPDATE"):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS retire_digest_on_{event}
                         AFTER {event} ON v3_changes WHEN OLD.action='consolidate'
                         BEGIN UPDATE topic_digest SET stale=1 WHERE id=OLD.result_id; END""")


def _clean(name):
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Empty topic name")
    return " ".join(unicodedata.normalize("NFKC", name).split())


def _hash(data):
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _roots(db):
    redirects = dict(db.execute("SELECT id,redirect FROM topic"))
    roots = {}
    for tid in redirects:
        current = tid
        seen = set()
        while redirects[current]:
            if current in seen:
                raise ValueError("Cyclic topic redirect")
            seen.add(current)
            current = redirects[current]
        roots[tid] = current
    return roots


def assign(db, fact, name, related, *, aliases=(), scope=None):
    """Exact reuse only. Position zero is primary. Validate all labels before writing."""
    if not fact.id or not isinstance(related, (list, tuple)) or not isinstance(aliases, (list, tuple)):
        raise ValueError("Invalid topic membership")
    names = [_clean(s) for s in (name, *related)]
    labels = [_clean(s) for s in aliases]
    if scope is not None:
        scope = _clean(scope) if scope else ""
    roots = _roots(db)
    known = {key: roots[tid] for key, tid in db.execute("SELECT key,topic_id FROM topic_name")}
    primary = known.get(names[0].casefold())
    if any(known.get(s.casefold(), primary) != primary for s in labels):
        raise ValueError("Alias belongs to another topic")
    ids = []
    for i, label in enumerate(names):
        key = label.casefold()
        if key not in known:
            tid = "t_" + _hash(key)[:32]
            db.execute("INSERT INTO topic(id,name,scope) VALUES(?,?,?)", (tid, label, ""))
            db.execute("INSERT INTO topic_name VALUES(?,?,?)", (key, label, tid))
            known[key] = tid
        tid = known[key]
        if not i:
            if scope is not None:
                db.execute("UPDATE topic SET scope=?,version=version+1 WHERE id=? AND scope<>?",
                           (scope, tid, scope))
            for alias in labels:
                if alias.casefold() not in known:
                    db.execute("INSERT INTO topic_name VALUES(?,?,?)", (alias.casefold(), alias, tid))
                    db.execute("UPDATE topic SET version=version+1 WHERE id=?", (tid,))
                    known[alias.casefold()] = tid
        if tid not in ids:
            ids.append(tid)
    old = _members(db, fact.id, roots)
    if old != ids:
        db.execute("DELETE FROM topic_member WHERE fact_id=?", (fact.id,))
        db.executemany("INSERT INTO topic_member VALUES(?,?,?)",
                       [(fact.id, pos, tid) for pos, tid in enumerate(ids)])
        db.executemany("UPDATE topic SET version=version+1 WHERE id=?", [(t,) for t in set(old + ids)])
    return ids[0]


def _members(db, fact_id, roots):
    rows = db.execute("SELECT topic_id FROM topic_member WHERE fact_id=? ORDER BY position", (fact_id,))
    return list(dict.fromkeys(roots[row[0]] for row in rows))


def for_fact(db, fact_id):
    names = dict(db.execute("SELECT id,name FROM topic"))
    return [names[t] for t in _members(db, fact_id, _roots(db))]


def primary_names(db, facts):
    """Resolve membership in this audience only. Do not mutate versioned payloads."""
    visible = {f.id for f in facts}
    result = {f.id: f.timeline.get("topic", "") for f in facts}
    if not visible or not db.execute("SELECT 1 FROM sqlite_master WHERE name='topic_member'").fetchone():
        return result
    rows = [(fid, tid, pos) for fid, tid, pos in db.execute(
        "SELECT fact_id,topic_id,position FROM topic_member") if fid in visible]
    allowed = {tid for _, tid, _ in rows}
    roots = _roots(db)
    names = dict(db.execute("SELECT id,name FROM topic"))
    for fid, tid, pos in rows:
        if pos == 0:
            target = roots[tid]
            result[fid] = names[target if target in allowed else tid]
    return result


# Activity qualifiers describe a view of a subject, not an alias for a
# second subject. Apply only to proposed labels, never existing headings.
_ACTIVITY_SUFFIX = re.compile(
    r"^(.{2,}?)(?:(?:与|、)(?:日常|平时|每日|每周|近期|阶段性)(?:记录|养护|维护|进展|总结|回顾|安排|计划)"
    r"|\s+and\s+(?:daily|weekly|routine) (?:logs?|updates?|progress|maintenance|reviews?))$", re.I)


def proposal(label, directory, *, distinct=False):
    """Normalize an activity heading, independent of the order of unseen pages.

    Related subjects, numerical qualifiers and explicit scopes remain distinct.
    Similarity is only a hint for the model. No stored topics are merged here.
    """
    name = _clean(label)
    key = name.casefold()
    known = {_clean(n).casefold(): n for n in directory}
    if key in known or distinct or any(c.isdigit() for c in key):
        return known.get(key, name)
    match = _ACTIVITY_SUFFIX.fullmatch(name)
    if not match:
        return name
    parent = match[1].strip()
    # Never collapse a pair of separately established headings.
    suffix = key[len(parent):].lstrip("与、 ").removeprefix("and ")
    return name if suffix in known else known.get(parent.casefold(), parent)


def merge(db, from_id, to_id):
    """Keep labels and membership rows intact as the undo record."""
    roots = _roots(db)
    if not from_id or not to_id or from_id == to_id or roots.get(from_id) != from_id or roots.get(to_id) != to_id:
        raise ValueError("Expected two distinct current topics")
    db.execute("UPDATE topic SET redirect=?,version=version+1 WHERE id=?", (to_id, from_id))
    db.execute("UPDATE topic SET version=version+1 WHERE id=?", (to_id,))


def undo_merge(db, from_id):
    target = _roots(db).get(from_id)
    if not target or target == from_id:
        raise ValueError("No such redirect")
    db.execute("UPDATE topic SET redirect=NULL,version=version+1 WHERE id=?", (from_id,))
    db.execute("UPDATE topic SET version=version+1 WHERE id=?", (target,))


def link(db, from_id, to_id, relation, *, evidence=()):
    if (not from_id or not to_id or from_id == to_id or
            relation not in ("related_to", "caused_by", "continues", "supersedes",
                             "contradicts", "summarizes")):
        raise ValueError("Invalid edge")
    if not isinstance(evidence, (list, tuple)) or any(not isinstance(r, str) or not r.strip() for r in evidence):
        raise ValueError("Invalid references")
    if relation == "caused_by" and not evidence:
        raise ValueError("Causality requires explicit evidence")
    if relation in ("supersedes", "summarizes") and db.execute("""
            WITH RECURSIVE path(id) AS (
              SELECT ? UNION SELECT dst FROM topic_edge JOIN path ON src=path.id
              WHERE active AND relation IN ('supersedes','summarizes'))
            SELECT 1 FROM path WHERE id=?""", (to_id, from_id)).fetchone():
        raise ValueError("Cyclic edge")
    prior = db.execute("SELECT evidence FROM topic_edge WHERE src=? AND dst=? AND relation=? AND active",
                       (from_id, to_id, relation)).fetchone()
    refs = set(evidence)
    if prior:
        refs.update(json.loads(prior[0]))
    return bool(db.execute("""
        INSERT INTO topic_edge(src,dst,relation,evidence) VALUES(?,?,?,?)
        ON CONFLICT(src,dst,relation) DO UPDATE SET active=1,version=version+1,
        evidence=excluded.evidence WHERE NOT active OR evidence<>excluded.evidence""",
        (from_id, to_id, relation, json.dumps(sorted(refs)))).rowcount)


def edges(db, from_id):
    return [{**dict(row), "evidence": json.loads(row["evidence"])} for row in db.execute(
        "SELECT dst AS to_id,relation,evidence,version FROM topic_edge WHERE src=? AND active", (from_id,))]


def unlink(db, from_id, to_id, relation):
    return bool(db.execute("UPDATE topic_edge SET active=0,version=version+1 "
                           "WHERE src=? AND dst=? AND relation=? AND active",
                           (from_id, to_id, relation)).rowcount)


def invalidate(db, fact_id):
    db.execute("UPDATE topic_digest SET stale=1 WHERE id IN "
               "(SELECT digest_id FROM topic_coverage WHERE fact_id=?)", (fact_id,))
    db.execute("UPDATE topic_edge SET active=0,version=version+1 WHERE active AND (src=? OR dst=?)",
               (fact_id, fact_id))


def _event(fact):
    return fact.timeline.get("id") or fact.timeline.get("event_id")


def _revision(f):
    # Archive bookkeeping changes after publication. Bind the underlying assertion and sources.
    return _hash([f.content, f.subject, f.kind, f.event_status, f.event_date, f.date_basis,
                  f.occurred_from, f.occurred_to, f.expires_at, f.timeline, f.evidence])


def _digest_id(topic, rows, summary):
    return "d_" + _hash([topic, rows, summary])[:32]


def consolidate(db, facts, member_ids, summary):
    if not isinstance(summary, str) or not summary.strip() or len(set(member_ids)) != len(member_ids):
        raise ValueError("Expected a summary and unique members")
    by_id = {f.id: f for f in facts}
    members = [by_id.get(key) for key in sorted(member_ids)]
    if len(members) < 2 or any(
        not f or not f.is_active() or f.is_manual or f.pinned or f.curation_protected
        or not _event(f) or f.kind not in ("event", "experience")
        or f.status_on() not in ("", "completed") for f in members
    ):
        raise ValueError("Expected eligible occurrences")
    if len({_event(f) for f in members}) < 2 or len({f.subject for f in members}) != 1:
        raise ValueError("Expected distinct events for the same subject")
    roots = _roots(db)
    groups = [_members(db, f.id, roots) for f in members]
    topic = next((t for t in groups[0] if all(t in group for group in groups)), None)
    if not topic:
        raise ValueError("No shared topic")
    return _publish_digest(db, topic, members, summary)


def summarize(db, facts, topic_id, member_ids, summary):
    """Publish a projection of authorized active rows without changing their lifecycle."""
    if (not db.in_transaction or not isinstance(summary, str) or not summary.strip()
            or not member_ids or len(member_ids) != len(set(member_ids))):
        raise ValueError("Expected a nonempty topic summary and unique members")
    roots = _roots(db)
    by_id = {f.id:f for f in facts}
    members = []
    for key in sorted(member_ids):
        f = by_id.get(key)
        if (not f or not f.is_active() or f.archived or f.merged_into or f.timeline.get("hidden")
                or topic_id not in _members(db, key, roots)):
            raise ValueError("Invalid topic member")
        members.append(f)
    return _publish_digest(db, topic_id, members, summary.strip())


def _publish_digest(db, topic, members, summary):
    rows = [(f.id, f.record_version, _event(f), f.event_date or f.occurred_from, _revision(f))
            for f in members]
    did = _digest_id(topic, rows, summary)
    if db.execute("INSERT OR IGNORE INTO topic_digest(id,topic_id,body) VALUES(?,?,?)",
                  (did, topic, summary)).rowcount:
        db.executemany("INSERT INTO topic_coverage VALUES(?,?,?,?,?,?)", [(did, *r) for r in rows])
        db.execute("UPDATE topic SET version=version+1 WHERE id=?", (topic,))
    elif db.execute("SELECT stale FROM topic_digest WHERE id=?", (did,)).fetchone()[0]:
        raise ValueError("Revoked digest")
    return did


def coverage(db, digest_id):
    return [dict(r) for r in db.execute(
        "SELECT fact_id,version,event_id,event_date,revision FROM topic_coverage "
        "WHERE digest_id=? ORDER BY fact_id", (digest_id,))]


def _snapshot(db, facts):
    if facts is None and db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_facts'").fetchone():
        from .store import load_facts
        facts = load_facts(db)
    return facts


def _matches(f, row):
    if not f or _revision(f) != row["revision"]:
        return False
    return (f.record_version == row["version"] or
            (f.archived and f.archive_reason == "consolidated" and f.record_version == row["version"] + 1
             and not f.versions[-1].get("archived", True)))


def directory(db, *, facts=None):
    """Use the caller's authorized snapshot if supplied; never resurface missing members."""
    entries, _, _ = _catalog(db, _snapshot(db, facts), management=facts is None)
    return list(entries.values())


def _catalog(db, facts, *, management=False):
    from .visibility import blocked_digests

    visible = {f.id: f for f in facts or [] if f.is_active() or f.archive_reason == "consolidated"}
    raw = defaultdict(set)
    for fid, tid in db.execute("SELECT fact_id,topic_id FROM topic_member"):
        if facts is None or fid in visible:
            raw[tid].add(fid)
    # A redirect must not expose the name or scope of a hidden endpoint.
    roots = {tid: root if root in raw else tid for tid, root in _roots(db).items() if tid in raw}
    membership = defaultdict(set)
    for tid, root in roots.items():
        membership[root].update(raw[tid])
    entries = {r["id"]: dict(r, aliases=[], summary="") for r in db.execute(
        "SELECT id,name,scope,version FROM topic ORDER BY name")
        if r["id"] in membership}
    for label, tid in db.execute("SELECT label,topic_id FROM topic_name ORDER BY key"):
        entry = entries.get(roots.get(tid))
        if entry and label != entry["name"]:
            entry["aliases"].append(label)
    if not entries:
        return entries, roots, membership
    blocked = blocked_digests(db, facts, management=management)
    for did, tid, body in db.execute("SELECT id,topic_id,body FROM topic_digest WHERE NOT stale ORDER BY rowid"):
        root = roots.get(tid)
        if root not in entries or did in blocked:
            continue
        rows = coverage(db, did)
        if _digest_id(tid, [tuple(r.values()) for r in rows], body) != did:
            continue
        if all(
            r["fact_id"] in membership[root] and (facts is None or _matches(visible.get(r["fact_id"]), r))
            for r in rows
        ):
            entry = entries[root]
            entry["summary"] += ("\n\n" if entry["summary"] else "") + body
    return entries, roots, membership


def candidates(db, query, limit=5, *, facts=None, vector_ids=()):
    """Positive-IDF BM25 for small catalogs. Only fuse already authorized vector hits."""
    if limit <= 0 or not query.strip():
        return []
    query = _clean(query).casefold()
    facts = _snapshot(db, facts)
    entries, roots, membership = _catalog(db, facts)
    if not entries:
        return []
    if roots.get(query) in entries:
        return [entries[roots[query]]]
    active = {f.id: f.content for f in facts or [] if f.is_active()}
    corpus = {}
    for tid, row in entries.items():
        labels = [row["name"], *row["aliases"]]
        if any(label.casefold() == query for label in labels):
            return [row]
        examples = [active[fid] for fid in sorted(membership[tid] & active.keys())[:3]]
        corpus[tid] = Counter(_tokenize(" ".join([*labels, row["scope"], *examples])))
    n = len(corpus)
    average = sum(doc.total() for doc in corpus.values()) / n
    scores = Counter()
    for term in set(_tokenize(query)):
        count = sum(term in doc for doc in corpus.values())
        idf = log1p((n - count + 0.5) / (count + 0.5))
        for tid, doc in corpus.items():
            if term in doc:
                scores[tid] += idf * doc[term] / (doc[term] + 1.5 * (.25 + .75 * doc.total() / average))
    ranked = _rrf_merge([t for t, _ in scores.most_common()], [t for t in vector_ids if t in entries])
    return [entries[t] for t in ranked[:limit]]
