"""Offline legacy transfer. The host freezes writers and owns activation."""
from contextlib import closing
from hashlib import sha256
import hmac
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

from ..engine import EngineVersion, StaleEngine, inspect_legacy, legacy_root
from ..event_storage import decode
from ..extraction_batches import message_hash
from ..long_term_store import LongTermFact, _valid_source_offsets
from ..conversation_store import unopened_group
from ..source_guard import epoch
from ..source_policy import SourcePolicy
from . import legacy_topics, operations, runner, scheduler, store, topics, visibility


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _read(path, default):
    if path.is_symlink() or path.resolve() != path or (path.exists() and path.stat().st_nlink != 1):
        raise ValueError("Indirect legacy source")
    return json.loads(path.read_bytes()) if path.exists() else default


def _frontiers(m, instance):
    # Scheduler orders completed turns by seq, not by message id. Do not
    # instantiate TurnLedger here: its constructor mutates old databases.
    home = m.engine_registry.root
    streams = {"single": home / "chat_records.db"}
    groups = home.parent.parent / "groups"
    # Include dormant memberships too, so enabling merge later cannot enqueue
    # old turns. Read only ledger coordinates, never group content here.
    if home.parent.name == "profiles" and groups.is_dir():
        if groups.resolve() != groups:
            raise StaleEngine("Indirect group directory")
        for folder in sorted(groups.iterdir()):
            if not folder.is_dir():
                continue
            config = _read(folder / "group_config.json", {})
            if any(p.get("profile_id") == m._profile_id for p in config.get("participants", [])):
                if config.get("group_id", folder.name) != folder.name:
                    raise StaleEngine("Wrong group identity")
                path = folder / "chat_records.db"
                if not unopened_group(path):
                    streams["group:" + folder.name] = path
    rows = []
    for stream, path in streams.items():
        if not path or not path.is_file() or path.resolve() != path:
            raise StaleEngine("Missing conversation source")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            tail = db.execute("SELECT coalesce(max(id),0) FROM messages").fetchone()[0]
            identity, high = None, 0
            if "v3_identity" in tables:
                row = db.execute("SELECT instance FROM v3_identity WHERE singleton=1").fetchone()
                if not row or (stream == "single" and instance and row[0] != instance):
                    raise StaleEngine("Wrong conversation instance")
                identity = row[0]
                if stream == "single":
                    # Read the same audience that EngineRegistry.ensure() will
                    # adopt, including for the group streams visited next.
                    instance = identity
            if "v3_turns" in tables:
                if not identity or db.execute("SELECT 1 FROM v3_attempts WHERE ended IS NULL LIMIT 1").fetchone():
                    raise StaleEngine("Unsettled conversation")
                high = db.execute("""SELECT coalesce(max(seq),0) FROM v3_closed
                    JOIN v3_turns USING(turn_id) JOIN v3_audience USING(turn_id)
                    WHERE instance=? AND source=?""", (instance, stream)).fetchone()[0]
            rows.append((stream, identity, high, tail))
    return rows


def _complete_quotes(reader, policy, evidence):
    # Legacy extraction_batches stored full-message hashes plus offsets, but
    # omitted quote_hash. A masked or changed message cannot prove this upgrade.
    slices = {}
    for refs in evidence.values():
        for ref in refs:
            if (visibility._valid_ref(ref) and "start_char" in ref and "end_char" in ref
                    and "quote_hash" not in ref and ref.get("content_hash")):
                slices.setdefault(ref["source"], []).append(ref)
    for stream, refs in slices.items():
        matches = visibility._verify_stream(reader, policy, stream, {r["id"] for r in refs})
        for ref in refs:
            record = matches.get(ref["id"])
            start, end = ref["start_char"], ref["end_char"]
            if (record and not record[3] and record[2] == ref["content_hash"]
                    and type(start) is int and type(end) is int and 0 <= start < end <= len(record[4])):
                ref["quote_hash"] = message_hash(record[4][start:end])


