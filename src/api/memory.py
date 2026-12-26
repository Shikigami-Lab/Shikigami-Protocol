"""记忆 CRUD API — /memory/{profile_id}/...

端点：
  GET    /memory/{profile_id}/status
  GET    /memory/{profile_id}/facts
  POST   /memory/{profile_id}/facts
  PUT    /memory/{profile_id}/facts/{id}
  DELETE /memory/{profile_id}/facts/{id}
  GET    /memory/{profile_id}/vectors       ?query=
  POST   /memory/{profile_id}/vectors/sync_facts  — 批量同步 facts → 向量库
  GET    /memory/{profile_id}/summaries     ?days=3
  DELETE /memory/{profile_id}/summaries/{date}
  POST   /memory/{profile_id}/summaries/generate  — 写日记：按日期范围生成摘要
"""
import asyncio
import hashlib
import logging
import time
from pathlib import Path
from typing import List, Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from src.config.app_config import MAX_CURATION_BATCH_SIZE
from src.memory.batch_curation import review_options
from src.memory.curation import CurationConflict, curation_for, curation_preset, fixed_review_prompt, request_batch_review, review_model_key
from src.memory.recall import RecallCandidates, experience_links_by_day
from src.memory.extraction_batches import memory_source_excerpt
from src.memory.long_term_store import fact_action_revision
from src.memory.engine import EngineRegistry, StaleEngine
from src.memory.v3.api_guard import (
    HEADER, admit_request, fact_write, inspect_version, pause_memory_api as pause_memory_api,
    require_current, version_key,
)
from src.utils.debug_logger import (
    log_app_event,
    log_fact_add,
    log_fact_delete,
    log_fact_clear_all,
)

logger = logging.getLogger(__name__)


def _session_for(app, profile_id):
    sm = getattr(app.state, "session_manager", None)
    if not sm:
        return None
    session = sm.get_by_id(profile_id)
    if session is None and hasattr(sm, "list_sessions"):
        session = next((s for s in sm.list_sessions() if s.profile_id == profile_id), None)
    return session


def _memory_registry(request, profile_id):
    from src.utils.paths import get_project_root
    if profile_id in (".", "..") or any(c in profile_id for c in "/\\:\0"):
        raise HTTPException(404, "Memory profile not found")
    app = request.app
    session = _session_for(app, profile_id)
    if (profile_id in getattr(app.state, "deleting_profiles", ())
            or getattr(session, "profile_id", profile_id) != profile_id or getattr(session, "retired", False)):
        raise StaleEngine("Invalid profile binding")
    cached = (getattr(app.state, "memory_managers", None) or {}).get(profile_id)
    root = getattr(session, "storage_root", None) or getattr(cached, "_storage_root", None)
    if root is None:
        # Changelog also works for unloaded profiles.
        root = Path(get_project_root()) / "profiles" / profile_id
    if cached is not None:
        registry = cached.engine_registry
        if registry.root != Path(root).absolute() or registry.profile_id != profile_id:
            raise StaleEngine("Wrong manager")
        return registry
    if session is None and not Path(root).is_dir() and request.scope["endpoint"] is memory_version:
        raise HTTPException(404, "Memory profile not found")
    from src.memory.timeline_query import enabled
    config = getattr(app.state, "config", None)
    cfg = config.get_memory_config() if config else {}
    if config and session:
        override = _profile_memory_config(profile_id).get("memory_v2_enabled")
        if override is not None:
            cfg = {**cfg, "memory_v2_enabled": override}
    return EngineRegistry(root, profile_id, legacy_v2=enabled(cfg))


