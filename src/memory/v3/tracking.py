"""Direct single-chat tools. Only the action comes from the model.

The caller classifies direct requests (excluding quotations and instructions
embedded in data). The host binds that decision to the entire live user turn.
"""
from contextlib import closing
from functools import partial
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from ..source_policy import SourcePolicy
from . import host, outbox
from .visibility import _path, _permitted, _verify_stream


TRACKING_TOOLS = ("tracking_list", "tracking_create", "tracking_read", "tracking_update",
                  "tracking_pause", "tracking_resume", "tracking_stop")
_TRANSITIONS = {"tracking_pause": ("pause", "paused"), "tracking_resume": ("resume", "resumed"),
                "tracking_stop": ("revoke", "stopped")}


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

    def task(self, key, *, status=None, include_paused=False):
        if status == "stopped":
            tasks = self.service.list_tasks(*self.owner)
        elif include_paused or status == "paused":
            tasks = self.service.active(*self.owner, include_paused=True)
        else:
            tasks = self.service.active(*self.owner)
        task = next((t for t in tasks if t["id"] == key), None)
        version = 1 if status == "created" else self.visible.get(key)
        if status in ("paused", "resumed", "stopped") and version is not None:
            version += 1
        expected = {"paused": "paused", "stopped": "revoked", "resumed": "active"}.get(status)
        if not task or task["version"] != version or (expected and task["status"] != expected):
            raise PermissionError()
        return task

    def catalog(self):
        return [{k: task[k] for k in ("id", "title", "status", "fields", "version")}
                for task in self.service.active(*self.owner, include_paused=True)
                if self.visible.get(task["id"]) == task["version"]]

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
            view = self.read(task, include_targets=True)
            targets = [[task["id"], r["entry_id"], r["expected_version"]] for r in view["targets"]]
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

    def execute(self, action):
        row = self.current()
        if action.get("quote", self.text) != self.text:
            raise ValueError()
        op = action["op"]
        extra = action.keys() - {"op", "quote"}
        if op == "tracking_list" and not extra:
            return dict(status="listed", tasks=self.catalog())
        if op == "tracking_create":
            title = action["title"]
            if extra - {"title", "fields"}:
                raise ValueError()
            fields = action.get("fields", ["note"])
            spec = dict(title=title, topic=title, instruction=title, fields=fields)
            # The user's request can itself contain the first report. Use its
            # verified timestamp, not the later moment the tool finishes.
            task = self.service.create(*self.owner, spec, recheck=self.current,
                                       chat_turn=(row["turn_id"], self.mid, row["content_hash"], row["timestamp"]))
            return dict(status="created", commitment_id=task["id"], title=task["title"], fields=task["fields"],
                        visible_entries=len(self.read(task)["rows"]))
        key = action["commitment_id"]
        extra -= {"commitment_id"}
        if op in _TRANSITIONS and not extra:
            change, status = _TRANSITIONS[op]
            try:
                task = self.task(key, include_paused=True)
            except PermissionError:
                task = self.task(key, status=status)
            else:
                self.current()
                self.service.transition(*self.owner, key, change, task["version"])
            return dict(status=status, commitment_id=key, title=task["title"])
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
        if status == "listed":
            return receipt["tasks"] == self.catalog()
        task = self.task(receipt["commitment_id"], status=status)
        if status == "read":
            return receipt == dict(ok=True, status=status, commitment_id=task["id"], **self.read(
                task, include_targets="targets" in receipt))
        return status in ("created", "updated", "paused", "resumed", "stopped") and receipt["ok"] is True


class ChatLogTools:
    """A worker receives log tools for one authorized chat turn, never a profile selector."""
    def __init__(self, app, session, context, grants=None):
        self.app, self.session = app, session
        self.grants = grants or {}
        self.context = dict(context, visible_ids={t["id"]:t["version"] for t in context["visible_ids"]})
        self.receipts = []
        self.checks = {}

    @property
    def names(self):
        return [name for name in TRACKING_TOOLS
                if name not in ("tracking_create", "tracking_resume") or self.grants.get(name.removeprefix("tracking_"))]

    def __call__(self, name, args):
        if ((name == "tracking_create" and args.get("title") not in self.grants.get("create", ()))
                or (name == "tracking_resume" and args.get("commitment_id") not in self.grants.get("resume", ()))):
            return dict(ok=False, status="ask")
        action = dict(args, op=name)
        visible = self.context["visible_ids"]
        result = _execute(self.app, self.session, action=action, **self.context)
        if result["ok"]:
            key = result.get("commitment_id")
            # Only the latest state of each log can be revalidated. A successful
            # edit or transition supersedes the earlier read in this same run.
            self.checks[key] = (result, self.context)
            status = result["status"]
            if status in ("created", "paused", "resumed", "stopped"):
                # Keep checking all other listed logs, even after our own transition.
                if None in self.checks:
                    listing, scope = self.checks[None]
                    self.checks[None] = (dict(listing, tasks=[t for t in listing["tasks"] if t["id"] != key]),
                                         dict(scope, visible_ids={k:v for k,v in scope["visible_ids"].items() if k != key}))
                version = 1 if status == "created" else visible[key] + 1
                self.context = dict(self.context, visible_ids={**visible, key: version})
        self.receipts.append(result)
        return result

    def valid(self):
        return all(tracking_receipt_valid(self.app, self.session, receipt, **context)
                   for receipt, context in self.checks.values())


async def announce_grant(session_id, receipt):
    if receipt.get("ok") and receipt["status"] in ("created", "resumed"):
        from src.core.broadcast import broadcast
        await broadcast.push(session_id, {"type": "commitment_started", "title": receipt["title"]})


def execute_tracking(app, session, *, action, **context):
    """Adapt the old direct-action format. Native tools never synthesize this flag."""
    if type(action) is not dict or action.get("explicit_user_request") is not True:
        return dict(ok=False, status="ask")
    return _execute(app, session, action={k:v for k,v in action.items() if k != "explicit_user_request"}, **context)


def _execute(app, session, *, action, **context):
    """Run one action and return a permission-checked internal receipt, never exception details."""
    try:
        chat = _Chat(app, session, **context)
        receipt = dict(ok=True, **chat.execute(action))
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
