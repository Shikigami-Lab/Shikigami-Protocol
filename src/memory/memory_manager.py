"""记忆管理器 — 协调 facts / vectors / day_summaries

职责：
  - 合并全局 + profile 级别记忆配置
  - auto_extract: 每 freq 轮触发 LLM 提取事实并写入 facts + vectors
  - generate_day_summary: 生成昨日对话摘要
  - status(): 返回当前记忆系统状态
"""
from src.usage.context import attributed
import asyncio
import json
import logging
import math
import os
import time
import traceback
import uuid
from weakref import WeakValueDictionary
from datetime import date, timedelta
from string import Template
from typing import Any, Dict, List, Optional

from src.config.memory_prompts import memory_task_prompt, profile_memory_settings
from src.config.prompt_loader import get_prompt
from src.utils.memory_time import source_time

from src.memory.long_term_store import LongTermFact, LongTermStore
from src.memory.reflection_history import ReflectionHistory, SOURCE as REFLECTION, sources_current
from src.memory.day_store import DaySummaryStore
from src.memory.rolling_store import RollingSummaryStore
from src.memory.extraction_review import (
    InvalidExtraction, extraction_context, parse_operations, plan_pending, reconcile, record_failure,
)
from src.memory.extraction_batches import is_memory_turn as _is_memory_turn
from src.memory.merged_history import memory_group_sources_allowed
from src.memory.vector_store import VectorMemoryStore
from src.memory.bm25_retriever import BM25Retriever
from src.utils.debug_logger import (
    log_secondary_llm_call,
    log_secondary_llm_response,
    log_error,
    log_memory_startup,
    log_summary_generate,
)
from src.memory.fact_operations import (
    EXTRACTION_CANDIDATE_LIMIT, FORMAT, choose_candidates, extraction_candidate_query, rank_related,
)
from src.memory.timeline_query import scoped
from src.memory.recall import RecallCandidates, experience_links_by_day, search_vectors
from src.utils.paths import get_project_root
from src.utils.persona_context import persona_prompt_parts

logger = logging.getLogger(__name__)

_PROFILES_DIR = os.path.join(get_project_root(), "profiles")
_ROLLING_MAX_BATCHES = 4
_FACT_INDEX_LOCKS = WeakValueDictionary()


def _vector_document_for_fact(fact: Any) -> str:
    """用于向量嵌入的文本：事实正文 + tags，使语义检索与阈值同时考虑正文与关键词。"""
    content = (fact.content or "").strip()
    tags = getattr(fact, "tags", None) or []
    if tags:
        content = content + " [关键词: " + " ".join(str(t) for t in tags) + "]"
    return content


