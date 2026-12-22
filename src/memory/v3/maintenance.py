"""Bounded review piggybacks on a normal decision. No model or scheduler here."""
from collections import defaultdict
from hashlib import sha256
import json

from ..fact_operations import _protected, rank_related
from .visibility import revision


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS v3_review(
        fact_id TEXT PRIMARY KEY, signature TEXT NOT NULL)""")


def refresh(db):
    """Invalidate completed reviews once. Normal pages drain the backlog."""
    if not db.in_transaction:
        raise RuntimeError("Review refresh requires a transaction")
    return db.execute("UPDATE v3_review SET signature='' WHERE signature<>''").rowcount


def duplicate(db, source, target):
    """Only bookkeeping and citation differences may disappear in an old-only merge."""
    from . import topics

    def assertion(fact):
        data = fact.snapshot()
        for key in ("id", "updated_at", "recorded_at", "record_version", "change_type", "evidence"):
            data.pop(key)
        data["timeline"].pop("id", None)
        data["content"] = " ".join(fact.content.split())
        return data

    if not source.content.strip() or assertion(source) != assertion(target):
        return False
    if topics.for_fact(db, source.id) != topics.for_fact(db, target.id):
        return False
    # Applying a merge invalidates links on both ends, including incoming ones.
    pair = (source.id, target.id)
    return not db.execute("SELECT 1 FROM topic_edge WHERE active AND (src IN (?,?) OR dst IN (?,?)) LIMIT 1",
                          pair + pair).fetchone()


def select(db, active, catalog, ranked, rules, today, *, review_all=False):
    """Return a small comparison set, its public description and private coverage."""
    from . import topics
    primary = topics.primary_names(db, active)
    by_id = {f.id: f for f in active}
    previous = {k: (sig, seq) for k, sig, seq in db.execute(
        "SELECT fact_id,signature,rowid FROM v3_review")}
    edges = defaultdict(list)
    refs = {f"{r['source']}:{r['id']}#{r.get('start_char')}-{r.get('end_char')}"
            for f in active for r in f.evidence if r.get("quote_hash")}
    for src, dst, label, version, evidence in db.execute(
            "SELECT src,dst,relation,version,evidence FROM topic_edge WHERE active ORDER BY src,dst,relation"):
        if src not in by_id or dst not in by_id:
            continue
        citations = json.loads(evidence)
        if not citations or not refs.issuperset(citations):
            continue
        for key in (src, dst):
            edges[key].append((src, dst, label, version))
    summaries = {t["name"]: t["summary"] for t in catalog if t.get("summary")}
    buckets = defaultdict(list)
    last = defaultdict(int)
    pending = {}
    for f in active:
        topic = primary[f.id] or f.category
        group = (topic, f.subject)
        buckets[group].append(f)
        prior, seq = previous.get(f.id, (None, 0))
        last[group] = max(last[group], seq)
        if _protected(f):
            continue
        data = [rules, revision(f), f.status_on(today), edges[f.id], topic, summaries.get(topic)]
        signature = sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()
        if review_all or signature != prior:
            pending[f.id] = signature
    if not pending:
        return [], {}, {}

    # Pick changed items from least recently served topics. Keep space for
    # previously reviewed neighbours even when the pending set is very large.
    priority = {f.id: i for i, f in enumerate(ranked)}
    selected = {}
    seeds = []
    queues = []
    for group in sorted(buckets, key=lambda g: (last[g], g)):
        items = [f for f in buckets[group] if f.id in pending]
        if items:
            items.sort(key=lambda f: (priority.get(f.id, 99), not edges[f.id],
                                      previous.get(f.id, ("", 0))[1], f.updated_at, f.id))
            queues.append(items)
    for i in range(4):
        for items in queues:
            if i < len(items) and len(seeds) < 4:
                seeds.append(items[i])
    for f in seeds:
        selected[f.id] = f
    for f in seeds:
        if len(selected) >= 6:
            break
        group = (primary[f.id] or f.category, f.subject)
        peers = [p for p in buckets[group] if p.id not in selected]
        linked = [by_id[b if a == f.id else a] for a, b, *_ in edges[f.id]]
        matches = rank_related(peers, f.content, limit=2)
        # A changed fact may have landed under a competing heading. Show the
        # nearest same-subject alternative, never merge on overlap alone.
        alternatives = [other for other in active if other.subject == f.subject
                        and other.id not in selected and primary[other.id] != primary[f.id]]
        cross = rank_related(alternatives, f.content, limit=1)
        for peer in [*linked, *cross, *matches, *peers]:
            if peer.id not in selected:
                selected[peer.id] = peer
                break
    covered = {k: pending[k] for k in selected if k in pending}
    links = [[a, b, label] for k in selected for a, b, label, _ in edges[k]
             if a == k and b in selected]
    names = {primary[f.id] or f.category for f in selected.values()}
    view = dict(pending_ids=list(covered), compare_ids=list(selected),
                previously_reviewed=[k for k in selected if k in previous],
                remaining=len(pending) - len(covered), links=links,
                summaries={k: v[-480:] for k, v in summaries.items() if k in names})
    return list(selected.values()), view, covered


def bind(reply, work, context):
    """Only the host can attach the allowlist and terminal coverage receipt."""
    commands = reply["operations"]
    scope = work.get("_review", {})
    complete = not (reply["reads"] or reply["remaining"] or reply["continue"] or context.get("unresolved"))
    for op in commands:
        if any(k.startswith("_") for k in op):
            raise ValueError("reserved memory field")
        if op.get("op") in ("archive", "merge", "consolidate") and "evidence" not in op:
            op["_review"] = scope
        ids = [op[k] for k in ("id", "target_id") if k in op]
        members = op.get("member_ids", [])
        if not isinstance(members, list) or any(k not in work["visible_ids"] for k in ids + members):
            complete = False
    if complete and work.get("_coverage"):
        commands.append(dict(op="keep", _coverage=work["_coverage"]))
    return reply


def acknowledge(db, coverage):
    db.executemany("INSERT OR REPLACE INTO v3_review(fact_id,signature) VALUES(?,?)", coverage.items())