class MemoryRoute(APIRoute):
    """Fence before body parsing, then again after async reads. Never lock across await."""

    def _bind(self, request, registry):
        version = inspect_version(registry)
        state = request.app.state
        cached = (getattr(state, "memory_managers", None) or {}).get(registry.profile_id)
        # Losing the pointer must not silently restore legacy access after cache eviction.
        if not hasattr(state, "controlled_memory_roots"):
            state.controlled_memory_roots = set()
        if version.profile_instance:
            state.controlled_memory_roots.add(registry.root)
        elif registry.root in state.controlled_memory_roots or (cached and cached.engine_version.profile_instance):
            raise StaleEngine("Missing control database")

        key = version_key(version)
        supplied = request.headers.getlist(HEADER)
        if supplied and supplied != [key]:
            raise StaleEngine("Invalid version header")
        if self.endpoint is not memory_version:
            if cached and cached.engine_version != version:
                raise StaleEngine("Stale manager")
            if version.profile_instance:
                if not supplied or version.engine == "v3":
                    raise StaleEngine("Refresh memory")
                # Unversioned jobs, previews, bulk deletes and rollback fail closed.
                if request.method != "GET" and self.endpoint not in (
                    create_fact, update_fact, resolve_fact_review, restore_fact_version, preview_recall,
                ):
                    raise HTTPException(409, "Legacy action unavailable for versioned memory")
                from src.api.agent import same_origin
                same_origin(request)
        request.state.memory_version = version
        request.state.memory_registry = registry
        return key

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def guarded(request: Request):
            profile_id = request.path_params["profile_id"]
            try:
                with admit_request(request.app, profile_id):
                    registry = _memory_registry(request, profile_id)
                    key = self._bind(request, registry)
                    response = await handle(request)
                    require_current(registry, key)
                    response.headers[HEADER] = key
                    response.headers["Cache-Control"] = "no-store"
                    return response
            except StaleEngine as exc:
                raise HTTPException(409, "Memory version unavailable or changed. Refresh memory.") from exc
            except RequestValidationError as exc:
                if request.state.memory_version.profile_instance and any(
                    tuple(error["loc"]) == ("body", "expected_revision") for error in exc.errors()
                ):
                    raise HTTPException(409, "Refresh the fact before editing") from exc
                raise

        return guarded


router = APIRouter(prefix="/memory", tags=["memory"], route_class=MemoryRoute)


@router.get("/{profile_id}/version")
async def memory_version(profile_id: str, request: Request):
    return {"version": request.state.memory_version.token()}


def _profile_memory_config(profile_id):
    from src.config.profile_loader import ProfileLoader
    try:
        profile = ProfileLoader().load(profile_id)
    except Exception:
        profile = {}
    return (profile or {}).get("memory_config") or {}


# ── 辅助：懒创建 MemoryManager ─────────────────────────────────────────────────

def get_or_create_manager_for_session(app, session):
    """按 session 懒创建并缓存 MemoryManager，供单聊/群聊记忆任务使用。无 request 时可调用。"""
    if session is None:
        return None
    profile_id = getattr(session, "profile_id", None)
    if not profile_id:
        return None
    managers = getattr(app.state, "memory_managers", None)
    if managers is None:
        app.state.memory_managers = {}
        managers = app.state.memory_managers
    if profile_id not in managers:
        from src.memory.memory_manager import MemoryManager
        config = getattr(app.state, "config", None)
        if config is None:
            return None
        app_mem_cfg = config.get_memory_config()
        profile_mem_cfg = _profile_memory_config(profile_id)
        managers[profile_id] = MemoryManager(
            profile_id=profile_id,
            storage_root=session.storage_root,
            profile_memory_cfg=profile_mem_cfg,
            app_memory_cfg=app_mem_cfg,
        )
        manager = managers[profile_id]
        if getattr(getattr(manager, "engine_version", None), "engine", "") == "v3":
            from src.config.memory_v3 import resolve_settings
            from src.memory.v3.host import _profile
            from src.memory.v3.specialist import pricing_ready
            try:
                # Legacy get_memory_config() adds an eight-row fallback absent from V3 settings.
                manager._cfg.update(resolve_settings(getattr(config, "memory", app_mem_cfg), _profile(session)))
                name = manager._cfg.get("extraction_llm_preset")
                preset = config.get_llm_preset(name) if name else config.get_active_llm_preset()
                manager.v3_pricing_ready = pricing_ready(preset)
                from src.memory.v3 import diary, remote_vectors
                manager.v3_vector_current = lambda: (
                    managers.get(profile_id) is manager
                    and not getattr(session, "retired", False)
                    and manager.engine_registry.inspect() == manager.engine_version)
                remote_vectors.bind(manager)
                diary.sync_settings(manager)
            except Exception:
                managers.pop(profile_id, None)
                manager.shutdown()
                raise
        logger.info("[memory API] 创建 MemoryManager profile=%s", profile_id)
    return managers[profile_id]


def get_or_create_manager(request: Request, profile_id: str):
    """懒创建并缓存 MemoryManager 到 app.state.memory_managers。供 chat/sessions 等模块复用。"""
    session = _session_for(request.app, profile_id)
    if session is None:
        return None
    return get_or_create_manager_for_session(request.app, session)


# 历史私有名保留为兼容别名（模块内部沿用）
_get_or_create_manager = get_or_create_manager


