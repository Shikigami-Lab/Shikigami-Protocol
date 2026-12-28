"""Permanent daily diary. Legacy keep_days values no longer delete entries."""
import json
import logging
import os
import time
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


def diary_batches(lines, max_messages, max_chars):
    """Bound each input, splitting long turns without discarding their suffix."""
    batch = []
    size = 0
    for line in lines:
        for offset in range(0, len(line), max_chars):
            part = line[offset:offset + max_chars]
            if batch and (len(batch) >= max_messages or size + 1 + len(part) > max_chars):
                yield "\n".join(batch)
                batch, size = [], 0
            size += len(part) + bool(batch)
            batch.append(part)
    if batch:
        yield "\n".join(batch)


class DaySummaryStore:

    def __init__(self, storage_root: str):
        from .engine import projection_root
        self._path = os.path.join(projection_root(storage_root), "day_summaries.json")
        self._summaries: List[Dict] = []
        self.file_initialized = False
        self._load()

    # ── Public API ────────────────────────────────────────────────────────────

    def add_summary(self, date_str: str, summary: str, message_count: int = 0,
                    keep_days: int = 14, *, experience_ids: Optional[List[str]] = None):
        """按日期更新，不自动淘汰。"""
        # A second manager may have written another date while generation was running.
        self._load()
        if self._unreadable:
            raise OSError("Cannot replace an unreadable diary")
        # 如果已有同一天的，覆盖
        self._summaries = [s for s in self._summaries if s.get("date") != date_str]
        self._summaries.append({
            "date": date_str,
            "summary": summary.strip(),
            "message_count": message_count,
            "generated_at": time.time(),
            **({"experience_ids": list(dict.fromkeys(experience_ids))} if experience_ids else {}),
        })
        self._summaries.sort(key=lambda s: s.get("date", ""))
        self._save()

    def invalidate(self, dates):
        self._load()
        if self._unreadable:
            raise OSError("Cannot invalidate an unreadable diary")
        changed = False
        for row in self._summaries:
            if row["date"] in dates and not row.get("source_changed"):
                row["source_changed"] = True
                changed = True
        if changed:
            self._save()
            self._load()
            if self._unreadable or any(row["date"] in dates and not row.get("source_changed")
                                       for row in self._summaries):
                raise OSError("Diary invalidation failed")

    def get_recent(self, n: int = 3, *, include_stale=False) -> List[Dict]:
        """返回最近 n 天的摘要（日期升序）。"""
        return self.get_all(include_stale=include_stale)[-n:]

    def has_summary_for(self, date_str: str) -> bool:
        return any(s.get("date") == date_str for s in self.get_all())

    def delete(self, date_str: str) -> bool:
        self._load()
        before = len(self._summaries)
        self._summaries = [s for s in self._summaries if s.get("date") != date_str]
        if len(self._summaries) < before:
            self._save()
            return True
        return False

    def clear_all(self) -> int:
        """清空全部摘要，返回删除条数。"""
        self._load()
        n = len(self._summaries)
        if n == 0:
            return 0
        self._summaries = []
        self._save()
        return n

    def count(self) -> int:
        return len(self.get_all(include_stale=True))

    def get_all(self, *, include_stale=False) -> List[Dict]:
        # Another manager can invalidate a day while this session remains loaded.
        try:
            stat = os.stat(self._path)
            stamp = stat.st_ino, stat.st_size, stat.st_mtime_ns
        except FileNotFoundError:
            stamp = None
        if stamp != self._stamp or self._unreadable:
            self._load()
        return [row for row in self._summaries if include_stale or not row.get("source_changed")]

    # ── Internal ──────────────────────────────────────────────────────────────

    def _load(self):
        self._stamp = None
        self._unreadable = False
        if not os.path.exists(self._path):
            self._summaries = []
            return
        try:
            with open(self._path, "r", encoding="utf-8") as fp:
                self.file_initialized = True
                data = json.load(fp)
                stat = os.fstat(fp.fileno())
                self._stamp = stat.st_ino, stat.st_size, stat.st_mtime_ns
            rows = data["summaries"]
            if not isinstance(rows, list) or any(not isinstance(r, dict) or not isinstance(r.get("date"), str)
                                                or not isinstance(r.get("summary"), str) for r in rows):
                raise ValueError("Invalid diary entries")
            self._summaries = rows
        except Exception as e:
            self._unreadable = True
            logger.error("[DaySummaryStore] 加载失败 %s: %s", self._path, e)
            self._summaries = []

    def _save(self):
        tmp = self._path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fp:
                json.dump({"summaries": self._summaries}, fp, ensure_ascii=False, indent=2)
            os.replace(tmp, self._path)
            self.file_initialized = True
        except Exception as e:
            self._load()
            logger.error("[DaySummaryStore] 保存失败: %s", e)
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
