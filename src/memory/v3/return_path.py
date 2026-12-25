"""Frozen host calls only. No pointer changes, model calls or writes to live stores."""
from contextlib import closing
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory

from .. import engine, event_storage
from ..conversation_store import unopened_group
from ..day_store import DaySummaryStore
from ..long_term_store import LongTermStore
from ..source_guard import epoch
from ..source_policy import SourcePolicy
from . import visibility
from .replay import Replay, Source, _read as read_source
from .store import load_facts


_FACTS = "long_term_facts.json"
_DIARY = "day_summaries.json"


def _bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(value):
    return sha256(_bytes(value)).hexdigest()


def _direct(path):
    if path.resolve() != path or path.is_symlink() or (path.is_file() and path.stat().st_nlink != 1):
        raise ValueError("Indirect storage")
    return path


def _hash(path):
    return sha256(path.read_bytes()).hexdigest() if _direct(path).exists() else None


def _read(path):
    return closing(sqlite3.connect(_direct(path).as_uri() + "?mode=ro", uri=True))


def _context(app, session, m, generation):
    reg, v = m.engine_registry, m.engine_version
    reg.inspect().validate(v)
    if (getattr(session, "retired", False) or Path(m._storage_root).absolute() != reg.root
            or not re.fullmatch("[0-9a-f]{32}", v.profile_instance)
            or getattr(session, "profile_instance", None) not in (None, "", v.profile_instance)
            or v.profile_id != session.profile_id
            or v.profile_id != m._profile_id or not re.fullmatch("[0-9a-f]{32}", generation)):
        raise engine.StaleEngine("Wrong return scope")
    root = _direct(reg.root)
    key = app.state.memory_snapshot_key
    folder = _direct(Path(app.state.memory_snapshot_root).absolute())
    if not isinstance(key, bytes) or len(key) != 32 or folder.is_relative_to(root):
        raise ValueError("Invalid snapshot settings")
    path = folder / "return" / v.profile_instance / (generation + ".bin")
    policy = SourcePolicy(root, v.profile_instance, profile_id=v.profile_id)
    _direct(policy.path)
    if not policy.permits_projection() or epoch(root) is None:
        raise ValueError("Cannot verify source permissions")
    return policy, _direct(path), key


def _sources(m, policy):
    root = policy.root
    chat = _direct(root / "chat_records.db")
    with _read(chat) as db:
        if db.execute("SELECT instance FROM v3_identity WHERE singleton=1").fetchone() != (policy.instance,):
            raise ValueError("Missing chat identity")
    sources = {"single": Source(policy.instance, chat)}
    thoughts = _direct(root / "reflection_history.db")
    if thoughts.exists():
        sources["reflection"] = Source(policy.instance, thoughts, bool(m._cfg.get("reflection_history_enabled")))
    groups = root.parent.parent / "groups"
    if root.parent.name == "profiles" and _direct(groups).exists():
        for folder in groups.iterdir():
            if not folder.is_dir():
                continue
            config = _direct(folder / "group_config.json")
            if not config.exists():
                continue
            card = json.loads(config.read_bytes())
            if not any(p["profile_id"] == policy.profile for p in card["participants"]):
                continue
            if card.get("group_id", folder.name) != folder.name:
                raise ValueError("Group mismatch")
            path = folder / "chat_records.db"
            if unopened_group(path):
                continue
            with _read(path) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_identity'").fetchone():
                    if not db.execute("SELECT 1 FROM messages LIMIT 1").fetchone():
                        continue
                    raise ValueError("Unidentified group history")
                identity, = db.execute("SELECT instance FROM v3_identity WHERE singleton=1").fetchone()
            sources["group:" + folder.name] = Source(
                identity, path, m._cfg.get("group_chat_merge_into_history") is not False)
    return sources


def _rules(policy, sources):
    """An unchanged maximum version alone cannot prove older barriers survived."""
    with policy._read() as db:
        if db is None:
            return {}
        scope, args = policy._scope()
        return {str(row[0]): _digest(row) for row in db.execute(
            f"SELECT * FROM rules WHERE {scope} ORDER BY version", args)
            if row[3] in sources or row[3] == "@merge"}