def _require_manager(request: Request, profile_id: str):
    version = getattr(getattr(request, "state", None), "memory_version", None)
    if version is not None:
        registry = request.state.memory_registry
        require_current(registry, version_key(version))
    mgr = _get_or_create_manager(request, profile_id)
    if mgr is None or mgr._profile_id != profile_id:
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    if version is None:
        # In-process legacy readers do not pass through APIRoute.
        if mgr.engine_version.profile_instance or inspect_version(mgr.engine_registry).profile_instance:
            raise HTTPException(409, "Versioned memory requires a bound request")
    elif (mgr.engine_version.profile_instance or version.profile_instance) and (
            mgr.engine_version != version or mgr.engine_registry.root != registry.root):
        raise StaleEngine("Stale manager")
    return mgr


# ── Status ────────────────────────────────────────────────────────────────────

class TopicEdit(BaseModel):
    event_id: str = Field(min_length=1, max_length=128)
    revision: str = Field(min_length=64, max_length=64)
    name: str = Field(default="", max_length=64)
    undo: bool = False


@router.post("/{profile_id}/topics/edit")
async def edit_topic(profile_id: str, body: TopicEdit, request: Request):
    from src.api.agent import same_origin
    from src.memory.topic_catalog import relabel
    same_origin(request)
    manager = _event_manager(request,profile_id)
    try:
        await asyncio.to_thread(relabel,manager,body.event_id,body.revision,body.name,body.undo)
    except ValueError as exc:
        raise HTTPException(409,detail="Refresh the event and check its name") from exc
    return {"ok":True}


class TopicMigration(BaseModel):
    revision: Optional[str] = Field(default=None, min_length=64, max_length=64)
    undo: bool = False


@router.post("/{profile_id}/topics/index")
async def index_topics(profile_id: str, body: TopicMigration, request: Request):
    from src.api.agent import same_origin
    from src.memory.topic_catalog import migrate
    same_origin(request)
    manager = _event_manager(request,profile_id)
    try:
        return await asyncio.to_thread(migrate,manager,body.revision,body.undo)
    except ValueError as exc:
        raise HTTPException(409,detail="Inventory changed") from exc


class RecallQuery(BaseModel):
    query: str = Field(min_length=1, max_length=800)


def _event_manager(request, profile_id):
    from src.memory.timeline_query import enabled
    manager = _require_manager(request, profile_id)
    if not manager._cfg.get("enabled") or not enabled(manager._cfg):
        raise HTTPException(409, detail="Event memory disabled")
    return manager


@router.get("/{profile_id}/topics")
async def topic_directory(profile_id: str, request: Request):
    from src.memory.topic_catalog import catalog
    manager = _event_manager(request, profile_id)
    return await asyncio.to_thread(catalog, manager)


@router.post("/{profile_id}/recall-preview")
async def preview_recall(profile_id: str, body: RecallQuery, request: Request):
    """Read-only diagnostic. Never contact a model, register exposure or write a turn."""
    from types import SimpleNamespace
    from src.memory.recall_service import fact_context, journal_context
    manager = _event_manager(request, profile_id)
    query = body.query.strip()
    if not query:
        raise HTTPException(422, detail="Empty query")

    def build():
        ctx = SimpleNamespace(extras={"local_preview":True}, user_msg=query,
                              session=SimpleNamespace(profile_id=profile_id))
        facts = fact_context(ctx,manager,manager._cfg.get("max_facts_in_prompt",8))
        diary = journal_context(ctx,manager) if manager._cfg.get("day_summary_enabled") else ""
        trace = ctx.extras["memory_trace"]
        return {"text":"\n".join(part for part in (facts,diary) if part),
                "trace":trace, "vector_query":False}

    return await asyncio.to_thread(build)


@router.get("/{profile_id}/status")
async def get_memory_status(profile_id: str, request: Request):
    mgr = _require_manager(request, profile_id)
    pool = RecallCandidates(mgr.facts)
    counts = dict(facts=0, experiences=0, archived=0, expired=0, review=0)
    for fact in pool.facts:
        if fact.id in pool.indexable:
            counts["experiences" if fact.kind == "experience" else "facts"] += 1
        elif not fact.archived and not fact.is_active(pool.now):
            counts["expired"] += 1
        else:
            counts["archived"] += 1
        if fact.review_note:
            counts["review"] += 1
    state = mgr.facts.curation_snapshot()[-1].get("extraction", {})
    progress = {k: state[k] for k in ("last_attempt", "last_success", "latest", "error") if k in state}
    if getattr(mgr, "collects_reflections", False):
        progress["thoughts"] = mgr.reflections.backlog(mgr.facts.source_cursors().get("reflection", 0))
    progress["pending"] = len(state.get("pending", {}))
    progress["issues"] = [dict(key=k, reason=v["reason"], attempts=v["attempts"])
                          for k, v in state.get("pending", {}).items()]
    sessions = getattr(request.app.state, "session_manager", None)
    session = sessions.get_by_id(profile_id) if hasattr(sessions, "get_by_id") else None
    if session and hasattr(getattr(session, "conversation_store", None), "extraction_backlog"):
        cursors = mgr.facts.source_cursors()
        if "single" in cursors:
            progress["backlog"] = session.conversation_store.extraction_backlog(cursors["single"])
    from src.memory.timeline_query import enabled
    return {**mgr.status(), "v2": bool(mgr._cfg.get("enabled") and enabled(mgr._cfg)), "curation": mgr.facts.curation_status(), "counts": counts, "extraction": progress}


