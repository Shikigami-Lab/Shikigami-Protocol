"""Rebuildable V3 projections. SQLite stores fingerprints and vectors, never source text."""
from array import array
from contextlib import nullcontext
from functools import lru_cache
from hashlib import sha256
import json
import math
from pathlib import Path
import time

from src.config.memory_v3 import DEFAULTS
from .. import embedding
from ..recall import _rrf_merge
from . import host, topics, visibility
from .budget import BudgetDenied, Call, Rates
from .queries import read_stamp
from .transport import BudgetTransport


REMOTE_BATCH = 64


def _paused(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v3_index_guard'").fetchone()
                and db.execute("SELECT 1 FROM v3_index_guard").fetchone())


class _Offline(embedding.EmbeddingProvider):
    def _try_init_local(self):
        # The legacy path loader does not pass local_files_only for directories.
        embedding._ensure_pretrained_model_on_transformers()
        from sentence_transformers import SentenceTransformer
        from src.utils.paths import get_models_root, get_project_root

        name = self._config["local_model"]
        for root in (get_models_root(), get_project_root()):
            path = Path(root) / name
            if path.is_dir():
                name = str(path)
                break
        self._local_model = SentenceTransformer(
            name, device=embedding._resolve_embedding_device(self._config), local_files_only=True)
        self._provider = "local"


@lru_cache(maxsize=2)
def _local(model, device):
    return _Offline(dict(provider="local", local_model=model, device=device, offline=True))


def _enabled(m):
    return (host.is_v3(m) and m._cfg.get("enabled") is True
            and m._cfg.get("vector_enabled") is True)


def _route(m):
    cfg = m._cfg["embedding"]
    provider, url = embedding.embedding_endpoint(cfg)
    model = (cfg.get("local_model") if provider == "local" else
             cfg.get("model") or ((cfg.get("gemini_model") or "gemini-embedding-001")
                                  if provider == "gemini" else ""))
    return provider, (model or "").strip(), url


def _scope(m):
    return m.facts, read_stamp(m), _route(m)


def _permitted(m, route, remote):
    provider, model, url = route
    if not model:
        return False
    if provider == "local":
        return True
    return (remote is True and provider in ("gemini", "openai_compat") and url.startswith("https://")
            and not m._cfg["embedding"].get("offline") and callable(getattr(m, "v3_vector_policy", None)))


def _embed(m, route, texts, purpose, valid, *, progress=None, job_id=None):
    provider, model, url = route
    cfg = m._cfg["embedding"].copy()
    if provider == "local":
        values = _local(model, cfg.get("device")).embed(texts)
    else:
        if not _permitted(m, route, True) or _route(m) != route:
            raise BudgetDenied("embedding disabled")
        policy = m.v3_vector_policy
        url += "embeddings"
        kwargs = dict(profile_id=m._profile_id, purpose=purpose, model=model, url=url, texts=tuple(texts))
        terms = policy(**kwargs)
        pinned = getattr(policy, "key_binding", None)
        bound = isinstance(pinned, str)
        key = embedding.resolve_embedding_api_key(cfg, require_binding=bound)
        if (not isinstance(terms, tuple) or len(terms) != 2
                or not (isinstance(terms[0], Rates) or (bound and terms[0] is None))
                or type(terms[1]) is not int or terms[1] <= 0 or not key
                or (bound and embedding.embedding_key_binding(cfg, key) != pinned)):
            raise BudgetDenied("untrusted embedding policy")
        ledger = host._ledger(m)
        fingerprint = sha256(json.dumps([route, purpose, texts], ensure_ascii=False).encode()).hexdigest()
        # Keep only successful query embeddings for this live manager. Never
        # cache the text, retrieved facts or grants. Rank against current rows.
        cache = getattr(m, "_v3_query_cache", ())
        if purpose == "query":
            for cached_id, cached_policy, values in cache:
                if cached_id == fingerprint and policy is cached_policy and valid():
                    return values
        owner = "vectors." + fingerprint if job_id is None else job_id
        call = Call(m._profile_id, owner, "vector_" + purpose,
                    model, terms[1], 0, terms[0], vector_key=fingerprint)

        def admit():
            if (not valid() or m.v3_vector_policy is not policy
                    or m._cfg["embedding"] != cfg or policy(**kwargs) != terms):
                return False
            # Last gate immediately before the single HTTP exchange.
            if progress is not None:
                progress["requests"] += 1
            return True

        result = BudgetTransport(ledger).embed(
            call, provider="openai", url=url, api_key=key, texts=texts, admit_send=admit)
        # A valid response can lack billing metadata. Keep its ledger hold.
        if (m.v3_vector_policy is not policy or m._cfg["embedding"] != cfg
                or getattr(m, "v3_vector_current", lambda: True)() is not True):
            raise BudgetDenied("embedding policy changed")
        values = result.vectors
    if not values or len(values) != len(texts):
        raise ValueError("incomplete embeddings")
    normalized = [_unit(v) for v in values]
    if provider != "local" and purpose == "query" and result.state == "unknown" and valid():
        m._v3_query_cache = ((fingerprint, policy, normalized), *cache[:31])
    return normalized