def _vector_inventory(path, rows):
    """Read the old memories collection without starting Chroma or its embedder."""
    from ..memory_manager import MemoryManager

    if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("Unsafe or missing legacy index")
    facts = {r["id"]: r for r in rows}
    matched = set()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Invalid legacy index")
        segments = db.execute("""SELECT c.id,s.id FROM collections c JOIN segments s ON s.collection=c.id
                               WHERE c.name='memories' AND s.scope='METADATA'""").fetchall()
        if len(segments) != 1:
            raise ValueError("Ambiguous legacy collection")
        collection, segment = segments[0]
        # A queued deletion can precede its application to the metadata segment.
        deleted = set()
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings_queue'").fetchone():
            deleted = {key for key, op, _ in db.execute("""SELECT id,operation,max(seq_id)
                FROM embeddings_queue WHERE topic LIKE ? GROUP BY id""", ("%/" + collection,)) if op == 3}
        inventory = db.execute("""SELECT e.embedding_id,f.string_value,d.string_value FROM embeddings e
            JOIN embedding_metadata f ON f.id=e.id AND f.key='fact_id'
            LEFT JOIN embedding_metadata d ON d.id=e.id AND d.key='chroma:document'
            WHERE e.segment_id=?""", (segment,))
        for vector, key, document in inventory:
            if key not in facts or vector in deleted or vector.startswith("staged_"):
                continue
            row = facts[key]
            fact = LongTermFact(row["content"], id=key, tags=row.get("tags"), kind=row.get("kind"))
            if MemoryManager.fact_vector_matches(fact, {"document": document}):
                matched.add(key)
    return matched