def _write_new(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if _direct(path).read_bytes() != data:
        raise OSError("Incomplete migration write")


def _result(v, original, digest, counts, blockers=(), warnings=()):
    return dict(version=v.token(), engine=original, digest=digest, counts=counts, warnings=list(warnings),
                blockers=sorted(set(blockers)), ready=not blockers)


def _archive_baseline(m, generation, policy):
    """Seal the importer's actual classifications, including historical vector removals."""
    path = policy.root / "memory_v3" / generation / "memory.sqlite3"
    archived = {}
    if _direct(path).exists():
        with _read(path) as db:
            db.execute("BEGIN")
            identity = db.execute("SELECT instance,generation FROM v3_fact_state WHERE singleton=1").fetchone()
            if identity != (policy.instance, generation):
                raise engine.StaleEngine("Wrong staged archive")
            archived = {f.id: [f.archive_reason, visibility.revision(f)]
                        for f in load_facts(db) if f.archived}
    return dict(rows=archived, stamp=epoch(policy.root), rules=policy.version())


def capture(app, session, m, generation):
    """Bind one immutable, authenticated Replay database to the next epoch."""
    policy, path, key = _context(app, session, m, generation)
    v = m.engine_version
    old = engine.legacy_root(m.engine_registry, v)
    stamp = _hash(old / _FACTS)
    diary = _hash(old / _DIARY)
    archives = _archive_baseline(m, generation, policy)
    archives["log"] = _hash(old / "memory_changelog.json")
    sources = _sources(m, policy)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(":memory:")) as db:
        replay = Replay(db, policy, generation)
        if stamp is None:
            with TemporaryDirectory(dir=path.parent) as tmp:
                (Path(tmp) / _FACTS).write_bytes(b'{"facts":[]}')
                marks = replay.capture_snapshot(tmp, sources)
        else:
            marks = replay.capture_snapshot(old, sources)
        with db:
            db.execute("CREATE TABLE origin(version TEXT, facts TEXT, rules TEXT, diary TEXT, archives TEXT)")
            db.execute("INSERT INTO origin VALUES(?,?,?,?,?)",
                       (json.dumps(v.token()), stamp, json.dumps(_rules(policy, sources)), diary,
                        json.dumps(archives)))
        data = db.serialize()
    m.engine_registry.inspect().validate(v)
    if _hash(old / _FACTS) != stamp or _hash(old / _DIARY) != diary:
        raise engine.StaleEngine("Baseline changed")
    sealed = hmac.digest(key, b"return-v1" + data, "sha256") + data
    _write_new(path, sealed)
    return _result(v, v.engine, sha256(sealed).hexdigest(), dict(sources=len(marks)))


def _commitments(app, v, root):
    service = getattr(app.state, "memory_commitments", None)
    if service is None:
        path = root.parent.parent / "data/agent/workspaces/versions.sqlite3"
        if root.parent.name != "profiles" or not _direct(path).exists():
            return []
    else:
        path = Path(service.store.root).absolute() / "versions.sqlite3"
    with _read(path) as db:
        return db.execute("""SELECT id,status,version,file_id,epoch FROM commitments
             WHERE profile=? AND instance=? ORDER BY id""", (v.profile_id, v.profile_instance)).fetchall()


def _trial(m, blockers, warnings):
    v = m.engine_version
    path = m.engine_registry.root / "memory_v3" / v.generation / "memory.sqlite3"
    with _read(path) as db:
        db.execute("BEGIN")
        instance, generation, revision, state = db.execute(
            "SELECT instance,generation,revision,state FROM v3_fact_state WHERE singleton=1").fetchone()
        if (instance, generation) != (v.profile_instance, v.generation):
            raise engine.StaleEngine("Wrong trial")
        if db.execute("SELECT 1 FROM entry_receipts WHERE receipt IS NULL LIMIT 1").fetchone() or db.execute(
                "SELECT 1 FROM runner_jobs WHERE pending IS NOT NULL LIMIT 1").fetchone():
            blockers.append("pending_action")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v3_cognition'").fetchone():
            # The earlier engine has no place for these. Say so before the switch instead of
            # refusing it, or anyone who once edited or confirmed a text could never go back.
            if db.execute("SELECT 1 FROM v3_cognition LIMIT 1").fetchone():
                warnings.append("cognition_left_behind")
        return load_facts(db), revision, json.loads(state)


