"""Generation-local topic index. The caller owns the transaction and source authorization."""
from collections import defaultdict
from hashlib import sha256
import json
import time
import unicodedata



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
    db.execute("CREATE INDEX IF NOT EXISTS by_topic_member ON topic_member(topic_id,fact_id)")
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


def _binding_roots(db, fact_id, by_id, requested=()):
    """Never let an assignment supply its own proof of a topic's visibility.

    Command groups can have unsaved changes. Other writers use the transaction's
    stored members. Standalone indexes (e.g. preview scratch DBs) have no facts.
    """
    roots = _roots(db)
    retired = set()
    if not requested and all(tid == root for tid, root in roots.items()):
        return roots, retired
    if by_id is None and (
            not db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_facts'").fetchone()
            or not db.execute("SELECT 1 FROM v3_facts LIMIT 1").fetchone()):
        # Initial bulk loads can build memberships before inserting the facts.
        return roots, retired

    now = time.time()

    def state(tid):
        from .store import load_fact
        reasons = set()
        for fid, in db.execute("SELECT fact_id FROM topic_member WHERE topic_id=?", (tid,)):
            f = by_id.get(fid) if by_id is not None else load_fact(db, fid)
            if (f and not f.merged_into and not f.timeline.get("hidden")
                    and (f.expires_at is None or f.expires_at > now)
                    and ((not f.archived and not f.archive_reason)
                         or (f.archived and f.archive_reason == "consolidated"))):
                return "visible"
            reasons.add(f.archive_reason if f and f.archived else None)
        if reasons == {"source_changed"}:
            return "withdrawn"
        if reasons <= {"archived", "source_changed"}:
            return "inactive"
        return "denied"

    for tid in requested:
        status = state(tid)
        if status == "visible":
            continue
        # Only an exact, standalone label can be supplied anew. Never use
        # an inactive name as a bridge to an alias, scope, digest or merge.
        if status == "denied" or not db.execute("""
                SELECT 1 FROM topic WHERE id=? AND name=? AND scope='' AND redirect IS NULL
                AND NOT EXISTS (SELECT 1 FROM topic WHERE redirect=?)
                AND NOT EXISTS (SELECT 1 FROM topic_digest WHERE topic_id=?)
                AND (SELECT count(*) FROM topic_name WHERE topic_id=?)=1
                """, (tid, requested[tid], tid, tid, tid)).fetchone():
            from .operations import Blocked
            raise Blocked("source_denied")
        if status == "withdrawn":
            retired.add(tid)
    # Check only redirects touched by this assignment, including the old routes.
    touched = set(requested)
    touched.update(tid for tid, in db.execute("SELECT topic_id FROM topic_member WHERE fact_id=?", (fact_id,)))
    for tid in touched:
        root = roots[tid]
        if root != tid and root not in requested and state(root) != "visible":
            roots[tid] = tid
    return roots, retired


def assign(db, fact, name, related, *, aliases=(), scope=None, by_id=None, restore=False):
    """Exact reuse only. Position zero is primary. Validate all labels before writing."""
    if not fact.id or not isinstance(related, (list, tuple)) or not isinstance(aliases, (list, tuple)):
        raise ValueError("Invalid topic membership")
    names = [_clean(s) for s in (name, *related)]
    labels = [_clean(s) for s in aliases]
    if scope is not None:
        scope = _clean(scope) if scope else ""
    raw = dict(db.execute("SELECT key,topic_id FROM topic_name"))
    requested = {raw[key]: s for s in names + labels if (key := s.casefold()) in raw}
    # Restoration replays a verified prior membership, never a later redirect.
    if restore:
        roots, retired = {tid: tid for tid in _roots(db)}, set()
    else:
        roots, retired = _binding_roots(db, fact.id, by_id, requested)
    known = {key: roots[tid] for key, tid in raw.items()}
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
        elif known[key] in retired:
            # Keep revoked memberships on the old ID. Only the name lookup
            # moves, inside the same savepoint as the new evidence.
            tid = "t_" + _hash([key, known[key]])[:32]
            db.execute("INSERT INTO topic(id,name,scope) VALUES(?,?,?)", (tid, label, ""))
            db.execute("UPDATE topic_name SET topic_id=? WHERE key=?", (tid, key))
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


def owner_assigned(db, fact_id):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v3_topic_locks'").fetchone()
                and db.execute("SELECT 1 FROM v3_topic_locks WHERE fact_id=?", (fact_id,)).fetchone())


def for_fact(db, fact_id, *, by_id=None):
    names = dict(db.execute("SELECT id,name FROM topic"))
    roots, _ = _binding_roots(db, fact_id, by_id)
    return [names[t] for t in _members(db, fact_id, roots)]


def original_names(db, fact_id):
    return [name for name, in db.execute(
        "SELECT t.name FROM topic_member m JOIN topic t ON t.id=m.topic_id "
        "WHERE m.fact_id=? ORDER BY m.position", (fact_id,))]