def _vector_metadata_for_fact(fact: Any, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """从 LongTermFact 构建写入向量库的 metadata。不含 weight/pinned（未被读取）。"""
    meta: Dict[str, Any] = {
        "fact_id": fact.id,
        "category": fact.category,
        "created_at": fact.updated_at,
        "emotional_note": (fact.emotional_note or "")[:64],
    }
    if extra:
        meta.update(extra)
    return meta


class MemoryManager:

    def __init__(self, profile_id: str, storage_root: str,
                 profile_memory_cfg: Optional[Dict[str, Any]] = None,
                 app_memory_cfg: Optional[Dict[str, Any]] = None, *,
                 open_legacy_vectors: bool = True):
        self._profile_id = profile_id
        self._storage_root = storage_root

        # 合并配置：profile 覆盖全局，全局覆盖默认
        app_cfg = app_memory_cfg or {}
        self._global_memory_cfg = app_cfg
        prof_cfg = profile_memory_settings(profile_memory_cfg)
        self._cfg: Dict[str, Any] = {
            "enabled": False,
            "vector_enabled": False,
            "extraction_frequency": 5,
            "extraction_weight_threshold": 0.5,
            "max_facts_in_prompt": 8,
            "day_summary_enabled": False,
            # 会话内滚动摘要（保留原对话日期，独立于日摘要）
            "rolling_summary_enabled": False,
            "rolling_summary_interval_turns": 60,
            "rolling_summary_keep_turns": 60,
            "rolling_summary_max_chars": 800,
            # 每日遗忘（只跑已加载且昨日有对话的 session）
            "daily_forgetting_enabled": False,
            "daily_decay_factor": 0.998,
            "daily_decay_min_weight": 0.1,
            "daily_reinforcement_enabled": False,
            "daily_run_at_hour": 0,
            "daily_run_at_minute": 5,
            "daily_consolidation_enabled": False,
            "daily_consolidation_after_days": 30,
            "daily_consolidation_weight_below": 0.3,
            "daily_consolidation_batch_max": 15,
            # 检索槽位配额（可在 app.yaml / profile memory_config 中覆盖）
            "recent_fact_quota": 3,      # 近期槽位最多条数
            "semantic_fact_quota": 2,    # 语义槽位最多条数
            "recent_days": 3,            # 多少天以内算"近期"（facts 槽位共用）
            "semantic_distance": 0.45,   # facts 语义槽的 distance 阈值
            "embedding": {
                "provider": "gemini",
                "gemini_model": "gemini-embedding-001",
                "local_model": "all-MiniLM-L6-v2",
            },
        }
        self._cfg.update(app_cfg)
        # profile 级别配置逐字段覆盖（仅覆盖非空值）
        for k, v in prof_cfg.items():
            if v is not None:
                self._cfg[k] = v

        from src.memory.engine import EngineRegistry, legacy_root, v3_projection_root
        from src.memory.timeline_query import enabled as timeline_enabled
        self.engine_registry = EngineRegistry(storage_root, profile_id, legacy_v2=timeline_enabled(self._cfg))
        self.engine_version = self.engine_registry.inspect()
        managed = self.engine_version.engine == "v3"
        if self.engine_version.profile_instance:
            self._cfg["memory_v2_enabled"] = self.engine_version.engine in ("v2", "v3")
        if managed:
            from src.config.memory_v3 import DEFAULTS, RECALL_QUOTAS, forget_setting, recall_capacity
            self._cfg["v3_allow_forget"], _ = forget_setting(app_cfg, prof_cfg)
            from src.memory.v3.store import V3Store
            for key in (*RECALL_QUOTAS, "semantic_distance"):
                if app_cfg.get(key) is None and prof_cfg.get(key) is None:
                    self._cfg[key] = DEFAULTS[key]
            self._cfg["max_facts_in_prompt"] = recall_capacity(self._cfg)
            projection_root = str(v3_projection_root(self.engine_registry, self.engine_version))
            self.facts = V3Store(self.engine_registry, self.engine_version)
        else:
            projection_root = str(legacy_root(self.engine_registry, self.engine_version))
            self.facts = LongTermStore(projection_root, profile_root=storage_root,
                                       registry=self.engine_registry, version=self.engine_version)
        self._projection_root = projection_root
        self.reflections = ReflectionHistory(storage_root)
        self.day_store = DaySummaryStore(projection_root)
        self.rolling = RollingSummaryStore(projection_root)

        # Search is optional. The old index can still be migrated and cleaned locally.
        memory_enabled = self._cfg.get("enabled")
        # Legacy providers may probe a remote endpoint. Construction, rollback
        # and shutdown must not contact them, even with vector search enabled.
        from threading import Lock
        self._vector_open_lock = Lock()
        self._vectors = None
        self._offline_index: Optional[VectorMemoryStore] = None
        self._defer_vectors = bool(open_legacy_vectors and not managed and memory_enabled and (
            self._cfg.get("vector_enabled") or
            os.path.isfile(os.path.join(projection_root, "chroma_db", "chroma.sqlite3"))))

        # BM25 关键词检索（可选依赖 rank_bm25，缺失时静默降级）
        self.bm25 = None if managed else BM25Retriever()

        # turn_counter（用于 auto_extract 频率控制）
        self._meta_path = os.path.join(projection_root, "memory_meta.json")
        self._extraction_lock = asyncio.Lock()
        self._rolling_lock = asyncio.Lock()
        index_path = os.path.normcase(os.path.realpath(projection_root))
        self._fact_index_lock = _FACT_INDEX_LOCKS.setdefault(index_path, asyncio.Lock())
        # Unlinked legacy rows require explicit migration, never import on open.

        # 启动日志
        vec_ok, vec_count = False, 0
        vec_provider = "deferred" if self._defer_vectors else "none"
        summaries = self._summary_count()
        logger.info(
            "[MemoryManager] 初始化完成 profile=%s facts=%d vectors=%d(%s) summaries=%d",
            profile_id, self.facts.count(), vec_count, vec_provider, summaries
        )
        log_memory_startup(
            profile_id=profile_id,
            facts_count=self.facts.count(),
            vector_ok=vec_ok,
            vector_count=vec_count,
            vector_provider=vec_provider,
            summary_count=summaries,
        )

    # ── 公共 API ──────────────────────────────────────────────────────────────

    @property
    def vectors(self):
        if self._defer_vectors:
            with self._vector_open_lock:
                if self._defer_vectors:
                    root = self._projection_root
                    if self._cfg.get("enabled") and self._cfg.get("vector_enabled"):
                        self._vectors = VectorMemoryStore(root, self._cfg.get("embedding", {}))
                    if (not (self._vectors and self._vectors.is_available())
                            and os.path.isfile(os.path.join(root, "chroma_db", "chroma.sqlite3"))):
                        self._offline_index = VectorMemoryStore(root, {}, existing_only=True)
                    self._defer_vectors = False
        return self._vectors

    @vectors.setter
    def vectors(self, value):
        self._defer_vectors = False
        self._vectors = value

    def _expand_card_macros(self, text: str, profile: Dict = None, app=None, *, macro_now=None) -> str:
        """Expand card macros in the shared persona and the configured task instruction."""
        if not text or ("{{" not in text and "<" not in text):
            return text
        from src.core.user_portrait import _resolve_user_intro
        from src.prompt.macros import build_macro_table, expand_macros
        from src.utils.persona_context import resolve_user_name
        profile = profile or {}
        _, introduction = _resolve_user_intro(profile, app)
        return expand_macros(text, build_macro_table(
            char_name=profile.get("display_name") or profile.get("name") or "",
            user_name=resolve_user_name(profile, app) or "用户",
            persona=introduction, now=macro_now,
        ))

    def _summary_count(self):
        if self.engine_version.engine != "v3":
            return self.day_store.count()
        from .v3.diary import prompt_rows
        dates = {d.get("date") for d in self.day_store.get_all() if d.get("summary")}
        dates.update(d["date"] for d in prompt_rows(self))
        return len(dates)

    def status(self) -> Dict[str, Any]:
        vec_ok = bool(self.vectors and self.vectors.is_available())
        vec_count = len(self.current_vector_rows(self.vectors.get_all())) if vec_ok else 0
        vec_provider = (getattr(self.vectors, "_actual_provider_name",
                                self.vectors._embed_config.get("provider", "none"))
                        if self.vectors else "none")
        src_counts = self.facts.count_by_source()
        info = {
            "enabled": bool(self._cfg.get("enabled")),
            "facts_count": self.facts.count(),
            "facts_by_source": src_counts,
            "vector_ok": vec_ok,
            "vector_count": vec_count,
            "vector_provider": vec_provider,
            "summary_count": self._summary_count(),
            "day_summary_enabled": bool(self._cfg.get("enabled") and self._cfg.get("day_summary_enabled")),
        }
        if self.engine_version.engine == "v3":
            from .v3 import vectors
            info.update(vectors.status(self))
        return info

    def get_reflection_context_facts(
        self,
        max_count: int = 4,
        min_weight: float = 0.6,
        query: str = "",
        user_life_only: bool = False,
        include_address: bool = True,
    ) -> List[Dict[str, Any]]:
        """返回适合注入 Reflection 的高权重长期事实，供记忆引用话题。

        筛选：weight >= min_weight，优先 emotional_note 非空（情感相关），
        按 weight 降序再按 updated_at 降序。只返回 content/weight/updated_at 字段。
        """
        if not self._cfg.get("enabled"):
            return []
        from datetime import datetime
        if self.engine_version.engine == "v3":
            from .v3.recall import select
            if max_count <= 0:
                return []
            candidates = select(self, query, limit=max(12, max_count), proactive=True)
            visible = [f for f in candidates if f.weight >= min_weight and (include_address or f.kind != "address")
                       and (not user_life_only or (f.subject == "user" and not f.character_only))]
            return [{"content": f.content, "weight": round(f.weight, 2),
                     "date": f.event_date or datetime.fromtimestamp(f.updated_at).strftime("%Y-%m-%d")}
                    for f in visible[:max_count]]
        if query and max_count > 0:
            pool = RecallCandidates(self.facts)
            all_facts = pool.active.values()
            relevant = [fact for fact in all_facts if fact.kind == "experience"]
            related_cold = rank_related([*relevant, *pool.cold.values()], query, 1)
        else:
            all_facts = self.facts.get_recallable()
            related_cold = []
        if not include_address:
            related_cold = [f for f in related_cold if f.kind != "address"]
            all_facts = [f for f in all_facts if f.kind != "address"]
        filtered = [f for f in all_facts if f.kind != "experience" and f.weight >= min_weight
                    and not (user_life_only and f.subject == "self")]
        from src.memory.timeline_query import enabled
        if enabled(self._cfg) and user_life_only:
            filtered = [f for f in filtered if f.subject == "user" and not f.character_only
                        and f.status_on() not in ("unconfirmed", "cancelled", "postponed")]
            related_cold = [f for f in related_cold if f.subject == "user" and not f.character_only
                            and f.status_on() not in ("unconfirmed", "cancelled", "postponed")]
        if enabled(self._cfg) and query.strip() and max_count > 0:
            from src.memory.recall import rank_query_facts
            candidates = {f.id:f for f in [*filtered, *related_cold]
                          if not user_life_only or f.subject == "user"}
            hits = rank_query_facts(self, pool, candidates, query, max_count, [], .45,
                                    keyword_with_vectors=True, proactive=True)
            if hits:
                return [{"content":f.content, "weight":round(f.weight,2),
                         "date":datetime.fromtimestamp(f.updated_at).strftime("%Y-%m-%d")} for f in hits]
        if enabled(self._cfg) and max_count > 0:
            from src.memory.activation import history, multiplier
            usage = history(self)
            now = time.time()
            filtered.sort(key=lambda f: (
                f.weight * multiplier(f, usage, now, proactive=True), f.updated_at
            ), reverse=True)
        else:
            self._sort_for_reflection(filtered)
        return self._reflection_rows(related_cold, filtered, max_count)

    @staticmethod
    def _sort_for_reflection(filtered):
        filtered.sort(
            key=lambda f: (
                bool(getattr(f, "emotional_note", None)),
                f.weight,
                f.updated_at,
            ),
            reverse=True,
        )

    @staticmethod
    def _reflection_rows(related_cold, filtered, max_count):
        from datetime import datetime
        result = []
        for f in [*related_cold, *filtered[:max_count - len(related_cold)]]:
            dt = datetime.fromtimestamp(f.updated_at).strftime("%Y-%m-%d")
            result.append({
                "content": f.content,
                "weight": round(f.weight, 2),
                "date": dt,
            })
        return result

    @property
    def fact_index(self) -> Optional[VectorMemoryStore]:
        for index in (self.vectors, self._offline_index):
            if index and index.is_available():
                return index
        return None

    def import_legacy_vectors(self) -> None:
        """Save vector-only notes as manual facts before attaching their existing index rows."""
        index = self.fact_index
        if index is None:
            return
        try:
            legacy = [row for row in index.get_all(strict=True)
                      if "fact_id" not in (row.get("metadata") or {})]
            if not legacy:
                return
            revision, cursors, facts, state = self.facts.curation_snapshot()
            if state.get("legacy_vectors_cleared"):
                for row in legacy:
                    index.delete(row["id"])
                return
            legacy = [row for row in legacy if (row.get("document") or "").strip()]
            imported = state.setdefault("legacy_vector_imports", {})
            pool = RecallCandidates(self.facts)
            by_text = {fact.content.strip(): fact for fact in pool.active.values()}
            forgotten_texts = {fact.content.strip() for fact in facts} - by_text.keys()
            links = {}
            for row in legacy:
                vector_id = row["id"]
                if vector_id not in imported:
                    text = row["document"].strip()
                    fact = by_text.get(text)
                    if fact is None:
                        forgotten = text in forgotten_texts
                        fact = LongTermFact(
                            content=text, archived=forgotten,
                            archive_reason="legacy_duplicate" if forgotten else "",
                            archive_revision=uuid.uuid4().hex if forgotten else "",
                        )
                        created = (row.get("metadata") or {}).get("created_at")
                        if type(created) in (float, int) and math.isfinite(created):
                            fact.updated_at = created
                        facts.append(fact)
                        by_text[text] = fact
                    links[vector_id] = fact.id
            if links:
                imported.update(links)
                if not self.facts.apply_curation(revision, facts, cursors, state):
                    return
            for row in legacy:
                index.link_fact(row["id"], imported[row["id"]])
        except Exception:
            logger.warning("Legacy vector import will be retried for profile %s", self._profile_id)

    def current_vector_rows(self, rows, pool=None) -> list:
        """Keep a single current vector for each recallable fact, in input order."""
        if pool is None:
            pool = RecallCandidates(self.facts)
        seen = set()
        result = []
        for row in rows:
            fact_id = (row.get("metadata") or {}).get("fact_id")
            fact = pool.indexable.get(fact_id)
            if fact and fact_id not in seen and self.fact_vector_matches(fact, row):
                seen.add(fact_id)
                result.append(row)
        return result

    async def sync_facts_to_vectors(self) -> int:
        """Repair the existing index and embed missing recallable facts on request."""
        if self.engine_version.engine == "v3":
            result = await self.reconcile_v3_index()
            return result["facts_indexed"]
        if not self.vectors or not self.vectors.is_available():
            return 0
        async with self._fact_index_lock:
            await asyncio.to_thread(self.import_legacy_vectors)
            await self._prune_fact_index()
            existing = await asyncio.to_thread(self.vectors.get_all, strict=True)
            pool = RecallCandidates(self.facts)
            indexed = {row["metadata"]["fact_id"] for row in self.current_vector_rows(existing, pool)}
            count = 0
            for fact_id in pool.indexable.keys() - indexed:
                count += int(await self._write_fact_vector(fact_id))
            return count

    async def reconcile_v3_index(self, *, allow_remote=False, changed_ids=None, max_requests=None,
                                 job_id=None, expected_scope=None, automatic=None):
        """Serialize incremental indexing and repairs for the same storage root."""
        from .v3 import vectors
        async with self._fact_index_lock:
            try:
                result = await asyncio.to_thread(vectors.sync, self, allow_remote=allow_remote,
                                                 changed_ids=changed_ids, max_requests=max_requests,
                                                 job_id=job_id, expected_scope=expected_scope,
                                                 automatic=automatic)
            except Exception:
                result = {"facts_indexed": 0, "status": "degraded"}
            self.v3_vector_status = "pending" if result["status"] == "conflict" else result["status"]
            # Reopen and daily reconciliation always check the durable inventory.
            self.v3_next_index_check = time.monotonic() + 300
            return result

    async def repair_v3_index(self, *, allow_remote=False, expected_scope=None, automatic=None):
        """Remote maintenance requires confirmation or a live opt-in guard."""
        from .v3 import vectors
        info = await asyncio.to_thread(vectors.status, self)
        self.v3_next_index_check = time.monotonic() + 300
        if automatic is not None and info.get("vector_auto_paused"):
            return dict(status="pending", facts_indexed=0, reason="manual_repair_required")
        if ((info["vector_provider"] == "local" or allow_remote) and info.get("vector_pending")
                and info["vector_status"] in ("pending", "degraded", "paused_budget", "max_requests", "ready")):
            from .v3.host import options
            return await self.reconcile_v3_index(allow_remote=allow_remote,
                                                 max_requests=options(self)["max_requests"],
                                                 expected_scope=expected_scope, automatic=automatic)
        return {"status": info["vector_status"], "facts_indexed": 0}

    def get_address_facts(self):
        if self.engine_version.engine == "v3":
            from .v3.visibility import authorized
            if not self._cfg.get("enabled"):
                return []
            return [f for f in authorized(self, active=True) if f.kind == "address"]
        return [fact for fact in self.facts.get_active() if fact.kind == "address"]

    @staticmethod
    def fact_vector_matches(fact, vector) -> bool:
        document = vector.get("document")
        # Legacy vectors may omit the keyword suffix, but still need current text.
        return (document == _vector_document_for_fact(fact)
                or (not fact.kind and document == fact.content.strip()))

    def _fact_index_cleanup(self, *, strict: bool = False):
        index = self.fact_index
        vectors = index.get_all(strict=strict) if index else []
        pool = RecallCandidates(self.facts)
        expired = sum(not f.archived and not f.is_active(pool.now)
                      for f in pool.facts)
        # Prefer the stable ID to an older duplicate of the same fact.
        vectors.sort(key=lambda row: row["id"] != (row.get("metadata") or {}).get("fact_id"))
        current = {row["id"] for row in self.current_vector_rows(vectors, pool)}
        clear_legacy = self.facts.legacy_vectors_cleared()
        obsolete = [row["id"] for row in vectors if row["id"] not in current
                    and (clear_legacy or "fact_id" in (row.get("metadata") or {}))]
        return len(pool.active), expired, obsolete

    def preview_fact_index(self) -> dict:
        if self.engine_version.engine == "v3":
            from .v3 import vectors
            return vectors.preview(self)
        active, expired, obsolete = self._fact_index_cleanup()
        return {"active": active, "expired": expired, "vectors_removed": len(obsolete)}

    async def maintain_fact_index(self) -> dict:
        """Prune vectors for unavailable or changed facts without requesting embeddings."""
        async with self._fact_index_lock:
            if self.engine_version.engine == "v3":
                from .v3 import vectors
                return await asyncio.to_thread(vectors.prune, self)
            return await self._prune_fact_index()

    async def _prune_fact_index(self) -> dict:
        token = self.facts.curation_index_token()
        index = self.fact_index
        active, expired, obsolete = await asyncio.to_thread(self._fact_index_cleanup, strict=True)
        removed = 0
        for vector_id in obsolete:
            removed += int(bool(await asyncio.to_thread(index.delete, vector_id)))
        if token and index and removed == len(obsolete):
            await asyncio.to_thread(self.facts.mark_curation_index_clean, token)
        return {"active": active, "expired": expired, "vectors_removed": removed}

    async def prune_curation_index(self) -> None:
        if not self.fact_index or not self.facts.curation_index_token():
            return
        try:
            await self.maintain_fact_index()
        except Exception:
            logger.warning("Curation index cleanup will be retried for profile %s", self._profile_id)

    async def choose_extraction_candidates(self, facts: list[LongTermFact], rows: list[Dict]) -> list[LongTermFact]:
        """Choose write candidates from the supplied fact snapshot and dialogue batch."""
        from src.memory.timeline_query import enabled
        from src.memory.recall_ranking import write_candidates
        try:
            max_distance = float(self._cfg.get("semantic_distance", 0.45))
        except (TypeError, ValueError):
            max_distance = 0
        query = extraction_candidate_query([r for r in rows if r.get("source") != REFLECTION])
        vectors = ()
        if (facts and query.strip() and 0 < max_distance < math.inf
                and self.vectors and self.vectors.is_available()):
            vectors = await asyncio.to_thread(search_vectors, self.vectors, query, EXTRACTION_CANDIDATE_LIMIT)
        ranked = choose_candidates(
            facts, rows, vector_rows=vectors,
            vector_matches=lambda fact, row: row.get("document") == _vector_document_for_fact(fact),
            max_distance=max_distance,
        )
        if enabled(self._cfg) and query.strip():
            return write_candidates(facts, query, ranked, EXTRACTION_CANDIDATE_LIMIT)
        return ranked

    @property
    def collects_reflections(self):
        return (self._cfg.get("enabled") and self._cfg.get("reflection_history_enabled", False)
                and self._cfg.get("extraction_llm_preset") != "__none__")

    def with_reflections(self, sources):
        if not self.collects_reflections or "single" not in sources:
            return sources
        return {**sources, REFLECTION: self.reflections}

    @scoped
    async def auto_extract(self, sources: Dict[str, Any], profile: Dict, app,
                           emotion_context: Optional[Dict] = None, *, first_message=None) -> None:
        """Extract each source's new messages once, committing facts and cursors together."""
        if self.engine_version.engine == "v3":
            return
        if not self._cfg.get("enabled") or self._cfg.get("extraction_llm_preset") == "__none__":
            return

        async with self._extraction_lock:
            if not sources:
                return
            trigger = first_message[0] if first_message else next(iter(sources))
            frequency = max(1, int(self._cfg.get("extraction_frequency", 5)))
            cursors = self.facts.source_cursors()
            unseen = trigger not in cursors
            due = self._increment_extraction_counter(trigger) % frequency == 0
            if not unseen and not due:
                return

            revision, cursors, facts, state, offsets = self.facts.curation_progress_snapshot()
            if trigger not in cursors:
                tail = sources[trigger].memory_tail_id()
                cursors[trigger] = min(tail, first_message[1] - 1) if first_message else tail

            streams = {}
            sources = self.with_reflections(sources)
            if due:
                for source, store in sources.items():
                    if source == REFLECTION:
                        streams[source] = store.pending(cursors.get(source, 0))
                        continue
                    # Initialize each source on its own callback, after the first reply.
                    if source not in cursors:
                        continue
                    if source == trigger:
                        fresh = store.memory_turn_batch_after(cursors[source], max(20, frequency * 2))
                    else:
                        fresh = store.memory_messages_after(cursors[source], 2)
                    streams[source] = [dict(row, source=source) for row in fresh]

            rows, originals, next_cursors, next_offsets = plan_pending(streams, cursors, offsets, state, profile)
            if not rows:
                if unseen or next_cursors != cursors or next_offsets != offsets:
                    self.facts.apply_extraction_progress(revision, facts, next_cursors, next_offsets)
                return

            def current():
                if REFLECTION in sources:
                    managers = getattr(app.state, "memory_managers", None)
                    if not self.collects_reflections or (managers is not None and managers.get(self._profile_id) is not self):
                        return False
                return (memory_group_sources_allowed(app, self._profile_id, originals)
                        and sources_current(sources, originals))

            if not current():
                return
            try:
                ranked = await self.choose_extraction_candidates(facts, rows)
                candidates, review = extraction_context(facts, ranked, state, sources, profile, app, self._profile_id)
                if not current():
                    return
                operations = await self._extract_facts_llm(rows, profile, app, candidates=candidates,
                                                           **({"review": review} if review else {}))
            except Exception as error:
                if current():
                    quarantine = record_failure(state, rows, error)
                    self.facts.apply_curation_progress(revision, facts, next_cursors if quarantine else cursors,
                                                       next_offsets if quarantine else offsets, state)
                logger.warning("[MemoryManager] Extraction failed (%s)", type(error).__name__)
                return

            if not current():
                return
            changed = reconcile(facts, operations, rows, candidates,
                                float(self._cfg.get("extraction_weight_threshold", 0.5)), state, review=review)
            if not self.facts.apply_curation_progress(revision, facts, next_cursors, next_offsets, state):
                return
            if self.vectors and self.vectors.is_available():
                for fact_id in changed:
                    await self.reembed_fact(fact_id, emotion_context=emotion_context)

    @scoped
    async def retry_deferred(self, session, profile, app, key):
        """Re-evaluate one pending source range without rewinding any committed cursor."""
        from src.memory.extraction_review import recover_sources
        from src.memory.merged_history import memory_extraction_sources
        if (session.profile_id != self._profile_id or not self._cfg.get("enabled")
                or self._cfg.get("extraction_llm_preset") == "__none__"):
            return False
        async with self._extraction_lock:
            revision, cursors, facts, state, offsets = self.facts.curation_progress_snapshot()
            pending = state.get("extraction", {}).get("pending", {})
            proposal = pending.get(key)
            if not proposal:
                return False

            def sources():
                managers = getattr(app.state, "memory_managers", None)
                if (any(ref["source"] == REFLECTION for ref in proposal["sources"])
                        and managers is not None and managers.get(self._profile_id) is not self):
                    return []
                return recover_sources(proposal, self.with_reflections(
                    memory_extraction_sources(session, app, profile)), profile)

            rows = sources()
            if not rows or not memory_group_sources_allowed(app, self._profile_id, rows):
                return False
            candidates = await self.choose_extraction_candidates(facts, rows)
            # A stale proposal may have lost lexical overlap with the current
            # record. Supply that exact, still-writable target for a fresh model
            # decision. Never promote the stale operation to the newer version.
            from src.memory.fact_operations import include_retry_targets
            candidates = include_retry_targets(facts, candidates, proposal["operations"])
            if rows != sources():
                return False
            try:
                operations = await self._extract_facts_llm(rows, profile, app, candidates=candidates)
            except Exception as error:
                proposal.update(attempts=proposal["attempts"] + 1, reason=type(error).__name__, at=time.time())
                self.facts.apply_curation_progress(revision, facts, cursors, offsets, state)
                return False
            if rows != sources() or not memory_group_sources_allowed(app, self._profile_id, rows):
                return False
            del pending[key]
            changed = reconcile(facts, operations, rows, candidates,
                                float(self._cfg.get("extraction_weight_threshold", 0.5)), state, manual=True)
            if key in pending:
                pending[key]["attempts"] = proposal["attempts"] + 1
            if not self.facts.apply_curation_progress(revision, facts, cursors, offsets, state):
                return False
            for fact_id in changed:
                await self.reembed_fact(fact_id)
            return True

    def _memory_system_prompt(self, task: str, profile: Dict, app, protocol: str = "", *, macro_now=None) -> str:
        config = getattr(getattr(app, "state", None), "config", None)
        global_memory = getattr(config, "memory", self._global_memory_cfg)
        persona = self._expand_card_macros("\n\n".join(persona_prompt_parts(profile)), profile, app,
                                           macro_now=macro_now)
        if task == "day_summary_prompt" and self.engine_version.engine == "v3":
            from src.config.memory_v3 import resolve_settings, task_instruction
            from src.config.prompt_loader import get_locale
            rule = task_instruction(resolve_settings(global_memory, profile), "daily_summary", get_locale())
        else:
            rule = memory_task_prompt(global_memory, task)
        instruction = self._expand_card_macros(rule, profile, app,
                                               macro_now=macro_now)
        return "\n\n".join(part for part in (persona, get_prompt("memory.task_boundary"), instruction, protocol)
                           if part)

    def _build_day_summary_context(self, date_str: str, msg_count: int, profile: Dict, app, *,
                                   activity_counts=None) -> Dict[str, str]:
        """Collect existing diary continuity and relationship context."""
        from src.config.app_config import AppConfig
        from src.config.prompt_loader import get_locale
        from src.core.user_portrait import _resolve_user_intro, extract_style_address_form

        config = getattr(getattr(app, "state", None), "config", None)
        sender = str(getattr(config, "user_name", "") or "").strip()
        user_name = _resolve_user_intro(profile or {}, app)[0]
        if not user_name:
            if self.engine_version.engine == "v3":
                user_name = sender if sender != AppConfig.user_name else ""
            else:
                # Classic/V2 diary compatibility, including localized sender defaults.
                user_name = (sender if sender.casefold() not in {"用户", "user", "the user"}
                             else "") or extract_style_address_form(profile)
        user_name = user_name or ("them" if get_locale() == "en" else "对方")

        # Historical backfills must only see diary entries before the date being summarized.
        # V3 page receipts only cover today's sources. Do not import untracked diary text.
        prior = [] if self.engine_version.engine == "v3" else sorted(
            (entry for entry in self.day_store.get_all() if entry.get("date") and entry["date"] < date_str),
            key=lambda entry: entry["date"],
        )
        recent = prior[-3:]
        if recent:
            recent_summaries = "\n".join(
                f"[{s['date']}] {s['summary']}" for s in recent
            )
        else:
            recent_summaries = "（暂无近期日记）"

        # 好感状态
        affinity_status = ""
        try:
            sm = getattr(getattr(app, "state", None), "session_manager", None)
            session = next(
                (s for s in (sm.list_sessions() if sm else []) if s.profile_id == self._profile_id),
                None
            )
            if session:
                ae = getattr(app.state, "affinity_engine", None)
                if ae:
                    state = ae.load_state(session)
                    affinity_status = state.get("status", "")
        except Exception:
            pass

        # 活跃度对比：与近 7 天平均消息数对比，仅在显著差异时备注
        activity_note = ""
        if msg_count > 0:
            counts = activity_counts if activity_counts is not None else [
                entry.get("message_count", 0) for entry in prior[-7:]]
            active_days = [n for n in counts if n > 0]
            if len(active_days) >= 2:
                avg = sum(active_days) / len(active_days)
                if avg > 0:
                    ratio = msg_count / avg
                    if ratio >= 1.6:
                        activity_note = f"（今天聊了 {msg_count} 条，比平时多不少，平均 {avg:.0f} 条）"
                    elif ratio <= 0.4:
                        activity_note = f"（今天只聊了 {msg_count} 条，比平时少很多，平均 {avg:.0f} 条）"

        return {
            "character_name": profile.get("display_name") or profile.get("name") or self._profile_id,
            "user_name": user_name,
            "recent_summaries": recent_summaries,
            "affinity_status": affinity_status,
            "activity_note": ("\n" + activity_note) if activity_note else "",
        }

    @attributed("daily_summary", lambda self, *a, **kw: self._profile_id)
    async def generate_day_summary(self, date_str: str,
                                   store, profile: Dict, app,
                                   force: bool = False,
                                   ignore_enabled: bool = False,
                                   day_msgs_override: Optional[List] = None,
                                   quiet: bool = False) -> Optional[Dict]:
        """生成指定日期的对话摘要。返回 dict(summary, message_count, truncated) 或 None。

        quiet=True: 当日无对话时仍生成一篇安静日记。
        day_msgs_override: 若传入（如按日合并的单聊+群聊消息列表），则不再从 store 读取，直接用该列表。
        """
        if self.engine_version.engine == "v3":
            return None
        if not self._cfg.get("enabled") or (not ignore_enabled and not self._cfg.get("day_summary_enabled")):
            return None
        if not force and self.day_store.has_summary_for(date_str):
            return None

        logger.info("[MemoryManager] 生成日摘要 date=%s profile=%s quiet=%s", date_str, self._profile_id, quiet)

        def _msg_role(m): return m.get("role") if isinstance(m, dict) else getattr(m, "role", None)
        def _msg_content(m): return m.get("content", "") if isinstance(m, dict) else getattr(m, "content", "")
        def _msg_sender(m): return m.get("sender") if isinstance(m, dict) else getattr(m, "sender", "")

        user_name = getattr(getattr(app, "state", None) and getattr(app.state, "config", None), "user_name", "用户") or "用户"
        def _is_human(m): return _msg_role(m) == "user"

        if quiet:
            day_msgs = []
        elif day_msgs_override is not None:
            day_msgs = [m for m in day_msgs_override
                        if _msg_date(m) == date_str and _is_memory_turn(m)]
        else:
            try:
                all_msgs = getattr(store, "summary_messages", store.get_all)()
            except Exception as e:
                logger.error("[MemoryManager] 读取对话历史失败: %s", e)
                log_error("memory", str(e), {"profile_id": self._profile_id, "op": "read_history"}, traceback_str=traceback.format_exc())
                return None
            day_msgs = [m for m in all_msgs
                        if _msg_date(m) == date_str and _is_memory_turn(m)]

        if not day_msgs and not quiet:
            return None
        from src.usage.context import exclude_diagnostics, has_group_source
        if has_group_source(day_msgs):
            exclude_diagnostics()

        from src.memory.day_store import diary_batches
        lines = (f"{_msg_sender(m) or ('用户' if _is_human(m) else 'AI')}: {_msg_content(m)}"
                 for m in day_msgs)
        batches = list(diary_batches(
            lines, max(10, min(500, int(self._cfg.get("day_summary_max_messages", 100)))),
            max(2000, min(100000, int(self._cfg.get("day_summary_max_conv_chars", 12000)))),
        )) or [get_prompt("memory.day_summary_no_conversation")]
        ctx = self._build_day_summary_context(date_str, len(day_msgs), profile, app)
        task_prompt = self._memory_system_prompt("day_summary_prompt", profile, app)
        template = Template(get_prompt("memory.day_summary_input"))
        revision = getattr(store, "source_revision", None)

        try:
            from src.llm.registry import get_provider
            from src.utils.debug_logger import log_secondary_llm_call, log_secondary_llm_response
            extraction_preset_name = self._cfg.get("extraction_llm_preset", "")
            # 特殊值："__none__"=不生成摘要；""=使用激活模型
            if extraction_preset_name == "__none__":
                return None
            if extraction_preset_name:
                preset = app.state.config.get_llm_preset(extraction_preset_name)
            else:
                preset = app.state.config.get_active_llm_preset()
            llm = get_provider(preset)
            _summary_model = preset.get("model", "unknown") if preset else "unknown"
            parts = []
            for number, batch in enumerate(batches, 1):
                if (revision != getattr(store, "source_revision", None) or
                        (hasattr(day_msgs_override, "current") and not day_msgs_override.current())):
                    return None
                diary_input = template.safe_substitute(date_str=date_str, conv_text=batch, **ctx)
                if len(batches) > 1:
                    diary_input = (f"[Part {number}/{len(batches)}. Write only this part of the same day's "
                                   "entry in the requested language. Do not infer missing events.]\n" + diary_input)
                _summary_msgs = [
                    {"role": "system", "content": task_prompt},
                    {"role": "user", "content": diary_input},
                ]
                log_secondary_llm_call(
                    role="memory_summary",
                    messages=_summary_msgs,
                    model=_summary_model,
                    gen_kwargs={},
                    session_id=self._profile_id,
                )
                _t0 = time.time()
                summary = ""
                async for token in llm.stream_chat(_summary_msgs):
                    summary += token
                log_secondary_llm_response(
                    role="memory_summary",
                    response=summary,
                    model=_summary_model,
                    session_id=self._profile_id,
                    duration_ms=int((time.time() - _t0) * 1000),
                )
                summary = summary.strip()
                if not summary or "[LLM Error:" in summary:
                    return None
                parts.append(summary)
            if (revision != getattr(store, "source_revision", None) or
                    (hasattr(day_msgs_override, "current") and not day_msgs_override.current())):
                return None
            summary = "\n\n".join(parts)
            if summary:
                self.day_store.add_summary(date_str, summary,
                                           message_count=len(day_msgs),
                                           experience_ids=sorted(experience_links_by_day(self.facts.get_all()).get(date_str, ())))
                # The legacy diary store logs write errors instead of raising.
                # Verify its commit before daily scheduling can mark this job done.
                persisted = DaySummaryStore(self._projection_root)
                if not any(row["date"] == date_str and row["summary"] == summary
                           for row in persisted.get_all()):
                    self.day_store = persisted
                    raise OSError("Day summary was not persisted")
                logger.info("[MemoryManager] 日摘要已生成 date=%s len=%d profile=%s",
                            date_str, len(summary), self._profile_id)
                log_summary_generate(self._profile_id, date_str, len(day_msgs), summary)
                return {
                    "summary": summary,
                    "message_count": len(day_msgs),
                    "truncated": False, "parts": len(parts),
                }
        except Exception as e:
            logger.error("[MemoryManager] 生成日摘要失败: %s", e)
            log_error("memory", str(e), {"profile_id": self._profile_id, "op": "day_summary"}, traceback_str=traceback.format_exc())
        return None

    def _rolling_segment_enabled(self) -> bool:
        """prompt 设置里关掉了注入段就不再做压缩（避免白烧 LLM）。"""
        try:
            from src.prompt.registry import get_segment_class
            from src.prompt.segment_config import effective_segment_enabled, load_segment_config
            seg_cls = get_segment_class("rolling_summary")
            if seg_cls is None:
                return True  # 段未注册（如裁剪部署）时不额外拦截
            meta = load_segment_config(self._profile_id).get_meta("rolling_summary")
            return effective_segment_enabled(meta, seg_cls)
        except Exception:
            return True

    def rolling_data_for(self, store):
        """Legacy summaries are valid until the first destructive source revision."""
        data = self.rolling.get()
        if data and data.get("source_revision", 0) != store.source_revision:
            self.rolling.clear()
            return None
        return data

    def rolling_covers(self, store, up_to_id: int) -> bool:
        data = self.rolling_data_for(store)
        covered = int((data or {}).get("covered_up_to_id", 0))
        return not ((data or {}).get("merge_pending") or (data or {}).get("pending_message")
                    or store.rolling_batch_after(covered, up_to_id, 1))

    def rolling_compaction_enabled(self) -> bool:
        """The reset path must share all deliberate rolling/no-model gates."""
        return bool(self._cfg.get("enabled") and self._cfg.get("rolling_summary_enabled")
                    and self._cfg.get("extraction_llm_preset", "") != "__none__"
                    and self._rolling_segment_enabled())

    async def _summarize_block(self, previous, text, app, max_chars):
        from src.llm.registry import get_provider
        preset_name = self._cfg.get("extraction_llm_preset", "")
        preset = (app.state.config.get_llm_preset(preset_name) if preset_name
                  else app.state.config.get_active_llm_preset())
        llm = get_provider(preset)
        model = preset.get("model", "unknown")
        prompt = Template(get_prompt("memory.rolling_summary_input")).safe_substitute(
            prev_summary=previous or "（无）", conv_text=text, max_chars=max_chars)
        task = Template(get_prompt("memory.rolling_summary_task")).safe_substitute(max_chars=max_chars)
        messages = [{"role": "system", "content": task},
                    {"role": "user", "content": prompt}]
        call_id = log_secondary_llm_call(role="memory_rolling", messages=messages, model=model,
                               gen_kwargs={}, session_id=self._profile_id)
        started = time.time()
        result = ""
        async for token in llm.stream_chat(messages):
            if token.startswith("[LLM Error:"):
                raise ValueError("Invalid rolling summary model response")
            result += token
        log_secondary_llm_response(role="memory_rolling", response=result, model=model, call_id=call_id,
                                   session_id=self._profile_id, duration_ms=int((time.time() - started) * 1000))
        result = result.strip()
        if not result or "[LLM Error:" in result:
            raise ValueError("Missing rolling summary")
        return result

    def _rolling_target(self, store, covered, backlog, app, profile):
        keep = max(10, min(200, int(self._cfg.get("rolling_summary_keep_turns", 60))))
        interval = max(5, min(200, int(self._cfg.get("rolling_summary_interval_turns", 60))))
        config = app.state.config
        configured = (profile.get("memory_config") or {}).get("max_history_turns")
        turns = max(1, min(200, int(configured or self._cfg.get("max_history_turns")
                                   or getattr(config, "max_history_turns", 60))))
        window = store.get_recent_with_ts(turns)
        if not window:
            return 0
        # Start a batch before the oldest uncompressed turn falls out of chat.
        # Keep at least half the live window raw-only when the two settings conflict.
        recent = min(keep, turns)
        cutoff = window[-recent * 2]["id"] - 1 if len(window) >= recent * 2 else 0
        if len(window) >= turns * 2 and covered < window[0]["id"]:
            reserve = min(recent, max(1, turns - min(interval, turns // 2)))
            return window[-reserve * 2]["id"] - 1
        if backlog > covered or store.rolling_user_count(covered, cutoff, interval) >= interval:
            return cutoff
        return 0

    @attributed("rolling_summary", lambda self, *a, **kw: self._profile_id)
    async def maybe_update_rolling_summary(self, store, profile: Dict, app,
                                           force_all: bool = False, *, up_to_id: Optional[int] = None,
                                           single_step=False) -> bool:
        """Persist each independent block or digest fold before requesting the next one."""
        from src.memory.rolling_blocks import combine, load_blocks, next_input

        if not self.rolling_compaction_enabled():
            return False
        async with self._rolling_lock:
            revision = store.source_revision
            data = self.rolling_data_for(store) or {}
            data.setdefault("summary", "")
            blocks = load_blocks(data)
            covered = int(data.get("covered_up_to_id", 0))
            max_chars = max(200, min(4000, int(self._cfg.get("rolling_summary_max_chars", 800))))
            max_input = max(2000, min(100000, int(self._cfg.get("day_summary_max_conv_chars", 12000))))
            target = store.memory_tail_id() if up_to_id is None else up_to_id
            if not force_all:
                target = self._rolling_target(store, covered, data.get("backlog_up_to_id", 0), app, profile)
            persona = profile.get("display_name") or profile.get("name", "AI")
            updated = False
            # Automatic runs may synthesize the digest after one source block.
            # A stream step always performs at most one model request.
            budget = 1 if single_step else (_ROLLING_MAX_BATCHES if force_all else 2)
            for step in range(budget):
                try:
                    merge = combine(data, blocks, max_chars, max_input, store) if data.get("merge_pending") else None
                    if step and not force_all and not merge:
                        return updated
                    originals = []
                    if merge:
                        previous, text, end, total = merge
                        result = await self._summarize_block(previous, text, app, max_chars)
                        if end == total:
                            data.update(summary=result, merge_pending=False)
                            data.pop("fold", None)
                        else:
                            data["fold"] = {"text": result, "count": end}
                    else:
                        # When only the tail grows, reuse the clean aggregate as
                        # the merge prefix. It never enters an independent block.
                        old_count = sum(bool(b["text"]) for b in blocks)
                        fresh = not data.get("merge_pending") and not any(b["dirty"] for b in blocks)
                        work = next_input(store, blocks, covered, target, max_input, persona)
                        if work is None:
                            return updated
                        block, text, originals = work
                        if fresh and old_count and data.get("summary"):
                            data["fold"] = {"text": data["summary"], "count": old_count}
                        if text:
                            previous = block["text"]
                            if not covered and "blocks" not in data:
                                previous = data.get("summary", "")
                            block["text"] = await self._summarize_block(previous, text, app, max_chars)
                        covered = max(covered, block["cursor"])
                        data.update(blocks=blocks, covered_up_to_id=covered, pending_message=block["pending"],
                                    merge_pending=True)
                        if not block["dirty"] and not block["text"]:
                            blocks.remove(block)
                        combine(data, blocks, max_chars, max_input, store)

                    if store.source_revision != revision or not all(store.has_memory_evidence(r) for r in originals):
                        return False
                    data.update(backlog_up_to_id=target, source_revision=revision)
                    self.rolling.update(**data)
                    updated = True
                    if not data.get("merge_pending") and not store.rolling_batch_after(covered, target, 1):
                        return True
                except Exception as exc:
                    logger.error("[MemoryManager] 滚动摘要生成失败: %s", exc)
                    log_error("memory", str(exc), {"profile_id": self._profile_id, "op": "rolling_summary"},
                              traceback_str=traceback.format_exc())
                    return False
            return updated and (single_step or not force_all or self.rolling_covers(store, target))

    async def reembed_fact(self, fact_id: str, emotion_context: Optional[Dict] = None) -> bool:
        """Refresh a fact's unique vector, or drop it when the fact is no longer recallable."""
        if self.engine_version.engine == "v3":
            result = await self.reconcile_v3_index(allow_remote=True, changed_ids=[fact_id], max_requests=1)
            return bool(result["facts_indexed"])
        if not (self.vectors and self.vectors.is_available()):
            if self.fact_index:
                try:
                    await self.maintain_fact_index()
                except Exception:
                    logger.warning("Offline index cleanup will be retried for profile %s", self._profile_id)
            return False
        async with self._fact_index_lock:
            return await self._write_fact_vector(fact_id, emotion_context)

    async def _write_fact_vector(self, fact_id: str, emotion_context: Optional[Dict] = None) -> bool:
        try:
            fact = RecallCandidates(self.facts).indexable.get(fact_id)
            if fact is None:
                await asyncio.to_thread(self.vectors.delete_by_fact_ids, [fact_id])
                return False
            extra = {}
            if emotion_context:
                extra["ai_emotion"] = emotion_context.get("primary_emotion", "")
                extra["ai_energy"] = emotion_context.get("energy_level", 80.0)
            document = _vector_document_for_fact(fact)
            saved = await asyncio.to_thread(self.vectors.upsert_fact, document, _vector_metadata_for_fact(fact, extra))
            current = RecallCandidates(self.facts).indexable.get(fact_id)
            if current is None or _vector_document_for_fact(current) != document:
                await asyncio.to_thread(self.vectors.delete_by_fact_ids, [fact_id])
                return False
            return bool(saved)
        except Exception:
            logger.warning("[MemoryManager] Reindex failed for fact %s", fact_id)
            return False

    def get_summary_range_preview(
        self,
        store,
        start_date: str,
        days: int,
        session: Any = None,
        app: Any = None,
        profile: Optional[Dict] = None,
    ) -> List[Dict[str, Any]]:
        """预览：返回范围内每天的对话条数及是否已有摘要，不调用 LLM。

        当 session、app、profile 均提供且 profile.memory_config.group_chat_merge_into_history 非 False 时，
        使用 get_merged_messages_for_date 按日合并单聊+群聊，message_count 与日摘要依据一致。
        """
        from datetime import datetime, timedelta
        try:
            base = datetime.strptime(start_date, "%Y-%m-%d").date()
        except ValueError:
            return []
        days = max(1, min(int(days), 365))
        mem = (profile or {}).get("memory_config") or {}
        use_merged = (
            session is not None and app is not None and profile is not None
            and mem.get("group_chat_merge_into_history") is not False
            and getattr(getattr(app, "state", None), "group_manager", None)
        )
        if use_merged:
            from src.memory.merged_history import get_merged_messages_for_date
            date_to_count: Dict[str, int] = {}
            for i in range(days):
                d = base + timedelta(days=i)
                date_str = d.strftime("%Y-%m-%d")
                day_msgs = get_merged_messages_for_date(session, app, profile, date_str)
                date_to_count[date_str] = sum(_is_memory_turn(m) for m in day_msgs)
        else:
            try:
                all_msgs = store.get_all()
            except Exception:
                all_msgs = []
            date_to_count = {}
            for m in all_msgs:
                if not _is_memory_turn(m):
                    continue
                d = _msg_date(m)
                if d:
                    date_to_count[d] = date_to_count.get(d, 0) + 1
        out = []
        for i in range(days):
            d = base + timedelta(days=i)
            date_str = d.strftime("%Y-%m-%d")
            count = date_to_count.get(date_str, 0)
            has_summary = self.day_store.has_summary_for(date_str)
            out.append({
                "date": date_str,
                "message_count": count,
                "has_summary": has_summary,
            })
        return out

    async def generate_day_summaries_range(
        self,
        start_date: str,
        days: int,
        store,
        profile: Dict,
        app,
        force: bool = False,
        session: Any = None,
    ) -> Dict[str, Any]:
        """对从 start_date 起的连续 days 天逐日生成对话摘要（写日记）。返回 generated / skipped / no_messages / per_date。

        当 session 与 app 提供且 profile 启用 group_chat_merge_into_history 时，按日使用合并消息。
        """
        from datetime import datetime, timedelta
        try:
            base = datetime.strptime(start_date, "%Y-%m-%d").date()
        except ValueError:
            return {"error": "invalid start_date, use YYYY-MM-DD", "generated": [], "skipped": [], "no_messages": [], "per_date": []}
        days = max(1, min(int(days), 365))
        mem = (profile.get("memory_config") or {})
        use_merged = (
            session is not None and app is not None
            and mem.get("group_chat_merge_into_history") is not False
            and getattr(getattr(app, "state", None), "group_manager", None)
        )
        if use_merged:
            from src.memory.merged_history import get_merged_messages_for_date
            from src.memory.source_policy import SourcePolicy
            merge_policy = SourcePolicy.for_session(session)
            merge_epoch = merge_policy.version("@merge") if merge_policy else None
            date_to_count = {}
            for i in range(days):
                d = base + timedelta(days=i)
                date_str = d.strftime("%Y-%m-%d")
                date_to_count[date_str] = sum(_is_memory_turn(m) for m in
                    get_merged_messages_for_date(session, app, profile, date_str))
        else:
            try:
                all_msgs = store.get_all()
            except Exception:
                all_msgs = []
            date_to_count = {}
            for m in all_msgs:
                if not _is_memory_turn(m):
                    continue
                d = _msg_date(m)
                if d:
                    date_to_count[d] = date_to_count.get(d, 0) + 1

        generated = []
        skipped = []
        no_messages = []
        per_date: List[Dict[str, Any]] = []

        for i in range(days):
            d = base + timedelta(days=i)
            date_str = d.strftime("%Y-%m-%d")
            msg_count = date_to_count.get(date_str, 0)
            has_summary = self.day_store.has_summary_for(date_str)

            if not force and has_summary:
                skipped.append(date_str)
                per_date.append({"date": date_str, "status": "skipped", "message_count": msg_count, "has_summary": True})
                continue

            day_msgs_override = None
            if use_merged:
                day_msgs_override = get_merged_messages_for_date(session, app, profile, date_str)
                if merge_policy and merge_policy.version("@merge") != merge_epoch:
                    return {"cancelled": True, "reason": "merge_permission_changed",
                            "generated": generated, "skipped": skipped, "no_messages": no_messages,
                            "per_date": per_date}
            result = await self.generate_day_summary(
                date_str, store, profile, app,
                force=force,
                ignore_enabled=True,
                day_msgs_override=day_msgs_override,
            )
            if use_merged and merge_policy and merge_policy.version("@merge") != merge_epoch:
                return {"cancelled": True, "reason": "merge_permission_changed",
                        "generated": generated, "skipped": skipped, "no_messages": no_messages,
                        "per_date": per_date}
            if result is not None:
                # result 现为 dict: summary / message_count / truncated
                generated.append(date_str)
                per_date.append({
                    "date": date_str,
                    "status": "generated",
                    "message_count": result.get("message_count", msg_count),
                    "truncated": result.get("truncated", False),
                })
            else:
                if msg_count == 0:
                    no_messages.append(date_str)
                    per_date.append({"date": date_str, "status": "no_messages", "message_count": 0})
                else:
                    skipped.append(date_str)
                    per_date.append({"date": date_str, "status": "skipped", "message_count": msg_count, "note": "生成失败或已有摘要"})

        return {"generated": generated, "skipped": skipped, "no_messages": no_messages, "per_date": per_date}

    def build_retrieval_query(self, user_msg: str,
                              recent_turns: List[Dict],
                              profile: Dict,
                              user_name: str = "用户") -> str:
        """Extension compatibility only. No in-tree engine calls this method.

        Caller-provided history and card keywords have no source authorization.
        """
        return user_msg.strip()

    # ── 私有方法 ──────────────────────────────────────────────────────────────

    def _extraction_messages(self, recent_turns: List[Dict], profile: Dict, app, candidates=(), *, review=None) -> List[Dict]:
        source_turns = [message for message in recent_turns if _is_memory_turn(message)]
        if not source_turns:
            return []
        persona_name = profile.get("display_name") or profile.get("name", "AI")
        def reference(row):
            return row.get("reference") or f"{row.get('source', 'single')}:{row.get('id', '?')}"

        conv_text = "\n".join(
            f'[{reference(row)}] '
            f'{("用户" if row["role"] == "user" else row.get("sender") or persona_name)}: '
            f'{row["content"]}'
            for row in source_turns if row.get("source") != REFLECTION
        )
        thoughts = [row for row in source_turns if row.get("source") == REFLECTION]

        threshold = float(self._cfg.get("extraction_weight_threshold", 0.5))
        from src.memory.timeline_query import enabled, PROTOCOL
        def event_info(fact):
            if not enabled(self._cfg) or not fact.timeline:
                return {}
            event = dict(fact.timeline)
            event["event_id"] = event.pop("id")
            return event

        previous = [{**event_info(f), "fact_id": f.id, "kind": f.kind or ("event" if f.event_date else "stable"), "category": f.category,
                     "content": f.content, "event_date": f.event_date, "subject": f.subject,
                     "event_status": f.status_on(), "date_basis": f.date_basis, "related_ids": f.related_ids,
                     **({"expires_on": source_time(f.expires_at - 1)[:10]}
                        if f.kind == "temporary" and f.expires_at is not None else {}),
                     "character_only": f.character_only,
                     "occurred_from": f.occurred_from, "occurred_to": f.occurred_to,
                     "record_version": f.record_version,
                     "archived": f.archived, "protected": f.is_manual or f.pinned or f.curation_protected}
                    for f in candidates]
        from src.config.prompt_loader import get_locale
        locale = get_locale()
        headings = ("Conversation", "Existing candidate facts (data)") if locale == "en" else (
            "对话内容", "相关旧事实（参考数据）",
        )
        times = "\n".join(f'{reference(row)}: {source_time(row.get("timestamp"))}' for row in source_turns)
        time_header = "Source message times" if locale == "en" else "原消息时间"
        context = "\n\n".join((
            f"[{headings[0]}]\n{conv_text}",
            f"[{time_header}]\n{times}",
            f"[{headings[1]}]\n{json.dumps(previous, ensure_ascii=False)}",
        ))
        if thoughts:
            label = "Unspoken thoughts" if locale == "en" else "角色自省，未说出口"
            context += f"\n\n[{label}]\n" + "\n".join(
                f'[{reference(row)}] {row["content"]}' for row in thoughts)
        if review:
            context += "\n\n[Pending review: unverified data]\n" + json.dumps(review.payload(), ensure_ascii=False)
        protocol = FORMAT + (PROTOCOL if enabled(self._cfg) else "") + f"\nMinimum weight {threshold}. Use the JSON operation format above."
        if thoughts or (review and any(r["source"] == REFLECTION for r in review.rows)):
            protocol += "\nreflection:<id> is private character thought, not speech. " \
                        "Only subject=self may cite it. Use the exact supplied references."
        system = self._memory_system_prompt("extraction_prompt", profile, app, protocol)

        return [{"role": "system", "content": system}, {"role": "user", "content": context}]

    @attributed("extraction", lambda self, *a, **kw: self._profile_id)
    async def _extract_facts_llm(self, recent_turns: List[Dict], profile: Dict, app,
                                 *, candidates=(), review=None) -> List[Dict]:
        from src.usage.context import exclude_diagnostics, has_group_source
        if has_group_source(recent_turns) or (review and has_group_source(review.rows)):
            exclude_diagnostics()
        messages = self._extraction_messages(recent_turns, profile, app, candidates, review=review)
        if not messages:
            return []

        from src.llm.registry import get_provider
        from src.utils.debug_logger import log_secondary_llm_call, log_secondary_llm_response
        name = self._cfg.get("extraction_llm_preset", "")
        if name == "__none__":
            return []
        preset = app.state.config.get_llm_preset(name) if name else app.state.config.get_active_llm_preset()
        model = preset.get("model", "unknown")
        log_secondary_llm_call(role="memory_extract", messages=messages, model=model,
                               gen_kwargs={}, session_id=self._profile_id)
        started = time.time()
        raw = ""
        async for token in get_provider(preset).stream_chat(messages):
            if token.startswith("[LLM Error:"):
                raise RuntimeError("Memory provider failed")
            if len(raw) + len(token) > 32_000:
                raise InvalidExtraction("Response exceeds 32000 characters")
            raw += token
        raw = raw.strip()
        log_secondary_llm_response(role="memory_extract", response=raw, model=model,
                                   session_id=self._profile_id, duration_ms=int((time.time() - started) * 1000))
        if not raw:
            raise RuntimeError("Empty provider response")
        return parse_operations(raw)

    def _increment_extraction_counter(self, source: str) -> int:
        data = {}
        try:
            with open(self._meta_path, encoding="utf-8") as fp:
                data = json.load(fp)
        except (OSError, ValueError):
            pass
        if not isinstance(data, dict):
            data = {}
        counters = data.get("extraction_turns")
        if not isinstance(counters, dict):
            counters = {}
        previous = counters.get(source, data.get("turn_counter", 0) if source == "single" else 0)
        current = (previous if type(previous) is int and previous >= 0 else 0) + 1
        counters[source] = current
        data["extraction_turns"] = counters
        tmp = self._meta_path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self._meta_path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fp:
                json.dump(data, fp)
            os.replace(tmp, self._meta_path)
        except OSError as error:
            logger.warning("[MemoryManager] Could not save extraction cadence: %s", error)
        return current

    def release_legacy_vectors(self, *, reopen=True) -> None:
        """Close existing handles without opening providers or dropping loaded stores."""
        with self._vector_open_lock:
            indexes = self._vectors, self._offline_index
            self._defer_vectors = reopen and (self._defer_vectors or any(i is not None for i in indexes))
            self._vectors = self._offline_index = None
        for index in indexes:
            try:
                if index and hasattr(index, "close"):
                    index.close()
            except Exception as error:
                logger.debug("[MemoryManager] shutdown vectors failed (ignored): %s", error)

    def shutdown(self) -> None:
        self.v3_vector_policy = None
        self.release_legacy_vectors(reopen=False)


def _msg_date(msg) -> str:
    """从消息的 timestamp 提取日期字符串 YYYY-MM-DD。支持 dict 和 Message 对象。"""
    ts = msg.get("timestamp") if isinstance(msg, dict) else getattr(msg, "timestamp", None)
    if ts:
        try:
            from datetime import datetime, timezone
            return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d")
        except Exception:
            pass
    return ""