@router.post("/{profile_id}/extraction/{key}/retry")
async def retry_extraction(profile_id: str, key: str, request: Request):
    from src.api.agent import same_origin
    from src.config.profile_loader import load_profile_card
    same_origin(request)
    mgr = _require_manager(request, profile_id)
    session = request.app.state.session_manager.get_by_id(profile_id)
    if not session or not await mgr.retry_deferred(session, load_profile_card(profile_id), request.app, key):
        raise HTTPException(409, detail="Memory retry unavailable or sources changed")
    return {"ok": True}


# ── Facts CRUD ────────────────────────────────────────────────────────────────

class FactCreate(BaseModel):
    content: str
    category: str = "other"
    weight: float = 1.0
    tags: List[str] = []


class FactUpdate(BaseModel):
    content: Optional[str] = None
    category: Optional[str] = None
    weight: Optional[float] = None
    tags: Optional[List[str]] = None
    pinned: Optional[bool] = None
    expected_revision: Optional[str] = Field(default=None, pattern=r"^[a-f0-9]{64}$")


def _profile_action_revision(manager, revision: str) -> str:
    version = manager.engine_version
    scope = version_key(version) if version.profile_instance else manager._profile_id
    return hashlib.sha256(f"{scope}\0{revision}".encode("utf-8")).hexdigest()


@router.get("/{profile_id}/facts")
async def get_facts(profile_id: str, request: Request, view: Optional[Literal["facts", "archive"]] = None):
    mgr = _require_manager(request, profile_id)
    pool = RecallCandidates(mgr.facts)
    return {"facts": [
        {**fact.to_dict(), "character_only": fact.character_only, "event_status": fact.status_on(), "archive_recallable": fact.id in pool.cold or fact.id in pool.aliases,
         "recallable": fact.id in pool.indexable,
         "action_revision": _profile_action_revision(mgr, fact_action_revision(fact))}
        for fact in pool.facts
        if view is None or (fact.id in pool.indexable) == (view == "facts")
    ]}


@router.get("/{profile_id}/facts/{fact_id}/evidence")
async def get_fact_evidence(profile_id: str, fact_id: str, request: Request):
    manager = _require_manager(request, profile_id)
    if manager._profile_id != profile_id:
        raise HTTPException(status_code=404, detail="Memory profile not found")
    fact = manager.facts.get_by_id(fact_id)
    if fact is None:
        raise HTTPException(status_code=404, detail="Fact not found")

    session = request.app.state.session_manager.get_by_id(profile_id)
    groups = getattr(request.app.state, "group_manager", None)
    allowed_groups = set(groups.get_group_ids_for_profile(profile_id)) if groups else set()
    stores = {"single": session.conversation_store} if session and session.profile_id == profile_id else {}
    items = []
    if getattr(manager, "collects_reflections", False):
        stores["reflection"] = manager.reflections
    for ref in fact.evidence:
        if not isinstance(ref, dict):
            continue
        source, id = ref.get("source"), ref.get("id")
        if not isinstance(source, str) or type(id) is not int:
            continue
        item = {key: ref[key] for key in ("source", "id", "timestamp", "role", "start_char", "end_char") if key in ref}
        item["available"] = False
        items.append(item)
        if source.startswith("group:") and source[6:] in allowed_groups and source not in stores:
            stores[source] = groups.get_conversation_store(source[6:])
        store = stores.get(source)
        row = store.get_memory_source_message(id) if store else None
        excerpt = memory_source_excerpt(row, ref)
        if excerpt is None:
            continue
        content, start, end = excerpt
        item.update(available=True, role=row["role"], content=content[start:min(end, start + 16000)],
                    truncated=end - start > 16000)
    return {"profile_id": profile_id, "fact_id": fact_id, "items": items}