def _scan(app, session, m):
    reg, v = m.engine_registry, m.engine_version
    if (v.profile_id != session.profile_id or m._profile_id != v.profile_id
            or getattr(session, "retired", False) or Path(m._storage_root).absolute() != reg.root):
        raise StaleEngine("Wrong migration owner")
    root = legacy_root(reg, v)
    info = inspect_legacy(reg)
    data = _read(root / "long_term_facts.json", {})
    original_data = _digest(data)
    notes = _read(root / "day_summaries.json", {"summaries": []})
    log = _read(root / "memory_changelog.json", [])
    if not isinstance(log, list) or not isinstance(notes, dict) or not isinstance(notes.get("summaries"), list):
        raise ValueError("Invalid legacy inventory")
    original_notes = _digest(notes)
    removed = set()
    for entry in log:
        if not isinstance(entry, dict) or type(entry.get("rolled_back", False)) is not bool:
            raise ValueError("Invalid rollback flag")
        if entry.get("rolled_back"):
            continue
        rollback = entry.get("rollback_data")
        if rollback is None:
            rollback = {}
        if not isinstance(rollback, dict) or not isinstance(rollback.get("consolidation", {}), (dict, type(None))):
            raise ValueError("Invalid removal history")
        ids = (rollback.get("consolidation") or {}).get("vectors_removed", [])
        if not isinstance(ids, list) or not all(isinstance(key, str) and key for key in ids):
            raise ValueError("Invalid removed IDs")
        removed.update(ids)

    policy = SourcePolicy(reg.root, v.profile_instance, profile_id=v.profile_id)
    marker, rules = epoch(reg.root), policy.version()
    memory_rules = policy.memory_version()
    if marker is None or not policy.permits_projection():
        raise StaleEngine("Unavailable source policy")
    bounds = _frontiers(m, v.profile_instance)
    # Cognition._head inherits these drafts directly from the card, subject
    # to its epoch and policy checks. Bind edits without duplicating the card.
    card = _read(reg.root.parent / (v.profile_id + ".json"), {}) if reg.root.parent.name == "profiles" else {}
    if card.get("profile_id", v.profile_id) != v.profile_id:
        raise StaleEngine("Wrong profile card")
    enabled = bool(m._cfg.get("enabled"))
    permissions = [enabled, m._cfg.get("group_chat_merge_into_history") is not False,
                   bool(m._cfg.get("reflection_history_enabled"))]
    rows = data.get("facts", [])
    # Only this request can authorize using the old index as a visibility gate.
    authoritative = m._cfg.get("legacy_vector_authoritative") is True
    index = root / "chroma_db" / "chroma.sqlite3"
    blockers = [] if v.profile_instance else ["unbound_profile"]
    matched = None
    if rows and (authoritative or index.exists() or index.is_symlink()):
        try:
            matched = _vector_inventory(index, rows)
        except (OSError, sqlite3.Error, ValueError):
            if authoritative:
                blockers.append("legacy_vector_inventory_unavailable")
    state = dict(cursors=data.get("source_cursors", {}), offsets=data.get("source_offsets", {}),
                 curation=data.get("curation", {}))
    if (not isinstance(state["cursors"], dict) or any(type(i) is not int or i < 0
            for i in state["cursors"].values()) or state["offsets"] != _valid_source_offsets(state["offsets"])):
        raise ValueError("Invalid legacy progress")
    decode(rows, state["curation"])
    facts, evidence, inherited = [], {}, []
    now = time.time()
    counts = dict(facts=len(rows), eligible=0, protected=info["protected"], unattributed=0,
                  removed=0, denied=0, legacy_notes=len(notes["summaries"]), pending=info["pending"])
    for row in rows:
        row.setdefault("source", "unknown")
        if row["source"] in ("auto", "reflection", "agent"):
            row.setdefault("is_manual", False)
        row.setdefault("updated_at", 0)
        refs = row.get("evidence", [])
        broken = not isinstance(refs, list) or not all(isinstance(r, dict) for r in refs)
        # Keep malformed originals in the frozen legacy store. Never interpret
        # a failed decode as absence of evidence.
        f = LongTermFact.from_dict(dict(row, evidence=[]) if broken else row)
        facts.append(f)
        if not isinstance(f.timeline, dict) or not isinstance(row.get("versions", []), list):
            raise ValueError("Invalid legacy evidence")
        manual = row.get("source") == "manual" and row.get("is_manual") is True
        if broken or row.get("source_changed") or (row.get("expires_at") is not None and f.expires_at is None):
            counts["denied"] += int(not f.evidence)
            f.archived, f.archive_reason = True, "source_changed"
        elif not f.evidence and not manual:
            counts["unattributed"] += 1
            if (row.get("is_manual") is False and f.source != "manual" and not row.get("source_changed")
                    and not f.archived and not f.archive_reason and not f.merged_into
                    and not f.timeline.get("hidden") and f.id not in removed
                    and (f.source != "reflection" or permissions[2])
                    and (f.expires_at is None or f.expires_at > now)
                    and all(isinstance(r, dict) and not r.get("source_changed") and not r.get("evidence")
                            for r in f.versions)):
                inherited.append((f.id, visibility.revision(f), memory_rules, marker))
            elif any(not isinstance(r, dict) or r.get("source_changed") for r in f.versions):
                f.archived, f.archive_reason = True, "source_changed"
            elif not f.archived and f.id not in removed:
                f.archived, f.archive_reason = True, f.archive_reason or "source_changed"
        elif f.evidence and all(visibility._valid_ref(r) for r in f.evidence):
            evidence[f.id] = f.evidence
        if f.id in removed:
            counts["removed"] += 1
            if f.archive_reason not in ("source_changed", "forgotten"):
                if not f.archived and not f.archive_reason:
                    f.versions.append(f.snapshot())
                f.archived, f.archive_reason = True, "forgotten"

    # Same evidence rules as model-facing reads, including masks and group audience.
    reader = SimpleNamespace(_storage_root=reg.root, _profile_id=v.profile_id, _cfg=m._cfg,
                             facts=SimpleNamespace(version=v),
                             reflections=SimpleNamespace(path=reg.root / "reflection_history.db"))

    def current():
        return (reg.inspect() == v and m.engine_version == v and epoch(reg.root) == marker
                and policy.version() == rules)

    _complete_quotes(reader, policy, evidence)
    valid = visibility._verify(reader, policy, evidence, current, marker, stored=True)
    mismatches = set()
    plan = []
    for f, row in zip(facts, rows):
        if f.evidence and f.id not in valid:
            counts["denied"] += 1
            f.archived, f.archive_reason = True, "source_changed"
        if (f.archived or f.archive_reason or f.merged_into or f.timeline.get("hidden")
                or (f.expires_at is not None and f.expires_at <= now)):
            continue
        if matched is not None and f.id not in matched:
            mismatches.add(f.id)
            if authoritative:
                f.versions.append(f.snapshot())
                f.archived, f.archive_reason = True, "forgotten"
                counts["removed"] += 1
                continue
        if enabled:
            plan.append(legacy_topics.classify(f, row))
    plan.sort(key=lambda item: (("topic", "domain", "category", "pending").index(item[2]), item[0]))
    counts["eligible"] = len(plan)
    counts["topic_pending"] = sum(item[2] == "pending" for item in plan)
    counts["topic_direct"] = len(plan) - counts["topic_pending"]
    if authoritative:
        inherited = [item for item in inherited if item[0] not in mismatches]
    counts["inherited"] = len(inherited)
    counts["vector_mismatch"] = len(mismatches) if matched is not None or not rows else None

    # Old single-field drafts have no exact citations. Never turn them into
    # verified V3 day summaries or infer an objective event from their text.
    blocked = set(state["curation"].get("excluded_diary_dates", []))
    for note in notes["summaries"]:
        if not isinstance(note.get("date"), str) or not isinstance(note.get("summary"), str):
            raise ValueError("Invalid diary entry")
        if marker or memory_rules or note["date"] in blocked:
            note["source_changed"] = True
    if not current():
        raise StaleEngine("Migration sources changed")
    warnings = [k for k in ("unattributed", "removed", "denied", "pending") if counts[k]]
    if mismatches:
        warnings.append("legacy_vector_mismatch")
    if rows and matched is None and (index.exists() or index.is_symlink()):
        warnings.append("legacy_vector_inventory_unavailable")
    if state["offsets"] or any(tail > state["cursors"].get(s, 0) for s, _, _, tail in bounds):
        warnings.append("legacy_uncovered")
    inventory = [authoritative, sorted(matched) if matched is not None else None, blockers]
    digest = _digest([info, log, original_notes, card, marker, rules, permissions, bounds, sorted(valid), counts,
                      inventory, original_data, plan, inherited])
    report = dict(version=v.token(), digest=digest, counts=counts, fact_count=len(facts),
                  warnings=warnings, blockers=blockers, ready=not blockers,
                  legacy_vector_authoritative=authoritative)
    # Enrollment changes the engine token and removes the unbound blocker.
    # Compare the inventory independently, never substitute this for the signed digest.
    # Opening a previously unused turn ledger allocates an identity at seq 0.
    frontiers = [(s, identity if high else None, high, tail) for s, identity, high, tail in bounds]
    report["inventory"] = _digest([info["digest"], log, original_notes, card, marker, rules,
                                   permissions, frontiers, sorted(valid), counts, inventory[:2],
                                   original_data, plan, inherited])
    return report, facts, state, notes, bounds, inherited, plan