def _unit(v):
    if not v or any(type(x) not in (int, float) for x in v):
        raise ValueError("invalid vector")
    norm = math.hypot(*v)
    if not norm or not math.isfinite(norm):
        raise ValueError("invalid vector norm")
    return array("f", (x / norm for x in v))


def portrait_hits(manager, query, details):
    """Compare only visible portrait summaries. Never upload them to a remote embedder."""
    if not query or not details or not _enabled(manager):
        return []
    texts = [d["summary"].strip() for d in details if isinstance(d, dict)
             and isinstance(d.get("summary"), str) and d["summary"].strip()]
    if not texts:
        return []
    try:
        route = _route(manager)
        if route[0] != "local":
            return []
        model = _local(route[1], manager._cfg["embedding"].get("device"))
        values = model.embed([query, *texts])
        if len(values) != len(texts) + 1 or not _enabled(manager) or _route(manager) != route:
            return []
        vector = _unit(values[0])
        ranked = sorted((1 - math.fsum(a*b for a,b in zip(vector, _unit(row), strict=True)), i)
                        for i, row in enumerate(values[1:]))
        threshold = manager._cfg.get("semantic_distance", DEFAULTS["semantic_distance"])
        return [texts[i] for distance, i in ranked[:3] if distance < threshold]
    except Exception:
        manager.v3_vector_status = "degraded"
        return []


def _facts(facts):
    # Tags are editable metadata, never retrieval input. Stamps cover the text.
    return {("fact", f.id): (f.record_version, f.content.strip())
            for f in facts if f.is_active() and f.content.strip()}


class RecallInput(list):
    """Request-local subset of a checked projection, never an index maintenance input."""

    def __init__(self, facts, view):
        super().__init__(facts)
        self.view = view


def _documents(m, allowed=None, *, include_topics=True, catalog_db=None):
    if isinstance(allowed, RecallInput):
        if allowed.view.manager is not m or allowed.view.store is not m.facts:
            return {}
        visible = {id(f) for f in allowed.view.allowed}
        docs = _facts(f for f in allowed if id(f) in visible)
        if include_topics:
            _add_topics(docs, allowed.view.entries.values())
        return docs
    facts = visibility.authorized(m, active=not include_topics)
    current = _facts(facts)
    docs = current if allowed is None else {k: v for k, v in _facts(allowed).items() if current.get(k) == v}
    if not include_topics:
        return docs
    with (nullcontext(catalog_db) if catalog_db is not None else m.facts._connection(write=False)) as db:
        _add_topics(docs, topics.directory(db, facts=facts))
    return docs


