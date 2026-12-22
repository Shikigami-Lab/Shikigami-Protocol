"""Exercise real group stores and rollback with a local compose provider."""
import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import test_v3_group_return as groups
from src.api import compose_assist as api
from src.memory.source_policy import group_legacy_end


class Continuation(unittest.TestCase):
    def setUp(self):
        g = self.g = groups.GroupReturn()
        self.addCleanup(g.doCleanups)
        g.setUp()
        g.t.enter()
        g.create([g.members[0], dict(g.members[1], muted=True)])
        g.open_group()

    def seed(self):
        g = self.g
        turn = g.ledger.accept(g.stream, [g.instance], "first", {})
        g.group.append("user", "shape", turn=turn)
        g.group.append("assistant", "square", sender="unit", turn=turn, speaker="unit")
        turn.finish("completed")

    def compose(self, effect=None):
        g = self.g
        session = NS(profile_id="unit", display_name="unit", conversation_store=g.t.chat,
                     storage_root=str(g.t.root), profile_instance=g.instance)
        state = g.t.app.state
        state.session_manager = NS(get_by_id=lambda pid: session)
        state.config = NS(get_active_llm_preset=lambda: "fake", user_name="reader")
        request = NS(app=g.t.app, is_disconnected=AsyncMock(return_value=False))
        body = api.ComposeAssistRequest(mode="continue", group_id=g.gid, session_id="unit",
                                        target_message_id=g.group.get_page_with_id(1)[0]["id"])
        provider = NS(chat=AsyncMock(return_value="triangle", side_effect=effect))
        with (patch.object(api, "get_provider", return_value=provider),
              patch.object(api, "preset_config_missing", return_value=False),
              patch.object(api, "ProfileLoader") as loader,
              patch.object(api, "get_effective_max_history_turns", return_value=12),
              patch.object(api, "build_messages", return_value=[]),
              patch("src.api.memory.get_or_create_manager"),
              patch.object(api.broadcast, "push", new=AsyncMock())):
            loader.return_value.load.return_value = {}
            return asyncio.run(api.compose_assist(request, body))

    def test_chain_keeps_original_audience_and_returns(self):
        self.seed()
        self.compose()
        self.compose()
        g = self.g
        g.stage()
        self.assertEqual(len(g.sources(g.instance)[g.stream].get_recent()), 4)
        self.assertFalse(g.sources("d"*32)[g.stream].get_recent())
        self.assertEqual(g.group._conn.execute("SELECT count(*) FROM v3_turns").fetchone()[0], 1)

    def test_revocation_during_generation(self):
        self.seed()
        def revoke(messages):
            with self.g.group._conn as db:
                db.execute("DELETE FROM v3_audience")
            return "triangle"
        with self.assertRaises(api.HTTPException) as caught:
            self.compose(revoke)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(len(self.g.group.get_all()), 2)

    def test_cancel_only_and_missing_turn_are_distinct(self):
        g = self.g
        g.group.append("user", "before")
        g.ledger.accept(g.stream, [g.instance], "cancel", {}).finish("cancelled")
        with g.group._conn as db:
            db.execute("DROP TABLE v3_group_boundary")
        self.assertEqual(group_legacy_end(db), 1)
        g.stage()
        with db:
            db.execute("DELETE FROM v3_turns")
        self.assertEqual(group_legacy_end(db), 0)
        self.assertFalse(groups.return_path.preview(*g.t.args)["ready"])

    def test_missing_anchor_receipt_never_calls_provider(self):
        self.seed()
        with self.g.group._conn as db:
            db.execute("DELETE FROM v3_replies")
        provider = AsyncMock(return_value="unexpected")
        with self.assertRaises(api.HTTPException) as caught:
            self.compose(provider)
        self.assertEqual(caught.exception.status_code, 409)
        provider.assert_not_awaited()

    def test_cancelled_first_attempt_preserves_only_legacy_prefix(self):
        g = self.g
        g.group.append("user", "historical")
        g.ledger.accept(g.stream, [g.instance], "cancel", {}).finish("cancelled")
        self.seed()
        with g.group._conn as db:
            db.execute("DROP TABLE v3_group_boundary")
        self.assertEqual(group_legacy_end(db), 1)
        self.assertEqual(len(g.sources(g.instance)[g.stream].get_recent()), 3)
        g.stage()
        g.group.append("assistant", "unlinked")
        self.assertEqual(group_legacy_end(db), 1)
        self.assertFalse(groups.return_path.preview(*g.t.args)["ready"])
