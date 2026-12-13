"""Keep user-todo deadlines aligned with the shared dated-reminder scheduler."""
from datetime import datetime
import time


def _store(runtime):
    return getattr(runtime, "reminders", None) if runtime is not None else None


def sync_todo_reminder(runtime, session, item):
    """Schedule only pending user todos; other states remove their pending reminder."""
    reminders = _store(runtime)
    if reminders is None:
        return None
    if item.owner != "user" or item.done or item.due_date is None or item.due_date <= time.time():
        reminders.cancel_todo(session.profile_id, item.id)
        return None
    # Convert before replacing an existing schedule: invalid host times fail explicitly.
    due_at = datetime.fromtimestamp(item.due_date).astimezone().isoformat()
    return reminders.schedule_todo(session.profile_id, item.id, due_at, item.content[:128])


def cancel_todo_reminder(runtime, profile_id, todo_id):
    reminders = _store(runtime)
    if reminders is not None:
        reminders.cancel_todo(profile_id, todo_id)


def cancel_todo_reminders(runtime, profile_id, items):
    for item in items:
        cancel_todo_reminder(runtime, profile_id, item.id)
