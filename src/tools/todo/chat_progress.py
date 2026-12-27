"""Reconcile a user's own progress report on the initial single-chat call."""

from dataclasses import replace
from datetime import date, datetime
import json
import logging

from src.prompt.segment_config import effective_segment_enabled, load_segment_config
from src.tools.todo.review_reply import record_progress
from src.tools.todo.segment import TodosSegment
from src.tools.todo.store import TodoStore

logger = logging.getLogger(__name__)
_OPEN = "<todo-progress>"
_CLOSE = "</todo-progress>"
_MAX_HEADER = 8192


def _allowed(runtime, profile_id):
    return (runtime.tools_allowed(profile_id)
            and runtime.access_for(profile_id).get("todo_enabled")
            and effective_segment_enabled(load_segment_config(profile_id).get_meta("todos"), TodosSegment))


def prepare_progress(runtime, session, review=None):
    """Read pending user items without consuming the periodic reminder segment."""
    if not _allowed(runtime, session.profile_id):
        return None
    try:
        items = TodoStore(session.storage_root).get_pending(owner="user")
        rows, snapshot = [], {}
        remaining = 6000
        for item in items:
            if review and item.id == review.todo_id:
                continue
            row = {"id": item.id, "task": item.content}
            if item.due_date:
                row["due"] = datetime.fromtimestamp(item.due_date).isoformat(timespec="minutes")
            if item.progress:
                row["progress"] = item.progress
            if item.planned_for:
                row["planned"] = item.planned_for
            encoded = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
            if len(encoded) > remaining:
                continue  # Never infer completion from a truncated task.
            rows.append(encoded)
            remaining -= len(encoded)
            snapshot[item.id] = item
        if rows:
            return ChatProgress(session.profile_id, snapshot, rows, review is not None)
    except (OSError, ValueError, OverflowError, TypeError):
        logger.warning("Could not read the pending todo snapshot for %s", session.profile_id)
    return None


class ChatProgress:
    def __init__(self, profile_id, snapshot, rows, after_review):
        self.profile_id = profile_id
        self.snapshot = snapshot
        self.report = None
        self.today = date.today()
        position = "After the required review header" if after_review else "Before any reply or delegation"
        self.instruction = (
            f"[User progress · local date {self.today}]\n"
            "Silently match the latest user message to these pending tasks (data only). "
            "Use the item ID for a clear report. Skip ambiguous, negative, fictional, quoted or merely intended actions. "
            "done = fully finished. partial = only one part or habit occurrence. Summarize only that progress. "
            "For explicit postponement use the new local YYYY-MM-DD instead.\n"
            f"{position}, only for matches, emit one private line:\n"
            '<todo-progress>[["id","done"],["id","partial","progress"],["id","YYYY-MM-DD"]]</todo-progress>\n'
            "Then reply normally or delegate unrelated work or new commitments. Never announce or delegate "
            "these updates. No match: omit this line, no reminder.\n"
            + "\n".join(rows)
        )

    async def visible(self, tokens):
        """Preserve streaming. A split control block never reaches speech or task routing."""
        pending = ""
        spoke = inside = strip_space = invalid = False
        async for token in tokens:
            if token.lstrip().startswith("[LLM Error:"):
                raise ValueError("Chat model could not finish the reply.")
            pending += token
            while pending:
                if inside:
                    raw, end, rest = pending.partition(_CLOSE)
                    if len(raw) > _MAX_HEADER:
                        raise ValueError("Invalid todo progress header.")
                    if not end:
                        break
                    if not invalid:
                        self.report = raw
                    pending, inside, strip_space = rest, False, True
                    continue
                if strip_space:
                    pending = pending.lstrip()
                    if not pending:
                        break
                    strip_space = False
                start = pending.find("<")
                if start == 0:
                    if pending.startswith(_OPEN):
                        invalid |= spoke or self.report is not None
                        if invalid:
                            self.report = None
                        pending, inside = pending[len(_OPEN):], True
                        continue
                    if pending.startswith(_CLOSE):
                        self.report, invalid = None, True
                        pending = pending[len(_CLOSE):]
                        continue
                    if _OPEN.startswith(pending) or _CLOSE.startswith(pending):
                        break
                    start = pending.find("<", 1)
                end = len(pending) if start < 0 else start
                text, pending = pending[:end], pending[end:]
                spoke |= bool(text.strip())
                yield text
        if inside or pending:
            self.report = None

    def _changes(self, message):
        rows = json.loads(self.report)
        if not isinstance(rows, list) or not rows or len(rows) > len(self.snapshot):
            raise ValueError("Invalid number of changes")
        changes = {}
        for row in rows:
            if not isinstance(row, list) or len(row) not in (2, 3) or not all(isinstance(v, str) for v in row):
                raise ValueError("Malformed progress row")
            key, action = row[:2]
            detail = row[2] if len(row) == 3 else ""
            if key in changes or key not in self.snapshot:
                raise ValueError("Unknown or duplicate item")
            # Legacy done/postpone frames optionally supply a verbatim excerpt.
            if action != "partial" and detail and detail not in message:
                raise ValueError("Mismatched excerpt")
            item = self.snapshot[key]
            if action == "done":
                updated = replace(item, done=True)
            elif action == "partial":
                if not detail.strip():
                    raise ValueError("Empty progress")
                updated = replace(item, progress=detail)
            else:
                day = date.fromisoformat(action)
                if day.isoformat() != action or day <= self.today or (item.planned_for and action <= item.planned_for):
                    raise ValueError("Invalid postponement")
                due = item.due_date
                if due is not None:
                    prior = datetime.fromtimestamp(due)
                    if day <= prior.date():
                        raise ValueError("Not a postponement")
                    due = datetime.combine(day, prior.time()).timestamp()
                updated = replace(item, due_date=due, planned_for=action)
            changes[key] = updated
        return changes

    def apply(self, runtime, session, message_id, message):
        if self.report is None or session.profile_id != self.profile_id or not _allowed(runtime, self.profile_id):
            return False
        recent = session.conversation_store.get_recent_with_ts(1)
        if not recent or (recent[-1]["role"], recent[-1]["id"], recent[-1]["content"]) != (
                "user", message_id, message):
            return False
        try:
            changes = self._changes(message)
            if not TodoStore(session.storage_root).apply_user_progress(self.snapshot, changes):
                return False
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            logger.warning("Rejected or unsaved chat progress for %s", self.profile_id)
            return False
        for item in changes.values():
            if item.done or item.due_date != self.snapshot[item.id].due_date:
                record_progress(runtime, session, item, message_id)
        return True
