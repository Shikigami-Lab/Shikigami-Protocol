"""Collapse explicit continuations and compare historical artifacts with live metadata."""
from src.agent.action_evidence import inventory_for, file_state


def lineage(records):
    roots = {}
    for row in reversed(records):  # parents were created before their children
        key = row["run_id"]
        roots[key] = roots.get(row.get("parent_run_id"), key)
    return roots


def recall(runtime, session, args, *, include_artifacts):
    from src.agent.task_search import search_tasks
    result = search_tasks(runtime.store, session, args, include_artifacts=include_artifacts)
    if include_artifacts and any(row["artifacts"] for row in result["matches"]):
        try:
            inv = inventory_for(runtime, session.profile_id)
        except (ValueError, OSError):
            inv = None
        for row in result["matches"]:
            row["file_states"] = {
                file["path"]: file_state(file, inv) if inv else "unknown" for file in row["artifacts"]
            }
    return result
