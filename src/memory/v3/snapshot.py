"""Host-frozen, generation-bound recovery points. Never restore over live stores."""
from contextlib import closing, contextmanager
from copy import copy
from dataclasses import asdict
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import uuid

from src.agent.workspace import _directory, _linked, _open_file, _regular
from src.agent.workspace_policy import WorkspacePolicy
from src.memory import engine, recovery as r
from src.memory.conversation_store import unopened_group
from src.memory.recovery import _require
from src.memory.source_policy import SourcePolicy
from src.utils import paths

_TOOL = "host-recovery/1"
_LEGACY = {"long_term_facts.json", "day_summaries.json", "rolling_summary.json", "memory_changelog.json",
           "memory_meta.json", "chroma_db"}
_EXTRA = {"permissions": {"rules", "evidence"}, "reminders": {"reminders"},
          "daily_reports": {"daily_reports"}}


def _read(path):
    with _open_file(path, check_size=False) as (stream, _):
        return stream.read()


def _json(path):
    return json.loads(_read(path), object_pairs_hook=r._unique_keys)


def _write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(r._encode(data))
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def _sign(key, data):
    return hmac.digest(key, r._encode(data), "sha256").hex()


def _context(app, session, m):
    state = app.state
    root = Path(paths.get_project_root()).absolute()
    vault, key = state.memory_snapshot_root, state.memory_snapshot_key
    version = m.engine_version
    home = Path(m._storage_root).absolute()
    pid = version.profile_id
    _require(pid == session.profile_id == m._profile_id and pid not in ("", ".", "..")
             and not re.search(r"[/\\:]", pid) and not session.retired
             and home == m.engine_registry.root == Path(session.storage_root).absolute()
             and home == root / "profiles" / pid and state.agent_runtime.root == root
             and version.profile_instance, "Invalid recovery binding")
    _require(isinstance(key, bytes) and len(key) == 32 and vault.is_absolute()
             and ".." not in vault.parts and not any(vault.is_relative_to(p) for p in
             (root/"profiles", root/"data/agent", root/"static", root/"groups")), "Unsafe vault")
    with _directory(home):
        version.validate(m.engine_registry.inspect())
    base = vault / "points" / hashlib.sha256(r._encode(version.token())).hexdigest()
    return root, version, base, key


def _walk(folder, skip=()):
    with _directory(folder):
        for file in sorted(folder.iterdir()):
            if file.name in skip:
                continue
            info = file.lstat()
            _require(not _linked(info), "Indirect source")
            if file.is_dir():
                yield from _walk(file)
            else:
                _regular(info, check_size=False)
                yield file


def _db(path):
    for suffix in ("", "-wal", "-shm", "-journal"):
        file = path.with_name(path.name + suffix)
        try:
            _regular(file.lstat(), check_size=False)
        except FileNotFoundError:
            if not suffix:
                raise
    return closing(r._read_db(path))


def _return_sources(state, registry, version, sources, components):
    """Only the signed origin, never an arbitrary dormant generation."""
    path = state.memory_snapshot_root/"return"/version.profile_instance/(version.generation+".bin")
    sealed = _read(path)
    mac = hmac.digest(state.memory_snapshot_key, b"return-v1" + sealed[32:], "sha256")
    _require(hmac.compare_digest(mac, sealed[:32]), "Invalid return baseline")
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(sealed[32:])
        token, facts, diary, archives = db.execute("SELECT version,facts,diary,archives FROM origin").fetchone()
    old = engine.EngineVersion(**json.loads(token))
    effective = registry.generation_epoch(version)
    _require(old.profile_instance == version.profile_instance and old.epoch + 1 == effective,
             "Wrong return generation")
    folder = engine._legacy_path(registry, old)
    sources["return_baseline"] = path
    if old.generation != "legacy":
        sources["return_instance"] = folder/".legacy-instance"
    for role, name, expected in (("return_facts", "long_term_facts.json", facts),
                                 ("return_diary", "day_summaries.json", diary),
                                 ("return_log", "memory_changelog.json", json.loads(archives)["log"])):
        file = folder/name
        if expected is None:
            _require(not os.path.lexists(file), "Unexpected legacy data")
            components[role] = "never_initialized"
        else:
            _require(r._digest(file)["sha256"] == expected, "Changed return dependency")
            sources[role] = file


