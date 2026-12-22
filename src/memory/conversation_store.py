import logging
import os
import sqlite3
import time
from copy import copy
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Dict, List, Optional

from .source_policy import SourcePolicy

logger = logging.getLogger(__name__)


def _validate_provenance(agent_run_id, generation_status):
    if not isinstance(generation_status, str) or generation_status not in ("completed", "cancelled", "failed"):
        raise ValueError("generation_status must be completed, cancelled or failed")
    if agent_run_id is not None and (
        not isinstance(agent_run_id, str) or not agent_run_id.strip() or len(agent_run_id) > 256
        or any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF for c in agent_run_id)
    ):
        raise ValueError("agent_run_id must be a nonblank, control-free ID or None")


@dataclass
class Message:
    role: str       # "user" | "assistant" | "system"
    content: str
    timestamp: float = 0.0
    sender: str = ""  # 发言者标识：用户名或人格 display_name，群聊防污染用
    agent_run_id: Optional[str] = None
    generation_status: str = "completed"
    id: Optional[int] = None

    def __post_init__(self):
        if not self.timestamp:
            self.timestamp = time.time()

    def to_llm_dict(self) -> Dict[str, str]:
        return {"role": self.role, "content": self.content}


def _model_read(method):
    """Scope SQL to this one reader. The UI and writer retain the original handle."""
    @wraps(method)
    def read(store, *args, **kwargs):
        with store.model_messages() as db:
            if db is store._conn:
                return method(store, *args, **kwargs)
            reader = copy(store)
            reader._conn = db
            return method(reader, *args, **kwargs)
    return read


def unopened_group(path):
    """A new group may have a card before its first conversation is opened."""
    return (not path.exists() and not path.is_symlink()
            and all(item.name == "group_config.json" for item in path.parent.iterdir()))


