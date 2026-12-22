"""Resolve tool grants for prompt construction and replay of past calls."""
from src.agent.capabilities import business_tools, native_tools


def allowed(runtime, profile, origin):
    # Passive reflection may already read authorized chat context. This
    # permission never admits a worker or grants a mutation.
    if origin == "reflection_context":
        return runtime.tools_allowed(profile) or runtime.autonomy_allowed(profile)
    if origin in ("reflection", "proactive"):
        return runtime.autonomy_allowed(profile)
    return origin == "user" and runtime.tools_allowed(profile)


def filter_record(record, access, *, timers=False):
    if not record:
        return record
    names = set(business_tools(access)) | set(native_tools(access))
    # Nested task records can themselves contain results from revoked tools.
    names.difference_update({"task_context", "task_search"})
    if not access.get("workspace_enabled"):
        # Free-text previews may embed source and evidence paths. Keep
        # content-free mutation receipts, but suppress the raw previews.
        names.discard("todo_list")
    if timers:
        names.update(("timer_create", "timer_cancel", "timer_schedule", "timer_list", "timer_daily_report"))

    def name(row):
        return str(row.get("tool_name") or "").removeprefix("mcp__shikigami__")

    calls = {}
    events = []
    for event in record["events"]:
        key = event.get("call_id")
        if not key:
            continue
        if event["type"] == "tool_call":
            calls[key] = name(event)
        if calls.get(key) in names and (not name(event) or name(event) == calls[key]):
            events.append(event)
    actions = [row for row in record["actions"] if name(row) in names]
    if not access.get("workspace_enabled"):
        events = [row for row in events if not calls[row["call_id"]].startswith("todo_")]
    return dict(record, events=events, actions=actions,
                events_truncated=record.get("events_truncated", False) or len(events) != len(record["events"]),
                actions_truncated=record.get("actions_truncated", False) or len(actions) != len(record["actions"]))


def run_access(runtime, profile, origin, *, scheduled=False):
    """Restrict the grant before building any history or worker envelope."""
    access = dict(runtime.access_for(profile))
    if origin == "proactive":
        return {k: k == "web_enabled" and v for k, v in access.items()}
    if origin == "reflection" and not scheduled:
        # Private reflection uses a separate public-only worker for research.
        access["web_enabled"] = False
    return access
