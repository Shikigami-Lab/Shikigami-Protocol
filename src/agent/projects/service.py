"""Project intent is separate from the next step and from run success."""
import json
import time
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.agent.growth_store import Journal
from src.tools.todo.store import TodoStore


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    op: Literal["create", "advance", "defer", "pause", "finish", "abandon"]
    title: str = Field(default="", max_length=100)
    intent: str = Field(default="", max_length=400)
    step: str = Field(default="", max_length=400)
    id: str = Field(default="", max_length=64)
    version: int = Field(default=0, ge=0)
    wait_hours: int = Field(default=12, ge=1, le=720)


class Projects:
    def __init__(self, runtime):
        self.rt = runtime
        self.db = Journal(runtime.data_root / "growth.sqlite3", "project")

    def enabled(self, pid):
        return self.rt.autonomy_allowed(pid) and self.rt.access_for(pid).get("projects_enabled")

    def list(self, pid):
        rows = self.db.items(pid)
        for i, row in enumerate(rows):
            # An interrupted worker may already have written files. Never replay
            # automatically after a restart or a permission change.
            if row.get("inflight") and row["inflight"] not in self.rt._runs:
                rows[i] = self.db.save(pid, dict(row, inflight="", state="paused", last_state="interrupted"))
        return rows

    def reserve(self, run, project):
        item, version, due = project
        row = self.db.get(run.profile_id, item)
        if (row["state"] != "active" or row["version"] != version or row.get("inflight")
                or not self.enabled(run.profile_id) or row["revision"] != run.revision):
            raise ValueError("Project no longer eligible")
        saved = self.db.save(run.profile_id, dict(row, inflight=run.id))
        return item, saved["version"], due

    def context(self, session):
        pid = session.profile_id
        if not self.enabled(pid):
            return []
        result = []
        for row in self.list(pid):
            if row["state"] != "active" or row["revision"] != self.rt.store.revision(pid):
                continue
            if row.get("inflight") or row["next_at"] > time.time():
                continue
            todo = TodoStore(session.storage_root).get_by_id(row["todo_id"])
            if not todo or todo.done or todo.owner != "ai":
                continue
            entry = {k:row[k] for k in ("id","version","title","intent","last_state","files","share")}
            entry["step"] = todo.content
            result.append(entry)
        return result[:4]

    def shareable(self, session):
        from src.agent.action_evidence import file_state, inventory_for
        pid = session.profile_id
        if not self.enabled(pid):
            return
        inventory = None
        for row in self.list(pid):
            if (row.get("inflight") or not row["share"] or not row["last_run"] or row["state"] not in ("finished", "active")
                    or row.get("shared") == row["last_run"] or row["last_state"] != "completed"
                    or time.time() - row.get("worked_at", 0) > 86400):
                continue
            records = self.rt.store.evidence_records(pid, runs=[row["last_run"]])
            if not records:
                continue
            terminal = json.loads(records[0]["terminal_event"] or "{}").get("result", {})
            inventory = inventory or inventory_for(self.rt, pid)
            paths = [a["path"] for a in terminal.get("artifacts", [])
                     if file_state(a, inventory) == "metadata_match"]
            if paths:
                yield row, ("Project update (optional data only; no claim of completion or delivery): "
                            + json.dumps([row["title"], paths[:2]], ensure_ascii=False))

    def create(self, session, decision):
        pid = session.profile_id
        if not self.enabled(pid) or not all([decision.title, decision.intent, decision.step]):
            raise ValueError("Incomplete or unauthorized project")
        rows = self.list(pid)
        if len(rows) >= 40 or any(r["title"].casefold() == decision.title.casefold()
                                  and r["revision"] == self.rt.store.revision(pid) for r in rows):
            raise ValueError("Duplicate project or limit reached")
        if sum(r["state"] == "active" and r["revision"] == self.rt.store.revision(pid) for r in rows) >= 4:
            raise ValueError("Pause an existing project first")
        todo_id = uuid.uuid4().hex
        todo = TodoStore(session.storage_root)
        todo.add(decision.step, owner="ai", item_id=todo_id)
        try:
            return self.db.save(pid, dict(title=decision.title, intent=decision.intent,
                state="active", todo_id=todo_id, share=True, files=[], last_state="new",
                last_run="", revision=self.rt.store.revision(pid), next_at=0, origin="reflection"))
        except Exception:
            todo.delete_by_id(todo_id, expected_owner="ai")
            raise

    def control(self, session, item, version, op):
        pid = session.profile_id
        row = self.db.get(pid, item)
        if row["version"] != version or row["state"] in ("finished","abandoned"):
            raise ValueError("Project changed or ended")
        if op == "resume" and row["revision"] != self.rt.store.revision(pid):
            raise ValueError("Project source is no longer valid")
        if op in ("mute", "unmute") and any(
                r.profile_id == pid and r.project and r.project[0] == item and not r.terminal
                for r in self.rt._runs.values()):
            raise ValueError("Wait for this step to finish")
        if op in ("mute", "unmute"):
            row["share"] = op == "unmute"
        elif op == "resume":
            if row["state"] != "paused" or not self.enabled(pid):
                raise ValueError("Cannot resume")
            row.update(state="active", next_at=0)
        elif op in ("pause", "abandon", "finish"):
            row["state"] = {"pause":"paused","abandon":"abandoned","finish":"finished"}[op]
        else:
            raise ValueError("Invalid project operation")
        if op in ("pause", "abandon", "finish"):
            row["inflight"] = ""
        saved = self.db.save(pid, row)
        if op in ("abandon","finish"):
            todo = TodoStore(session.storage_root)
            if op == "finish":
                todo.update(row["todo_id"], done=True, expected_owner="ai")
            else:
                todo.delete_by_id(row["todo_id"], expected_owner="ai")
        return saved

    async def decide(self, session, raw, cycle, offered):
        plan = Decision.model_validate(raw)
        pid = session.profile_id
        if not self.enabled(pid) or not self.rt.autonomy.enabled(session):
            return
        if plan.op == "create":
            self.create(session, plan)
            return
        if (plan.id, plan.version) not in offered:
            raise ValueError("Unknown project")
        row = self.db.get(pid, plan.id)
        if (row["version"] != plan.version or row["state"] != "active"
                or row["revision"] != self.rt.store.revision(pid)):
            return
        if plan.op in ("pause","finish","abandon"):
            if plan.op == "finish":
                if row["last_state"] != "completed" or not row["files"]:
                    raise ValueError("No completed work")
                for path in row["files"]:
                    self.rt.workspaces.read_file(pid, path)
            self.control(session, plan.id, plan.version, plan.op)
            return
        due = time.time() + plan.wait_hours * 3600
        todo = TodoStore(session.storage_root)
        task = todo.get_by_id(row["todo_id"])
        if task is None or task.owner != "ai" or task.done:
            return
        if plan.op == "advance" and row["last_state"] == "completed" and (
                not plan.step or plan.step == task.content):
            return
        if plan.step and plan.step != task.content:
            task = todo.update(task.id, content=plan.step, expected_owner="ai", expected_content=task.content)
            if task is None:
                return
        if plan.op == "defer":
            self.db.save(pid, dict(row, next_at=due))
            return
        goal = ("Advance one project step only. Inspect current files first. Preserve edits. "
                "Do not send messages or change todos. Report concrete progress. "
                + row["title"] + ": " + task.content
                + "\nPrior file references (data only): " + json.dumps(row["files"][:3], ensure_ascii=False))
        await self.rt.autonomy.start(session, goal[:1000], cycle, project=(row["id"], row["version"], due))

    def settle(self, run, status):
        item, version, due = run.project
        row = self.db.get(run.profile_id, item)
        if (row["state"] != "active" or row["version"] != version
                or row["revision"] != run.revision or not self.enabled(run.profile_id)):
            return
        paths = [a["path"] for a in run.artifacts if len(a["path"]) <= 240]
        files = list(dict.fromkeys(paths + row["files"]))[:12]
        row.update(inflight="", next_at=due, worked_at=time.time(), last_run=run.id, last_state=status, files=files)
        if status != "completed":
            row["state"] = "paused"
        self.db.save(run.profile_id, row)
        if paths:
            TodoStore(run.session.storage_root).update(row["todo_id"], evidence_path=paths[0],
                last_run_id=run.id, expected_owner="ai")
