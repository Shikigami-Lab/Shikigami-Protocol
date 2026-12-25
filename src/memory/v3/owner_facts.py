"""Owner-only changes to uncited imports. Never create a new source grant."""
from contextlib import closing
from dataclasses import replace
import os
import sqlite3
import time
from uuid import uuid4

from ..source_guard import epoch
from ..source_policy import SourcePolicy
from . import visibility
from .operations import Blocked


def history(m):
    allowed = visibility.authorized(m, history=True)
    if not hasattr(allowed, "verify"):
        return allowed
    # A forgotten row is excluded on downgrade, even if originally pinned.
    # Only this owner view distinguishes archive from delete. Reconstruct the
    # exact original and compare it to the live grant before disclosing either.
    allowed.excluded = {}
    v = m.engine_version
    policy = SourcePolicy(m._storage_root, v.profile_instance, profile_id=v.profile_id)
    grants = visibility._inherited(m.facts, v, policy.memory_version(), epoch(m._storage_root))
    if not grants:
        return allowed
    visible = {f.id for f in allowed}
    if grants.keys() <= visible:
        return allowed
    for f in m.facts.get_all():
        if (f.id not in grants or not f.archived or f.archive_reason != "forgotten"
                or f.evidence or f.is_manual or f.timeline.get("hidden") or f.merged_into
                or f.source == "reflection" and not m._cfg.get("reflection_history_enabled")):
            continue
        parts = f.archive_revision.split(":", 2)
        if len(parts) != 3 or parts[0] not in ("archive", "delete", "delete_archive"):
            continue
        original = replace(f, archived=False, archive_reason="", archive_revision=parts[2])
        if ((original.expires_at is not None and original.expires_at <= time.time())
                or visibility.revision(original) != grants[f.id]):
            continue
        allowed.excluded[f.id] = (parts[0], original, visibility.revision(f))
        if parts[0] == "archive":
            row = visibility._project(f, visible)
            row._action_revision = visibility.revision(f)
            row.archive_reason = "archived"
            allowed.append(row)
    return allowed


def library(app, session, m):
    """Read-only owner inventory. Never feed historical rows into recall or writes."""
    from . import legacy_topics, return_path

    allowed = history(m)
    if not hasattr(allowed, "verify"):
        return allowed, [], 0
    shown = {f.id for f in allowed}
    now = time.time()
    extra = [f for f in m.facts.get_all() if f.id not in shown and not f.timeline.get("hidden")
             and (f.archived or f.expires_at is not None and f.expires_at <= now)
             and (f.source != "reflection" or m._cfg.get("reflection_history_enabled"))]
    if not extra:
        return allowed, [], 0

    # A migration exclusion and a subsequent user deletion can both have reason
    # "forgotten". Only the former is part of this library, with its signed proof.
    prior, proofs, clean = {}, {}, False
    try:
        if session and hasattr(app.state, "memory_snapshot_key"):
            prior, archive, _ = legacy_topics._origin(app, session, m)
            proofs = archive["rows"]
            policy = SourcePolicy(m._storage_root, m.engine_version.profile_instance, profile_id=m._profile_id)
            with m.facts._connection(write=False) as db:
                clean = (not archive["stamp"] and not archive["rules"] and not policy.version()
                         and clean_boundary(db, epoch(m._storage_root)))
    except legacy_topics._INVALID:
        prior, proofs, clean = {}, {}, False

    verified = allowed.verify({f.id: f.evidence for f in extra if f.evidence})
    historical = []
    restricted = 0
    for fact in extra:
        if not fact.archived:
            if (fact.id in verified or (not fact.evidence and fact.is_manual and fact.source == "manual")):
                historical.append(fact)
            continue
        proof = proofs.get(fact.id)
        original = prior.get(fact.id)
        if (not original or not proof or proof != [fact.archive_reason, visibility.revision(fact)]
                or fact.archive_reason not in {"low_value", "legacy_forgotten", "forgotten",
                                               "merged", "source_changed", "archived", "consolidated", ""}):
            continue
        # Apply the same source checks as rollback, on a disposable copy.
        if return_path._archive(replace(fact), original, proof, clean, fact.id in verified, []) is None:
            restricted += 1
        else:
            historical.append(fact)
    return allowed, historical, restricted


def counts(allowed, historical, restricted):
    active = sum(not f.archived for f in allowed)
    expired = sum(not f.archived for f in historical)
    total = len(allowed) + len(historical) + restricted
    return dict(all=total, active=active, archived=total-active-expired, expired=expired)


