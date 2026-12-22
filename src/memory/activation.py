"""Profile-local, bounded feedback. Never persist the question or response."""

import logging
import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from src.memory.fact_operations import _terms
from src.memory.recall import semantic_version
from src.memory.timeline_query import enabled

log = logging.getLogger(__name__)


def history(manager):
    root = getattr(manager, "_storage_root", None)
    if not root or not manager._cfg.get("recall_feedback", True):
        return {}
    path = Path(root, "recall_feedback.sqlite3")
    result = {}
    if not path.is_file():
        return result
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.15)) as db:
            for key, at, used in db.execute("SELECT key, at, used FROM exposure ORDER BY at DESC LIMIT 512"):
                result.setdefault(key, []).append((at, used))
    except sqlite3.Error:
        log.debug("Feedback history unavailable")
    return result


def multiplier(fact, history_map, now, *, direct=False, proactive=False):
    samples = history_map.get(semantic_version(fact), [])
    if not samples:
        return 1.0
    # ACT-R base activation on supported references only. Exposure is not a use.
    base = sum(max(1, (now - t) / 3600) ** -0.5 for t, used in samples[:16] if used)
    bonus = min(0.18, math.log1p(base) * 0.12)
    penalty = 0 if direct else (0.48 if proactive else 0.17) * math.exp(-max(0, now - samples[0][0]) / 3600)
    return 1 + bonus - penalty


def commit_usage(manager, extras, message_id, reply, question):
    trace = extras.get("memory_trace") or {}
    if (
        not manager
        or not trace.get("chosen")
        or not message_id
        or not reply.strip()
        or not enabled(manager._cfg)
        or not manager._cfg.get("recall_feedback", True)
        or not manager._cfg.get("enabled")
        or trace.get("profile") != manager._profile_id
    ):
        return
    try:
        from .v3.host import is_v3
        # V3 tracks exposure only. Word overlap cannot show a fact was used.
        terms = None if is_v3(manager) else _terms(reply) - _terms(question)
        rows = []
        for item in trace["chosen"]:
            fact = manager.facts.get_by_id(item["id"])
            if not fact or not fact.is_active() or semantic_version(fact) != item["version"]:
                continue
            overlap = terms & _terms(fact.content) if terms else set()
            supported = len(overlap) >= 3 or any(len(t) >= 6 for t in overlap)
            rows.append((message_id, item["version"], time.time(), int(supported)))
        if not rows:
            return
        path = Path(manager._storage_root, "recall_feedback.sqlite3")
        with closing(sqlite3.connect(path, timeout=0.15)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS exposure(msg INTEGER, key TEXT, at REAL, used INTEGER, PRIMARY KEY(msg,key))"
            )
            db.executemany("INSERT OR IGNORE INTO exposure VALUES (?,?,?,?)", rows)
            db.execute(
                "DELETE FROM exposure WHERE rowid IN (SELECT rowid FROM exposure ORDER BY at DESC LIMIT -1 OFFSET 512)"
            )
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
        log.warning("Could not save optional recall feedback")
