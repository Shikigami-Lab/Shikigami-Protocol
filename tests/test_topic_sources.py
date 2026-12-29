import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.commands.topic_cmds import handle_topic
from src.config.app_config import AppConfig
from src.core.topics import TopicSourceContext, all_source_ids, get_enabled_sources, get_source
from src.core.topics.sources.random_api import _BUILTIN_POOLS, _builtin_pool


class TopicSourceTests(unittest.IsolatedAsyncioTestCase):
    def test_chat_pipeline_loads_weather_without_the_retired_trend_segment(self):
        from src.prompt.pipeline import get_registered

        segment_ids = {segment.segment_id for segment in get_registered()}
        self.assertIn("weather", segment_ids)
        self.assertNotIn("trend_awareness", segment_ids)

    def test_web_research_candidates_are_opt_in_and_require_evidence(self):
        self.assertNotIn("trend", all_source_ids())
        self.assertNotIn("web_research", {s.source_id for s in get_enabled_sources({})})
        enabled = get_enabled_sources({"sources": {"trend": {"enabled": True}, "web_research": {"enabled": True}}})
        self.assertIn("web_research", {source.source_id for source in enabled})
        self.assertFalse(get_source("web_research").get_candidates(TopicSourceContext("sample", "")))

    async def test_manual_life_topic_honors_the_existing_source_setting(self):
        with tempfile.TemporaryDirectory() as root, patch("src.config.profile_loader.PROFILES_DIR", root):
            session = SimpleNamespace(profile_id="example", storage_root=root)
            fact = "Synthetic fact for the manual command."
            memory = SimpleNamespace(get_reflection_context_facts=lambda **kwargs: [{"content": fact}])
            config = AppConfig()
            app = SimpleNamespace(state=SimpleNamespace(config=config, memory_managers={"example": memory}))
            self.assertIn(fact, (await handle_topic("life", "", session, app)).context_for_llm)
            config.topic_discovery = {"sources": {"user_life": {"enabled": False}}}
            self.assertNotIn(fact, (await handle_topic("life", "", session, app)).context_for_llm)

    def test_old_http_settings_and_cached_items_do_not_supply_random_topics(self):
        with tempfile.TemporaryDirectory() as root:
            cache = Path(root) / "topic_random_cache.json"
            old_entry = {"text": "Externally acquired topic", "fetched_at": 1}
            cache.write_text(json.dumps({"items": {"old": old_entry}}), encoding="utf-8")
            ctx = TopicSourceContext("example", root, config={"sources": {"random_api": {
                "enabled": True, "mode": "http", "http_url": "https://old.invalid", "builtin_pool": "trivia",
            }}})
            source = get_source("random_api")
            self.assertIsNone(source.resolve("old", ctx))
            candidate, = source.get_candidates(ctx)
            material = source.resolve(candidate.item_id, ctx)
            self.assertIn("。", material.material)
            source.mark_used(candidate.item_id, ctx)
            next_candidate, = source.get_candidates(ctx)
            self.assertNotEqual(material.material, source.resolve(next_candidate.item_id, ctx).material)
            self.assertEqual(old_entry, json.loads(cache.read_text(encoding="utf-8"))["items"]["old"])

    def test_random_topic_language_follows_reflection_and_rejects_old_language_cache(self):
        from src.prompt.base import ReflectionBuildContext
        from src.prompt.segments.reflection.topic_candidates import ReflectionTopicCandidatesSegment

        source = get_source("random_api")
        config = {"sources": {sid: {"enabled": sid == "random_api"} for sid in all_source_ids()}}
        settings = config["sources"]["random_api"]
        with tempfile.TemporaryDirectory() as root, patch(
                "src.prompt.segments.reflection.topic_candidates.get_project_root", return_value=root):
            path = Path(root) / "profiles" / "example"
            path.mkdir(parents=True)
            ctx = TopicSourceContext("example", str(path), config=config)
            prior = source.get_candidates(ctx)[0]
            ctx.locale = "en"
            self.assertIsNone(source.resolve(prior.item_id, ctx))
            for name, chinese in _BUILTIN_POOLS.items():
                settings["builtin_pool"] = name
                english = _builtin_pool(ctx)
                self.assertEqual(len(chinese), len(set(english)))
                self.assertTrue(set(chinese).isdisjoint(english))
            settings["builtin_pool"] = "all"
            build = ReflectionBuildContext("example", {}, [], None, None, 0, "", "", None, None, [],
                                           None, None, locale="en", topic_discovery_cfg=config)
            segment = ReflectionTopicCandidatesSegment()
            result = segment.build(build)
            candidate = build.topic_candidates[0]
            text = source.resolve(candidate.item_id, ctx).material
            self.assertIn(text, _builtin_pool(ctx))
            self.assertIn(text, result.messages[0]["content"])
            ctx.locale = "zh"
            self.assertIsNone(source.resolve(candidate.item_id, ctx))
            self.assertIsNotNone(source.resolve(prior.item_id, ctx))
            settings["enabled"] = False
            self.assertFalse(segment.build(build).messages)

    def test_all_random_topics_draw_from_every_local_pool(self):
        topics = {text for pool in _BUILTIN_POOLS.values() for text in pool}
        with tempfile.TemporaryDirectory() as root, patch("src.core.topics.sources.random_api.random.choice") as choose:
            ctx = TopicSourceContext("example", root, config={"sources": {"random_api": {"builtin_pool": "all"}}})
            source = get_source("random_api")
            trivia = _BUILTIN_POOLS["trivia"][0]
            choose.return_value = trivia
            candidate, = source.get_candidates(ctx)
            self.assertEqual(topics, set(choose.call_args.args[0]))
            self.assertEqual(trivia, source.resolve(candidate.item_id, ctx).material)

            source.mark_used(candidate.item_id, ctx)
            choose.return_value = _BUILTIN_POOLS["would_you_rather"][0]
            candidate, = source.get_candidates(ctx)
            self.assertEqual(topics - {trivia}, set(choose.call_args.args[0]))
            self.assertEqual(choose.return_value, source.resolve(candidate.item_id, ctx).material)