def _delta(replay, sources, plan, blockers):
    """Map early changes to the old retry queue, never rewind past completed rows."""
    policy = replay.policy
    queue = {}
    if any(p.stream == "reflection" for p in plan.excluded):
        # Legacy ReflectionHistory.pending reads raw rows without SourcePolicy.
        blockers.append("restricted_reflection")
    with policy._read() as rules:
        for name, mark in plan.watermarks.items():
            if name not in sources or not sources[name].allowed:
                continue
            if name != "reflection":
                scope, args = policy._scope()
                deleted = set() if rules is None else {mid for mid, in rules.execute(
                    f"SELECT mid FROM rules WHERE {scope} AND stream=? AND intent='deleted'",
                    (*args, name))}
                # Include messages added and removed entirely inside the trial.
                with read_source(sources[name]) as reader:
                    live = {mid for mid, in reader.execute("SELECT id FROM messages")}
                if (any(p.stream == name and p.mid not in live and p.mid not in deleted
                        for p in plan.excluded) or
                        sum(mid is not None and mid > mark["upper"] for mid in live | deleted)
                        != mark["sequence"] - mark["upper"]):
                    blockers.append("unexplained_history_gap")
            parts = [p for p in plan.pending if p.stream == name and p.kind == "extract"
                     and p.mid <= mark["cursor"]]
            if not parts:
                continue
            masked = {p.mid for p in plan.excluded if p.stream == name}
            with read_source(sources[name]) as reader:
                for part in parts:
                    if part.mid in masked:
                        blockers.append("masked_retry")
                        continue
                    row = replay._excerpt(reader, part)
                    ref = {k: row[k] for k in ("source", "id", "role", "timestamp", "content_hash",
                                              "start_char", "end_char")}
                    queue[_digest([ref])] = dict(sources=[ref], operations=[], reason="source_changed",
                                                status="pending", attempts=0, at=row["timestamp"])
    return queue


def _archive(f, prior, proof, unchanged, verified, blockers):
    """Keep the archived row only. Never repopulate it from a stale original."""
    if not f.archived:
        blockers.append("archive_reactivated")
        return None
    if (prior.get("source_changed") or prior.get("archive_reason") == "source_changed"
            or f.archive_reason == "source_changed" or f.timeline.get("hidden")
            or proof and proof[0] == "source_changed"
            or any(not isinstance(r, dict) or r.get("source_changed") for r in f.versions)):
        return None
    if f.evidence:
        if not verified:
            return None
    elif (not unchanged or not proof or proof[1] != visibility.revision(f)
          or prior.get("evidence") or any(r.get("evidence") for r in f.versions)):
        return None
    if prior.get("archive_reason") == "forgotten" or proof and proof[0] == "forgotten":
        f.archive_reason = "forgotten"
    if any(r.get("evidence") for r in f.versions):
        f.versions = []
    return f.to_dict()