def _add_topics(docs, entries):
    for row in entries:
        title = " ".join([row["name"], *row["aliases"], row["scope"]]).strip()
        docs["topic", row["id"]] = (row["version"], title)
        if row["summary"]:
            docs["summary", row["id"]] = (row["version"], row["summary"])


def upgrade_scope(m, *, db=None, docs=None):
    """Bind the generation, source permissions and actual outbound documents.
    A topic writer passes its own transaction so only its changes advance the scope.
    """
    stamp = read_stamp(m)
    if docs is None:
        docs = _documents(m, catalog_db=db)
    return topics._hash([stamp, sorted(docs.items())])


def _stamp(route, key, doc, value):
    digest = sha256(json.dumps([1, route, key, doc], ensure_ascii=False).encode())
    digest.update(value)
    return digest.digest()


def _rows(db, route, docs):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v3_vectors'").fetchone():
        for kind, ident, stamp, value in db.execute("SELECT kind,id,stamp,value FROM v3_vectors"):
            key = kind, ident
            current = (key in docs and isinstance(value, bytes) and value and len(value) % 4 == 0
                       and stamp == _stamp(route, key, docs[key], value))
            yield key, value if current else None


def _inventory(m, prune=False):
    scope = _scope(m)
    route = scope[-1]
    docs = _documents(m)
    missing = dict(docs)
    stale = []
    dim = 0
    with m.facts._connection(write=prune) as db:
        if _scope(m) != scope:
            raise ValueError("stale vector scope")
        for key, blob in _rows(db, route, docs):
            if blob and (not dim or dim == len(blob)):
                dim = len(blob)
                missing.pop(key)
            else:
                stale.append(key)
        if prune and stale:
            db.executemany("DELETE FROM v3_vectors WHERE kind=? AND id=?", stale)
    return scope, docs, missing, len(stale), dim


def status(manager):
    """No model probes. Count only matching, authorized active fact projections."""
    m = manager
    try:
        if not _enabled(m):
            return dict(vector_ok=False, vector_count=0, vector_provider="none",
                        vector_status="disabled", vector_pending=0)
        scope, docs, missing, _, _ = _inventory(m)
        route = scope[-1]
        count = sum(k[0] == "fact" for k in docs.keys() - missing.keys())
        state = getattr(m, "v3_vector_status", "ready")
        if not _permitted(m, route, True):
            state = "untrusted_remote" if route[0] != "local" else "degraded"
        elif state in ("ready", "disabled", "untrusted_remote") or (route[0] == "local" and state != "degraded"):
            state = "pending" if missing else "ready"
        remote = route[0] != "local"
        with m.facts._connection(write=False) as db:
            paused = remote and bool(missing) and _paused(db)
        return dict(vector_ok=state == "ready" and bool(docs), vector_count=count, vector_pending=len(missing),
                    vector_auto_paused=paused, vector_auto_rebuild=m._cfg.get("v3_auto_rebuild") is True,
                    vector_estimated_requests=math.ceil(len(missing) / REMOTE_BATCH) if remote else 0,
                    vector_provider=route[0], vector_status=state)
    except Exception:
        return dict(vector_ok=False, vector_count=0, vector_provider="none",
                    vector_status="degraded", vector_pending=None)


def _maintenance(m, remove):
    try:
        _, docs, _, obsolete, _ = _inventory(m, remove)
        now = time.time()
        expired = sum(not f.archived and f.expires_at is not None and f.expires_at <= now
                      for f in m.facts.get_all())
        return dict(active=sum(k[0] == "fact" for k in docs), expired=expired, vectors_removed=obsolete)
    except Exception:
        m.v3_vector_status = "degraded"
        return dict(active=0, expired=0, vectors_removed=0, status="degraded")


def preview(manager):
    return _maintenance(manager, False)


def prune(manager):
    return _maintenance(manager, True)


