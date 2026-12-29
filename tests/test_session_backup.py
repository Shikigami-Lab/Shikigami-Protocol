"""The ordinary profile backup must include committed, uncheckpointed turns."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.api.sessions import backup_session_memory
from src.core.session import Session


class SessionBackup(unittest.IsolatedAsyncioTestCase):
    async def test_open_reader_does_not_hide_the_last_turn(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(root)
        session = Session("example", "example", "Example", str(root / "example"))
        self.addCleanup(session.shutdown)
        store = session.conversation_store
        store.append("user", "north")
        store._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        with closing(sqlite3.connect(store._db_path)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM messages").fetchall()
            store.append("assistant", "south")
            (root / "example" / "notes.txt").write_bytes(b"notes")
            manager = SimpleNamespace(get_by_id=lambda _: session)
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(session_manager=manager)))
            with patch("src.api.sessions.log_backup"):
                result = await backup_session_memory(session.id, request)
            dest = Path(result["path"])
            self.assertEqual((dest / "notes.txt").read_bytes(), b"notes")
            uri = (dest / "chat_records.db").resolve().as_uri() + "?immutable=1"
            with closing(sqlite3.connect(uri, uri=True)) as saved:
                self.assertEqual(saved.execute("SELECT content FROM messages ORDER BY id").fetchall(),
                                 [("north",), ("south",)])
