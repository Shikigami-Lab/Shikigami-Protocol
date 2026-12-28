"""长期事实存储 — profiles/{id}/long_term_facts.json

事实原文和旧版本保留，日常使用按有效期过滤。
"""
import hashlib
import json
import logging
import math
import os
import threading
import time
import uuid
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields
from datetime import date
from typing import List, Optional

logger = logging.getLogger(__name__)

_WRITE_LOCK = threading.Lock()


@contextmanager
def _fact_file_lock(path: str):
    """Serialize the disk revision check and atomic replace across processes."""
    with open(path + ".lock", "a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        # The OS releases the advisory lock when the handle closes.
        yield


def _disk_stamp(stat):
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def valid_category(value):
    return (isinstance(value, str) and 1 <= len(value) <= 48
            and all(c.isalnum() or c in "_- " for c in value) and bool(value.strip()))


_VALID_SOURCES = frozenset({"manual", "auto", "reflection", "agent"})
EXPERIENCE_CONTENT_LIMIT = 1200
_REVIEW_ARCHIVE_REASONS = ("cold_memory", "low_value", "unsupported")
_DAILY_COUNTERS = (
    "requests", "dialogue_messages", "dialogue_slices", "reflection_count", "added", "updated", "confirmed",
    "merged", "archived", "reviewed", "subjects", "active_limit", "active_before", "excess_before", "excess_after",
)


def _valid_source_offsets(data):
    if not isinstance(data, dict):
        return {}
    return {
        source: {key: value[key] for key in ("id", "offset", "content_hash")}
        for source, value in data.items()
        if isinstance(source, str) and source and isinstance(value, dict)
        and type(value.get("id")) is int and value["id"] > 0
        and type(value.get("offset")) is int and value["offset"] >= 0
        and isinstance(value.get("content_hash"), str) and value["content_hash"]
    }


@dataclass
class LongTermFact:
    content: str
    id: str = field(default_factory=lambda: "f_" + uuid.uuid4().hex[:8])
    weight: float = 1.0
    source: str = "manual"        # manual | auto | reflection | agent
    is_manual: bool = True
    category: str = "other"       # habit|preference|taboo|relationship|location|milestone|ai_insight|other
    updated_at: float = field(default_factory=time.time)
    tags: List[str] = field(default_factory=list)
    pinned: bool = False
    emotional_note: str = ""     # AI 对这条事实的情感注记，如"令人担心"，提取时生成，可为空

    kind: str = ""
    event_date: Optional[str] = None
    expires_at: Optional[float] = None
    evidence: List[dict] = field(default_factory=list)
    versions: List[dict] = field(default_factory=list)
    archived: bool = False
    archive_reason: str = ""
    merged_into: Optional[str] = None
    merged_source_version: str = ""
    merged_target_version: str = ""
    archive_revision: str = ""
    archive_note: str = ""
    review_note: str = ""
    curation_protected: bool = False
    occurred_from: Optional[str] = None
    occurred_to: Optional[str] = None
    retention_reason: str = ""
    subject: str = "user"
    date_basis: str = "unknown"
    event_status: str = ""
    related_ids: List[str] = field(default_factory=list)
    recorded_at: Optional[float] = None
    timeline: dict = field(default_factory=dict)
    change_type: str = ""

    def status_on(self, today=None):
        if self.kind != "event" and not (self.kind == "experience" and self.event_status):
            return ""
        status = self.event_status or "planned"
        last_day = self.occurred_to or self.event_date
        if status in ("planned", "postponed") and last_day and last_day < (today or date.today()).isoformat():
            return "unconfirmed"
        return status

    @property
    def record_version(self) -> int:
        return len(self.versions) + 1

    def snapshot(self) -> dict:
        values = {item.name: getattr(self, item.name) for item in fields(self) if item.name != "versions"}
        return {**deepcopy(values), "record_version": self.record_version}

    def is_active(self, now: Optional[float] = None) -> bool:
        return not self.archived and (
            self.kind == "experience" or (self.kind == "event" and bool(self.event_date))
            or self.expires_at is None
            or self.expires_at > (time.time() if now is None else now)
        )

    @property
    def character_only(self):
        """Literal provenance, independent of the model's choice of subject."""
        return bool(self.evidence) and all(
            isinstance(row, dict) and row.get("speaker_role", row.get("role")) == "assistant"
            for row in self.evidence)

    def contextual_content(self):
        markers = []
        if any(r.get("source") == "reflection" for r in self.evidence if isinstance(r, dict)):
            markers.append("含角色自省，未必说出口")
        elif self.character_only:
            markers.append("仅引用角色发言，非用户本人确认")
        if self.subject != "user":
            markers.append("角色自身" if self.subject == "self" else "双方共同")
        status = self.status_on()
        if status:
            markers.append({"planned": "计划", "completed": "已发生", "cancelled": "已取消",
                            "postponed": "已延期", "unconfirmed": "结果未确认"}.get(status, "结果未确认"))
        if self.kind == "event":
            if self.occurred_from and self.occurred_to:
                markers.append(f"{self.occurred_from} 至 {self.occurred_to}")
            elif self.occurred_from:
                markers.append(f"开始于 {self.occurred_from}")
            elif self.occurred_to:
                markers.append(f"结束于 {self.occurred_to}")
        if self.date_basis == "inferred":
            markers.append("时间为推断")
        return ("【" + "，".join(markers) + "】" if markers else "") + self.content

    def score(self) -> float:
        """排序得分：weight * 0.7 + recency * 0.3"""
        hours = (time.time() - self.updated_at) / 3600.0
        recency = 1.0 / (1.0 + math.log1p(hours))
        return self.weight * 0.7 + recency * 0.3

    def to_dict(self) -> dict:
        data = asdict(self)
        for name in ("timeline", "change_type"):
            if not data[name]:
                data.pop(name)
        if self.kind == "experience":
            data["record_version"] = self.record_version
        else:
            # Keep unchanged legacy records' serialized shape and curation fingerprints.
            for name in ("occurred_from", "occurred_to", "retention_reason"):
                if not data[name]:
                    data.pop(name)
        for key, default in (("subject", "user"), ("date_basis", "unknown"), ("related_ids", []),
                             ("recorded_at", None), ("event_status", "")):
            if data[key] == default:
                data.pop(key)
        return data

    @classmethod
    def from_dict(cls, d: dict) -> "LongTermFact":
        return cls(
            id=d.get("id", "f_" + uuid.uuid4().hex[:8]),
            content=d.get("content", ""),
            weight=float(d.get("weight", 1.0)),
            source=d.get("source", "manual"),
            is_manual=bool(d.get("is_manual", True)),
            category=d.get("category", "other"),
            updated_at=float(d.get("updated_at", time.time())),
            tags=d.get("tags", []),
            pinned=bool(d.get("pinned", False)),
            emotional_note=str(d.get("emotional_note", "")),
            kind=d.get("kind") or "",
            event_date=d.get("event_date"),
            expires_at=d.get("expires_at") if type(d.get("expires_at")) in (int, float) else None,
            evidence=list(d.get("evidence") or []),
            versions=list(d.get("versions") or []),
            archived=bool(d.get("archived", False)),
            archive_reason=d.get("archive_reason") or "",
            merged_into=d.get("merged_into") or None,
            merged_source_version=d.get("merged_source_version") or "",
            merged_target_version=d.get("merged_target_version") or "",
            archive_revision=d.get("archive_revision") or "",
            archive_note=d.get("archive_note") or "",
            review_note=d.get("review_note") or "",
            curation_protected=bool(d.get("curation_protected", False)),
            occurred_from=d.get("occurred_from"),
            occurred_to=d.get("occurred_to"),
            retention_reason=d.get("retention_reason") or "",
            subject=d.get("subject") or "user", date_basis=d.get("date_basis") or "unknown",
            related_ids=list(d.get("related_ids") or []), event_status=d.get("event_status") or "",
            recorded_at=d.get("recorded_at"),
            timeline=d.get("timeline") or {}, change_type=d.get("change_type", ""),
        )


def fact_action_revision(fact: LongTermFact) -> str:
    """Fingerprint the entire current fact and its history for explicit user actions."""
    data = asdict(fact)
    for name in ("timeline", "change_type"):
        if not data[name]:
            data.pop(name)
    data["weight"], data["updated_at"] = float(fact.weight), float(fact.updated_at)
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_iso_date(value):
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _valid_experience_range(start, end):
    known = [value for value in (start, end) if value is not None]
    return all(_is_iso_date(value) for value in known) and known == sorted(known)


def _has_source_reference(ref):
    return (
        isinstance(ref, dict) and isinstance(ref.get("source"), str) and bool(ref["source"].strip())
        and type(ref.get("id")) is int and ref["id"] > 0
    )


def _valid_cold_reference(ref):
    if not _has_source_reference(ref):
        return False
    source, timestamp = ref["source"], ref.get("timestamp")
    start, end = ref.get("start_char"), ref.get("end_char")
    return (
        (source == "single" or (source.startswith("group:") and bool(source[6:].strip())))
        and type(timestamp) in (int, float) and 0 < timestamp < float("inf")
        and (ref.get("speaker_role"), ref.get("assertion")) in (
            ("user", "self_statement"), ("assistant", "character_context"),
        )
        and ref.get("generation_status", "completed") == "completed"
        and ("start_char" not in ref and "end_char" not in ref
             or type(start) is int and type(end) is int and 0 <= start < end)
        and ("content_hash" not in ref
             or isinstance(ref["content_hash"], str) and bool(ref["content_hash"].strip()))
    )


def historical_experience(fact: LongTermFact) -> bool:
    """Older experiences lack a status. A scheduled date alone is not proof of completion."""
    return (
        fact.kind == "experience" and fact.expires_at is None
        and (fact.event_status == "completed" or (not fact.event_status and not fact.event_date))
        and (fact.event_date is None or _is_iso_date(fact.event_date))
        and _valid_experience_range(fact.occurred_from, fact.occurred_to)
        and max(fact.event_date or "", fact.occurred_from or "", fact.occurred_to or "") <= date.today().isoformat()
    )


def can_cold_archive_experience(fact: LongTermFact) -> bool:
    """Check stored provenance for recallable cold archives."""
    return (
        historical_experience(fact)
        and all(_valid_cold_reference(ref) for ref in fact.evidence)
        and bool(fact.evidence) and (fact.subject != "user" or not fact.character_only)
    )


def _restore_fields(version, fact):
    if not isinstance(version, dict) or version.get("source_changed") or version.get("id", fact.id) != fact.id:
        return None
    old_kind = version.get("kind", "")
    # The first correction could classify an untyped legacy record as stable.
    if old_kind not in ("", "stable", "event", "experience", "address", "temporary"):
        return None
    if old_kind != fact.kind:
        if not old_kind and fact.kind == "stable" and "record_version" not in version:
            old_kind = "stable"
        elif version.get("id") != fact.id or "record_version" not in version:
            return None
    subject = version.get("subject", "user")
    if subject not in ("user", "self", "shared"):
        return None
    if subject != fact.subject and (version.get("id") != fact.id or "record_version" not in version):
        return None
    content = version.get("content")
    category = version.get("category", "other")
    tags = version.get("tags", [])
    evidence = version.get("evidence", [])
    note = version.get("emotional_note", "")
    reason = version.get("retention_reason", "")
    event_date = version.get("event_date")
    expires_at = version.get("expires_at")
    start, end = version.get("occurred_from"), version.get("occurred_to")
    if (
        not isinstance(content, str) or not content.strip()
        or not valid_category(category)
        or not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags)
        or not isinstance(evidence, list) or not all(_has_source_reference(ref) for ref in evidence)
        or not isinstance(note, str) or not isinstance(reason, str)
        or (event_date is not None and not _is_iso_date(event_date))
        or (expires_at is not None and (
            type(expires_at) not in (int, float) or not -float("inf") < expires_at < float("inf")
        ))
        or not _valid_experience_range(start, end)
    ):
        return None
    if old_kind == "experience" and (
        len(content) > EXPERIENCE_CONTENT_LIMIT or expires_at is not None
        or version.get("event_status", "") not in ("", "planned", "completed", "cancelled", "postponed", "unconfirmed")
    ):
        return None
    if old_kind == "temporary" and expires_at is None:
        return None
    return {
        "subject": subject, "content": content, "kind": old_kind, "category": category, "tags": deepcopy(tags), "evidence": deepcopy(evidence),
        "emotional_note": note, "retention_reason": reason, "event_date": event_date,
        "expires_at": expires_at, "occurred_from": start, "occurred_to": end,
        "date_basis": version.get("date_basis", "unknown"), "related_ids": list(version.get("related_ids") or []),
        "event_status": version.get("event_status", ""),
        "timeline": deepcopy(version.get("timeline", {})), "change_type":version.get("change_type", ""),
    }


