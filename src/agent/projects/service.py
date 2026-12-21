"""Project intent is separate from the next step and from run success."""
import hashlib
import json
import os
import time
import unicodedata
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.agent.growth_store import Journal
from src.agent.growth import profile_instance
from src.tools.todo.store import TodoStore


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    op: Literal["create", "advance", "defer", "pause", "finish", "abandon"]
    title: str = Field(default="", max_length=100)
    topic: str = Field(default="", max_length=100)
    intent: str = Field(default="", max_length=400)
    step: str = Field(default="", max_length=400)
    id: str = Field(default="", max_length=64)
    version: int = Field(default=0, ge=0)
    wait_hours: int = Field(default=12, ge=1, le=720)


def _key(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


class Projects:
    def __init__(self, runtime):
        self.rt = runtime
        self.db = Journal(runtime.data_root / "growth.sqlite3", "project")
        runtime.store.project_guard = self.hidden_runs
        runtime.workspaces.projects = self

    def shared(self, pid):
        if not self.enabled(pid):
            return {}
        rows = [p for p in self.db.items(pid)
                if p["share"] and p.get("shared") == p["last_run"] and p["last_state"] == "completed"
                and p["state"] in ("active", "finished") and not p.get("inflight") and self._current(pid, p)]
        if not rows:
            return {}
        sources = self.rt.store.activity_sources(pid, profile_instance(self.rt, pid), {p["last_run"] for p in rows})
        return {p["id"]:p for p in rows if sources.get(p["last_run"], {}).get("state") == "completed"}

    def file_policy(self, pid, run_id=None):
        """Absent means ordinary. A project file requires its exact shared digest."""
        outputs = self.db.outputs(pid)
        if not outputs:
            return {}
        shared = self.shared(pid)
        worker = self.rt._runs.get(run_id)
        own = worker.project[0] if worker and worker.profile_id == pid and worker.project else None
        policy = {}
        for (item, path), (run, digest) in outputs.items():
            if item == own:
                continue
            key = os.path.normcase(path)
            expected = digest if shared.get(item, {}).get("last_run") == run else ""
            policy[key] = expected if policy.get(key, expected) == expected else ""
        return policy

    def published(self, pid, run_id, edits):
        # Capture all paths before the bounded artifact preview discards any.
        run = self.rt._runs.get(run_id)
        if run and run.profile_id == pid and run.project and edits:
            self.db.record_outputs(pid, run.project[0], run_id,
                {os.path.normcase(k):hashlib.sha256(v).hexdigest() for k,v in edits.items()})

    def hidden_runs(self, pid, runs, bound):
        instance = profile_instance(self.rt, pid)
        hidden = {r["run_id"] for r in runs if instance is None or
                  (r["profile_instance"] and r["profile_instance"] != instance)}
        owners = self.db.project_runs(pid, [r["run_id"] for r in runs])
        owners.update(bound)
        if not owners:
            return hidden
        shared = {item:p["last_run"] for item,p in self.shared(pid).items()}
        return hidden | {run for run, item in owners.items() if shared.get(item) != run}

    def enabled(self, pid):
        return self.rt.autonomy_allowed(pid) and self.rt.access_for(pid).get("projects_enabled")

    def _current(self, pid, row):
        return (row["revision"] == self.rt.store.revision(pid)
                and (not row.get("profile_instance") or row["profile_instance"] == profile_instance(self.rt, pid))
                and (not row["last_run"] or self.rt.store.is_current(row["last_run"], pid)))

    def list(self, pid):
        instance = profile_instance(self.rt, pid)
        rows = [p for p in self.db.items(pid) if not p.get("profile_instance") or p["profile_instance"] == instance]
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
                or not self.enabled(run.profile_id) or row["revision"] != run.revision
                or (row.get("profile_instance") and not self.rt.store.is_current(
                    run.id, run.profile_id, instance=row["profile_instance"]))
                or not self._current(run.profile_id, row)):
            raise ValueError("Project no longer eligible")
        if hasattr(run, "before_files"):
            run.before_files = {f["path"]:(f["size"], f["modified"])
                                for f in self.rt.workspaces.list_files(run.profile_id)}
        self.rt.store.bind_project(run.profile_id, run.id, item)
        saved = self.db.save(run.profile_id, dict(row, inflight=run.id))
        return item, saved["version"], due

    def context(self, session):
        pid = session.profile_id
        if not self.enabled(pid):
            return []
        result = []
        for row in self.list(pid):
            if row["state"] != "active" or not self._current(pid, row):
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
            if (not self._current(pid, row) or row.get("inflight") or not row["share"] or not row["last_run"] or row["state"] not in ("finished", "active")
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

    def _admit(self, db, session, revision):
        pid = session.profile_id
        if (not self.enabled(pid) or getattr(session, "retired", False)
                or revision != self.rt.store.revision(pid)):
            raise ValueError("Project source is no longer valid")
        instance = profile_instance(self.rt, pid)
        rows = [r for r in self.db.items(pid, db) if r["revision"] == revision
                and (not r.get("profile_instance") or r["profile_instance"] == instance)]
        if sum(r["state"] == "active" for r in rows) >= 4:
            raise ValueError("Pause an existing project first")
        return rows

    def create(self, session, decision, *, revision=None, cycle=None):
        pid = session.profile_id
        if (decision.op != "create" or decision.id or decision.version
                or not all(map(_key, (decision.title, decision.intent, decision.step)))):
            raise ValueError("Incomplete or ambiguous project")
        instance = profile_instance(self.rt, pid)
        if instance is None:
            raise ValueError("Invalid profile binding")
        if revision is None:
            revision = self.rt.store.revision(pid)
        source = uuid.uuid5(uuid.NAMESPACE_URL, str(cycle)).hex if cycle else ""
        todo_id = uuid.uuid4().hex
        todo = TodoStore(session.storage_root)
        added = False
        try:
            with self.db.write() as db:
                rows = self._admit(db, session, revision)
                if len(rows) >= 40:
                    raise ValueError("Project limit reached")
                for row in rows:
                    same_goal = _key(row["intent"]) == _key(decision.intent)
                    same_topic = decision.topic and _key(row.get("topic", "")) == _key(decision.topic)
                    if ((source and source == row.get("source_cycle"))
                            or _key(row["title"]) == _key(decision.title)
                            or (same_goal and (same_topic or row["state"] != "active"))):
                        raise ValueError("Project already exists")
                commitments = getattr(self.rt.app.state, "memory_commitments", None)
                if commitments and instance and any(
                        _key(t["instruction"]) == _key(decision.intent) or _key(t["title"]) == _key(decision.title)
                        for t in commitments.active(pid, instance)):
                    raise ValueError("User commitment is not a personal project")
                todo.add(decision.step, owner="ai", item_id=todo_id)
                added = True
                if (revision != self.rt.store.revision(pid) or not self.enabled(pid)
                        or instance != profile_instance(self.rt, pid)
                        or (cycle and not self.rt.autonomy.enabled(session))):
                    raise ValueError("Project revoked")
                return self.db.save(pid, dict(title=decision.title, intent=decision.intent,
                    topic=decision.topic, profile_instance=instance, source_cycle=source,
                    state="active", todo_id=todo_id,
                    share=True, files=[], last_state="new", last_run="", revision=revision,
                    next_at=0, origin="reflection"), db=db)
        except Exception:
            if added:
                todo.delete_by_id(todo_id, expected_owner="ai")
            raise

    def control(self, session, item, version, op):
        pid = session.profile_id
        if op == "resume":
            with self.db.write() as db:
                row = self.db.get(pid, item, db=db)
                self._admit(db, session, row["revision"])
                task = TodoStore(session.storage_root).get_by_id(row["todo_id"])
                if (row["state"] != "paused" or row["version"] != version or not self._current(pid, row)
                        or not task or task.owner != "ai" or task.done or row.get("inflight")):
                    raise ValueError("Cannot resume")
                return self.db.save(pid, dict(row, state="active", next_at=0), db=db)
        row = self.db.get(pid, item)
        if (row["version"] != version or (row["state"] in ("finished","abandoned") and op != "mute")
                or (row.get("profile_instance") and row["profile_instance"] != profile_instance(self.rt, pid))):
            raise ValueError("Project changed or ended")
        if op in ("mute", "unmute") and any(
                r.profile_id == pid and r.project and r.project[0] == item and not r.terminal
                for r in self.rt._runs.values()):
            raise ValueError("Wait for this step to finish")
        if op in ("mute", "unmute"):
            row["share"] = op == "unmute"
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

    async def decide(self, session, raw, cycle, offered, *, revision=None):
        plan = Decision.model_validate(raw)
        pid = session.profile_id
        if not self.enabled(pid) or not self.rt.autonomy.enabled(session):
            return
        if plan.op == "create":
            self.create(session, plan, revision=revision, cycle=cycle)
            return
        if (plan.id, plan.version) not in offered:
            raise ValueError("Unknown project")
        row = self.db.get(pid, plan.id)
        if (row["version"] != plan.version or row["state"] != "active"
                or not self._current(pid, row)):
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
            self.db.save(pid, dict(row, next_at=due), notify=False)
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
                or row["revision"] != run.revision or not self.enabled(run.profile_id)
                or not self._current(run.profile_id, row) or not self.rt.store.is_current(
                    run.id, run.profile_id, instance=profile_instance(self.rt, run.profile_id))):
            return
        paths = [a["path"] for a in run.artifacts if len(a["path"]) <= 240]
        if run.artifacts:
            hashes = {}
            for file in run.artifacts:
                path = file["path"]
                try:
                    digest = hashlib.sha256(self.rt.workspaces.read_bytes(run.profile_id, path)).hexdigest()
                except (OSError, ValueError):
                    digest = ""
                hashes[os.path.normcase(path)] = digest
            self.db.record_outputs(run.profile_id, item, run.id, hashes)
        partial = []
        if (status == "failed" and not paths and not row.get("inflight")
                and getattr(run, "origin", None) == "user" and not run.process
                and not run.worker_mount and not run.cleanup_failed and self.rt.permissions_valid(run)):
            # Direct, unmounted runs may already have changed ordinary files. Retain
            # references for review only, never publish or certify them as evidence.
            source = self.rt.store.get_run(run.id, run.profile_id)
            partial = [f["path"] for f in self.rt.workspaces.list_files(run.profile_id)
                       if source["created_at"] <= f["modified"] <= source["updated_at"] and len(f["path"]) <= 240]
        files = list(dict.fromkeys(paths + row["files"] + partial))[:12]
        row.update(inflight="", next_at=due, worked_at=time.time(), last_run=run.id, last_state=status, files=files)
        if status != "completed":
            row["state"] = "paused"
        self.db.save(run.profile_id, row)
        if paths:
            TodoStore(run.session.storage_root).update(row["todo_id"], evidence_path=paths[0],
                last_run_id=run.id, expected_owner="ai")