def _payload(m, policy, old, plan, facts, state, counts, blockers, queue, archives):
    # Keep only projections that can be proved against current, authorized sources.
    # Never copy the old vector index, rolling text or generated diary cache.
    originals = {row["id"]: row for row in old["facts"]}
    old_ids = originals.keys()
    unchanged = archives["stamp"] == epoch(policy.root) and archives["rules"] == policy.version()
    denied = {(p.stream, p.mid) for p in plan.excluded}
    refs = {f.id: f.evidence for f in facts if f.evidence}
    valid = visibility._verify(m, policy, refs, lambda: True, epoch(policy.root), stored=True)
    # A missing quote is not a grant. Reuse the live, generation-scoped grant
    # check and compare the raw revision behind the authorized projection.
    inherited = {}
    if any(f.id in old_ids and not f.archived and not f.evidence and not f.is_manual for f in facts):
        if not m._cfg.get("enabled", True):
            blockers.append("inheritance_disabled")
        inherited = {f.id: visibility.revision(f) for f in visibility.authorized(m, active=True)
                     if visibility.is_legacy_inherited(f) and f.id in old_ids}
    counts["inherited"] = 0
    rows = []
    for f in facts:
        prior = originals.get(f.id)
        verified = f.id in valid and not any((r["source"], r["id"]) in denied for r in f.evidence)
        proof = archives["rows"].get(f.id)
        if prior and (prior.get("archived") is True or proof and proof[0] == "forgotten"):
            row = _archive(f, prior, proof, unchanged, verified, blockers)
            if row is not None:
                rows.append(row)
            continue
        if f.archive_reason in ("source_changed", "forgotten"):
            continue
        if f.evidence:
            if not verified:
                if f.curation_protected or f.is_manual:
                    blockers.append("restricted_edit")
                continue
        elif inherited.get(f.id) == visibility.revision(f):
            counts["inherited"] += 1
        elif not (f.is_manual and f.source == "manual"):
            if f.curation_protected or f.pinned:
                blockers.append("unverified_edit")
            continue
        if f.timeline.get("hidden") or f.merged_into or f.archive_reason == "consolidated":
            continue
        if f.versions and any(r.get("source_changed") or r.get("evidence") for r in f.versions):
            # Old history readers cannot enforce permissions per revision.
            f.versions = []
        rows.append(f.to_dict())
    counts.update(facts=len(rows), omitted=len(old_ids - {r["id"] for r in rows}),
                  archived=sum(r["archived"] for r in rows),
                  forgotten=sum(r["archive_reason"] == "forgotten" for r in rows),
                  protected=sum(f.curation_protected for f in facts))
    # Replay.extract is pending work, never a completed receipt. Explicitly seed
    # new streams so the first legacy callback cannot initialize at the tail.
    cursors = {name: mark["cursor"] for name, mark in plan.watermarks.items()}
    offsets = dict(old.get("source_offsets", {}))
    for part in plan.pending:
        if part.kind == "extract":
            off = offsets.get(part.stream)
            if off and part.mid == off["id"] and part.start < off["offset"]:
                offsets.pop(part.stream)
    excluded = set(old.get("curation", {}).get("excluded_diary_dates", []))
    excluded.update(state.get("curation", {}).get("excluded_diary_dates", []))
    curation = event_storage.encode(rows, {"excluded_diary_dates": sorted(excluded)})
    if queue:
        curation["extraction"] = {"pending": queue}
    return dict(facts=rows, source_cursors=cursors, source_offsets=offsets, curation=curation)


def _diary(folder):
    path = folder / _DIARY
    if not _direct(path).exists():
        return {}
    rows = json.loads(path.read_bytes())["summaries"]
    by_date = {row["date"]: row for row in rows}
    if len(by_date) != len(rows) or any(not isinstance(day, str) or not isinstance(row["summary"], str)
                                        for day, row in by_date.items()):
        raise ValueError("Invalid legacy diary")
    return by_date


def _restore_days(m, policy, original, payload, counts, blockers):
    # An old summary has no exact citations. Require the same unwithdrawn
    # day in both generations and the importer's original permission gate.
    old = _diary(original)
    live = _diary(policy.root / "memory_v3" / m.engine_version.generation)
    excluded = payload["curation"]["excluded_diary_dates"]
    visible = {r["id"] for r in payload["facts"] if not r.get("archived")}
    days = []
    from .owner_facts import clean_boundary
    with m.facts._connection(write=False) as db:
        clean = clean_boundary(db, epoch(policy.root))
    if clean and not policy.version():
        for day, row in old.items():
            current = live.get(day)
            if (not current or day in excluded or row.get("source_changed") or current.get("source_changed")
                    or not set(row.get("experience_ids", ())) <= visible):
                continue
            if row != current:
                blockers.append("changed_diary")
            else:
                days.append(row)
    counts.update(legacy_notes=len(days), omitted_notes=len(old) - len(days))
    return days, _digest(live)