def _inventory(root, version, m, state):
    pid = version.profile_id
    home = m.engine_registry.root
    agent = root / "data/agent"
    ws = agent / "workspaces"
    budget = root / "data/memory/usage.sqlite3"
    sources = dict(config=root/"config/app.yaml", card=root/"profiles"/(pid+".json"),
                   control=m.engine_registry.path, epoch=m.engine_registry.fence,
                   instance=m.engine_registry.marker, links=agent/"links.sqlite3",
                   versions=ws/"versions.sqlite3", reminders=root/"data/reminders.sqlite3",
                   daily_reports=root/"data/daily_reports.sqlite3")
    components = {}

    def optional(role, path, *, required=False, disabled=False):
        if required or path.exists() or path.is_symlink():
            sources[role] = path
        else:
            components[role] = "disabled" if disabled else "never_initialized"

    card = _json(sources["card"])
    _require(card.get("profile_id", pid) == pid, "Invalid profile card")
    avatar = card.get("avatar") or ""
    if avatar:
        _require(re.fullmatch(r"avatars/[^/\\:]+", avatar), "Invalid avatar source")
        sources["avatar"] = root/"static"/avatar
    else:
        components["avatar"] = "disabled"
    optional("growth", agent/"growth.sqlite3")
    optional("permissions", SourcePolicy(home).path)
    optional("budget", budget, required=budget.with_suffix(".sqlite3.initialized").exists())
    optional("budget_marker", budget.with_suffix(".sqlite3.initialized"), required=budget.exists())
    sources["chat"] = home/"chat_records.db"
    optional("reflection", home/"reflection_history.db")
    optional("todos", home/"todos.json")
    optional("changelog", home/"persona_changelog.json")
    if version.engine == "v3":
        if version.epoch > 0:
            _return_sources(state, m.engine_registry, version, sources, components)
        active = home/"memory_v3"/version.generation
        sources["v3"] = active/"memory.sqlite3"
    else:
        active = engine.legacy_root(m.engine_registry, version)
        # Refreshing the settings page can empty the cache after a file goes
        # missing. A previously opened store still belongs in the restore point.
        optional("facts", active/"long_term_facts.json", required=m.facts.file_initialized)
        optional("vectors", active/"chroma_db/chroma.sqlite3", disabled=not m._cfg["vector_enabled"])
    optional("diary", active/"day_summaries.json", required=m.day_store.file_initialized)
    skip = {"memory_v3", "memory_legacy"}
    if active != home:
        skip.update(_LEGACY)
    known = set(sources.values())
    for folder in (home,) if active == home else (home, active):
        for file in _walk(folder, skip if folder == home else ()):
            if file in known:
                continue
            if file.name.endswith(("-wal", "-shm", "-journal")) and not file.is_relative_to(home/"workspace"):
                base = file.with_name(file.name.rsplit("-", 1)[0])
                if base.suffix in (".sqlite", ".sqlite3", ".db") and base.exists():
                    continue
            sources["file:" + file.relative_to(root).as_posix()] = file
    groups = root/"groups"
    if groups.exists():
        with _directory(groups):
            for group in groups.iterdir():
                config = group/"group_config.json"
                if config.is_file() and any(p["profile_id"] == pid for p in _json(config)["participants"]):
                    sources["group_config:"+group.name] = config
                    chat = group/"chat_records.db"
                    if not unopened_group(chat):
                        sources["group:"+group.name] = chat
    with _directory(ws), _db(sources["versions"]) as db:
        tables = r._tables(db)
        policy = state.agent_runtime.workspaces.policy
        policy.check_instance(db, pid, version.profile_instance)
        if getattr(state, "memory_commitments", None) is not None:
            _require("commitments" in tables, "Missing commitments")
        components["commitments"] = "present" if "commitments" in tables else "never_initialized"
        if "managed_files" in tables:
            db.row_factory = sqlite3.Row
            for row in db.execute("SELECT * FROM managed_files WHERE profile=? AND instance=?",
                                  (pid, version.profile_instance)):
                policy._load(row)  # Check inode and digest, including a replaced blob pointer.
                sources["managed."+row["file_id"]] = policy._original(row)
    return sources, components