def preview(app, session, m):
    report, facts, *_, plan = _scan(app, session, m)
    if getattr(m, "estimate_upgrade", False):
        from .organize import estimate
        active = {row[0] for row in plan}
        names = {row[3].casefold(): row[3] for row in plan if row[3]}
        report["upgrade"] = estimate(app, session, m, [f for f in facts if f.id in active],
                                     list(names.values()))
    return report


def _write(folder, version, facts, state, notes, bounds, inherited, plan):
    with closing(sqlite3.connect(folder / "memory.sqlite3")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        store._init(db, version)
        for module in (operations, scheduler, topics, runner):
            module.init(db)
        store.save_facts(db, facts)
        legacy_topics.write(db, facts, plan)
        db.execute("""CREATE TABLE v3_legacy_inheritance(
            fact_id TEXT PRIMARY KEY, revision TEXT NOT NULL, policy_version INTEGER NOT NULL,
            source_epoch TEXT NOT NULL, instance TEXT NOT NULL, generation TEXT NOT NULL, epoch INTEGER NOT NULL)""")
        db.executemany("INSERT INTO v3_legacy_inheritance VALUES(?,?,?,?,?,?,?)",
                       [(*row, version.profile_instance, version.generation, version.epoch) for row in inherited])
        db.execute("UPDATE v3_fact_state SET state=?", (store._encode(state),))
        db.executemany("INSERT INTO v3_frontiers VALUES(?,?,?,?,'[]')",
                       [(s, identity, seq, seq) for s, identity, seq, _ in bounds if seq])
    if notes["summaries"]:
        (folder / "day_summaries.json").write_text(store._encode(notes), encoding="utf8")


def _verify(folder, version, facts, state, notes, bounds, inherited, plan):
    path = folder / "memory.sqlite3"
    if (folder.resolve() != folder or not path.is_file() or path.resolve() != path or path.stat().st_nlink != 1
            or any(p.name not in ("memory.sqlite3", "day_summaries.json") for p in folder.iterdir())):
        raise StaleEngine("Invalid shadow directory")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT instance,generation,state FROM v3_fact_state").fetchone()
        try:
            legacy_topics.verify(db, facts, plan)
        except sqlite3.DatabaseError as exc:
            raise StaleEngine("Unreadable legacy topic coverage") from exc
        actual = db.execute("SELECT * FROM v3_frontiers ORDER BY source").fetchall()
        expected = sorted((s, i, n, n, "[]") for s, i, n, _ in bounds if n)
        markers = db.execute("SELECT * FROM v3_legacy_inheritance ORDER BY fact_id").fetchall()
        if markers != sorted((*r, version.profile_instance, version.generation, version.epoch) for r in inherited):
            raise StaleEngine("Invalid inherited facts")
        if (not row or row[:2] != (version.profile_instance, version.generation)
                or json.loads(row[2]) != state or actual != expected or store.load_facts(db) != facts
                or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or _read(folder / "day_summaries.json", {"summaries": []}) != notes):
            raise StaleEngine("Shadow verification failed")
    return _digest([sha256(path.read_bytes()).hexdigest(), notes])


def stage(app, session, m, generation):
    old = m.engine_version
    version = EngineVersion(old.profile_id, old.profile_instance, "v3", generation, old.epoch + 1)
    report = preview(app, session, m)
    if not report["ready"]:
        raise StaleEngine("Legacy migration prerequisites failed")
    check, *payload = _scan(app, session, m)
    if check != report:
        raise StaleEngine("Migration input changed")
    parent = m.engine_registry.root / "memory_v3"
    target = parent / generation
    vault, key = app.state.memory_snapshot_root, app.state.memory_snapshot_key
    receipts = vault / "transfer"
    if (parent.resolve() != parent or receipts.resolve() != receipts or vault.is_relative_to(m.engine_registry.root)
            or not isinstance(key, bytes)
            or len(key) != 32 or target.is_symlink()):
        raise StaleEngine("Invalid staging location")
    receipt = receipts / (_digest(version.token()) + ".mac")

    def signature(digest):
        return hmac.digest(key, _digest([version.token(), report["digest"], digest]).encode(), "sha256")

    reused = target.exists()
    if reused:
        digest = _verify(target, version, *payload)
        if receipt.is_symlink() or not receipt.is_file() or not hmac.compare_digest(
                receipt.read_bytes(), signature(digest)):
            raise StaleEngine("Unverified shadow")
        if preview(app, session, m) != report:
            raise StaleEngine("Migration input changed")
    else:
        parent.mkdir(exist_ok=True)
        receipts.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(dir=parent) as tmp:
            folder = Path(tmp) / generation
            folder.mkdir()
            _write(folder, version, *payload)
            digest = _verify(folder, version, *payload)
            if preview(app, session, m) != report:
                raise StaleEngine("Migration input changed")
            if receipt.is_symlink():
                raise StaleEngine("Indirect receipt")
            with TemporaryDirectory(dir=receipts) as scratch:
                mac = Path(scratch) / "receipt"
                mac.write_bytes(signature(digest))
                mac.replace(receipt)
            folder.rename(target)
    return dict(report, generation=generation, staged_digest=digest, reused=reused)
