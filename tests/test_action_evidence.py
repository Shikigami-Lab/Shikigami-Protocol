"""Synthetic action projections, replay boundaries and routing contracts."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.agent.chat_routing import WORKSPACE_HANDOFF, dispatch_instruction
from src.agent.link_store import LinkStore
from src.core.reflection import _action_evidence, _attach_action_evidence
from src.prompt.segments.proactive_activity import ProactiveActivitySegment


class ActivityTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = LinkStore(Path(root.name) / "tasks.db")
        self.addCleanup(self.store.close)
        self.access = dict(history_enabled=True, workspace_enabled=True)
        self.runtime = SimpleNamespace(store=self.store, tools_allowed=lambda pid: True,
                                       access_for=lambda pid: self.access)
        self.ctx = SimpleNamespace(session=SimpleNamespace(profile_id="sample"),
                                   extras={"app": SimpleNamespace(state=SimpleNamespace(agent_runtime=self.runtime)),
                                           "include_workspace_catalog": True})

    def finish(self, rid, profile="sample", state="completed", origin="reflection", paths=()):
        self.store.begin_run(rid, profile, rid, origin=origin)
        self.store.append_event(rid, {"type": "tool_call", "tool_name": "edit",
                                      "result": {"arguments": {"label": "never-copy-arguments"}}})
        self.store.append_event(rid, {"type": "status", "result": {
            "terminal_type": state, "artifacts": [{"path": p} for p in paths]}})
        self.store.finish_run(rid, state, publish_result=True,
                              outcome={"summary": "model note " + rid + " {{char}}"})

    def activity(self):
        return "".join(m["content"] for m in ProactiveActivitySegment().build(self.ctx).messages)

    def test_receipt_survives_ack_and_does_not_repeat_notifications(self):
        self.finish("one", paths=["samples/palette.svg"])
        self.store.acknowledge_results([r["id"] for r in self.store.peek_results("sample")])
        for text in (self.activity(), _action_evidence(self.runtime, "sample")):
            self.assertIn("samples/palette.svg", text)
            self.assertIn('"edit": 1', text)
            self.assertNotIn("never-copy-arguments", text)
            self.assertNotIn("{{char}}", text)
            self.assertIn("model note one", text)
        self.assertEqual(self.store.peek_results("sample"), [])

    def test_edited_context_and_foreign_runs_do_not_reappear(self):
        self.finish("old", paths=["old.csv"])
        self.finish("other", profile="other", paths=["foreign.csv"])
        self.store.invalidate("sample")
        self.assertEqual(self.activity(), "")
        self.finish("fresh", paths=["new.csv"])
        self.assertIn("new.csv", self.activity())
        self.assertNotIn("old.csv", self.activity())
        self.assertNotIn("foreign.csv", self.activity())

    def test_permissions_and_group_boundaries(self):
        self.finish("one", paths=["scores.txt"])
        for key in self.access:
            with patch.dict(self.access, {key: False}):
                for text in (self.activity(), _action_evidence(self.runtime, "sample")):
                    self.assertNotIn("scores.txt", text)
                    self.assertNotIn("model note", text)
        for extra in ({"group_reply_as_sender": "A"}, {"current_group_id": "room"}):
            with patch.dict(self.ctx.extras, extra):
                self.assertEqual(self.activity(), "")
        self.ctx.extras["include_workspace_catalog"] = False
        self.assertNotIn("scores.txt", self.activity())
        self.runtime.tools_allowed = lambda pid: False
        self.assertEqual(self.activity(), "")

    def test_user_action_and_partial_work_are_not_autonomous_success(self):
        self.finish("manual", origin="user", paths=["manual.txt"])
        self.assertEqual(self.activity(), "")
        self.assertIn("manual.txt", _action_evidence(self.runtime, "sample"))
        for state in ("failed", "cancelled"):
            self.finish(state, state=state, paths=["partial.svg"])
        text = self.activity()
        self.assertNotIn("model note", text)
        self.assertIn("partial.svg", text)
        self.assertNotIn("已完成", text)

    def test_empty_activity_and_optional_workspace_routing(self):
        self.assertEqual(self.activity(), "")
        self.assertIn("not proof", _action_evidence(self.runtime, "sample"))
        self.assertNotIn("[Workspace decisions", dispatch_instruction(True))
        rules = WORKSPACE_HANDOFF
        self.assertIn("[Workspace decisions", rules)
        self.assertIn("不写文件", rules)
        self.assertNotIn("history_search", rules)

    def test_old_attempt_is_not_evidence_for_a_later_request(self):
        self.finish("old", paths=["track.wav"])
        for source, run_id, unlinked in (("single", None, True), ("group", None, False),
                                          ("single", "linked", False)):
            with self.subTest(source=source, run=run_id):
                messages = [{"role": "system", "content": "base"}, {"role": "user", "content": "reflect"}]
                recent = [dict(role="assistant", content="I finished the mix.", source=source,
                               agent_run_id=run_id)]
                _attach_action_evidence(messages, self.runtime, "sample", 4000000000, "en", recent)
                self.assertEqual("no linked tool execution" in messages[0]["content"], unlinked)
                self.assertIn("finished_before", messages[0]["content"])
                self.assertIn("track.wav", messages[0]["content"])
                self.assertIn("not proof", messages[0]["content"])
                self.assertNotIn("I finished", messages[0]["content"])
                self.assertIn("partial work", messages[1]["content"])

    def test_tool_segment_only_opts_in_for_live_workspace_routing(self):
        from src.prompt.segments.tool_capability import ToolCapabilitySegment
        from src.agent.capabilities import capabilities
        self.runtime.timer_allowed = lambda pid: False
        self.runtime.autonomy_allowed = lambda pid: True
        for extra, enabled in (({}, True), ({"conversation_only": True}, False),
                               ({"agent_origin": "reflection"}, False),
                               ({"continue_run_id": True}, False)):
            for allowed in (True, False):
                with self.subTest(extra=extra, allowed=allowed):
                    self.runtime.access_for = lambda pid: capabilities({"workspace_enabled": allowed}, {})
                    ctx = SimpleNamespace(session=self.ctx.session, user_msg="ok",
                                          extras={**self.ctx.extras, "include_tool_capability": True, **extra})
                    ToolCapabilitySegment().build(ctx)
                    self.assertEqual(bool(ctx.extras.get("workspace_handoff")), enabled and allowed)

    def test_bounded_reports(self):
        for i in range(8):
            self.finish(f"s{i}", paths=[f"file{i}.txt"])
        text = self.activity()
        self.assertEqual(text.count("model note"), 2)
        self.assertEqual(text.count('"changed_files"'), 5)
        self.assertNotIn("file0", text)