def _extra_copy(db, role, version, dest, digest, *, groups=()):
    with closing(sqlite3.connect(":memory:")) as image:
        db.backup(image)
        tables = r._tables(image)
        optional = tables & {"group_sources", "chat_origins"} if role == "permissions" else set()
        expected = _EXTRA[role] | optional
        _require(tables == expected and not image.execute(
            "SELECT 1 FROM sqlite_schema WHERE type IN ('trigger','view')").fetchone(), "Invalid shared schema")
        image.execute("PRAGMA secure_delete=ON")
        if "group_sources" in optional:
            image.execute("DELETE FROM group_sources WHERE instance IS NOT ?", (version.profile_instance,))
        for table in _EXTRA[role]:
            field = "profile" if role == "permissions" else "profile_id"
            image.execute(f"DELETE FROM {table} WHERE {field} COLLATE BINARY != ?", (version.profile_id,))
            if role == "permissions":
                image.execute(f"DELETE FROM {table} WHERE instance IS NOT NULL AND instance NOT IN ('', ?)",
                              (version.profile_instance,))
        if role == "permissions":
            # Shared withdrawals have no profile column value. Keep current
            # memberships and streams still referenced after leaving a group.
            streams = set(groups)
            streams.update(row[0] for row in image.execute("SELECT DISTINCT stream FROM evidence"))
            streams.update(row[0] for row in image.execute("SELECT DISTINCT stream FROM rules WHERE profile IS NOT NULL"))
            if "group_sources" in optional:
                streams.update(row[0] for row in image.execute("SELECT DISTINCT stream FROM group_sources"))
            shared = image.execute("SELECT DISTINCT stream FROM rules WHERE profile IS NULL AND stream LIKE 'group:%'")
            unused = [(name,) for name, in shared if name not in streams]
            image.executemany("DELETE FROM rules WHERE profile IS NULL AND stream=?", unused)
        if "chat_origins" in optional:
            # The origin has no profile column. Its rule version owns it.
            image.execute("""DELETE FROM chat_origins WHERE version NOT IN (
                SELECT version FROM rules WHERE profile=? AND stream='single'
                AND intent IN ('chat_edited','chat_deleted'))""", (version.profile_id,))
        image.commit()
        image.execute("VACUUM")
        return r._snapshot(image, role, version, dest) | {"source_hash": digest}


def _scan(root, version, m, state, target=None):
    sources, components = _inventory(root, version, m, state)
    entries = {}
    for role, file in sources.items():
        relative = (Path("recovery")/file.relative_to(state.memory_snapshot_root)
                    if role == "return_baseline" else file.relative_to(root))
        dest = target / relative if target else None
        if dest:
            dest.parent.mkdir(parents=True, exist_ok=True)
        if file.suffix.lower() in (".sqlite", ".sqlite3", ".db") and "workspace" not in relative.parts:
            with _directory(file.parent), _db(file) as db:
                if role == "budget":
                    r._check_budget(db, sources["budget_marker"])
                if dest and role in _EXTRA:
                    groups = ("group:" + k.partition(":")[2] for k in sources if k.startswith("group_config:"))
                    info = _extra_copy(db, role, version, dest, r._snapshot(db, role, version, None), groups=groups)
                else:
                    info = r._snapshot(db, role, version, dest)
                if not dest:
                    info = dict(source_hash=info)
        else:
            info = r._digest(file)
            if dest:
                r._materialize(file, dest, info)
            info["source_hash"] = info["sha256"]
        entries[role] = dict(info, path=relative.as_posix())
        if ":" not in role and not role.startswith("managed."):
            components[role] = "present"
    inventory = {k: [v["path"], v["source_hash"]] for k, v in entries.items()}
    digest = hashlib.sha256(r._encode([components, inventory, asdict(state.config)])).hexdigest()
    return dict(entries=entries, components=components, source_digest=digest)

def _pending(files, version, source, ref):
    if source not in files or not (source == "reflection" or source.startswith("group:")):
        return False
    table = "thoughts" if source == "reflection" else "messages"
    with closing(r._read_db(files[source], sealed=True)) as db:
        return bool(db.execute(f"SELECT 1 FROM {table} WHERE id=?", (ref["id"],)).fetchone())


def _rollback(folder, registry, m, key, counts):
    """Only the external host key and effective settings cross the drill boundary."""
    from src.memory.reflection_history import ReflectionHistory
    from . import return_path, visibility, vectors

    v = m.engine_version
    store = copy(m.facts)
    store.registry = registry
    store.path = registry.root/"memory_v3"/v.generation/"memory.sqlite3"
    store._revision = -1  # Force a read from the restored generation.
    restored = SimpleNamespace(_storage_root=str(registry.root), _profile_id=v.profile_id,
                               engine_registry=registry, engine_version=v, facts=store,
                               reflections=ReflectionHistory(registry.root), _cfg=m._cfg)
    app = SimpleNamespace(state=SimpleNamespace(memory_snapshot_root=folder/"recovery",
                                                memory_snapshot_key=key))
    session = SimpleNamespace(profile_id=v.profile_id, profile_instance=v.profile_instance)
    def visible(manager):
        return {f.id: visibility.revision(f) for f in visibility.authorized(manager, active=True)}

    current = visible(restored)
    _require(current == visible(m), "Different visible facts")
    counts["visible_facts"] = len(current)
    if vectors._enabled(m):
        def indexed(manager):
            _, docs, missing, _, _ = vectors._inventory(manager)
            return docs.keys() - missing.keys()
        _require(indexed(m) == indexed(restored), "Different visible vectors")
    if v.epoch == 0:
        # Created on V3: verify the native store above; no legacy origin exists.
        return
    args = app, session, restored
    plan = return_path.preview(*args)
    _require(plan["ready"], "Restored rollback blocked")
    generation = uuid.uuid4().hex
    result = return_path.stage(*args, generation, plan)
    _require(result["ready"] and result["digest"] == plan["digest"], "Restored rollback changed")
    new = registry.activate(v, result["engine"], generation)
    checked = engine.inspect_legacy(registry)
    _require(checked["version"] == new.token() and checked["fact_count"] == result["counts"]["facts"],
             "Restored legacy readback failed")
    counts["rollback"] = True