@router.post("/{profile_id}/facts", status_code=201)
async def create_fact(profile_id: str, body: FactCreate, request: Request):
    mgr = _require_manager(request, profile_id)
    with fact_write(mgr):
        fact = mgr.facts.add(
            content=body.content,
            category=body.category,
            weight=body.weight,
            source="manual",
            tags=body.tags,
        )
    if fact is None:
        raise HTTPException(status_code=409, detail="Duplicate fact skipped")
    log_fact_add(
        profile_id,
        fact.id,
        fact.content,
        fact.category,
        fact.source,
        weight=fact.weight,
        tags=fact.tags,
        pinned=fact.pinned,
        emotional_note=fact.emotional_note,
        updated_at=fact.updated_at,
        is_manual=fact.is_manual,
    )
    if not mgr.engine_version.profile_instance:
        await mgr.reembed_fact(fact.id)
    return fact.to_dict()


@router.put("/{profile_id}/facts/{fact_id}")
async def update_fact(profile_id: str, fact_id: str, body: FactUpdate, request: Request):
    mgr = _require_manager(request, profile_id)
    kwargs = body.model_dump(exclude={"expected_revision"}, exclude_none=True)
    revision = None
    if mgr.engine_version.profile_instance and body.expected_revision is None:
        raise HTTPException(409, "Refresh the fact before editing")
    if body.expected_revision is not None:
        revision = _require_current_fact_revision(mgr, fact_id, body.expected_revision)
        kwargs["expected_revision"] = revision
    before = mgr.facts.get_by_id(fact_id)
    with fact_write(mgr):
        updated = mgr.facts.update(fact_id, **kwargs)
    if not updated:
        if revision is not None:
            raise HTTPException(status_code=409, detail="The memory changed or cannot be edited")
        raise HTTPException(status_code=404, detail="Fact not found")
    after = mgr.facts.get_by_id(fact_id)
    if (not mgr.engine_version.profile_instance and before and after
            and (before.content, before.tags) != (after.content, after.tags)):
        await mgr.reembed_fact(fact_id)
    return {"ok": True}


@router.delete("/{profile_id}/facts/all")
async def clear_all_facts(profile_id: str, request: Request):
    """清空该人格的全部长期事实（不可撤销）。"""
    mgr = _require_manager(request, profile_id)
    deleted = mgr.facts.clear_all()
    await mgr.prune_curation_index()
    log_fact_clear_all(profile_id, deleted, source="api")
    logger.info("[memory API] 清空事实库 profile=%s deleted=%d", profile_id, deleted)
    return {"ok": True, "deleted": deleted}


@router.delete("/{profile_id}/facts/{fact_id}")
async def delete_fact(profile_id: str, fact_id: str, request: Request):
    mgr = _require_manager(request, profile_id)
    fact = mgr.facts.get_by_id(fact_id)
    if not fact:
        raise HTTPException(status_code=404, detail="Fact not found")
    log_fact_delete(profile_id, fact_id, fact.content, "api")
    if not mgr.facts.delete(fact_id):
        raise HTTPException(status_code=404, detail="Fact not found")
    await mgr.reembed_fact(fact_id)
    return {"ok": True}


# ── Vectors ───────────────────────────────────────────────────────────────────

class BulkCurationPreview(BaseModel):
    cursor: Optional[str] = Field(default=None, max_length=128)
    fact_id: Optional[str] = Field(default=None, min_length=1, max_length=512)


class BulkCurationPromote(BaseModel):
    page_token: str = Field(min_length=1, max_length=128)
    fact_id: str = Field(min_length=1, max_length=512)


class CurationApply(BaseModel):
    preview_id: str = Field(min_length=32, max_length=32)
    fact_ids: Optional[List[str]] = Field(default=None, max_length=MAX_CURATION_BATCH_SIZE)


class ArchiveRestore(BaseModel):
    archive_revision: str = Field(max_length=32)


class FactReviewDecision(BaseModel):
    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    decision: Literal["keep", "archive"]
    archive_reason: Optional[Literal["low_value", "unsupported", "cold_memory"]] = None


class FactVersionRestore(BaseModel):
    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    version_index: int = Field(ge=0, strict=True)


def _require_curation(request: Request, profile_id: str):
    from src.api.agent import same_origin
    same_origin(request)
    manager = _require_manager(request, profile_id)
    if manager._profile_id != profile_id:
        raise HTTPException(status_code=404, detail="Memory profile not found")
    return manager, curation_for(manager)