def visible_memberships(db, facts):
    """Read ordered membership without revealing a redirect's invisible endpoint."""
    visible = {f.id for f in facts}
    result = {f.id: [] for f in facts}
    if not visible or not db.execute("SELECT 1 FROM sqlite_master WHERE name='topic_member'").fetchone():
        return result
    rows = [(fid, tid) for fid, tid in db.execute(
        "SELECT fact_id,topic_id FROM topic_member ORDER BY fact_id,position") if fid in visible]
    allowed = {tid for _, tid in rows}
    roots = _roots(db)
    names = dict(db.execute("SELECT id,name FROM topic"))
    for fid, tid in rows:
        target = roots[tid]
        name = names[target if target in allowed else tid]
        if name not in result[fid]:
            result[fid].append(name)
    return result


def primary_names(db, facts):
    """Never mutate the versioned source facts with the derived view."""
    names = visible_memberships(db, facts)
    return {f.id: names[f.id][0] if names[f.id] else f.timeline.get("topic", "") for f in facts}


def proposal(label, directory, *, distinct=False):
    """Resolve spelling and explicit aliases only. Never infer scope from a suffix."""
    name = _clean(label)
    known = {}
    for item in directory:
        if isinstance(item, str):
            item = {"name":item}
        for alias in [item["name"], *item.get("aliases", ())]:
            known[_clean(alias).casefold()] = item["name"]
    return known.get(name.casefold(), name)


def regroup(db, facts, assignments, *, locked=()):
    """Apply a complete, reviewed old-index ID -> canonical name map atomically.

    The source memberships and summaries stay attached to the original IDs.
    There is no numerical target. Never match a name from an invisible topic.
    """
    if not db.in_transaction:
        raise ValueError("A caller-owned transaction is required")
    entries, roots, members = _catalog(db, facts)
    if set(entries) != set(assignments):
        raise ValueError("Incomplete or stale topic map")
    owners = dict(db.execute("SELECT key,topic_id FROM topic_name"))
    groups = defaultdict(list)
    names = {}
    for tid, value in assignments.items():
        label = _clean(value)
        key = label.casefold()
        names.setdefault(key, label)
        groups[key].append(tid)
    locked = set(locked)
    plan = []
    for key, ids in groups.items():
        existing = owners.get(key)
        if existing is not None and (existing not in roots or roots[existing] not in ids):
            raise ValueError("Topic alias belongs to another group")
        root = roots[existing] if existing else min(ids, key=lambda tid: (-len(members[tid]), tid))
        if len(ids) > 1 or names[key] != entries[root]["name"]:
            if any(members[tid] & locked for tid in ids):
                raise ValueError("Topic assignment locked")
            plan.append((root, names[key], ids, existing))
    db.execute("SAVEPOINT regroup_catalog")
    try:
        for root, label, ids, existing in plan:
            if existing is None:
                db.execute("INSERT INTO topic_name VALUES(?,?,?)", (label.casefold(), label, root))
            if label != entries[root]["name"]:
                db.execute("UPDATE topic SET name=?,scope='',version=version+1 WHERE id=?", (label, root))
            for src in ids:
                if src != root:
                    merge(db, src, root)
        db.execute("RELEASE regroup_catalog")
    except Exception:
        db.execute("ROLLBACK TO regroup_catalog")
        db.execute("RELEASE regroup_catalog")
        raise
    return len(groups)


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


def _span_key(ref):
    return f"{ref['source']}:{ref['id']}#{ref['start_char']}-{ref['end_char']}"


def _record_ref(fact):
    """An assertion revision, never a fabricated chat reference."""
    from .visibility import revision
    return "record:" + _hash([fact.id, revision(fact)])


def reviewed_link(db, source, target):
    """Only connect an authorized pair, without asserting chronology or causality."""
    from ..fact_operations import _protected
    if (source.subject != target.subject or source.id == target.id
            or any(not f.is_active() or _protected(f) or f.timeline.get("hidden")
                   for f in (source, target))):
        raise ValueError("Invalid record pair")
    if db.execute("SELECT 1 FROM topic_edge WHERE src=? AND dst=? AND relation='related_to' AND active",
                  (source.id, target.id)).fetchone():
        return False
    return link(db, source.id, target.id, "related_to",
                evidence=[_record_ref(source), _record_ref(target)])