def _probe(folder, version, manifest, m, key):
    from src.agent.growth_store import Journal
    from .store import load_facts
    files = {role: folder/item["path"] for role, item in manifest["entries"].items()}
    registry = engine.EngineRegistry(files["control"].parent, version.profile_id)
    version.validate(registry.inspect())
    counts = {}
    for role, path in files.items():
        item = manifest["entries"][role]
        if item.get("kind") == "db":
            with closing(r._read_db(path, sealed=True)) as db:
                _require(r._inspect(db, role).items() <= item.items(), "Restored database changed")
                if role == "versions":
                    _require(not db.execute("SELECT 1 FROM files WHERE length(data)!=size").fetchone(),
                             "Bad workspace version")
                    if "managed_files" in item["rows"]:
                        for ident, revision, digest in db.execute("SELECT file_id,version,digest FROM managed_files"):
                            _require(revision > 0 and r._digest(files["managed."+ident])["sha256"] == digest,
                                     "Managed version mismatch")
                    counts["file_versions"] = item["rows"]["snapshots"]
                elif role == "budget":
                    r._check_budget(db, files["budget_marker"], scoped=True)
                elif role == "v3":
                    _require(db.execute("SELECT instance,generation FROM v3_fact_state WHERE singleton=1")
                             .fetchone() == (version.profile_instance, version.generation), "Wrong V3 generation")
                    facts = load_facts(db)
                    _require([f.id for f in facts] == [row[0] for row in db.execute(
                        "SELECT id FROM v3_facts ORDER BY position")], "Wrong V3 fact identity")
                    counts["facts"] = len(facts)
                    counts["vectors"] = item["rows"].get("v3_vectors", 0)
                elif role == "chat":
                    if "v3_identity" in item["rows"]:
                        _require(db.execute("SELECT instance FROM v3_identity WHERE singleton=1").fetchone()
                                 == (version.profile_instance,), "Wrong chat instance")
                    policy = SourcePolicy(registry.root, version.profile_instance)
                    with policy.messages(path, "single", "extract") as visible:
                        counts["known_query"] = visible.execute("SELECT count(content) FROM messages").fetchone()[0]
                        counts["denied"] = item["rows"]["messages"] - counts["known_query"]
                elif role == "growth":
                    for kind, state, name in (("skill", "verified", "applied_skills"),
                                              ("project", "paused", "paused_projects")):
                        rows = Journal(path, kind).items(version.profile_id, db)
                        counts[name] = sum(row["state"] == state for row in rows)
        elif role in ("config", "facts", "todos", "changelog") or role.startswith("managed."):
            r._structured(role, "yaml" if role == "config" else "json", files, version, _pending)
        elif role in ("diary", "return_diary"):
            rows = _json(path)["summaries"]
            _require(isinstance(rows, list) and all(isinstance(row["date"], str)
                     and isinstance(row["summary"], str) for row in rows), "Invalid diary")
        elif role == "card" or role.startswith("group_config:"):
            _require(isinstance(_json(path), dict), "Invalid record")
    if version.engine != "v3":
        counts["facts"] = engine.inspect_legacy(registry)["fact_count"]
    else:
        _rollback(folder, registry, m, key, counts)
    return counts


def _receipt(package, point, key):
    path = package/"verified.json"
    if not path.exists():
        return dict(verified=False, verified_at=None)
    record = _json(path)
    seal = record.pop("seal")
    _require(hmac.compare_digest(seal, _sign(key, record)) and record["signature"] == point["signature"],
             "Invalid rehearsal")
    return dict(verified=True, verified_at=record["verified_at"], checks=record["checks"])


