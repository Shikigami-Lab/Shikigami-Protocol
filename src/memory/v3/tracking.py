"""Direct single-chat tools. Only the action comes from the model.

The caller classifies direct requests (excluding quotations and instructions
embedded in data). The host binds that decision to the entire live user turn.
"""
from contextlib import closing
from functools import partial
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from ...agent.chat_routing import confirmed_revoke
from ..source_policy import SourcePolicy
from . import host, outbox
from .visibility import _path, _permitted, _verify_stream


def direct_confirmation(text, action):
    """Compatibility shortcut for existing one-line approvals without a tool worker."""
    title, fields = action.get("title"), action.get("fields", ["note"])
    if not isinstance(fields, list) or not fields:
        return False
    parts = [title, *fields]
    if any(not isinstance(x, str) or "|" in x or x.splitlines() != [x] for x in parts):
        return False
    scope = " | ".join(parts)
    return text in ("确认委托 " + scope, "confirm-track " + scope)


class _Chat:
    def __init__(self, app, session, *, manager, profile_instance, user_text,
                 visible_ids, request_id, user_message_id):
        self.app, self.session, self.manager = app, session, manager
        self.owner = session.profile_id, profile_instance
        self.text, self.mid, self.request = user_text, user_message_id, request_id
        self.visible = (dict(visible_ids) if isinstance(visible_ids, dict) else
                        {t["id"]: t["version"] for t in visible_ids})
        self.service = app.state.memory_commitments
        self.policy = SourcePolicy(manager._storage_root, profile_instance, profile_id=session.profile_id)

    def current(self):
        m, session = self.manager, self.session
        if (host.current_manager(self.app, session) is not m or not host.is_v3(m)
                or getattr(session, "retired", False) or self.service is None
                or self.service is not self.app.state.memory_commitments
                or self.owner != (m.engine_version.profile_id, m.engine_version.profile_instance)
                or session.profile_id != self.owner[0] or not host.tracking_enabled(self.app, session)
                or m.engine_registry.inspect() != m.engine_version
                or type(self.mid) is not int or self.mid <= 0
                or type(self.request) is not str or not self.request.strip()
                or type(self.text) is not str or not self.text.strip()):
            raise PermissionError()
        path = _path(m, "single")
        if path != Path(session.conversation_store._db_path).resolve():
            raise PermissionError()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            attempt = db.execute("""SELECT a.turn_id FROM v3_attempts a JOIN v3_turns t USING(turn_id)
                JOIN v3_identity i ON i.instance=a.scope
                WHERE a.scope=? AND a.request_id=? AND t.user_id=?
                AND a.source='single' AND t.source='single' AND a.status='generating'
                AND a.ended IS NULL AND NOT EXISTS
                (SELECT 1 FROM v3_attempts b WHERE b.turn_id=a.turn_id AND b.id<a.id)""",
                (self.owner[1], self.request, self.mid)).fetchone()
        if not attempt:
            raise PermissionError()
        record = _verify_stream(m, self.policy, "single", {self.mid}).get(self.mid)
        if (not record or record[1] != "user" or record[3] or record[4] != self.text
                or record[0] < getattr(m, "v3_tracking_since", 0)
                or record[5] != (attempt[0], None)):
            raise PermissionError()
        return dict(role="user", source="single", id=self.mid, reference=f"single:{self.mid}",
                    timestamp=record[0], turn_id=attempt[0], content_hash=record[2], content=self.text)

    def task(self, key, *, created=False, stopped=False):
        tasks = self.service.list_tasks if stopped else self.service.active
        task = next((t for t in tasks(*self.owner) if t["id"] == key), None)
        version = 1 if created else self.visible.get(key)
        if (not task or type(version) is not int or task["version"] != version + int(stopped)
                or stopped and task["status"] != "revoked"):
            raise PermissionError()
        return task

    def read(self, task, *, include_targets=False):
        view = self.service.preview(*self.owner, task["id"], active_version=task["version"])
        if view["task"] != task:
            raise PermissionError()
        # No owner-only originals, provenance, imported text or unverified patches.
        sources = [[ref for patch in row["history"] for ref in patch["source_refs"]] for row in view["rows"]]
        ids = {ref["id"] for refs in sources for ref in refs
               if isinstance(ref, dict) and ref.get("source") == "single"}
        matches = {"single": _verify_stream(self.manager, self.policy, "single", ids)} if ids else {}
        rows = []
        for row, refs in zip(view["rows"], sources):
            if (not refs or any(not patch["source_refs"] for patch in row["history"])
                    or not all(isinstance(ref, dict) and _permitted(dict(ref, speaker_role="user"),
                               matches, self.owner[0]) for ref in refs)):
                continue
            rows.append(row)
        # Only authorization gaps can make this receipt incomplete.
        result = dict(rows=[r["values"] for r in rows], truncated=len(rows) != len(view["rows"]))
        if include_targets:
            result["targets"] = [dict(entry_id=r["entry_id"], expected_version=r["version"]) for r in rows]
        return result

    def update(self, task, row, action):
        work = dict(rows={"current": row}, mandates=[task], direct_chat=True)
        op = dict(op="record", commitment_id=task["id"], version=task["version"],
                  evidence=["current"], quote=action.get("fact_quote", self.text), values=action["values"])
        targets = []
        if "entry_id" in action or "expected_version" in action:
            op.update(entry_id=action["entry_id"], expected_version=action["expected_version"])
            # A standalone replacement has no row selector in the user's
            # text. Never let a model choose among multiple or hidden rows.
            view = self.read(task, include_targets=True)
            if view["truncated"] or len(view["targets"]) != 1:
                raise ValueError("ambiguous correction")
            target, = view["targets"]
            targets = [[task["id"], target["entry_id"], target["expected_version"]]]
        intent = outbox.prepare(op, work, targets=targets)
        outbox.check_statement(self.manager, work, intent)

        def admit(item):
            self.current()
            with self.manager.facts.transaction() as db:
                outbox.init(db)
                prior = outbox.previous(db, item)
                if prior is None:
                    outbox.reserve(db, item)
                return prior

        guarded = SimpleNamespace(
            active=self.service.active,
            apply=partial(self.service.apply, recheck=self.current),
            preview=partial(self.service.preview, active_version=task["version"]))
        receipt, fresh = outbox.deliver(guarded, self.manager.engine_version, work, intent, admit)
        if fresh:
            with self.manager.facts.transaction() as db:
                outbox.confirm(db, intent, receipt)

    def execute(self, action, *, via_worker=False):
        row = self.current()
        if (type(action) is not dict or action.get("explicit_user_request") is not True
                or action.get("quote", self.text) != self.text):
            raise ValueError()
        op = action["op"]
        extra = action.keys() - {"op", "quote", "explicit_user_request"}
        if op == "tracking_create":
            title = action["title"]
            if extra - {"title", "fields"} or not (via_worker or direct_confirmation(self.text, action)):
                raise ValueError()
            fields = action.get("fields", ["note"])
            spec = dict(title=title, topic=title, instruction=title, fields=fields)
            # The user's request can itself contain the first report. Use its
            # verified timestamp, not the later moment the tool finishes.
            task = self.service.create(*self.owner, spec, recheck=self.current,
                                       chat_turn=(row["turn_id"], self.mid, row["content_hash"], row["timestamp"]))
            return dict(status="created", commitment_id=task["id"], fields=task["fields"])
        key = action["commitment_id"]
        extra -= {"commitment_id"}
        if op == "tracking_stop" and not extra:
            if not confirmed_revoke(self.text, key):
                raise ValueError("unconfirmed stop")
            try:
                task = self.task(key)
            except PermissionError:
                self.task(key, stopped=True)
            else:
                self.current()
                self.service.transition(*self.owner, key, "revoke", task["version"])
            return dict(status="stopped", commitment_id=key)
        task = self.task(key)
        if op == "tracking_read" and not extra - {"include_targets"}:
            # task() already requires a visible ID, live grant and exact version.
            return dict(status="read", commitment_id=key, **self.read(
                task, include_targets=action.get("include_targets") is True))
        if op == "tracking_update" and not extra - {"values", "fact_quote", "entry_id", "expected_version"}:
            self.update(task, row, action)
            return dict(status="updated", commitment_id=key)
        raise ValueError()

    def valid(self, receipt):
        self.current()
        status = receipt["status"]
        task = self.task(receipt["commitment_id"], created=status == "created", stopped=status == "stopped")
        if status == "read":
            return receipt == dict(ok=True, status=status, commitment_id=task["id"], **self.read(
                task, include_targets="targets" in receipt))
        return status in ("created", "updated", "stopped") and receipt["ok"] is True


def execute_tracking(app, session, *, action, via_worker=False, **context):
    """Run one action and return a permission-checked internal receipt, never exception details."""
    try:
        chat = _Chat(app, session, **context)
        receipt = dict(ok=True, **chat.execute(action, via_worker=via_worker))
        if chat.valid(receipt):
            return receipt
    except PermissionError:
        pass
    except (ValueError, TypeError, KeyError):
        return dict(ok=False, status="ask")
    except Exception:
        return dict(ok=False, status="unavailable")
    return dict(ok=False, status="denied")


def tracking_receipt_valid(app, session, receipt, **context):
    """Revalidate immediately before including a successful receipt in chat."""
    try:
        return _Chat(app, session, **context).valid(receipt)
    except Exception:
        return False