def sync(m, *, allow_remote=False, changed_ids=None, max_requests=None, job_id=None,
         expected_scope=None, automatic=None):
    """Remote only: None selects full repair, an empty ID set sends nothing.

    max_requests is the remaining allowance for this invocation.
    """
    result = dict(indexed=0, facts_indexed=0, removed=0, requests=0)
    state = "disabled"
    try:
        if automatic is not None and not automatic():
            return dict(result, status="disabled")
        if host.is_v3(m):
            scope, docs, missing, result["removed"], size = _inventory(m, True)
            if expected_scope and upgrade_scope(m, docs=docs) != expected_scope:
                return dict(result, status="conflict", reason="scope_changed")
            route = scope[-1]
            if _enabled(m):
                if not _permitted(m, route, allow_remote):
                    state = "untrusted_remote" if route[0] != "local" else "degraded"
                else:
                    selected = missing
                    if route[0] != "local" and changed_ids is not None:
                        ids = {changed_ids} if isinstance(changed_ids, str) else set(changed_ids)
                        selected = {k: doc for k, doc in missing.items() if k[0] == "fact" and k[1] in ids}
                    state = "degraded" if route[0] == "local" else "pending"
                    if automatic is not None and route[0] != "local":
                        with m.facts._connection(write=False) as db:
                            if _paused(db) and missing:
                                return dict(result, status="pending", reason="manual_repair_required")
                    _project(m, scope, selected, size, result, max_requests, job_id, expected_scope,
                             automatic, manual=automatic is None and changed_ids is None and allow_remote)
                    state = result.get("reason") or ("ready" if result["indexed"] == len(missing) else "pending")
    except BudgetDenied:
        state = "paused_budget"
    except Exception:
        if state != "pending":
            state = "degraded"
    if expected_scope and (result.get("reason") == "scope_changed" or upgrade_scope(m) != expected_scope):
        m.v3_vector_status = "pending"
        return dict(result, status="conflict", reason="scope_changed")
    m.v3_vector_status = state
    return dict(result, status=state)


def _project(m, scope, missing, size, result, max_requests, job_id, expected_scope, automatic, *, manual):
    route = scope[-1]
    items = list(missing.items())
    # SentenceTransformer.encode already batches locally. Revalidate once per
    # local job, and before each separately authorized remote dispatch.
    step = max(1, len(items)) if route[0] == "local" else REMOTE_BATCH
    for i in range(0, len(items), step):
        if route[0] != "local" and max_requests is not None:
            if type(max_requests) is not int or result["requests"] >= max_requests:
                result["reason"] = "max_requests"
                return
        batch = items[i:i + step]

        claimed = False

        def valid():
            if automatic is not None and not automatic():
                return False
            if not _enabled(m) or _scope(m) != scope:
                if expected_scope:
                    result["reason"] = "scope_changed"
                return False
            current = _documents(m)
            if expected_scope and upgrade_scope(m, docs=current) != expected_scope:
                result["reason"] = "scope_changed"
                return False
            return all(current.get(k) == doc for k, doc in batch)

        def admit():
            # Persist before HTTP. A timeout or crash must also block a differently
            # packed automatic batch after restart. Incremental updates stay independent.
            nonlocal claimed
            if not valid():
                return False
            with m.facts.transaction() as db:
                db.execute("CREATE TABLE IF NOT EXISTS v3_index_guard(id INTEGER PRIMARY KEY)")
                claimed = bool(db.execute("INSERT OR IGNORE INTO v3_index_guard VALUES(1)").rowcount)
                if automatic is not None and not claimed:
                    return False
            return automatic is None or automatic()

        values = _embed(m, route, [doc[1] for _, doc in batch], "index", admit,
                        progress=result, job_id=job_id)
        size = size or 4 * len(values[0])
        if not valid() or any(4 * len(v) != size for v in values):
            raise ValueError("stale or incompatible projection")
        added = []
        with m.facts.transaction() as db:
            if _scope(m) != scope:
                raise ValueError("stale vector scope")
            db.execute("""CREATE TABLE IF NOT EXISTS v3_vectors(
                kind TEXT, id TEXT, stamp BLOB NOT NULL, value BLOB NOT NULL, PRIMARY KEY(kind,id))""")
            for (key, doc), value in zip(batch, values):
                written = db.execute("INSERT OR IGNORE INTO v3_vectors VALUES(?,?,?,?)",
                                     (*key, _stamp(route, key, doc, value), value)).rowcount
                if written:
                    added.append(key[0])
            if route[0] != "local" and (claimed or (manual and i + step >= len(items) and _paused(db))):
                db.execute("DELETE FROM v3_index_guard")
        result["indexed"] += len(added)
        result["facts_indexed"] += added.count("fact")


