"""Conversation topics drawn from authorized memories."""
import logging
from typing import Optional

from src.core.topics.base import (TopicCandidate, TopicMaterial, TopicSource,
                                  TopicSourceContext, topic_id_hash)
from src.core.topics.registry import register_topic_source

logger = logging.getLogger(__name__)


@register_topic_source
class UserLifeTopicSource(TopicSource):
    source_id = "user_life"
    label = "记忆与经历"
    label_en = "Memories and experiences"
    enabled_by_default = True
    framing_hint = "分清是谁的经历和计划，根据当下的兴趣自然分享或询问。"
    framing_hint_en = "Respect whose experience or plan it is. Share or ask naturally."

    def _facts(self, ctx: TopicSourceContext, *, resolve=False) -> list[dict]:
        mm = ctx.memory_manager
        if mm is None:
            return []
        try:
            from src.memory.v3.host import is_v3
            managed = is_v3(mm)
            if managed and ctx.profile_id != mm._profile_id:
                return []
            if managed:
                from src.memory.v3.recall import RecallView, guarded
                from src.memory.recall_service import cached_facts, _prompt_recall

                def read():
                    view = RecallView(mm, details=True, proactive=True)
                    cache = getattr(ctx.session, "_reflection_recall", None)
                    if resolve:
                        rows = [f for f in view.allowed if not f.archived and f.kind != "address"]
                    elif cache and cache[0] == view.stamp:
                        rows = cached_facts(view, cache[2])
                    else:
                        rows, _, _ = _prompt_recall(mm, view, ctx.profile, ctx.reflection_thought, "",
                                                     mm._cfg.get("max_facts_in_prompt", 8))
                    return [dict(content=f.contextual_content(), date=f.event_date, id=f.id)
                            for f in rows if f.kind != "address"]
                return guarded(mm, read, session=ctx.session, app=ctx.app) or []
            facts = mm.get_reflection_context_facts(max_count=8, user_life_only=True)
            return facts or []
        except Exception as e:
            logger.debug("[topics.user_life] 读取事实失败: %s", e)
            return []

    def get_candidates(self, ctx: TopicSourceContext) -> list[TopicCandidate]:
        out: list[TopicCandidate] = []
        for f in self._facts(ctx):
            content = (f.get("content") or "").strip()
            if not content:
                continue
            fid = topic_id_hash(f.get("id", "") + content)
            if f"user_life:{fid}" in ctx.recently_used:
                continue
            summary = content[:60] + ("…" if len(content) > 60 else "")
            out.append(TopicCandidate("user_life", fid, summary))
        return out

    def resolve(self, item_id: str, ctx: TopicSourceContext) -> Optional[TopicMaterial]:
        from src.memory.v3.host import is_v3
        if is_v3(ctx.memory_manager) and f"user_life:{item_id}" in ctx.recently_used:
            return None
        for f in self._facts(ctx, resolve=True):
            content = (f.get("content") or "").strip()
            if content and topic_id_hash(f.get("id", "") + content) == item_id:
                return TopicMaterial("user_life", item_id, content,
                                     meta={"date": f.get("date", "")})
        return None