def _prepare(app, session, m):
    v = m.engine_version
    if v.engine != "v3":
        raise engine.StaleEngine("Not in trial")
    policy, path, key = _context(app, session, m, v.generation)
    sealed = path.read_bytes()
    if not hmac.compare_digest(sealed[:32], hmac.digest(key, b"return-v1" + sealed[32:], "sha256")):
        raise ValueError("Invalid baseline")
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(sealed[32:])
        token, stamp, rules, diary, metadata = db.execute(
            "SELECT version,facts,rules,diary,archives FROM origin").fetchone()
        archives = json.loads(metadata)
        original = engine.EngineVersion(**json.loads(token))
        trial_epoch = m.engine_registry.generation_epoch(v)
        if original.epoch + 1 != trial_epoch or original.profile_instance != v.profile_instance:
            raise engine.StaleEngine("Wrong trial epoch")
        source = engine._legacy_path(m.engine_registry, original) / _FACTS
        if (_hash(source) != stamp or _hash(source.parent / _DIARY) != diary
                or _hash(source.parent / "memory_changelog.json") != archives["log"]):
            return _result(v, original.engine, "", {}, ["legacy_changed"]), None
        old = json.loads(source.read_bytes()) if stamp else {"facts": []}
        replay = Replay(db, policy, v.generation)
        sources = _sources(m, policy)
        streams = sources.keys() | replay._state()["marks"].keys()
        current_rules = _rules(policy, streams)
        plan = replay.plan_delta(sources)
        blockers = ["source_gap"] if plan.blockers else []
        if not json.loads(rules).items() <= current_rules.items():
            blockers.append("lost_restriction")
        queue = {} if blockers else _delta(replay, sources, plan, blockers)
        changes = db.execute("SELECT stream,mid,data FROM replay_changes ORDER BY version").fetchall()
    counts = dict(sources=len(plan.watermarks), excluded=len(plan.excluded), deferred=len(queue),
                  pending=sum(p.kind == "extract" for p in plan.pending),
                  invalidated=sum(p.kind == "invalidate" for p in plan.pending))
    tasks = _commitments(app, v, policy.root)
    counts["commitments"] = len(tasks)
    counts["active_commitments"] = sum(t[1] == "active" for t in tasks)
    warnings = []
    facts, revision, state = _trial(m, blockers, warnings)
    payload = _payload(m, policy, old, plan, facts, state, counts, blockers, queue, archives)
    # A proven withdrawal remains in the signed comparison, but a dangling
    # legacy cursor would require the vanished database on the next trial.
    for name in plan.watermarks.keys() - sources.keys():
        payload["source_cursors"].pop(name, None)
        payload["source_offsets"].pop(name, None)
    days, diary_digest = _restore_days(m, policy, source.parent, payload, counts, blockers)
    if _rules(policy, streams) != current_rules:
        blockers.append("permissions_changed")
    digest = _digest([v.token(), sealed[:32].hex(), plan.watermarks, changes, tasks, current_rules,
                      revision, state, payload, days, diary_digest, epoch(policy.root),
                      _hash(policy.root.parent / (v.profile_id + ".json"))])
    m.engine_registry.inspect().validate(v)
    return _result(v, original.engine, digest, counts, blockers, warnings), (payload, days)


def _checked(app, session, m):
    try:
        return _prepare(app, session, m)
    except (ValueError, KeyError, OSError, sqlite3.Error, TypeError, AttributeError):
        return _result(m.engine_version, None, "", {}, ["unverified_return"]), None


def preview(app, session, m):
    """No durable delta writes. Bind this digest in the host's signed preview."""
    return _checked(app, session, m)[0]


def stage(app, session, m, generation, preview):
    """Publish only a new, inactive generation. The host retains the freeze."""
    result, prepared = _checked(app, session, m)
    if not result["ready"]:
        return result
    if not preview.get("ready") or preview.get("digest") != result["digest"]:
        return dict(result, ready=False, blockers=["stale_return"])
    if not re.fullmatch("[0-9a-f]{32}", generation):
        raise ValueError("Invalid return generation")
    payload, days = prepared
    target = _direct(m.engine_registry.root / "memory_legacy" / generation)
    target.mkdir(parents=True, exist_ok=False)
    _write_new(target / _FACTS, _bytes(payload))
    if days:
        _write_new(target / _DIARY, _bytes(dict(summaries=days)))
        if DaySummaryStore(target).get_all() != days:
            raise ValueError("Unreadable diary")
    store = LongTermStore(str(target))
    if ([f.id for f in store.get_all()] != [r["id"] for r in payload["facts"]]
            or store.source_cursors() != payload["source_cursors"]):
        raise ValueError("Unreadable return")
    if _checked(app, session, m)[0] != result:
        return dict(result, ready=False, blockers=["stale_return"])
    _write_new(target / ".legacy-instance", m.engine_version.profile_instance.encode("ascii"))
    return dict(result, generation=generation, staged_digest=_digest(prepared))
