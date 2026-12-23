"""Generation-local reversal receipts. The caller owns the SQLite transaction."""
from hashlib import sha256
import json
import time

from ..long_term_store import LongTermFact, fact_action_revision
from . import store, topics, visibility
from .operations import Blocked


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS v3_undo(
        seq INTEGER PRIMARY KEY, change_id TEXT UNIQUE NOT NULL, job_id TEXT,
        proof TEXT NOT NULL, checksum TEXT NOT NULL, undone REAL)""")
    db.execute("CREATE INDEX IF NOT EXISTS v3_undo_job ON v3_undo(job_id,seq)")


def _hash(data):
    return sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _members(db, fid):
    return [row[0] for row in db.execute(
        "SELECT topic_id FROM topic_member WHERE fact_id=? ORDER BY position", (fid,))]


def _directory(db, proof):
    # Topic versions also change for unrelated new members. Bind only the
    # labels, scope and redirects on the two membership paths.
    paths = {}
    for field in ("members", "assigned"):
        for ids in proof[field].values():
            for tid in ids:
                while tid and tid not in paths:
                    row = db.execute("SELECT name,scope,redirect FROM topic WHERE id=?", (tid,)).fetchone()
                    if not row:
                        raise Blocked("stale_revision")
                    paths[tid] = list(row)
                    tid = row[2]
    return _hash(paths)


def _edge(db, key):
    row = db.execute("SELECT version,active,evidence FROM topic_edge WHERE src=? AND dst=? AND relation=?",
                     key).fetchone()
    return list(row) if row else None


def _digest(db, did):
    row = db.execute("SELECT topic_id,body,stale FROM topic_digest WHERE id=?", (did,)).fetchone()
    return _hash([list(row), topics.coverage(db, did)]) if row and not row[2] else None


def capture(db, op, targets):
    proof = {"members": {fid: _members(db, fid) for fid, _ in targets}}
    if op["op"] == "consolidate":
        proof["kept"] = op.get("keep_ids", [])
        if op.get("previous_digest"):
            proof["previous_digest"] = op["previous_digest"]
    if op["op"] == "link":
        key = [op["id"], op["target_id"], op.get("relation", "related_to")]
        proof.update(edge=key, prior=_edge(db, key))
    return proof


def _change(db, cid):
    row = db.execute("""SELECT payload_hash,result_id,action,targets,evidence
                        FROM v3_changes WHERE operation_id=?""", (cid,)).fetchone()
    if not row:
        raise Blocked("unknown_change")
    return list(row)


def record(db, job_id, cid, proof, after):
    change = _change(db, cid)
    proof.update(after=after, assigned={fid: _members(db, fid) for fid in after})
    proof["directory"] = _directory(db, proof)
    if "edge" in proof:
        proof["linked"] = _edge(db, proof["edge"])
    if change[2] == "consolidate":
        proof["digest"] = _digest(db, change[1])
    checksum = _hash([job_id, cid, change, proof])
    db.execute("INSERT INTO v3_undo(change_id,job_id,proof,checksum) VALUES(?,?,?,?)",
               (cid, job_id, json.dumps(proof), checksum))


def _job(db, job_id):
    row = db.execute("SELECT status,pending,checkpoint FROM runner_jobs WHERE page=?", (job_id,)).fetchone()
    if not row:
        raise Blocked("unknown_job")
    status, pending, raw = row
    if pending or status != "completed":
        raise Blocked("job_not_ready")
    expected = {}
    found = {}
    decisions = set()
    try:
        for cid, op, rid, targets in db.execute("""
                SELECT u.change_id,c.action,c.result_id,c.targets FROM v3_undo u LEFT JOIN v3_changes c
                ON c.operation_id=u.change_id WHERE job_id=? ORDER BY seq DESC""", (job_id,)):
            expected[cid] = (op, rid, [fid for fid, _ in json.loads(targets)] or [rid])
        checkpoint = json.loads(raw)
        if checkpoint.get("unresolved") or checkpoint.get("specializing"):
            raise Blocked("job_not_ready")
        requested = checkpoint.get("cognition_completed") or checkpoint.get("cognition")
        if requested:
            outcomes = checkpoint.get("cognition_results", {})
            if (any(outcomes.get(kind) not in ("unchanged", "disabled") for kind in requested)
                    or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v3_cognition'").fetchone()
                    or db.execute("SELECT 1 FROM v3_cognition WHERE job_id=?", (job_id,)).fetchone()):
                raise Blocked("external_effect")
        for result in checkpoint["results"]:
            if result["op"] in ("record", "propose_tracking"):
                raise Blocked("external_effect")
            if result["status"] in ("unchanged", "skipped"):
                continue
            if result["status"] != "applied" or result["change_id"] in found:
                raise Blocked("incomplete_receipt")
            oid = result["operation_id"]
            if not isinstance(oid, str) or not oid or oid in decisions:
                raise Blocked("incomplete_receipt")
            decisions.add(oid)
            found[result["change_id"]] = (result["op"], result["id"], result["changed_ids"])
    except Blocked:
        raise
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise Blocked("incomplete_receipt") from exc
    if not found or found != expected:
        raise Blocked("incomplete_receipt")
    return list(expected)


def _receipt(db, cid, change, job_id):
    row = db.execute("SELECT job_id,proof,checksum,undone FROM v3_undo WHERE change_id=?", (cid,)).fetchone()
    if not row:
        raise Blocked("incomplete_receipt")
    owner, raw, checksum, undone = row
    if undone is not None:
        raise Blocked("already_undone")
    try:
        proof = json.loads(raw)
        verified = checksum == _hash([owner, cid, change, proof])
    except (TypeError, ValueError) as exc:
        raise Blocked("incomplete_receipt") from exc
    if not verified:
        raise Blocked("incomplete_receipt")
    if job_id is not None and owner != job_id:
        raise Blocked("incomplete_receipt")
    if owner and not job_id:
        _job(db, owner)
    return proof


def link_evidence(db, pending):
    """Collect only citations belonging to live link changes, excluding undone receipts."""
    tables = db.execute("SELECT count(*) FROM sqlite_master WHERE type='table' "
                        "AND name IN ('v3_changes','v3_undo')").fetchone()[0]
    if tables != 2:
        return {}
    wanted = {key[:3]: key for key in pending}
    found = {key: {} for key in pending}
    sources = sorted({key[0] for key in pending})
    # Restrict interactive reads to the seed IDs. A full review may exceed
    # SQLite's bound-variable limit, so use one scan of link receipts there.
    params = sources if len(sources) <= 500 else []
    clause = " AND c.result_id IN (" + ",".join("?" for _ in params) + ")" if params else ""
    for cid, owner, raw, checksum, *change in db.execute("""
            SELECT c.operation_id,u.job_id,u.proof,u.checksum,c.payload_hash,
                   c.result_id,c.action,c.targets,c.evidence
            FROM v3_changes c JOIN v3_undo u ON u.change_id=c.operation_id
            WHERE c.action='link' AND u.undone IS NULL""" + clause + ' ORDER BY u.seq', params):
        try:
            receipt = json.loads(raw)
            key = wanted.get(tuple(receipt["edge"]))
            if key is None or _hash([owner, cid, change, receipt]) != checksum:
                continue
            for ref in json.loads(change[-1]):
                span = topics._span_key(ref)
                if span in pending[key] and ref.get("quote_hash"):
                    found[key][span] = ref
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return {key: list(refs.values()) for key, refs in found.items() if refs.keys() == pending[key]}


def _prior(fact, expected):
    if not fact.versions or fact.versions[-1].get("source_changed"):
        raise Blocked("source_denied")
    prior = LongTermFact.from_dict(fact.versions[-1])
    prior.versions = fact.versions[:-1]
    if fact_action_revision(prior) != expected or prior.id != fact.id:
        raise Blocked("stale_revision")
    if not prior.evidence or prior.archive_reason == "source_changed":
        raise Blocked("source_denied")
    return prior


class _Plan:
    """Walk the version chain in memory. Only publish the final state after all checks."""

    def __init__(self, db, allowed):
        self.db = db
        self.original = {f.id: f for f in store.load_facts(db)}
        self.facts = self.original.copy()
        self.allowed = allowed
        self.visible = {f.id: f for f in allowed}
        self.citations = {}
        self.members = {}
        self.edges = {}
        self.digests = set()
        self.previous = set()
        self.touched = {}
        self.changes = []

    def reverse(self, cid, change, proof):
        _, result, op, targets, evidence = change
        if op == "forget":
            raise Blocked("source_denied")
        refs = json.loads(evidence)
        before = dict(json.loads(targets))
        after = proof["after"]
        if set(after) != (set(before) or {result}):
            raise Blocked("incomplete_receipt")
        if proof["directory"] != _directory(self.db, proof):
            raise Blocked("stale_revision")
        for fid, expected in after.items():
            fact = self.facts.get(fid)
            if (not fact or fact_action_revision(fact) != expected or fact.pinned
                    or fact.is_manual or fact.curation_protected):
                raise Blocked("stale_revision")
            if fid not in self.touched:
                # Hidden aliases are authorized only through their visible survivor.
                survivor = fact.merged_into if op == "merge" else None
                if survivor and survivor != result:
                    raise Blocked("source_denied")
                visible_id = survivor or fid
                if (visible_id not in self.visible or visible_id not in self.original or
                        visibility.revision(self.visible[visible_id]) != fact_action_revision(self.original[visible_id])):
                    raise Blocked("source_denied")
            if self.members.get(fid, _members(self.db, fid)) != proof["assigned"][fid]:
                raise Blocked("stale_revision")
            if not fact.evidence or fact.archive_reason == "source_changed":
                raise Blocked("source_denied")
            refs.extend(fact.evidence)
        restored = {}
        if op != "link":
            for fid, rev in before.items():
                if fid in proof.get("kept", ()):
                    continue
                prior = _prior(self.facts[fid], rev)
                refs.extend(prior.evidence)
                restored[fid] = prior
        if getattr(self.allowed, "verify", None):
            self.citations[cid] = refs
        else:
            # Legacy host review supplies authorized current facts only.
            covered = [e for f in self.allowed if f.id in after for e in f.evidence]
            if any(e not in covered for e in refs):
                raise Blocked("source_denied")

        if op == "link":
            key = tuple(proof["edge"])
            current = self.edges.get(key, _edge(self.db, key))
            if not current or not current[1] or current != proof["linked"]:
                raise Blocked("stale_revision")
            self.edges[key] = proof["prior"]
        else:
            if op == "consolidate":
                if not proof["digest"] or _digest(self.db, result) != proof["digest"]:
                    raise Blocked("stale_revision")
                self.digests.add(result)
                if parent := proof.get("previous_digest"):
                    if not all(r["fact_id"] in self.visible and topics._matches(self.visible[r["fact_id"]], r)
                               for r in topics.coverage(self.db, parent)):
                        raise Blocked("source_denied")
                    self.previous.add(parent)
            for fid in after:
                if fid in proof.get("kept", ()):
                    continue
                self.members[fid] = proof["members"].get(fid, [])
                if fid in restored:
                    self.facts[fid] = restored[fid]
                else:
                    del self.facts[fid]
        self.touched.update(after)

    def dependencies(self):
        # save_facts invalidates incident edges and summaries. Never silently
        # drop another change, or leave a reference to an erased addition.
        for fid in self.members:
            for row in self.db.execute("SELECT src,dst,relation FROM topic_edge WHERE active AND (src=? OR dst=?)",
                                       (fid, fid)):
                key = tuple(row)
                if key not in self.edges or (self.edges[key] and self.edges[key][1]):
                    raise Blocked("stale_revision")
            for did, in self.db.execute("""SELECT d.id FROM topic_digest d JOIN topic_coverage c
                                           ON c.digest_id=d.id WHERE c.fact_id=? AND NOT d.stale""", (fid,)):
                if did not in self.digests:
                    raise Blocked("stale_revision")
        removed = self.original.keys() - self.facts.keys()
        if removed and any(f.merged_into in removed or removed.intersection(f.related_ids)
                           for f in self.facts.values()):
            raise Blocked("stale_revision")

    def publish(self):
        db = self.db
        now = time.time()
        for fid, members in self.members.items():
            old = self.original[fid]
            if fid in self.facts:
                f = self.facts[fid]
                f.versions = [*old.versions, old.snapshot()]
                f.curation_protected = True
                f.updated_at = now
            current = _members(db, fid)
            if current != members:
                db.execute("DELETE FROM topic_member WHERE fact_id=?", (fid,))
                db.executemany("INSERT INTO topic_member VALUES(?,?,?)",
                               [(fid, pos, tid) for pos, tid in enumerate(members)])
                db.executemany("UPDATE topic SET version=version+1 WHERE id=?",
                               [(tid,) for tid in set(current + members)])
        for key, prior in self.edges.items():
            if prior and prior[1]:
                db.execute("""UPDATE topic_edge SET version=version+1,evidence=?
                              WHERE src=? AND dst=? AND relation=?""", (prior[2], *key))
            else:
                topics.unlink(db, *key)
        for did in self.digests:
            db.execute("UPDATE topic_digest SET stale=1 WHERE id=?", (did,))
            db.execute("UPDATE topic SET version=version+1 WHERE id=(SELECT topic_id FROM topic_digest WHERE id=?)",
                       (did,))
        for prior in self.previous:
            db.execute("UPDATE topic_digest SET stale=0 WHERE id=?", (prior,))
        if self.members:
            store.save_facts(db, list(self.facts.values()))
        elif self.edges:
            db.execute("UPDATE v3_fact_state SET revision=revision+1 WHERE singleton=1")
            # Link-only changes bypass save_facts, but invalidate the same cached projections.
            if db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='projection_changed'").fetchone():
                db.execute("INSERT OR IGNORE INTO projection_changed VALUES(1)")
        for item in self.changes:
            if not db.execute("UPDATE v3_undo SET undone=? WHERE change_id=? AND undone IS NULL",
                              (now, item["id"])).rowcount:
                raise Blocked("already_undone")
        return list(self.touched)


def _run(db, allowed, *, cid=None, job_id=None, apply=False):
    if apply and not db.in_transaction:
        raise RuntimeError("Undo requires a transaction")
    plan = _Plan(db, allowed)
    conflicts = []
    key = job_id or cid
    try:
        ids = _job(db, job_id) if job_id is not None else [cid]
        for key in ids:
            change = _change(db, key)
            item = dict(id=key, revision=_hash([key, change]), op=change[2], status="applied",
                        reason="", can_undo=False)
            plan.changes.append(item)
            proof = _receipt(db, key, change, job_id)
            plan.reverse(key, change, proof)
            item["can_undo"] = True
        plan.dependencies()
        if plan.citations:
            # Check the complete chain against a single fresh source-policy snapshot.
            permitted = allowed.verify(plan.citations)
            for item in plan.changes:
                key = item["id"]
                if key not in permitted:
                    raise Blocked("source_denied")
    except Blocked as exc:
        if apply or str(exc) == ("unknown_change" if cid is not None else "unknown_job"):
            raise
        conflicts.append(dict(id=key, reason=str(exc)))
        if plan.changes:
            item.update(can_undo=False, reason=str(exc))
            if str(exc) == "already_undone":
                item.update(status="undone", revision=_hash([item["revision"], "undone"]))
    if not apply:
        return dict(can_apply=not conflicts, changes=plan.changes, conflicts=conflicts)
    db.execute("SAVEPOINT v3_reversal")
    try:
        return plan.publish()
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK TO v3_reversal")
        raise
    finally:
        if db.in_transaction:
            db.execute("RELEASE v3_reversal")


def preview(db, change_id, *, allowed):
    return _run(db, allowed, cid=change_id)["changes"][0]


def undo_change(db, change_id, *, allowed):
    return _run(db, allowed, cid=change_id, apply=True)


def preview_job(db, job_id, *, allowed):
    return _run(db, allowed, job_id=job_id)


def undo_job(db, job_id, *, allowed):
    return _run(db, allowed, job_id=job_id, apply=True)
