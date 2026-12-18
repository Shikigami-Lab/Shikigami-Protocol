import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from src.memory.conversation_store import ConversationStore
from src.memory.merged_history import panel_user_activity


class PanelActivityTests(unittest.TestCase):
    def store(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = ConversationStore(directory.name)
        self.addCleanup(store.close)
        return store

    def test_local_days_rolling_windows_and_named_group_members(self):
        single, group = self.store(), self.store()
        now = datetime(2024, 2, 4, 12).timestamp()
        with patch("time.time", side_effect=[now - 8*86400, now - 7*86400, now - 86400,
                                             now - 10, now, now, now, now + 100]):
            single.append("user", "A")
            single.append("user", "B", "Member")
            group.append("user", "C", "Member")
            group.append("user", "D")
            single.append("user", "E")
            group.append("assistant", "F", "Bot")
            group.append("user", "G", "Guest")
            single.append("user", "H")
        groups = SimpleNamespace(get_group_ids_for_profile=lambda pid: [1, 2],
                                 get_conversation_store=lambda gid: group if gid == 1 else None)
        with patch("time.time", return_value=now):
            data = panel_user_activity("one", single, groups, "Member")
        self.assertTrue(data["partial"])
        self.assertEqual(data["first_user_ts"], now - 8*86400)
        self.assertEqual(data["last_user_ts"], now)
        self.assertEqual((data["direct_count"], data["group_count"], data["total_count"]), (3, 2, 5))
        self.assertEqual((data["count_today"], data["count_24h"], data["count_7d"]), (2, 3, 4))
        self.assertEqual([d["count"] for d in data["daily"]], [0, 0, 0, 0, 0, 1, 2])
        self.assertEqual(data["daily"][0]["date"], "2024-01-29")
        self.assertEqual(data["daily"][-1]["date"], "2024-02-04")

    def test_empty_history_has_no_first_or_last_and_zero_counts(self):
        data = panel_user_activity("two", self.store(), None, "Member")
        self.assertIsNone(data["first_user_ts"])
        self.assertIsNone(data["last_user_ts"])
        self.assertFalse(data["partial"])
        self.assertEqual(data["total_count"], 0)
        self.assertEqual([d["count"] for d in data["daily"]], [0]*7)
