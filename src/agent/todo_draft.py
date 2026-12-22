"""A workspace run reads its own todo changes before publication."""
from dataclasses import replace
import time

from src.agent.workspace import _parts
from src.tools.todo.store import TodoItem, _content


class TodoDraft:
    def __init__(self, store):
        self.store = store
        self.before = {}
        self.after = {}
        self.calls = {}

    def view(self, items):
        merged = {item.id: item for item in items}
        merged.update(self.after)
        return [item for item in merged.values() if item is not None]

    def row(self, item):
        row = item.to_dict()
        if item.id in self.after:
            row["pending_publication"] = True
        return row

    def stage(self, run, name, args, key, owner, call, digest):
        if call in self.calls:
            prior, signature, result = self.calls[call]
            if (prior, signature) != (name, digest):
                raise ValueError("Conflicting todo request")
            return result
        if len(self.calls) >= 64:
            raise ValueError("Too many pending todo changes")
        for path in (getattr(args, "source_path", ""), getattr(args, "evidence_path", "")):
            if not path:
                continue
            if not run.access.get("workspace_enabled"):
                raise ValueError("Enable workspace access to link a file")
            mount = run.worker_mount
            mount.verify()
            mount.store._migration_bytes(mount.path.joinpath(*_parts(path)))

        old = self.after[key] if key in self.after else self.store.get_by_id(key)
        if name == "todo_add":
            if old:
                raise ValueError("Duplicate todo identity")
            item = TodoItem(id=key, owner=owner, content=_content(args.content), created_at=time.time(),
                            priority=args.priority, due_date=args.due_date, source_path=args.source_path,
                            last_run_id=run.id)
        else:
            if old is None or (run.origin == "reflection" and old.owner != "ai"):
                raise ValueError("Todo not available")
            item = replace(old, last_run_id=run.id)
            if name == "todo_update":
                if args.content is not None and old.content != _content(args.content):
                    item.content = _content(args.content)
                    item.progress = item.planned_for = ""
                if args.done is not None:
                    item.done = args.done
                if "due_date" in args.model_fields_set:
                    item.due_date = args.due_date
                    item.planned_for = ""
                if args.source_path is not None:
                    item = replace(item, source_path=args.source_path)
                if args.evidence_path is not None:
                    item = replace(item, evidence_path=args.evidence_path,
                                   evidence_run_id=run.id if args.evidence_path else "")

        self.before.setdefault(key, old)
        self.after[key] = None if name == "todo_delete" else item
        result = dict(ok=True, todo_id=key, owner=item.owner, done=item.done, pending_publication=True)
        self.calls[call] = name, digest, result
        return result

    def commit(self, runtime, run):
        from src.tools.todo.reminders import cancel_todo_reminder, sync_todo_reminder
        if not self.calls:
            return
        for key, item in self.after.items():
            if item is None:
                continue
            for field in ("source_path", "evidence_path"):
                path = getattr(item, field)
                if path and path != getattr(self.before[key], field, ""):
                    runtime.workspaces.read_file(run.profile_id, path)
        for call, (name, digest, _) in self.calls.items():
            claim = runtime.store.claim_action(run.id, call, name, {"arguments_sha256": digest})
            if claim["status"] != "new":
                raise ValueError("Previous todo outcome uncertain")
        self.store.commit_changes(self.before, self.after)
        for key, item in self.after.items():
            if item is None:
                cancel_todo_reminder(runtime, run.profile_id, key)
            else:
                sync_todo_reminder(runtime, run.session, item)
        for call, (_, _, result) in self.calls.items():
            receipt = {k: v for k, v in result.items() if k != "pending_publication"}
            runtime.store.complete_action(run.id, call, receipt, publish_result=True)