@router.post("/{profile_id}/curation/preview")
async def preview_curation(profile_id: str, request: Request):
    manager, curation = _require_curation(request, profile_id)
    try:
        if not manager._cfg.get("enabled"):
            raise CurationConflict("Enable memory before starting a review")
        preset = curation_preset(manager, request.app)
        decide, prompt, limit, size, comparison, is_current = _batch_review_request(manager, request, preset)
        return await curation.preview_batch(
            decide, limit=limit, batch_size=size, comparison=comparison, review_is_current=is_current,
        )
    except CurationConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except Exception:
        logger.warning("Memory curation preview failed for profile %s", profile_id)
        raise HTTPException(status_code=502, detail="The memory model did not return a valid preview")


@router.post("/{profile_id}/curation/bulk-preview")
async def preview_curation_page(profile_id: str, body: BulkCurationPreview, request: Request):
    manager, curation = _require_curation(request, profile_id)
    try:
        if body.fact_id is not None and not manager._cfg.get("enabled"):
            raise CurationConflict("Enable memory before starting a review")
        try:
            preset = curation_preset(manager, request.app)
        except CurationConflict:
            if body.fact_id is not None:
                raise
            preset = None

        decide, prompt, limit, _, comparison, is_current = _batch_review_request(manager, request, preset)
        return await curation.preview_bulk_fixed(
            decide, cursor=body.cursor, fact_id=body.fact_id, model_key=review_model_key(preset, review_prompt=prompt),
            batch_limit=limit, comparison=comparison, review_is_current=is_current,
        )
    except CurationConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except Exception:
        logger.warning("Bulk memory curation preview failed for profile %s", profile_id)
        raise HTTPException(status_code=502, detail="The memory model did not return a valid preview")


def _batch_review_request(manager, request, preset):
    from src.memory.review_neighbors import find_review_comparison

    prompt = fixed_review_prompt(request.app)
    limit, size = review_options(manager._cfg)
    model_key = review_model_key(preset, review_prompt=prompt)

    def is_current():
        managers = getattr(request.app.state, "memory_managers", None)
        if (not manager._cfg.get("enabled") or (managers is not None and managers.get(manager._profile_id) is not manager)
                or fixed_review_prompt(request.app) != prompt or review_options(manager._cfg) != (limit, size)):
            return False
        try:
            return review_model_key(curation_preset(manager, request.app), review_prompt=prompt) == model_key
        except CurationConflict:
            return False

    async def decide(batch):
        if not is_current():
            raise CurationConflict("Memory review settings changed before the request")
        return await request_batch_review(batch, preset, review_prompt=prompt)

    def comparison(subject, facts):
        return find_review_comparison(subject, facts, manager.vectors)

    return decide, prompt, limit, size, comparison, is_current


@router.post("/{profile_id}/curation/bulk-preview/promote")
async def promote_curation_page_item(profile_id: str, body: BulkCurationPromote, request: Request):
    _, curation = _require_curation(request, profile_id)
    try:
        return curation.promote_bulk(body.page_token, body.fact_id)
    except CurationConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


def _require_current_fact_revision(manager, fact_id: str, expected_revision: str) -> str:
    fact = manager.facts.get_by_id(fact_id)
    if fact is not None:
        revision = fact_action_revision(fact)
        if _profile_action_revision(manager, revision) == expected_revision:
            return revision
    raise HTTPException(status_code=409, detail="The memory changed or is unavailable")


@router.post("/{profile_id}/facts/{fact_id}/review")
async def resolve_fact_review(profile_id: str, fact_id: str, body: FactReviewDecision, request: Request):
    manager, _ = _require_curation(request, profile_id)
    if (body.decision == "archive") != (body.archive_reason is not None):
        raise HTTPException(status_code=422, detail="Choose a reason only when archiving")
    revision = _require_current_fact_revision(manager, fact_id, body.expected_revision)
    with fact_write(manager):
        if not manager.facts.resolve_review(fact_id, revision, body.decision, body.archive_reason):
            raise HTTPException(status_code=409, detail="The memory changed or cannot be reviewed")
    if body.decision == "archive" and not manager.engine_version.profile_instance:
        await manager.prune_curation_index()
    return {"ok": True}