def transition(f, allowed, action):
    excluded = getattr(allowed, "excluded", {}).get(f.id)
    if excluded:
        mode, original, revision = excluded
        if revision != visibility.revision(f):
            raise Blocked("stale_revision")
        if (mode, action) in (("archive", "unarchive"), ("delete", "recover")):
            return original
        if mode == "archive" and action == "delete":
            action = "delete_archive"
        elif mode == "delete_archive" and action == "recover":
            action = "archive"
        else:
            raise Blocked("source_denied")
    else:
        original = f
        if action not in ("archive", "delete"):
            raise Blocked("source_denied")
    return replace(original, archived=True, archive_reason="forgotten",
                   archive_revision=f"{action}:{uuid4().hex}:{original.archive_revision}")


def clean_boundary(db, token):
    """Only internal fact changes may extend a clean import boundary."""
    if token == "":
        return True
    return bool(token and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_projection'").fetchone()
                and db.execute("SELECT 1 FROM legacy_projection WHERE token=?", (token,)).fetchone())


def text_boundary(store, token):
    """Whether imported portraits and personas still rest on everything they were written from."""
    if token == "":
        return True
    try:
        with closing(sqlite3.connect(store.path.as_uri() + "?mode=ro", uri=True)) as db:
            return bool(token and db.execute("SELECT 1 FROM legacy_text WHERE token=?", (token,)).fetchone())
    except sqlite3.Error:
        return False


def advance_revision(store, db, fact, previous):
    """Move only a live grant that preserve_grants can carry through commit."""
    v = store.version
    stamp = epoch(store.registry.root)
    if not clean_boundary(db, stamp):
        raise Blocked("source_denied")
    changed = db.execute("""UPDATE v3_legacy_inheritance SET revision=?
        WHERE fact_id=? AND revision=? AND instance=? AND generation=? AND epoch=?
        AND policy_version=? AND source_epoch=?""",
        (visibility.revision(fact), fact.id, previous, v.profile_instance, v.generation,
         store.registry.generation_epoch(v), SourcePolicy(store.registry.root, v.profile_instance,
                                                          profile_id=v.profile_id).memory_version(), stamp))
    if changed.rowcount != 1:
        raise Blocked("source_denied")


def preserve_grants(store, db, old):
    """Retire derived text without withdrawing every unrelated import.

    Source withdrawals replace the marker file. Write only the checked inode
    (or exclusively create the absent marker), never replace a concurrent
    withdrawal. A crash before commit leaves old grants invalid, fail closed.
    """
    v = store.version
    root = store.registry.root
    if not clean_boundary(db, old) or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='v3_legacy_inheritance' AND type='table'").fetchone():
        return False
    if db.execute("SELECT 1 FROM projection_changed WHERE id=2").fetchone():
        return False
    path = root / ".memory-generation"
    token = uuid4().hex
    if path.is_symlink() or (old and len(old) != len(token)):
        raise Blocked("stale_revision")
    try:
        with path.open("r+b" if old else "x+b", buffering=0) as marker:
            if os.fstat(marker.fileno()).st_nlink != 1 or marker.read() != old.encode("ascii"):
                raise Blocked("stale_revision")
            marker.seek(0)
            if marker.write(token.encode("ascii")) != len(token):
                raise Blocked("stale_revision")
            os.fsync(marker.fileno())
    except (FileExistsError, FileNotFoundError) as exc:
        raise Blocked("stale_revision") from exc
    if epoch(root) != token:
        raise Blocked("stale_revision")
    db.execute("""UPDATE v3_legacy_inheritance SET source_epoch=?
                  WHERE instance=? AND generation=? AND epoch=? AND policy_version=? AND source_epoch=?""",
               (token, v.profile_instance, v.generation, store.registry.generation_epoch(v),
                SourcePolicy(root, v.profile_instance, profile_id=v.profile_id).memory_version(), old))
    db.execute("CREATE TABLE IF NOT EXISTS legacy_projection(token TEXT PRIMARY KEY)")
    db.execute("DELETE FROM legacy_projection")
    db.execute("INSERT INTO legacy_projection VALUES(?)", (token,))
    db.execute("CREATE TABLE IF NOT EXISTS legacy_text(token TEXT PRIMARY KEY)")
    kept = old == "" or db.execute("SELECT 1 FROM legacy_text WHERE token=?", (old,)).fetchone()
    db.execute("DELETE FROM legacy_text")
    if kept and not db.execute("SELECT 1 FROM projection_changed WHERE id=3").fetchone():
        db.execute("INSERT INTO legacy_text VALUES(?)", (token,))
    return True
