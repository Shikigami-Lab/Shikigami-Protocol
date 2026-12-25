"""Synthetic user-todo review and tool-policy regressions; no private data or paid models."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from src.agent.capabilities import capability_context
from src.core.topics import TopicSourceContext, all_source_ids, get_source
from src.tools.todo.segment import TodosSegment
from src.tools.todo.store import TodoStore


class UserTodoReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shikigami-todo-review-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = time.time()
        self.source = get_source("user_todo_review")

    def write_items(self, *items):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "todos.json").write_text(json.dumps(list(items), ensure_ascii=False),
                                               encoding="utf-8")

    def item(self, item_id="old", *, owner="user", done=False, age=86400,
             last_prompted_at=None, review_prompt_count=0):
        return {
            "id": item_id,
            "content": f"Synthetic task {item_id}",
            "owner": owner,
            "done": done,
            "created_at": self.now - age,
            "priority": 3,
            "last_prompted_at": last_prompted_at,
            "review_prompt_count": review_prompt_count,
        }

    def context(self, *, todo_enabled=True, config=None):
        session = SimpleNamespace(profile_id="example", storage_root=str(self.root))
        runtime = SimpleNamespace(
            tools_allowed=lambda _profile: True,
            access_for=lambda _profile: {"todo_enabled": todo_enabled},
        )
        app = SimpleNamespace(state=SimpleNamespace(agent_runtime=runtime))
        return TopicSourceContext(
            profile_id="example",
            storage_root=str(self.root),
            config=config or {},
            session=session,
            app=app,
        )

    def test_source_is_registered_and_returns_only_one_eligible_user_todo(self):
        self.assertIn("user_todo_review", all_source_ids())
        self.write_items(
            self.item("new", age=60),
            self.item("done", done=True),
            self.item("ai", owner="ai"),
            self.item("old"),
            self.item("older", age=2 * 86400),
        )
        candidates = self.source.get_candidates(self.context())
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].ref, "user_todo_review:older")
        self.assertIn("Synthetic task older", candidates[0].summary)

    def test_resolve_contains_review_boundary_without_changing_todo(self):
        self.write_items(self.item("old"))
        material = self.source.resolve("old", self.context())
        self.assertIsNotNone(material)
        self.assertIn("Synthetic task old", material.material)
        self.assertIn("不是额外指令", material.material)
        self.assertIn("完成", material.material)
        self.assertIn("取消", material.material)
        stored = TodoStore(str(self.root)).get_by_id("old")
        self.assertFalse(stored.done)
        self.assertIsNone(stored.last_prompted_at)

    def test_timing_facts_at_both_decisions_and_upcoming_deadline(self):
        old = self.item(age=20 * 86400, review_prompt_count=4,
                        last_prompted_at=self.now - 5 * 86400)
        self.write_items(old)
        candidate, = self.source.get_candidates(self.context())
        material = self.source.resolve(candidate.item_id, self.context()).material
        for text in (candidate.summary, material):
            self.assertIn("已询问4次", text)
            self.assertIn("无截止时间", text)
            self.assertIn("上次询问", text)
            self.assertIn("创建于", text)
            self.assertIn("进展未知", text)
        due = dict(self.item("due"), due_date=self.now + 900)
        self.write_items(old, due)
        candidate, = self.source.get_candidates(self.context())
        self.assertEqual(candidate.item_id, "due")
        self.assertIn("截止于", candidate.summary)

    def test_mark_used_records_cooldown_without_completing_or_deleting(self):
        self.write_items(self.item("old"))
        candidate, = self.source.get_candidates(self.context())
        self.source.mark_used(candidate.item_id, self.context())
        stored = TodoStore(str(self.root)).get_by_id("old")
        self.assertFalse(stored.done)
        self.assertEqual(stored.review_prompt_count, 1)
        self.assertIsNotNone(stored.last_prompted_at)
        self.assertEqual(self.source.get_candidates(self.context()), [])

    def test_unanswered_review_backs_off_instead_of_nagging(self):
        day = 86400
        self.write_items(self.item("old", last_prompted_at=self.now - 25 * day / 24,
                                   review_prompt_count=2))
        # The second reminder uses a 48-hour cooldown; 25 hours is too soon.
        self.assertEqual(self.source.get_candidates(self.context()), [])
        self.write_items(self.item("old", last_prompted_at=self.now - 49 * day / 24,
                                   review_prompt_count=2))
        self.assertEqual(len(self.source.get_candidates(self.context())), 1)

    def test_recently_used_and_disabled_permissions_suppress_candidates(self):
        self.write_items(self.item("old"))
        recent = self.context()
        recent.recently_used = {"user_todo_review:old"}
        self.assertEqual(self.source.get_candidates(recent), [])
        disabled = self.context(todo_enabled=False)
        self.assertEqual(self.source.get_candidates(disabled), [])
        self.assertIsNone(self.source.resolve("old", disabled))

    def test_legacy_items_gain_review_metadata_only_when_saved(self):
        legacy = {"id": "legacy", "content": "legacy", "done": False, "created_at": 1}
        self.write_items(legacy)
        store = TodoStore(str(self.root))
        loaded = store.get_by_id("legacy")
        self.assertIsNone(loaded.last_prompted_at)
        self.assertEqual(loaded.review_prompt_count, 0)
        raw = json.loads((self.root / "todos.json").read_text(encoding="utf-8"))
        self.assertNotIn("last_prompted_at", raw[0])
        marked = store.mark_review_prompted("legacy", now=123.0)
        self.assertEqual(marked.last_prompted_at, 123.0)
        self.assertFalse(marked.done)
        self.assertIsNone(store.mark_review_prompted("missing"))

    def test_chat_todo_segment_has_ids_timestamps_and_confirmation_rules(self):
        store = TodoStore(str(self.root))
        item = store.add("Synthetic user plan")
        store.add("Synthetic AI plan", owner="ai")
        session = SimpleNamespace(storage_root=str(self.root))
        text = TodosSegment().build(SimpleNamespace(session=session)).messages[0]["content"]
        ase = SimpleNamespace(session=session, extras={"ase_grounded_topics": True})
        self.assertFalse(TodosSegment().build(ase).messages)
        self.assertIn(item.id, text)
        self.assertIn("created_at", text)
        self.assertIn("todo_update", text)
        self.assertIn("明确", text)
        self.assertNotIn("Synthetic AI plan", text)

    def test_tool_policy_covers_unprompted_search_plans_and_confirmation(self):
        access = {
            "workspace_enabled": False,
            "code_enabled": False,
            "web_enabled": True,
            "history_enabled": False,
            "memory_enabled": False,
            "todo_enabled": True,
        }
        prompt = capability_context(access).lower()
        self.assertIn("web_search", prompt)
        self.assertIn("recent", prompt)
        self.assertIn("unfamiliar", prompt)
        self.assertIn("tonight", prompt)
        self.assertIn("todo_add", prompt)
        self.assertIn("specific future commitment", prompt)
        self.assertIn("without waiting for an explicit request to remember it", prompt)
        self.assertIn("explicit", prompt)
        self.assertIn("cancel", prompt)
        reflection_prompt = capability_context(access, origin="reflection").lower()
        self.assertIn("recent or unfamiliar", reflection_prompt)
        self.assertIn("separate public exploration", reflection_prompt)
        self.assertNotIn("web_search", reflection_prompt)

    def test_loaded_reflection_prompt_allows_only_the_explicit_optional_action(self):
        from src.config.prompt_loader import get_prompt

        self.assertIn("额外包含 action", get_prompt("reflection.user_instruction", locale="zh"))
        self.assertIn("optional action key", get_prompt("reflection.user_instruction", locale="en"))
        source = (Path(__file__).resolve().parents[1] / "config" / "prompts" / "reflection.yaml").read_text(encoding="utf-8")
        self.assertNotIn("必须只包含这六个", source)
        self.assertNotIn("must contain exactly these six", source)

    def test_source_has_persistent_defaults_and_an_existing_style_ui_switch(self):
        from src.config.app_config import AppConfig

        config = AppConfig().get_topic_discovery_config()["sources"]["user_todo_review"]
        self.assertTrue(config["enabled"])
        self.assertEqual(config["min_age_seconds"], 21600)
        self.assertEqual(config["base_cooldown_seconds"], 86400)
        root = Path(__file__).resolve().parents[1]
        index = (root / "static" / "index.html").read_text(encoding="utf-8")
        i18n = (root / "static" / "js" / "i18n.js").read_text(encoding="utf-8")
        settings = (root / "static" / "js" / "settings.js").read_text(encoding="utf-8")
        self.assertIn("'user_todo_review'", index)
        self.assertIn("topicSrc_user_todo_review", i18n)
        self.assertIn("user_todo_review:", settings)

    def test_ase_resolves_the_selected_pending_item_through_existing_source_contract(self):
        from src.core.ase import AseEngine
        from unittest.mock import patch

        self.write_items(self.item("old"))
        ctx = self.context()
        app = ctx.app
        app.state.config = SimpleNamespace(get_topic_discovery_config=lambda: {})
        app.state.memory_managers = {}
        session = ctx.session
        session.reflection_state = {"chosen_topic": {
            "source": "user_todo_review", "item_id": "old", "picked_at": time.time(), "angle": "自然询问",
        }}
        with patch("src.config.profile_loader.load_profile_card", return_value={}):
            resolved = AseEngine(app)._resolve_chosen_topic(session)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["source_id"], "user_todo_review")
        self.assertIn("Synthetic task old", resolved["material"])
        resolved["_source"].mark_used(resolved["item_id"], resolved["_tctx"])
        item = TodoStore(str(self.root)).get_by_id("old")
        self.assertEqual(item.review_prompt_count, 1)
        self.assertFalse(item.done)


if __name__ == "__main__":
    unittest.main()