def _rank(m, query, allowed, remote, include_topics, *, compare=False, turns=()):
    if not _enabled(m) or not query.strip():
        return [], []
    scope = _scope(m)
    route = scope[-1]
    if not _permitted(m, route, remote):
        m.v3_vector_status = "untrusted_remote" if route[0] != "local" else "degraded"
        return [], []
    docs = _documents(m, allowed, include_topics=include_topics)
    with m.facts._connection(write=False) as db:
        rows = {k: blob for k, blob in _rows(db, route, docs) if blob}
    if not rows:
        return [], []

    def valid():
        if not _enabled(m):
            return False
        if isinstance(allowed, RecallInput):
            return (m.facts is scope[0] and _route(m) == route
                    and allowed.view.current(m, verify=True, stamp=scope[1]))
        if _scope(m) != scope:
            return False
        current = _documents(m, allowed, include_topics=include_topics)
        return all(current.get(k) == docs[k] for k in rows)

    if turns and (not compare or route[0] != "local"):
        raise ValueError("Per-turn retrieval is local only")
    queries = _embed(m, route, turns or [query], "query", valid)
    threshold = float(m._cfg.get("semantic_distance", DEFAULTS["semantic_distance"]))
    ranked = [_rank_one(rows, q, threshold, compare) for q in queries]
    if not valid():
        return [], []
    m.v3_vector_status = "ready"
    return ranked if turns else ranked[0]


def _rank_one(rows, q, threshold, compare):
    scores = {"fact": [], "topic": [], "summary": []}
    alternatives = []
    for (kind, key), blob in rows.items():
        v = array("f", blob)
        if len(v) != len(q):
            raise ValueError("incompatible query vector")
        distance = 1 - math.fsum(a * b for a, b in zip(q, v))
        if distance < threshold:
            scores[kind].append((distance, key))
        elif compare and kind == "fact" and distance < 1:
            # These are authorized comparison candidates, not evidence for
            # chat. Let a writer distinguish a paraphrase from a new event.
            alternatives.append((distance, key))
    if alternatives and not scores["fact"]:
        scores["fact"] = sorted(alternatives)[:2]

    def ranked(kind):
        return [key for _, key in sorted(scores[kind])]

    return ranked("fact"), _rrf_merge(ranked("topic"), ranked("summary"))


def recall_hits(manager, query, allowed, *, include_topics=True, allow_remote=False, compare=False, turns=()):
    """Return fact IDs and fused topic/summary IDs from one scoped query embedding."""
    try:
        if not isinstance(allowed, RecallInput):
            allowed = list(allowed)
        return _rank(manager, query, allowed, allow_remote, include_topics, compare=compare, turns=turns)
    except BudgetDenied:
        manager.v3_vector_status = "paused_budget"
    except Exception:
        manager.v3_vector_status = "degraded"
    return [], []


def hits(manager, query, allowed, *, allow_remote=False):
    """Rank only matching, authorized active facts. An unavailable index contributes no results."""
    if not allowed:
        return []
    return recall_hits(manager, query, allowed, include_topics=False, allow_remote=allow_remote)[0]


def topic_hits(manager, query, *, allow_remote=False):
    """Pass the returned topic IDs to topics.candidates(vector_ids=...)."""
    return recall_hits(manager, query, (), allow_remote=allow_remote)[1]
