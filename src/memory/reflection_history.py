"""Private, per-profile thought history. Never insert thoughts into conversation history."""
from contextlib import closing
from pathlib import Path
import sqlite3

from src.memory.extraction_batches import memory_source_excerpt

SOURCE = "reflection"
MAX_THOUGHTS = 64
MAX_CHARS = 6000


class ReflectionHistory:
    def __init__(self, storage_root):
        self.path = Path(storage_root) / "reflection_history.db"

    def append(self, thought, timestamp):
        text = thought.strip()
        if not text:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS thoughts(
                id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp REAL NOT NULL,
                content TEXT NOT NULL, UNIQUE(timestamp,content))""")
            db.execute("INSERT OR IGNORE INTO thoughts(timestamp,content) VALUES(?,?)",
                       (timestamp, text))

    def _rows(self, after, limit):
        if not self.path.exists():
            return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            return [dict(source=SOURCE, id=i, role="assistant", content=text, timestamp=ts)
                    for i, ts, text in db.execute(
                        "SELECT id,timestamp,content FROM thoughts WHERE id>? ORDER BY id LIMIT ?",
                        (after, limit))]

    def pending(self, after):
        result, size = [], 0
        for row in self._rows(after, MAX_THOUGHTS):
            if result and size + len(row["content"]) > MAX_CHARS:
                break
            result.append(row)
            size += len(row["content"])
        return result

    def backlog(self, after):
        if not self.path.exists():
            return 0
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT COUNT(*) FROM thoughts WHERE id>?", (after,)).fetchone()[0]

    def get_memory_source_message(self, message_id):
        rows = self._rows(message_id - 1, 1)
        return rows[0] if rows and rows[0]["id"] == message_id else None

    def matches(self, rows):
        if not rows:
            return True
        current = self._rows(rows[0]["id"] - 1, len(rows))
        return len(current) == len(rows) and all(
            live["id"] == row["id"] and memory_source_excerpt(live, row) is not None
            and live["content"] == row["content"] for live, row in zip(current, rows)
        )


def sources_current(stores, rows):
    """Validate the entire thought prefix in one DB read, separately from chat."""
    thoughts = [r for r in rows if r["source"] == SOURCE]
    return ((not thoughts or stores[SOURCE].matches(thoughts))
            and all(stores[r["source"]].has_memory_evidence(r) for r in rows if r["source"] != SOURCE))