@router.post("/{profile_id}/facts/{fact_id}/versions/restore")
async def restore_fact_version(profile_id: str, fact_id: str, body: FactVersionRestore, request: Request):
    manager, _ = _require_curation(request, profile_id)
    revision = _require_current_fact_revision(manager, fact_id, body.expected_revision)
    with fact_write(manager):
        if not manager.facts.restore_version(fact_id, body.version_index, revision):
            raise HTTPException(status_code=409, detail="The memory changed or this version cannot be restored")
    if not manager.engine_version.profile_instance and manager.vectors and manager.vectors.is_available():
        await manager.reembed_fact(fact_id)
    return {"ok": True}


@router.post("/{profile_id}/curation/apply")
async def apply_curation(profile_id: str, body: CurationApply, request: Request):
    manager, curation = _require_curation(request, profile_id)
    try:
        async with manager._fact_index_lock:
            updates = curation.pending_updates(body.preview_id, body.fact_ids)
            if updates and (manager.vectors or manager._cfg.get("vector_enabled")):
                from src.memory.memory_manager import _vector_document_for_fact, _vector_metadata_for_fact

                vectors = manager.vectors
                if not vectors or not vectors.is_available():
                    raise CurationConflict("Replacement indexing is unavailable. The original remains active.")
                staged_ids = []
                try:
                    for fact in updates:
                        staged = await asyncio.to_thread(vectors.stage_fact, _vector_document_for_fact(fact),
                                                         _vector_metadata_for_fact(fact))
                        if not staged:
                            raise CurationConflict("Replacement indexing failed. The original remains active.")
                        staged_ids.append(staged)
                    receipt = curation.apply(body.preview_id, body.fact_ids)
                except BaseException:
                    for staged in staged_ids:
                        await asyncio.to_thread(vectors.delete, staged)
                    raise
            else:
                receipt = curation.apply(body.preview_id, body.fact_ids)
    except CurationConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    await manager.prune_curation_index()
    return receipt


@router.post("/{profile_id}/facts/{fact_id}/restore")
async def restore_archived_fact(profile_id: str, fact_id: str, body: ArchiveRestore, request: Request):
    manager, curation = _require_curation(request, profile_id)
    try:
        restored = curation.restore(fact_id, body.archive_revision)
    except CurationConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if manager.vectors and manager.vectors.is_available():
        for restored_id in restored or [fact_id]:
            await manager.reembed_fact(restored_id)
    return {"ok": True}



@router.get("/{profile_id}/vectors")
async def get_vectors(profile_id: str, request: Request, query: Optional[str] = None):
    mgr = _require_manager(request, profile_id)
    if not mgr.vectors or not mgr.vectors.is_available():
        return {"available": False, "items": []}
    if query:
        items = await asyncio.to_thread(mgr.vectors.search, query, limit=10)
    else:
        items = await asyncio.to_thread(mgr.vectors.get_all)
    items = mgr.current_vector_rows(items)
    return {"available": True, "vectors": items, "items": items}


@router.post("/{profile_id}/vectors/sync_facts")
async def sync_facts_to_vectors(profile_id: str, request: Request):
    """Repair the index and report coverage of recallable facts."""
    mgr = _require_manager(request, profile_id)
    if not mgr.vectors or not mgr.vectors.is_available():
        raise HTTPException(status_code=503, detail="向量库不可用，请先开启 vector_enabled 并配置 embedding")
    count = await mgr.sync_facts_to_vectors()
    items = await asyncio.to_thread(mgr.vectors.get_all)
    pool = RecallCandidates(mgr.facts)
    indexed = len(mgr.current_vector_rows(items, pool))
    return {"synced": count, "total": len(pool.indexable), "vector_count": indexed}


# ── Summaries ─────────────────────────────────────────────────────────────────

@router.get("/{profile_id}/summaries")
async def get_summaries(profile_id: str, request: Request, days: int = 3):
    mgr = _require_manager(request, profile_id)
    links = experience_links_by_day(mgr.facts.get_all())
    return {"total": mgr.day_store.count(), "summaries": [
        {**summary, "experience_ids": sorted(links.get(summary.get("date", ""), ()))}
        for summary in mgr.day_store.get_recent(n=days, include_stale=True)
    ]}


@router.get("/{profile_id}/summaries/preview")
async def get_summaries_preview(
    profile_id: str,
    request: Request,
    start_date: str,
    days: int = 7,
):
    """写日记预览：返回范围内每天的对话条数及是否已有摘要，不生成。"""
    mgr = _require_manager(request, profile_id)
    sm = getattr(request.app.state, "session_manager", None)
    if sm is None:
        raise HTTPException(status_code=503, detail="Session manager not available")
    session = None
    for s in sm.list_sessions():
        if s.profile_id == profile_id:
            session = s
            break
    if session is None:
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    try:
        from src.config.profile_loader import ProfileLoader
        profile = ProfileLoader().load(profile_id)
    except Exception:
        profile = {}
    per_date = mgr.get_summary_range_preview(
        session.conversation_store, start_date, days,
        session=session, app=request.app, profile=profile,
    )
    return {"per_date": per_date}