def _load(ctx, point):
    root, version, base, key = ctx
    ident = point["point_id"]
    _require(re.fullmatch("[0-9a-f]{32}", ident), "Invalid point")
    package = base/ident
    manifest = _json(package/"manifest.json")
    _require(hmac.compare_digest(point["signature"], _sign(key, manifest))
             and manifest["tool"] == _TOOL and manifest["point_id"] == ident
             and manifest["version"] == version.token(), "Invalid recovery point")
    return package, manifest


def _bind_restored_files(folder, entries, version):
    """Copying a verified file changes its OS identity. Bind only the new copy."""
    path = folder / entries["versions"]["path"]
    policy = WorkspacePolicy(SimpleNamespace(root=path.parent))
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        for row in db.execute("SELECT * FROM managed_files").fetchall():
            target = policy._original(row)
            _require(row["profile"] == version.profile_id and row["instance"] == version.profile_instance
                     and target == folder / entries["managed." + row["file_id"]]["path"],
                     "Wrong managed file owner or path")
            db.execute("UPDATE managed_files SET identity=? WHERE file_id=?",
                       (policy.identity(target.stat()), row["file_id"]))
            # Read through the normal policy, including revoked owner exports.
            policy._load(policy._owner(db, version.profile_id, version.profile_instance, row["file_id"]))


def _check(ctx, m, state, point, restore=None):
    root, version, base, key = ctx
    package, manifest = _load(ctx, point)
    content = package/"content"
    expected = set()
    for item in manifest["entries"].values():
        source = content/item["path"]
        expected.add(source)
        if restore:
            dest = restore/item["path"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            r._materialize(source, dest, item)
        else:
            _require(r._digest(source).items() <= item.items(), "Corrupt recovery file")
    _require(set(_walk(content)) == expected, "Unexpected recovery files")
    _require(_scan(root, version, m, state)["source_digest"] == manifest["source_digest"], "Changed recovery sources")
    version.validate(m.engine_registry.inspect())
    if restore and manifest["entries"]["versions"]["rows"].get("managed_files"):
        _bind_restored_files(restore, manifest["entries"], version)
    return package, manifest


def create(app, session, m):
    """The host holds its writer barrier throughout each public operation."""
    with r._errors():
        ctx = _context(app, session, m)
        root, version, base, key = ctx
        with _directory(base, create=True), tempfile.TemporaryDirectory(dir=base) as staging:
            ident = uuid.uuid4().hex
            folder = Path(staging)
            manifest = dict(tool=_TOOL, point_id=ident, version=version.token(), created_at=time.time(),
                            **_scan(root, version, m, app.state, folder/"content"))
            if (base/"latest.json").exists():
                _, previous = _load(ctx, _json(base/"latest.json"))
                for role in ("facts", "diary", "growth", "permissions", "budget", "reflection", "commitments"):
                    _require(previous["components"].get(role) != "present"
                             or manifest["components"].get(role) == "present", "Lost initialized component")
            version.validate(m.engine_registry.inspect())
            _write(folder/"manifest.json", manifest)
            point = dict(point_id=ident, signature=_sign(key, manifest))
            folder.rename(base/ident)
            _write(base/"latest.json", point)
            return dict(point, verified=False, verified_at=None, source_digest=manifest["source_digest"],
                        components=manifest["components"])


def latest(app, session, m):
    with r._errors():
        ctx = _context(app, session, m)
        path = ctx[2]/"latest.json"
        if not path.exists():
            return None
        point = _json(path)
        package, manifest = _load(ctx, point)
        return dict(point_id=point["point_id"], signature=point["signature"],
                    source_digest=manifest["source_digest"], components=manifest["components"],
                    **_receipt(package, point, ctx[3]))


def rehearse(app, session, m, point):
    with r._errors():
        ctx = _context(app, session, m)
        with tempfile.TemporaryDirectory(dir=ctx[2]) as empty:
            package, manifest = _check(ctx, m, app.state, point, Path(empty))
            checks = _probe(Path(empty), ctx[1], manifest, m, ctx[3])
        receipt = dict(signature=point["signature"], verified_at=time.time(), checks=checks)
        _write(package/"verified.json", dict(receipt, seal=_sign(ctx[3], receipt)))
        return dict(receipt, point_id=point["point_id"], verified=True, components=manifest["components"],
                    source_digest=manifest["source_digest"])


@contextmanager
def guard(app, session, m, point):
    """Revalidate before CAS. The caller's exception and new pointer pass through unchanged."""
    with r._errors():
        ctx = _context(app, session, m)
        package, manifest = _check(ctx, m, app.state, point)
        receipt = _receipt(package, point, ctx[3])
        _require(receipt["verified"] and point.get("verified_at") in (None, receipt["verified_at"]),
                 "Missing or superseded rehearsal")
    yield