def supported_edges(db, facts, rows, verify=None):
    """Require visible endpoints and independently authorized evidence for each edge."""
    pending = {}
    for src, dst, relation, version, raw in rows:
        if src not in facts or dst not in facts:
            continue
        citations = set(json.loads(raw))
        if not citations:
            continue
        key = (src, dst, relation, version)
        if any(key.startswith("record:") for key in citations):
            # Callers supply the authorized projection. Both endpoints must
            # still exist, be visible and match the original decision.
            expected = {_record_ref(facts[src]), _record_ref(facts[dst])}
            if (relation == "related_to" and len(expected) == 2 and expected <= citations
                    and all(facts[k].is_active() for k in (src, dst))):
                citations -= expected
                if not citations:
                    yield (src, dst, relation, version)
                    continue
            else:
                continue
        refs = {_span_key(r) for fid in (src, dst) for r in facts[fid].evidence if r.get("quote_hash")}
        if citations <= refs:
            yield key
        elif verify:
            pending[key] = citations - refs
    if not pending:
        return

    # A later message can establish a relationship without changing either fact.
    # Inspect its existing, reversible link receipt. Never promote the quotation
    # into the endpoint facts or grant access based on a message ID alone.
    from .undo import link_evidence
    proof = link_evidence(db, pending)
    if proof:
        for key in verify(proof):
            if key in proof:
                yield key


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
    key = fact.timeline.get("id") or fact.timeline.get("event_id")
    if key or fact.kind not in ("experience", "event") or not fact.event_date:
        return key
    # Older dated occurrences may have source messages but no event identifier.
    # The same source set must not count as two separate occurrences.
    refs = sorted({(r["source"], str(r["id"])) for r in fact.evidence
                   if r.get("source") and r.get("id") and r.get("content_hash")})
    return "source:" + _hash(refs) if refs else None


def _revision(f):
    # Archive bookkeeping changes after publication. Bind the underlying assertion and sources.
    return _hash([f.content, f.subject, f.kind, f.event_status, f.event_date, f.date_basis,
                  f.occurred_from, f.occurred_to, f.expires_at, f.timeline, f.evidence])


def _digest_id(topic, rows, summary):
    return "d_" + _hash([topic, rows, summary])[:32]


def consolidate(db, facts, member_ids, summary, *, previous=None):
    if not isinstance(summary, str) or not summary.strip() or len(set(member_ids)) != len(member_ids):
        raise ValueError("Expected a summary and unique members")
    by_id = {f.id: f for f in facts}
    members = [by_id.get(key) for key in sorted(member_ids)]
    if len(members) < (1 if previous else 2) or any(
        not f or not f.is_active() or f.is_manual or f.pinned or f.curation_protected
        or not _event(f) or f.kind not in ("event", "experience")
        or f.status_on() not in ("", "completed") for f in members
    ):
        raise ValueError("Expected eligible occurrences")
    if previous:
        prior = db.execute("SELECT topic_id FROM topic_digest WHERE id=? AND NOT stale", (previous,)).fetchone()
        old = coverage(db, previous)
        if not prior or not old or not all(_matches(by_id.get(r["fact_id"]), r) for r in old):
            raise ValueError("stale_revision")
        known = {r["fact_id"] for r in old}
        if not set(member_ids) - known:
            raise ValueError("missing_new_member")
        members = [by_id[k] for k in sorted(known.union(member_ids))]
    if len({_event(f) for f in members}) < 2 or len({f.subject for f in members}) != 1:
        raise ValueError("Expected distinct events for the same subject")
    roots = _roots(db)
    groups = [_members(db, f.id, roots) for f in members]
    topic = next((t for t in groups[0] if all(t in group for group in groups)), None)
    if not topic:
        raise ValueError("No shared topic")
    if previous:
        topic = roots.get(prior[0], prior[0])
        if not all(topic in group for group in groups):
            raise ValueError("No shared topic")
        db.execute("UPDATE topic_digest SET stale=1 WHERE id=?", (previous,))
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


def _catalog(db, facts, *, management=False, series=None):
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
            if series is not None and len(rows) >= 2 and db.execute(
                    "SELECT 1 FROM v3_changes c JOIN v3_review_undo u ON c.operation_id=u.change_id "
                    "WHERE c.result_id=? AND c.action='consolidate' AND c.evidence='[]'", (did,)).fetchone():
                # Only continuations derived entirely from authorized members.
                series[did] = dict(topic=entries[root]["name"], content=body,
                                   members=[r["fact_id"] for r in rows])
            entry = entries[root]
            entry["summary"] += ("\n\n" if entry["summary"] else "") + body
    return entries, roots, membership


def candidates(db, query="", limit=5, *, facts=None, vector_ids=()):
    """Prefer explicit topic addresses, otherwise combine authorized BM25 and vector hits."""
    if limit <= 0:
        return []
    entries, roots, _ = _catalog(db, _snapshot(db, facts))
    if query.strip():
        key = _clean(query).casefold()
        if roots.get(key) in entries:
            return [entries[roots[key]]]
        for row in entries.values():
            if any(text.casefold() == key for text in (row["name"], *row["aliases"])):
                return [row]
    from .lexical import topic_hits
    ranked = topic_hits(entries.values(), query, vector_ids)
    return [entries[key] for key in ranked[:limit]]