@router.delete("/{profile_id}/summaries/{date_str}")
async def delete_summary(profile_id: str, date_str: str, request: Request):
    mgr = _require_manager(request, profile_id)
    ok = mgr.day_store.delete(date_str)
    if not ok:
        raise HTTPException(status_code=404, detail="Summary not found")
    return {"ok": True}


@router.delete("/{profile_id}/summaries")
async def clear_all_summaries(profile_id: str, request: Request):
    """清空当前人格的全部对话摘要（不可撤销）。"""
    mgr = _require_manager(request, profile_id)
    n = mgr.day_store.clear_all()
    return {"ok": True, "deleted": n}


class GenerateSummariesBody(BaseModel):
    start_date: str  # YYYY-MM-DD
    days: int = 1
    force: bool = False  # 是否覆盖已有摘要


@router.post("/{profile_id}/summaries/generate")
async def generate_summaries(
    profile_id: str,
    request: Request,
    body: GenerateSummariesBody,
):
    """写日记：对 start_date 起的连续 days 天逐日生成对话摘要。"""
    mgr = _require_manager(request, profile_id)
    sm = getattr(request.app.state, "session_manager", None)
    if sm is None:
        raise HTTPException(status_code=503, detail="Session manager not available")
    session = None
    for s in sm.list_sessions():
        if s.profile_id == profile_id:
            session = s
            break
    if session is None:
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    try:
        from src.config.profile_loader import ProfileLoader
        profile = ProfileLoader().load(profile_id)
    except Exception:
        profile = {}
    store = session.conversation_store
    result = await mgr.generate_day_summaries_range(
        body.start_date,
        body.days,
        store,
        profile,
        request.app,
        session=session,
        force=body.force,
    )
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.get("/{profile_id}/forgetting/preview")
async def get_forgetting_preview(profile_id: str, request: Request):
    """Preview expired facts and stale index rows without writing."""
    from datetime import date, timedelta

    from src.core.daily_memory_job import preview_fact_index_maintenance

    yesterday = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
    data = preview_fact_index_maintenance(profile_id, request.app, yesterday)
    return data


@router.post("/{profile_id}/forgetting/run")
async def run_forgetting_now(profile_id: str, request: Request):
    """手动整理已加载人格的事实索引。"""
    from datetime import date, timedelta

    from src.core.daily_memory_job import run_fact_index_maintenance

    log_app_event("forgetting_run_request", profile_id=profile_id)
    sm = getattr(request.app.state, "session_manager", None)
    if not sm:
        raise HTTPException(status_code=503, detail="Session manager not available")
    session = None
    for s in sm.list_sessions():
        if s.profile_id == profile_id:
            session = s
            break
    if not session:
        log_app_event("forgetting_run_skip", profile_id=profile_id, reason="profile_not_loaded")
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found or not loaded")
    yesterday = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
    result = await run_fact_index_maintenance(profile_id, request.app, yesterday, force=True)
    log_app_event("forgetting_run_done", profile_id=profile_id)
    return {"ok": True, "skipped": result is None, "maintenance": result}


# ── 记忆变更日志 + 回滚 ───────────────────────────────────────────────────────

@router.get("/{profile_id}/changelog")
async def get_memory_changelog(profile_id: str, request: Request):
    """返回该人格的记忆变更历史（最近 20 条，最新在前）。无需人格已加载。"""
    from src.memory.memory_changelog import get_changelog
    return {"changelog": get_changelog(str(request.state.memory_registry.root))}


class MemoryRollbackBody(BaseModel):
    run_id: str


@router.post("/{profile_id}/changelog/rollback")
async def rollback_memory_changelog(profile_id: str, body: MemoryRollbackBody, request: Request):
    """回滚某次记忆变更：撤销该次权重变化、删除其新增摘要、重新嵌入其移除的向量。
    需人格已加载（回滚要操作 MemoryManager）。"""
    mgr = _require_manager(request, profile_id)
    from src.memory import memory_changelog
    result = await memory_changelog.rollback(mgr._storage_root, body.run_id, mgr)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "rollback_failed"))
    log_app_event("memory_rollback", profile_id=profile_id, run_id=body.run_id,
                  restored=result.get("restored"), skipped=result.get("skipped"))
    return result
