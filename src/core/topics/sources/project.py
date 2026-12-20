"""Offer one recent, verified workspace change. No work is executed here."""
from src.core.topics.base import TopicCandidate, TopicMaterial, TopicSource
from src.core.topics.registry import register_topic_source


@register_topic_source
class ProjectProgress(TopicSource):
    source_id = "project"
    label = "项目进展"
    label_en = "Project progress"

    def _eligible(self, ctx):
        runtime = getattr(getattr(ctx.app, "state", None), "agent_runtime", None)
        projects = getattr(runtime, "projects", None)
        if not projects or not ctx.session or ctx.session.profile_id != ctx.profile_id:
            return
        if not projects.enabled(ctx.profile_id) or not runtime.autonomy.enabled(ctx.session):
            return
        yield from projects.shareable(ctx.session)

    def get_candidates(self, ctx):
        for row, note in self._eligible(ctx):
            if f"project:{row['last_run']}" not in ctx.recently_used:
                return [TopicCandidate(self.source_id, row["last_run"], note)]
        return []

    def resolve(self, item_id, ctx):
        for row, note in self._eligible(ctx):
            if row["last_run"] == item_id and f"project:{item_id}" not in ctx.recently_used:
                return TopicMaterial(self.source_id, item_id, note)
        return None

    def mark_used(self, item_id, ctx):
        for row, _ in self._eligible(ctx):
            if row["last_run"] == item_id:
                ctx.app.state.agent_runtime.projects.db.save(ctx.profile_id, dict(row, shared=item_id))
                break