class ConversationStore:
    """Stores conversation history in a SQLite database under storage_root.

    max_turns=0  → never trim (permanent memory, use for profile-level store).
    max_turns>0  → keep at most max_turns*2 messages (session-level store).

    Prompt readers respect the captured ID boundary (or legacy since_ts marker).
    Reset messages remain in raw/UI history and in durable extraction readers.
    reset_context() hides the captured prefix without hiding concurrent appends.
    clear() wipes everything including the reset marker.

    Auto-migrates from chat_records.json on first open (renames to .json.bak).
    """

    def __init__(self, storage_root: str, max_turns: int = 60):
        self.storage_root = storage_root
        self._db_path = os.path.join(storage_root, "chat_records.db")
        self._ctx_path = os.path.join(storage_root, "context_reset.json")
        self.max_turns = max_turns
        self._context_since_ts: float = 0.0
        self._context_after_id: Optional[int] = None
        os.makedirs(storage_root, exist_ok=True)
        folder = Path(storage_root)
        if folder.parent.name == "groups":
            # Keep evidence of initialization even if SQLite files disappear.
            marker = folder / ".chat-initialized"
            if marker.is_symlink() or (marker.exists() and not Path(self._db_path).is_file()):
                raise FileNotFoundError("Missing group conversation")
            if not marker.exists():
                marker.touch()
        self._conn = self._init_db()
        self._load_ctx_ts()

    def close(self) -> None:
        """Close the DB connection so the DB file can be deleted (e.g. when removing a group)."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # ── DB initialisation & migration ────────────────────────────────────────

    def _init_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                role      TEXT    NOT NULL,
                content   TEXT    NOT NULL,
                timestamp REAL    NOT NULL,
                sender    TEXT    NOT NULL DEFAULT ''
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ts ON messages(timestamp)")
        conn.execute("CREATE TABLE IF NOT EXISTS memory_source_state (revision INTEGER NOT NULL)")
        conn.execute("INSERT INTO memory_source_state SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM memory_source_state)")
        conn.commit()

        # Additive migration, serialized across connections; old rows are completed.
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
                for name, declaration in (
                    ("sender", "TEXT NOT NULL DEFAULT ''"),
                    ("agent_run_id", "TEXT"),
                    ("generation_status", "TEXT NOT NULL DEFAULT 'completed' "
                     "CHECK(generation_status IN ('completed','cancelled','failed'))"),
                ):
                    if name not in columns:
                        conn.execute(f"ALTER TABLE messages ADD COLUMN {name} {declaration}")
        except BaseException:
            conn.close()
            raise

        # Auto-migrate from JSON if .bak doesn't already exist
        json_path = os.path.join(self.storage_root, "chat_records.json")
        bak_path  = os.path.join(self.storage_root, "chat_records.json.bak")
        if os.path.exists(json_path) and not os.path.exists(bak_path):
            self._migrate_from_json(conn, json_path, bak_path)

        return conn

    def _migrate_from_json(self, conn: sqlite3.Connection,
                           json_path: str, bak_path: str) -> None:
        import json as _json
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = _json.load(f)
            rows = [
                (m.get("role", ""), m.get("content", ""),
                 float(m.get("timestamp") or time.time()),
                 m.get("sender", "") or ("用户" if m.get("role") == "user" else ""))
                for m in data if m.get("role") and m.get("content")
            ]
            with conn:
                conn.executemany(
                    "INSERT INTO messages (role, content, timestamp, sender) VALUES (?, ?, ?, ?)",
                    rows
                )
            os.rename(json_path, bak_path)
            logger.info("[ConversationStore] migrated %d messages from JSON → SQLite (%s)",
                        len(rows), self._db_path)
        except Exception as e:
            logger.warning("[ConversationStore] JSON migration failed: %s", e)

    # ── Context reset persistence (context_reset.json stays as-is) ───────────

    def _load_ctx_ts(self):
        if not os.path.exists(self._ctx_path):
            return
        try:
            import json as _json
            with open(self._ctx_path, "r", encoding="utf-8") as f:
                data = _json.load(f)
            self._context_since_ts = float(data.get("since_ts", 0.0))
            self._context_after_id = data.get("after_id")
        except Exception:
            self._context_since_ts = 0.0
            self._context_after_id = None

    def _save_ctx_ts(self, since_ts, after_id):
        tmp = self._ctx_path + ".tmp"
        try:
            import json as _json
            with open(tmp, "w", encoding="utf-8") as f:
                _json.dump({"since_ts": since_ts, "after_id": after_id}, f)
            os.replace(tmp, self._ctx_path)
        except Exception as e:
            logger.warning("[ConversationStore] save context_ts failed: %s", e)
            if os.path.exists(tmp):
                os.remove(tmp)
            raise

    @property
    def source_revision(self) -> int:
        """Durable invalidation token; appends do not invalidate a captured prefix."""
        revision = self._conn.execute("SELECT revision FROM memory_source_state").fetchone()[0]
        policy, stream, _ = self._read_scope()
        # Keep legacy revision numbers when no policy exists. A changed rule
        # invalidates opaque rolling summaries even after an engine switch.
        return revision + (policy.version(stream) << 64)

    def _invalidate_rolling(self):
        from src.memory.rolling_store import RollingSummaryStore
        from .engine import projection_root
        RollingSummaryStore(projection_root(self.storage_root)).clear()

    def _changed(self, ids, timestamps=(), *, edits=None):
        """Invalidate only summaries built from the changed rows, in this write transaction."""
        if ids:
            from src.memory.rolling_store import RollingSummaryStore
            from datetime import datetime
            dates = {datetime.fromtimestamp(ts).date().isoformat() for ts in timestamps}
            policy, stream, _ = self._read_scope()
            previous, current = policy.changed(stream, ids, edits or {}, dates)
            self._bump_source_revision()
            # Preserve unaffected blocks only across this exact ledger transition.
            # Never restamp them with a later, possibly unrelated restriction.
            local = self._conn.execute("SELECT revision FROM memory_source_state").fetchone()[0]
            from .engine import projection_root
            folder = projection_root(self.storage_root)
            rolling = RollingSummaryStore(folder)
            checkpoint = rolling.get()
            if checkpoint and previous and "source_revision" not in checkpoint:
                # An unversioned prefix cannot prove it obeyed earlier denials.
                rolling.clear()
            elif checkpoint:
                transition = local + (previous << 64)
                rolling.invalidate(ids, transition)
                remaining = rolling.get()
                if remaining and remaining.get("source_revision") == transition:
                    remaining["source_revision"] = local + (current << 64)
                    rolling.update(**remaining)
            # SourcePolicy.changed already withdrew linked facts in the selected generation.

    def _bump_source_revision(self):
        self._conn.execute("UPDATE memory_source_state SET revision=revision+1")

    # ── Write operations ─────────────────────────────────────────────────────

    def append(self, role: str, content: str, sender: str = "", *,
               agent_run_id: Optional[str] = None, generation_status: str = "completed",
               turn=None, speaker: str = "", final_status: Optional[str] = None) -> int:
        """Persist speech unchanged; provenance is metadata, never a speech prefix."""
        _validate_provenance(agent_run_id, generation_status)
        ts = time.time()
        if turn and turn.ledger.store is not self:
            raise ValueError("Turn belongs to a different conversation")
        with (turn.ledger.transaction() if turn else self._conn) as db:
            cur = db.execute(
                "INSERT INTO messages (role, content, timestamp, sender, agent_run_id, generation_status) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (role, content, ts, (sender or "").strip(), agent_run_id, generation_status)
            )
            if turn:
                turn.link(db, role, cur.lastrowid, speaker, final_status)
        message_id = int(cur.lastrowid)
        if self.max_turns > 0:
            limit = self.max_turns * 2
            with self._conn:
                self._conn.execute("""
                    DELETE FROM messages WHERE id NOT IN (
                        SELECT id FROM messages ORDER BY timestamp DESC, id DESC LIMIT ?
                    )
                """, (limit,))
        return message_id

    def bind_user_task(self, message_id: int, run_id: str) -> None:
        _validate_provenance(run_id, "completed")
        with self._conn:
            updated = self._conn.execute(
                "UPDATE messages SET agent_run_id=? WHERE id=? AND role='user' AND agent_run_id IS NULL",
                (run_id, message_id),
            )
            if updated.rowcount != 1:
                raise ValueError("Task request message is no longer available")

    def reset_context(self, up_to_id: Optional[int] = None, *, since_ts: Optional[float] = None):
        """Hide only the captured prefix; keep raw speech and durable extraction."""
        after_id = self.memory_tail_id() if up_to_id is None else up_to_id
        stamp = time.time() if since_ts is None else since_ts
        self._save_ctx_ts(stamp, after_id)
        self._context_since_ts = stamp
        self._context_after_id = after_id

    def clear(self):
        """Wipe all messages and remove the context-reset marker."""
        self._invalidate_rolling()
        with self._conn:
            removed = dict(self._conn.execute("DELETE FROM messages RETURNING id, timestamp"))
            if removed:
                self._changed(set(removed), removed.values())
            else:
                self._bump_source_revision()
        self._context_since_ts = 0.0
        self._context_after_id = None
        if os.path.exists(self._ctx_path):
            try:
                os.remove(self._ctx_path)
            except Exception:
                pass

    def save_all(self, messages: List[Message]) -> None:
        """Replace messages, retaining IDs/provenance on previously read messages."""
        rows = []
        for m in messages:
            run_id = getattr(m, "agent_run_id", None)
            status = getattr(m, "generation_status", "completed")
            _validate_provenance(run_id, status)
            rows.append((getattr(m, "id", None), m.role, m.content, m.timestamp,
                         getattr(m, "sender", "") or "", run_id, status))
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            def snapshot():
                return {row[0]: row[1:] for row in self._conn.execute(
                    "SELECT id,role,content,timestamp,sender,agent_run_id,generation_status FROM messages")}
            before = snapshot()
            self._conn.execute("DELETE FROM messages")
            self._conn.executemany(
                "INSERT INTO messages (id, role, content, timestamp, sender, agent_run_id, generation_status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)", rows
            )
            after = snapshot()
            changed = {key for key in before if before[key] != after.get(key)}
            self._changed(changed, (rows[key][2] for rows in (before, after) for key in changed if key in rows),
                          edits={key: after[key][1] for key in changed if key in after})

    def delete_from_index(self, idx: int, *, removed_ids=None) -> bool:
        """Delete the idx-th message in time order (0-based, same order as get_all) and everything after it."""
        if idx < 0:
            return False
        with self._conn:
            cur = self._conn.execute("""
                DELETE FROM messages WHERE id IN (
                    SELECT id FROM messages ORDER BY timestamp, id LIMIT -1 OFFSET ?
                ) RETURNING id, timestamp
            """, (idx,))
            removed = dict(cur)
            ids = set(removed)
            self._changed(ids, removed.values())
        if removed_ids is not None:
            removed_ids.update(ids)
        return bool(ids)

    def delete_at_index(self, idx: int, *, removed_ids=None) -> bool:
        """Delete the idx-th message in time order (0-based, same order as get_all)."""
        if idx < 0:
            return False
        with self._conn:
            cur = self._conn.execute("""
                DELETE FROM messages WHERE id IN (
                    SELECT id FROM messages ORDER BY timestamp, id LIMIT 1 OFFSET ?
                ) RETURNING id, timestamp
            """, (idx,))
            removed = dict(cur)
            ids = set(removed)
            self._changed(ids, removed.values())
        if removed_ids is not None:
            removed_ids.update(ids)
        return bool(ids)

    # ── Read operations ──────────────────────────────────────────────────────

    def for_source(self, policy, stream, purpose):
        """Bind a reader without changing the group store cached for other members."""
        reader = copy(self)
        reader._policy_scope = (policy, stream, purpose)
        return reader

    def _read_scope(self):
        if hasattr(self, "_policy_scope"):
            return self._policy_scope
        root = Path(self.storage_root)
        stream = "group:" + root.name if root.parent.name == "groups" else "single"
        return SourcePolicy(root), stream, "automatic"

    def model_messages(self):
        policy, stream, purpose = self._read_scope()
        return policy.messages(self._db_path, stream, purpose, existing=self._conn)

    def contains_message(self, message_id):
        return self._conn.execute("SELECT 1 FROM messages WHERE id=?", (message_id,)).fetchone() is not None

    def message_ids_at(self, index, *, through_end=False):
        """Match the UI deletion order without copying message bodies."""
        if index < 0:
            return []
        return [row[0] for row in self._conn.execute(
            "SELECT id FROM messages ORDER BY timestamp,id LIMIT ? OFFSET ?",
            (-1 if through_end else 1, index))]

    @_model_read
    def summary_messages(self):
        return self.get_all()

    @_model_read
    def get_recent(self, n_turns: int = 20) -> List[Dict]:
        """Return recent speech with IDs and structured generation metadata.

        Respects the ID reset boundary, falling back to the legacy timestamp
        marker, without deleting visible chat history or durable evidence.
        Includes incomplete AI replies unchanged for compatibility. Memory and
        summary consumers must inspect generation_status before flattening
        content; history prompts render it separately as trusted context.
        """
        since = self._context_since_ts
        rows = self._conn.execute("""
            SELECT role, content, sender, id, agent_run_id, generation_status FROM messages
            WHERE role IN ('user', 'assistant')
              AND ((? IS NOT NULL AND id > ?) OR (? IS NULL AND (? = 0 OR timestamp >= ?)))
            ORDER BY timestamp DESC, id DESC
            LIMIT ?
        """, (self._context_after_id, self._context_after_id, self._context_after_id, since, since, n_turns * 2)).fetchall()
        rows.reverse()
        return [{"role": r[0], "content": r[1], "sender": r[2] or "",
                 "id": r[3], "agent_run_id": r[4], "generation_status": r[5]} for r in rows]

    def memory_tail_id(self) -> int:
        row = self._conn.execute("SELECT MAX(id) FROM messages").fetchone()
        return int(row[0] or 0)

    @_model_read
    def rolling_batch_after(self, after_id: int, up_to_id: int, limit: int = 256) -> List[Dict]:
        """Bounded rolling input, respecting the prompt reset rather than durable cursors."""
        rows = self._conn.execute(
            "SELECT id, role, content, sender, timestamp, generation_status FROM messages "
            "WHERE id > ? AND id <= ? AND "
            "((? IS NOT NULL AND id > ?) OR (? IS NULL AND (? = 0 OR timestamp >= ?))) ORDER BY id LIMIT ?",
            (after_id, up_to_id, self._context_after_id, self._context_after_id,
             self._context_after_id, self.context_since_ts, self.context_since_ts, limit),
        ).fetchall()
        return [dict(zip(("id", "role", "content", "sender", "timestamp", "generation_status"), row))
                for row in rows]

    @_model_read
    def rolling_range(self, first: int, last: int) -> List[Dict]:
        """Rebuild a previously admitted block even after a prompt reset."""
        rows = self._conn.execute(
            "SELECT id,role,content,sender,timestamp,generation_status FROM messages "
            "WHERE id BETWEEN ? AND ? ORDER BY id LIMIT 256", (first, last))
        return [dict(zip(("id", "role", "content", "sender", "timestamp", "generation_status"), row))
                for row in rows]

    def rolling_remaining(self, data, through: int) -> int:
        """Count extant messages, including local repairs behind the watermark."""
        covered = data.get("covered_up_to_id", 0)
        total = self.rolling_count(covered, through)
        for block in data.get("blocks", []):
            if not block["dirty"]:
                continue
            end = min(covered, through, block["last"])
            if block.get("legacy"):
                total += self.rolling_count(block["cursor"], end)
            else:
                total += self._conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE id > ? AND id <= ?",
                    (block["cursor"], end)).fetchone()[0]
        return total

    def rolling_count(self, after: int, through: int) -> int:
        cutoff = self._context_after_id
        return self._conn.execute(
            "SELECT COUNT(*) FROM messages WHERE id > ? AND id <= ? AND timestamp >= ?",
            (max(after, cutoff or 0), through, 0 if cutoff is not None else self.context_since_ts)
        ).fetchone()[0]

    def rolling_user_count(self, after_id: int, up_to_id: int, cap: int) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM messages WHERE role='user' AND id > ? AND id <= ? "
            "AND ((? IS NOT NULL AND id > ?) OR (? IS NULL AND (? = 0 OR timestamp >= ?))) LIMIT ?)",
            (after_id, up_to_id, self._context_after_id, self._context_after_id,
             self._context_after_id, self.context_since_ts, self.context_since_ts, cap),
        ).fetchone()[0]

    def extraction_backlog(self, after_id: int) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM messages WHERE id > ?", (after_id,)).fetchone()[0]

    @_model_read
    def memory_messages_after(self, after_id: int, limit: int) -> List[Dict]:
        """Durable extraction input; prompt resets do not discard pending facts."""
        rows = self._conn.execute(
            "SELECT id, role, content, sender, timestamp, generation_status FROM messages "
            "WHERE id > ? ORDER BY id LIMIT ?",
            (after_id, limit),
        ).fetchall()
        return [dict(zip(("id", "role", "content", "sender", "timestamp", "generation_status"), row))
                for row in rows]

    @_model_read
    def memory_turn_batch_after(self, after_id: int, max_user_turns: int) -> List[Dict]:
        """Read durable user turns independently of the prompt-context cutoff."""
        boundary = self._conn.execute(
            "SELECT id FROM messages WHERE id > ? AND role='user' "
            "ORDER BY id LIMIT 1 OFFSET ?",
            (after_id, max_user_turns),
        ).fetchone()
        upper = boundary[0] - 1 if boundary else self.memory_tail_id()
        rows = self._conn.execute(
            "SELECT id, role, content, sender, timestamp, generation_status FROM messages "
            "WHERE id > ? AND id <= ? ORDER BY id",
            (after_id, upper),
        ).fetchall()
        return [dict(zip(("id", "role", "content", "sender", "timestamp", "generation_status"), row))
                for row in rows]

    @_model_read
    def get_memory_source_message(self, message_id: int) -> Optional[Dict]:
        """Read a cited original even after a non-destructive context reset."""
        row = self._conn.execute(
            "SELECT id,role,content,timestamp,sender,generation_status FROM messages WHERE id=?",
            (message_id,),
        ).fetchone()
        if row is None:
            return None
        return dict(zip(("id", "role", "content", "timestamp", "sender", "generation_status"), row))

    @_model_read
    def has_memory_evidence(self, message: Dict) -> bool:
        row = self._conn.execute(
            "SELECT role, content, sender, timestamp, generation_status FROM messages WHERE id=?",
            (message["id"],),
        ).fetchone()
        expected = (*[message[key] for key in ("role", "content", "sender", "timestamp")],
                    message.get("generation_status", "completed"))
        return row is not None and tuple(row) == expected

    @_model_read
    def get_recent_with_ts(self, n_turns: int = 20) -> List[Dict]:
        """Like get_recent but each dict includes 'timestamp' for merging with group messages."""
        since = self._context_since_ts
        rows = self._conn.execute("""
            SELECT role, content, sender, timestamp, id, agent_run_id, generation_status FROM messages
            WHERE role IN ('user', 'assistant')
              AND ((? IS NOT NULL AND id > ?) OR (? IS NULL AND (? = 0 OR timestamp >= ?)))
            ORDER BY timestamp DESC, id DESC
            LIMIT ?
        """, (self._context_after_id, self._context_after_id, self._context_after_id, since, since, n_turns * 2)).fetchall()
        rows.reverse()
        return [
            {"role": r[0], "content": r[1], "sender": r[2] or "", "timestamp": r[3],
             "id": r[4], "agent_run_id": r[5], "generation_status": r[6]}
            for r in rows
        ]

    @_model_read
    def get_recent_by_sender(self, n: int = 10, sender: str = "") -> List[Dict]:
        """Return the last n messages where sender matches (e.g. 群聊按发言人召回)."""
        if not (sender and sender.strip()):
            return []
        s = sender.strip()
        rows = self._conn.execute("""
            SELECT role, content, sender, id, agent_run_id, generation_status FROM messages
            WHERE sender = ? AND role IN ('user', 'assistant')
            ORDER BY timestamp DESC, id DESC LIMIT ?
        """, (s, n)).fetchall()
        rows.reverse()
        return [{"role": r[0], "content": r[1], "sender": r[2] or "",
                 "id": r[3], "agent_run_id": r[4], "generation_status": r[5]} for r in rows]

    def get_recent_since(self, since_ts: float, limit: int = 50) -> List[Dict]:
        """Return up to `limit` messages with timestamp >= since_ts (all senders), chronological order.
        Used for 单聊合并群近期：merged_history 在短期上下文时间窗内取群消息。
        """
        items = self.get_recent_since_with_ts(since_ts, limit)
        return [{k: v for k, v in m.items() if k != "timestamp"} for m in items]

    @_model_read
    def get_recent_since_with_ts(self, since_ts: float, limit: int = 50) -> List[Dict]:
        """Like get_recent_since but each dict includes 'timestamp' for merging (单聊+群聊合并)."""
        if limit <= 0:
            return []
        rows = self._conn.execute("""
            SELECT role, content, sender, timestamp, id, agent_run_id, generation_status FROM messages
            WHERE role IN ('user', 'assistant') AND timestamp >= ?
            ORDER BY timestamp DESC, id DESC LIMIT ?
        """, (max(0.0, since_ts), max(1, limit))).fetchall()
        rows.reverse()
        return [
            {"role": r[0], "content": r[1], "sender": r[2] or "", "timestamp": r[3],
             "id": r[4], "agent_run_id": r[5], "generation_status": r[6]}
            for r in rows
        ]

    def get_all(self) -> List[Message]:
        """Return all stored messages (for history API / client sync).

        Heavy on large tables (reads everything and builds an object per row); new code should use
        SQL-level queries such as get_last / get_page_with_id / count_all instead of slicing this.
        """
        rows = self._conn.execute(
            "SELECT role, content, timestamp, sender, id, agent_run_id, generation_status FROM messages ORDER BY timestamp, id"
        ).fetchall()
        return [
            Message(role=r[0], content=r[1], timestamp=r[2], sender=r[3] or "",
                    id=r[4], agent_run_id=r[5], generation_status=r[6])
            for r in rows
        ]

    def get_all_with_id(self) -> List[Dict]:
        """Return all messages as dicts with id, role, content, timestamp, sender (for paginated history)."""
        rows = self._conn.execute(
            "SELECT id, role, content, timestamp, sender, agent_run_id, generation_status FROM messages ORDER BY timestamp, id"
        ).fetchall()
        return [
            {"id": r[0], "role": r[1], "content": r[2], "timestamp": r[3], "sender": r[4] or "",
             "agent_run_id": r[5], "generation_status": r[6]}
            for r in rows
        ]

    def count_all(self) -> int:
        """Total message count (used by the history API instead of len(get_all()))."""
        row = self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()
        return row[0] if row else 0

    def get_last(self, limit: int) -> List[Message]:
        """The last `limit` messages in chronological order; limit <= 0 is the same as get_all()."""
        if limit <= 0:
            return self.get_all()
        rows = self._conn.execute("""
            SELECT role, content, timestamp, sender, id, agent_run_id, generation_status FROM messages
            ORDER BY timestamp DESC, id DESC LIMIT ?
        """, (limit,)).fetchall()
        rows.reverse()
        return [
            Message(role=r[0], content=r[1], timestamp=r[2], sender=r[3] or "",
                    id=r[4], agent_run_id=r[5], generation_status=r[6])
            for r in rows
        ]

    def get_page_with_id(self, limit: int, offset: int = 0) -> List[Dict]:
        """Page backwards from the newest (offset=0 is the newest page); returns dicts with id, in chronological order."""
        if limit <= 0:
            return self.get_all_with_id()
        rows = self._conn.execute("""
            SELECT id, role, content, timestamp, sender, agent_run_id, generation_status FROM messages
            ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?
        """, (limit, max(0, offset))).fetchall()
        rows.reverse()
        return [
            {"id": r[0], "role": r[1], "content": r[2], "timestamp": r[3], "sender": r[4] or "",
             "agent_run_id": r[5], "generation_status": r[6]}
            for r in rows
        ]

    def has_messages_between(self, start_ts: float, end_ts: float) -> bool:
        """Whether any user/assistant message exists in [start_ts, end_ts) (used by the yesterday-summary check)."""
        row = self._conn.execute("""
            SELECT 1 FROM messages
            WHERE role IN ('user', 'assistant') AND timestamp >= ? AND timestamp < ?
            LIMIT 1
        """, (start_ts, end_ts)).fetchone()
        return row is not None

    def count_since(self, since_ts: float, cap: int = 0) -> int:
        """Number of user/assistant messages with timestamp > since_ts.

        With cap > 0, counting stops at cap, so callers that only need to know whether a threshold
        was reached don't scan the whole table.
        """
        if cap > 0:
            row = self._conn.execute("""
                SELECT COUNT(*) FROM (
                    SELECT 1 FROM messages
                    WHERE role IN ('user', 'assistant') AND timestamp > ?
                    LIMIT ?
                )
            """, (since_ts, cap)).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE role IN ('user', 'assistant') AND timestamp > ?",
                (since_ts,)
            ).fetchone()
        return row[0] if row else 0

    def search_messages(self, q: str = "", limit: int = 50,
                        offset: int = 0) -> List[Dict]:
        """Search messages by content (LIKE), newest first, paginated.

        Returns list of dicts with keys: id, role, content, timestamp.
        Empty q returns all messages (newest first).
        """
        pattern = f"%{q}%" if q else "%"
        rows = self._conn.execute("""
            SELECT id, role, content, timestamp, sender, agent_run_id, generation_status FROM messages
            WHERE content LIKE ?
            ORDER BY timestamp DESC, id DESC
            LIMIT ? OFFSET ?
        """, (pattern, limit, offset)).fetchall()
        return [
            {"id": r[0], "role": r[1], "content": r[2], "timestamp": r[3], "sender": r[4] or "",
             "agent_run_id": r[5], "generation_status": r[6]}
            for r in rows
        ]

    def delete_by_id(self, msg_id: int) -> bool:
        """Delete a single message by its SQLite row id. Returns True if deleted."""
        with self._conn:
            removed = self._conn.execute("DELETE FROM messages WHERE id = ? RETURNING timestamp", (msg_id,)).fetchone()
            if removed:
                self._changed({msg_id}, removed)
        return removed is not None

    def count_messages(self, q: str = "") -> int:
        """Count messages matching q (empty = all)."""
        pattern = f"%{q}%" if q else "%"
        row = self._conn.execute(
            "SELECT COUNT(*) FROM messages WHERE content LIKE ?", (pattern,)
        ).fetchone()
        return row[0] if row else 0

    def last_user_message_time(self, human_sender: Optional[str] = None) -> Optional[float]:
        """Return timestamp of the most recent human message, or None.
        When human_sender is set (e.g. config.user_name), match sender=human_sender OR
        (role='user' AND empty sender) so legacy rows without sender are included.
        """
        if human_sender is not None and str(human_sender).strip():
            row = self._conn.execute(
                """SELECT timestamp FROM messages
                   WHERE sender = ? OR (role = 'user' AND (sender = '' OR sender IS NULL))
                   ORDER BY timestamp DESC, id DESC LIMIT 1""",
                (human_sender.strip(),),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT timestamp FROM messages WHERE role='user' ORDER BY timestamp DESC, id DESC LIMIT 1"
            ).fetchone()
        return row[0] if row else None

    def first_message_time(self) -> Optional[float]:
        """Return timestamp of the very first stored message, or None."""
        row = self._conn.execute(
            "SELECT timestamp FROM messages ORDER BY timestamp LIMIT 1"
        ).fetchone()
        return row[0] if row else None

    def user_activity_rows(self, human_sender: str, start: float, now: float):
        """Panel aggregates only. Keep older messages in one bucket, never load their text."""
        return self._conn.execute(
            """SELECT CASE WHEN timestamp >= ? THEN date(timestamp, 'unixepoch', 'localtime')
                           ELSE '' END AS local_day,
                      MIN(timestamp), MAX(timestamp), COUNT(*),
                      SUM(timestamp >= ?), SUM(timestamp >= ?)
               FROM messages
               WHERE (sender = ? OR (role = 'user' AND (sender = '' OR sender IS NULL)))
                 AND timestamp <= ?
               GROUP BY local_day""",
            (start, now - 86400, now - 7 * 86400, human_sender.strip(), now),
        ).fetchall()

    def count_user_messages_since(self, since_ts: float, human_sender: Optional[str] = None) -> int:
        """Count human messages with timestamp >= since_ts. When human_sender set, includes
        sender=human_sender OR (role='user' AND empty sender) for legacy rows."""
        if human_sender is not None and str(human_sender).strip():
            row = self._conn.execute(
                """SELECT COUNT(*) FROM messages
                   WHERE (sender = ? OR (role = 'user' AND (sender = '' OR sender IS NULL)))
                     AND timestamp >= ?""",
                (human_sender.strip(), since_ts),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE role='user' AND timestamp >= ?",
                (since_ts,),
            ).fetchone()
        return row[0] if row else 0

    @staticmethod
    def read_user_message_timestamps(storage_root: str, since_ts: float) -> List[float]:
        """Read timestamps of human messages (role='user') with timestamp >= since_ts straight
        from an existing chat_records.db, skipping __init__'s side effects (makedirs, schema /
        JSON migration). Used to scan every profile and group cheaply; returns [] if unreadable."""
        db_path = os.path.join(storage_root, "chat_records.db")
        if not os.path.exists(db_path):
            return []
        try:
            conn = sqlite3.connect(db_path, timeout=5)
            try:
                rows = conn.execute(
                    "SELECT timestamp FROM messages WHERE role='user' AND timestamp >= ?",
                    (since_ts,),
                ).fetchall()
            finally:
                conn.close()
        except Exception as e:
            logger.debug("[ConversationStore] read_user_message_timestamps failed (%s): %s", db_path, e)
            return []
        return [float(r[0]) for r in rows]

    def total_user_messages_count(self, human_sender: Optional[str] = None) -> int:
        """Count all human messages. When human_sender set, includes sender=human_sender OR
        (role='user' AND empty sender) so legacy user messages without sender are counted."""
        if human_sender is not None and str(human_sender).strip():
            row = self._conn.execute(
                """SELECT COUNT(*) FROM messages
                   WHERE sender = ? OR (role = 'user' AND (sender = '' OR sender IS NULL))""",
                (human_sender.strip(),),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE role='user'"
            ).fetchone()
        return row[0] if row else 0

    @_model_read
    def get_recent_ai_messages(self, n: int) -> List[str]:
        """Completed assistant contents for the legacy text-only emotion reader."""
        rows = self._conn.execute(
            "SELECT content FROM messages WHERE role='assistant' AND generation_status='completed' "
            "ORDER BY timestamp DESC, id DESC LIMIT ?",
            (n,)
        ).fetchall()
        rows.reverse()
        return [r[0] for r in rows]

    @_model_read
    def get_context_start_ts(self, n_turns: int) -> float:
        """Return the timestamp of the oldest message in the effective LLM context window.

        Combines the context_since_ts hard cutoff with the n_turns rolling limit.
        Returns 0.0 if the store is empty.
        """
        since = self._context_since_ts
        row = self._conn.execute("""
            SELECT MIN(timestamp) FROM (
                SELECT timestamp FROM messages
                WHERE role IN ('user', 'assistant')
                  AND ((? IS NOT NULL AND id > ?) OR (? IS NULL AND (? = 0 OR timestamp >= ?)))
                ORDER BY timestamp DESC, id DESC
                LIMIT ?
            )
        """, (self._context_after_id, self._context_after_id, self._context_after_id, since, since, n_turns * 2)).fetchone()
        return row[0] if row and row[0] is not None else 0.0

    @property
    def context_since_ts(self) -> float:
        return self._context_since_ts