class LongTermStore:
    """持久化事实库，原子写入，永久保存。"""

    def __init__(self, storage_root: str, *, profile_root=None, registry=None, version=None):
        self._profile_root = profile_root or storage_root
        self._binding = (registry, version) if registry else None
        self._path = os.path.join(storage_root, "long_term_facts.json")
        self._facts: List[LongTermFact] = []
        self._cursors: dict[str, int] = {}
        self._offsets: dict[str, dict] = {}
        self._curation: dict = {}
        self._revision = 0
        self._disk_stamp = None
        self.file_initialized = False
        self._load()

    # ── Public API ────────────────────────────────────────────────────────────

    def add(self, content: str, category: str = "other", weight: float = 1.0,
            source: str = "manual", tags: Optional[List[str]] = None,
            emotional_note: str = "", *,
            updated_at: Optional[float] = None) -> Optional[LongTermFact]:
        """添加新事实。重复时 skip（不修改、不删除已有事实），返回 None。
        updated_at: 可选，合并摘要时传入被合并事实的最旧时间以保持 recency 语义。"""
        self._refresh()
        content = content.strip()
        if not content:
            return None
        if self._is_duplicate(content):
            logger.debug("[LongTermStore] 跳过重复事实: %.40s", content)
            return None

        fact = LongTermFact(
            content=content,
            weight=round(float(weight), 2),
            source=source if source in _VALID_SOURCES else "auto",
            is_manual=(source == "manual"),
            category=category if valid_category(category) else "other",
            tags=tags or [],
            emotional_note=emotional_note[:15] if emotional_note else "",  # cap to prevent runaway output
        )
        if updated_at is not None:
            fact.updated_at = float(updated_at)
        if not self._commit([*self._facts, fact], self._cursors):
            return None
        logger.info("[LongTermStore] 新增事实 id=%s category=%s source=%s", fact.id, fact.category, fact.source)
        return fact

    def update(self, fact_id: str, *, expected_revision: Optional[str] = None, **kwargs) -> bool:
        """更新事实字段。返回是否成功。
        只有 content / category 变更才刷新 updated_at（影响 score 衰减）。
        pinned / weight / tags 为元数据，不影响时间戳。
        expected_revision: optional raw token from fact_action_revision().
        """
        revision, cursors, facts = self.extraction_snapshot()
        fact = next((item for item in facts if item.id == fact_id), None)
        if fact is None or (expected_revision is not None and fact_action_revision(fact) != expected_revision):
            return False
        content = kwargs.get("content")
        if fact.kind == "experience" and content and len(str(content).strip()) > EXPERIENCE_CONTENT_LIMIT:
            return False
        previous = fact
        fact = deepcopy(fact)
        semantic_changed = False
        for k, v in kwargs.items():
            if k == "content" and v:
                fact.content = str(v).strip()
                semantic_changed = True
            elif k == "category" and valid_category(v):
                fact.category = v
                semantic_changed = True
            elif k == "weight":
                # 4 位小数：每日衰减 0.998 的单步变化约 0.002，2 位精度会把它整个舍掉
                fact.weight = round(float(v), 4)
            elif k == "tags" and isinstance(v, list):
                fact.tags = v
            elif k == "pinned":
                fact.pinned = bool(v)
        if semantic_changed:
            fact.versions.append(previous.snapshot())
            if fact.content != previous.content:
                fact.timeline = {}  # unstructured manual text cannot validate earlier measurements
            fact.updated_at = time.time()
            fact.curation_protected = True
            fact.review_note = ""
        if fact.archived and fact != previous:
            fact.archive_revision = uuid.uuid4().hex
        return self._commit([fact if item.id == fact_id else item for item in facts], cursors,
                            expected_revision=revision)

    def resolve_review(self, fact_id: str, expected_revision: str, decision: str,
                       archive_reason: Optional[str] = None) -> bool:
        """Resolve a pending review against the exact fact shown to the user."""
        if decision not in ("keep", "archive"):
            return False
        if (decision == "archive" and archive_reason not in _REVIEW_ARCHIVE_REASONS
                or decision == "keep" and archive_reason is not None):
            return False
        revision, cursors, facts, state = self.curation_snapshot()
        fact = self._fact_for_action(facts, fact_id, expected_revision)
        if fact is None or not fact.is_active() or not isinstance(fact.review_note, str) or not fact.review_note.strip():
            return False
        if decision == "archive":
            if fact.is_manual or fact.source == "manual" or fact.pinned:
                return False
            if archive_reason == "cold_memory" and not can_cold_archive_experience(fact):
                return False
            fact.archived = True
            fact.archive_reason = archive_reason
            fact.archive_note = fact.review_note
            fact.archive_revision = uuid.uuid4().hex
            fact.merged_into = None
            fact.merged_source_version = fact.merged_target_version = ""
            state["index_cleanup_pending"] = fact.archive_revision
        fact.review_note = ""
        fact.curation_protected = True
        return self.apply_curation(revision, facts, cursors, state)

    def restore_version(self, fact_id: str, version_index: int, expected_revision: str) -> bool:
        """Restore historical content while preserving current identity and user overrides."""
        if type(version_index) is not int or version_index < 0:
            return False
        revision, cursors, facts, state = self.curation_snapshot()
        fact = self._fact_for_action(facts, fact_id, expected_revision)
        if fact is None or version_index >= len(fact.versions):
            return False
        restored = _restore_fields(fact.versions[version_index], fact)
        if restored is None:
            return False
        previous = fact.snapshot()
        if fact.archive_reason in ("source_changed", "consolidated"):
            return False
        for key, value in restored.items():
            setattr(fact, key, value)
        if fact.archived and fact.archive_reason == "cold_memory" and not can_cold_archive_experience(fact):
            return False
        fact.versions.append(previous)
        fact.review_note = ""
        fact.curation_protected = True
        fact.updated_at = time.time()
        if fact.archived:
            fact.archive_revision = uuid.uuid4().hex
        return self.apply_curation(revision, facts, cursors, state)

    @staticmethod
    def _fact_for_action(facts, fact_id, expected_revision):
        fact = next((item for item in facts if item.id == fact_id), None)
        return fact if fact is not None and fact_action_revision(fact) == expected_revision else None

    def invalidate_single_sources(self, ids):
        """Withdraw unsupported derived statements without discarding original versions."""
        self.invalidate_sources("single", ids, preserve_manual=True)

    def invalidate_sources(self, stream, ids, *, preserve_manual=False):
        changed_ids = None if ids is None else set(ids)

        def affected(refs):
            return any(isinstance(ref, dict) and ref.get("source") == stream
                       and (changed_ids is None or ref.get("id") in changed_ids) for ref in refs)

        for _ in range(2):
            revision, cursors, facts = self.extraction_snapshot()
            changed = False
            for fact in facts:
                for version in fact.versions:
                    if isinstance(version, dict) and affected(version.get("evidence") or []):
                        version["source_changed"] = True
                        changed = True
                if (preserve_manual and not fact.archived and not fact.timeline
                        and (fact.pinned or fact.is_manual or fact.curation_protected)):
                    continue
                if not affected(fact.evidence):
                    continue
                fact.archived = True
                fact.archive_reason = "source_changed"
                fact.archive_revision = uuid.uuid4().hex
                fact.archive_note = ""
                fact.merged_into = None
                fact.merged_source_version = fact.merged_target_version = ""
                changed = True
            if not changed or self.apply_extraction(revision, facts, cursors):
                return
        raise OSError("Could not invalidate changed memory sources")

    def delete(self, fact_id: str) -> bool:
        """按 ID 删除事实（唯一删除入口）。"""
        revision, cursors, facts, state = self.curation_snapshot()
        removed = [f for f in facts if f.id == fact_id]
        if not removed:
            return False
        from src.memory.source_guard import revoke, exclude_diaries
        self._check_binding()
        revoke(self._profile_root)
        exclude_diaries(state, removed)
        remaining = [f for f in facts if f.id != fact_id]
        if self.apply_curation(revision, remaining, cursors, state):
            logger.info("[LongTermStore] 删除事实 id=%s", fact_id)
            return True
        return False

    def get_all(self) -> List[LongTermFact]:
        self._refresh()
        return list(self._facts)

    def get_active(self, now: Optional[float] = None) -> List[LongTermFact]:
        self._refresh()
        now = time.time() if now is None else now
        return [fact for fact in self._facts if fact.is_active(now)]

    def excluded_diary_dates(self):
        from src.memory.source_guard import source_days
        self._refresh()
        blocked = set(self._curation.get("excluded_diary_dates", ()))
        for fact in self._facts:
            if not fact.is_active() and fact.archive_reason not in ("merged","consolidated"):
                blocked.update(source_days(fact))
        return blocked

    def get_recallable(self, now: Optional[float] = None) -> List[LongTermFact]:
        return self.get_active(now)

    def source_cursors(self) -> dict[str, int]:
        self._refresh()
        return dict(self._cursors)

    def extraction_snapshot(self):
        revision, cursors, facts, _ = self.extraction_progress_snapshot()
        return revision, cursors, facts

    def apply_extraction(self, revision: int, facts: List[LongTermFact], cursors: dict[str, int]) -> bool:
        return self._commit(facts, cursors, expected_revision=revision)

    def extraction_progress_snapshot(self):
        self._refresh()
        with _WRITE_LOCK:
            return self._revision, dict(self._cursors), deepcopy(self._facts), deepcopy(self._offsets)

    def apply_extraction_progress(self, revision: int, facts: List[LongTermFact],
                                  cursors: dict[str, int], offsets: dict[str, dict]) -> bool:
        validated = _valid_source_offsets(offsets)
        if validated != offsets:
            return False
        return self._commit(facts, cursors, expected_revision=revision, offsets=validated)

    def curation_snapshot(self):
        revision, cursors, facts, state, _ = self.curation_progress_snapshot()
        return revision, cursors, facts, state

    def curation_progress_snapshot(self):
        self._refresh()
        with _WRITE_LOCK:
            return (self._revision, dict(self._cursors), deepcopy(self._facts),
                    deepcopy(self._curation), deepcopy(self._offsets))

    def curation_status(self) -> dict:
        self._refresh()
        with _WRITE_LOCK:
            daily = self._curation.get("daily")
            daily_status = None
            if daily:
                daily_status = {
                    "day": daily["day"], "status": daily["status"],
                    **{key: daily[key] for key in _DAILY_COUNTERS
                       if type(daily.get(key)) is int and daily[key] >= 0},
                }
            return {
                "latest": deepcopy(self._curation.get("latest")),
                "index_pending": bool(self._curation.get("index_cleanup_pending")),
                "daily": daily_status,
            }

    def curation_index_token(self) -> Optional[str]:
        self._refresh()
        with _WRITE_LOCK:
            return self._curation.get("index_cleanup_pending")

    def legacy_vectors_cleared(self) -> bool:
        self._refresh()
        with _WRITE_LOCK:
            return self._curation.get("legacy_vectors_cleared") is True

    def mark_curation_index_clean(self, token: str) -> bool:
        revision, cursors, facts, state = self.curation_snapshot()
        if state.get("index_cleanup_pending") != token:
            return False
        state.pop("index_cleanup_pending")
        return self.apply_curation(revision, facts, cursors, state)

    def apply_curation(self, revision: int, facts: List[LongTermFact], cursors: dict[str, int], state: dict) -> bool:
        return self._commit(facts, cursors, expected_revision=revision, curation=state)

    def apply_curation_progress(self, revision: int, facts: List[LongTermFact],
                                cursors: dict[str, int], offsets: dict[str, dict], state: dict) -> bool:
        validated = _valid_source_offsets(offsets)
        if validated != offsets:
            return False
        return self._commit(facts, cursors, expected_revision=revision, curation=state, offsets=validated)

    def count(self) -> int:
        self._refresh()
        return len(self._facts)

    def clear_all(self) -> int:
        """清空所有事实，返回删除数量。"""
        revision, cursors, facts, state = self.curation_snapshot()
        state.pop("extraction", None)
        state.pop("event_groups", None)
        from src.memory.source_guard import revoke, exclude_diaries
        exclude_diaries(state, facts)
        self._check_binding()
        revoke(self._profile_root)
        state["legacy_vectors_cleared"] = True
        state["index_cleanup_pending"] = uuid.uuid4().hex
        if not self.apply_curation(revision, [], cursors, state):
            return 0
        logger.info("[LongTermStore] 清空全部事实 (%d 条)", len(facts))
        return len(facts)

    def count_by_source(self) -> dict:
        self._refresh()
        result = {"manual": 0, "auto": 0, "reflection": 0}
        for f in self._facts:
            src = f.source if f.source in result else "auto"
            result[src] += 1
        return result

    # ── Internal ──────────────────────────────────────────────────────────────

    def _is_duplicate(self, content: str) -> bool:
        """Jaccard 相似度 > 0.8 视为重复。"""
        tokens_new = set(content.lower().split())
        if not tokens_new:
            return False
        for f in self._facts:
            tokens_old = set(f.content.lower().split())
            if not tokens_old:
                continue
            intersection = len(tokens_new & tokens_old)
            union = len(tokens_new | tokens_old)
            if union > 0 and intersection / union > 0.8:
                return True
        return False

    def get_by_id(self, fact_id: str) -> Optional[LongTermFact]:
        """按 ID 查找事实（公开接口）。"""
        self._refresh()
        return self._get_by_id(fact_id)

    def _get_by_id(self, fact_id: str) -> Optional[LongTermFact]:
        for f in self._facts:
            if f.id == fact_id:
                return f
        return None

    def _check_binding(self):
        if self._binding:
            from .engine import legacy_root
            legacy_root(*self._binding)

    def _refresh(self):
        # A retained original can still be inspected after a switch. Returned
        # copies always require their live binding, including on cached reads.
        if self._binding and self._binding[1].generation != "legacy":
            self._check_binding()
        try:
            current = _disk_stamp(os.stat(self._path))
        except FileNotFoundError:
            current = None
        if current != self._disk_stamp:
            with _WRITE_LOCK:
                self._load()

    def _load(self):
        try:
            with open(self._path, "r", encoding="utf-8") as fp:
                self.file_initialized = True
                data = json.load(fp)
                stamp = _disk_stamp(os.fstat(fp.fileno()))
            offsets = _valid_source_offsets(data.get("source_offsets"))
            curation = data.get("curation")
            curation = curation if isinstance(curation, dict) else {}
            from src.memory.event_storage import decode
            rows = data.get("facts", [])
            decode(rows, curation)
            facts = [LongTermFact.from_dict(d) for d in rows]
            cursors = {key: value for key, value in (data.get("source_cursors") or {}).items()
                       if type(value) is int and value >= 0}
        except FileNotFoundError:
            facts, cursors, offsets, curation, stamp = [], {}, {}, {}, None
        except (OSError, ValueError, TypeError, AttributeError) as error:
            logger.error("[LongTermStore] Could not load facts: %s", error)
            return
        self._facts, self._cursors, self._offsets, self._curation, self._disk_stamp = (
            facts, cursors, offsets, curation, stamp
        )
        self._revision += 1

    def _commit(self, facts: List[LongTermFact], cursors: dict[str, int],
                *, expected_revision: Optional[int] = None, curation: Optional[dict] = None,
                offsets: Optional[dict] = None) -> bool:
        """Atomically replace only the version this store instance loaded."""
        self._check_binding()
        with _WRITE_LOCK:
            if expected_revision is not None and self._revision != expected_revision:
                return False
            return self._replace_file(facts, cursors, curation, offsets)

    def _replace_file(self, facts: List[LongTermFact], cursors: dict[str, int],
                      curation: Optional[dict] = None, offsets: Optional[dict] = None) -> bool:
        curation = self._curation if curation is None else curation
        if curation.get("event_groups"):
            from src.memory.consolidation import reconcile_groups
            curation = deepcopy(curation)
            facts = deepcopy(facts)
            reconcile_groups(facts, curation)
        offsets = self._offsets if offsets is None else offsets
        tmp = f"{self._path}.{uuid.uuid4().hex}.tmp"
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            with _fact_file_lock(self._path):
                stamp = self._write_current_file(tmp, facts, cursors, curation, offsets)
                if stamp is None:
                    return False
        except (OSError, TypeError, ValueError) as error:
            logger.error("[LongTermStore] Could not save facts: %s", error)
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            return False
        self._disk_stamp = stamp
        self.file_initialized = True
        self._facts = facts
        self._cursors = dict(cursors)
        self._offsets = deepcopy(offsets)
        self._curation = deepcopy(curation)
        self._revision += 1
        return True

    def _write_current_file(self, tmp, facts, cursors, curation, offsets):
        try:
            current = _disk_stamp(os.stat(self._path))
        except FileNotFoundError:
            current = None
        if current != self._disk_stamp:
            logger.warning("[LongTermStore] Fact file changed since this store was loaded")
            return None
        with open(tmp, "w", encoding="utf-8") as fp:
            payload = {"facts": [f.to_dict() for f in facts], "source_cursors": cursors}
            if offsets:
                payload["source_offsets"] = offsets
            from src.memory.event_storage import encode
            stored = encode(payload["facts"], curation)
            if stored:
                payload["curation"] = stored
            json.dump(payload, fp, ensure_ascii=False, indent=2)
            fp.flush()
            stamp = _disk_stamp(os.fstat(fp.fileno()))
        os.replace(tmp, self._path)
        return stamp
