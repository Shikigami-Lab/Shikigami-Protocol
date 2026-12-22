import json
import gc
import logging
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path
import time
import uuid
import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:
    from src.memory.conversation_store import ConversationStore

logger = logging.getLogger(__name__)

_RUNTIME_STATE_FILE = "runtime_state.json"


def chat_context(app, session, *, session_id=None):
    """In-process fence for replies, including when no agent runtime is installed."""
    pid = getattr(session, "profile_id", session_id)
    if getattr(session, "retired", False) or pid in getattr(app.state, "deleting_profiles", ()):
        return None
    return getattr(app.state, "chat_contexts", {}).get(pid, 0)


def expire_chat_context(app, profile_id):
    if not hasattr(app.state, "chat_contexts"):
        app.state.chat_contexts = {}
    contexts = app.state.chat_contexts
    contexts[profile_id] = contexts.get(profile_id, 0) + 1


# A profile can also have on-demand sessions outside SessionManager._sessions.
_live_sessions = weakref.WeakValueDictionary()


def retire_sessions(storage_root):
    root = Path(storage_root).resolve()
    sessions = [s for s in _live_sessions.values() if s._instance_root == root]
    for session in sessions:
        session.retired = True
    return sessions


@dataclass
class Session:
    id: str
    profile_id: str
    display_name: str
    storage_root: str
    created_at: float = field(default_factory=time.time)

    # ── Cached ConversationStore (lives for session lifetime) ────────────────
    _store: Any = field(default=None, init=False, repr=False)
    retired: bool = field(default=False, init=False, repr=False)

    def __post_init__(self):
        self._instance_root = Path(self.storage_root).resolve()
        self.runtime_instance = next((s.runtime_instance for s in _live_sessions.values()
            if not s.retired and s._instance_root == self._instance_root), None) or uuid.uuid4().hex
        _live_sessions[id(self)] = self

    # Session only. Never serialize the rolling window with reflection_state.
    thought_window: Optional[tuple] = field(default=None, init=False, repr=False)

    # ── Runtime state (persisted to runtime_state.json) ──────────────────────
    # Reflection engine output: {thought, urgency, topic_anchor, updated_at}
    reflection_state: Optional[Dict[str, Any]] = field(default=None, repr=False)
    # Timestamp of the most recent user message (for silent_seconds calculation)
    last_user_message_time: float = field(default_factory=time.time, repr=False)
    # Base64 screenshot uploaded by frontend for ASE VLM integration
    last_screenshot_b64: Optional[str] = field(default=None, repr=False)
    # Current ASE activity mode (low / medium / high / game / focus)
    ase_mode: str = field(default="medium", repr=False)
    last_proactive_message: Optional[Dict[str, Any]] = field(default=None, repr=False)
    # Segment cooldown: segment_id -> last_fired (epoch seconds), persisted so cooldown survives restart
    segment_last_fired: Dict[str, float] = field(default_factory=dict, repr=False)
    # Segment once_per_day: segment_id -> last fired date "YYYY-MM-DD"
    segment_last_fired_date: Dict[str, str] = field(default_factory=dict, repr=False)

    @classmethod
    def from_profile(cls, profile_id: str, display_name: str) -> "Session":
        """Create a Session bound 1:1 to a profile (id == profile_id)."""
        return cls(
            id=profile_id,
            profile_id=profile_id,
            display_name=display_name,
            storage_root=f"profiles/{profile_id}",
        )

    # ── ConversationStore accessor ───────────────────────────────────────────

    @property
    def conversation_store(self) -> "ConversationStore":
        """Return the cached ConversationStore for this session (lazy init)."""
        if self.retired:
            raise RuntimeError("Profile instance was deleted")
        if self._store is None:
            from src.memory.conversation_store import ConversationStore
            self._store = ConversationStore(self.storage_root, max_turns=0)
        return self._store

    # ── Runtime state persistence ─────────────────────────────────────────────

    def get_segment_last_fired(self, segment_id: str) -> float:
        """Return last fired time (epoch seconds) for a segment; 0 if never."""
        return self.segment_last_fired.get(segment_id, 0.0)

    def set_segment_last_fired(self, segment_id: str, ts: float) -> None:
        """Record that a segment just fired; persisted with save_runtime_state()."""
        self.segment_last_fired[segment_id] = ts

    def get_segment_last_fired_date(self, segment_id: str) -> Optional[str]:
        """Return last fired date (YYYY-MM-DD) for once_per_day; None if never."""
        return self.segment_last_fired_date.get(segment_id)

    def set_segment_last_fired_date(self, segment_id: str, date_str: str) -> None:
        """Record that a segment fired today (for once_per_day)."""
        self.segment_last_fired_date[segment_id] = date_str

    def get_proactive_notice(self):
        """Return a persisted notice only if the original message still exists."""
        notice = self.last_proactive_message
        if notice is None:
            return None
        if self._store is not None:
            return notice if self._store.get_memory_source_message(notice["message_id"]) else None
        path = Path(self.storage_root, "chat_records.db").resolve()
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                row = db.execute("SELECT 1 FROM messages WHERE id=? AND role='assistant'",
                                 (notice["message_id"],)).fetchone()
                return notice if row else None
        except sqlite3.Error:
            return None

    def save_runtime_state(self) -> bool:
        """Persist volatile runtime state so it survives server restarts."""
        if self.retired:
            return False
        path = os.path.join(self.storage_root, _RUNTIME_STATE_FILE)
        data = {
            "reflection_state": self.reflection_state,
            "ase_mode": self.ase_mode,
            "last_proactive_message": self.last_proactive_message,
            "last_user_message_time": self.last_user_message_time,
            "segment_last_fired": self.segment_last_fired,
            "segment_last_fired_date": self.segment_last_fired_date,
        }
        temporary = None
        try:
            import tempfile
            os.makedirs(self.storage_root, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".runtime-", suffix=".tmp", dir=self.storage_root)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, path)
            return True
        except Exception as e:
            logger.warning("[Session] save_runtime_state failed: %s", e)
            return False
        finally:
            if temporary and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def load_runtime_state(self) -> None:
        """Load persisted runtime state from disk on startup."""
        path = os.path.join(self.storage_root, _RUNTIME_STATE_FILE)
        if not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("reflection_state"):
                self.reflection_state = data["reflection_state"]
            if data.get("ase_mode"):
                self.ase_mode = data["ase_mode"]
            notice = data.get("last_proactive_message")
            self.last_proactive_message = None
            if (isinstance(notice, dict) and type(notice.get("message_id")) is int
                    and notice["message_id"] > 0 and type(notice.get("timestamp")) in (int, float)
                    and math.isfinite(notice["timestamp"]) and notice["timestamp"] > 0):
                self.last_proactive_message = {"message_id": notice["message_id"], "timestamp": notice["timestamp"]}
            if data.get("last_user_message_time"):
                self.last_user_message_time = float(data["last_user_message_time"])
            if data.get("segment_last_fired") and isinstance(data["segment_last_fired"], dict):
                self.segment_last_fired = {
                    k: float(v) for k, v in data["segment_last_fired"].items()
                }
            if data.get("segment_last_fired_date") and isinstance(data["segment_last_fired_date"], dict):
                self.segment_last_fired_date = dict(data["segment_last_fired_date"])
            logger.debug("[Session] loaded runtime state for profile=%s", self.profile_id)
        except Exception as e:
            logger.warning("[Session] load_runtime_state failed: %s", e)

    def shutdown(self) -> None:
        """Best-effort close cached resources (e.g. SQLite handles).

        This is required when deleting profiles on Windows; otherwise
        `chat_records.db` may remain locked and the directory deletion will fail.
        """
        try:
            store = getattr(self, "_store", None)
            if store is not None:
                close_fn = getattr(store, "close", None)
                if callable(close_fn):
                    close_fn()
        except Exception as e:
            logger.debug("[Session] shutdown failed (ignored): %s", e)
        finally:
            self._store = None
            gc.collect()
