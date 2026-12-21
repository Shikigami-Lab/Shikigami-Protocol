"""Text methods proposed from completed work, with independent application receipts."""
import hashlib
import time
import uuid

from pydantic import BaseModel, ConfigDict, Field

from src.agent.growth_store import Journal
from src.agent.growth import profile_instance


class Method(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    title: str = Field(min_length=1, max_length=80)
    topic: str = Field(default="", max_length=100)
    when: str = Field(min_length=1, max_length=240)
    avoid: str = Field(min_length=1, max_length=240)
    steps: str = Field(min_length=1, max_length=1800)
    lesson: str = Field(default="", max_length=300)


class Proposal(Method):
    source_run: str = Field(min_length=1, max_length=128)
    id: str = Field(default="", max_length=64)
    version: int = Field(default=0, ge=0)


def _revision(old, data):
    if not old:
        return 1
    return old.get("method_revision", 1) + int(any(
        old.get(k, "") != data[k] for k in ("title", "when", "avoid", "steps", "lesson")))


class Skills:
    def __init__(self, runtime):
        self.runtime = runtime
        self.db = Journal(runtime.data_root / "growth.sqlite3", "skill")

    def enabled(self, pid):
        return ((self.runtime.tools_allowed(pid) or self.runtime.autonomy_allowed(pid))
                and self.runtime.access_for(pid).get("skills_enabled"))

    def _current(self, pid, row, hidden=None):
        if hidden is None:
            hidden = self.runtime.store.hidden_project_runs(pid, [row["source_run"]])
        return (row["source_run"] not in hidden and self.runtime.store.is_current(row["source_run"], pid)
                and (not row.get("profile_instance")
                     or row["profile_instance"] == profile_instance(self.runtime, pid)))

    def _run_current(self, run):
        instance = profile_instance(self.runtime, run.profile_id)
        return (instance is not None and self.enabled(run.profile_id)
                and self.runtime.store.is_current(run.id, run.profile_id, instance=instance))

    def receipts(self, pid, key):
        row = self.db.get(pid, key)
        if row.get("profile_instance") and row["profile_instance"] != profile_instance(self.runtime, pid):
            return []
        return self.db.receipts(pid, key)

    def list(self, pid):
        instance = profile_instance(self.runtime, pid)
        records = [s for s in self.db.items(pid) if not s.get("profile_instance") or s["profile_instance"] == instance]
        hidden = self.runtime.store.hidden_project_runs(pid, [s["source_run"] for s in records])
        for item in records:
            if not self._current(pid, item, hidden):
                item["state"] = "stale"
            item.setdefault("method_revision", 1)
            receipts = self.db.receipts(pid, item["id"])
            if receipts:
                item["uses"] = receipts[-10:]
            item["applied_count"] = sum(r["applied"] for r in receipts)
        return records

    def propose(self, pid, raw, allowed):
        if not self.enabled(pid) or not self.runtime.autonomy_allowed(pid):
            raise ValueError("Learning disabled")
        data = Proposal.model_validate(raw).model_dump()
        if data["source_run"] not in allowed or not self._current(pid, data):
            raise ValueError("Source not in this review")
        instance = profile_instance(self.runtime, pid)
        if instance is None:
            raise ValueError("Invalid profile binding")
        if instance:
            sources = self.runtime.store.activity_sources(pid, instance, {data["source_run"]})
            if sources.get(data["source_run"], {}).get("state") != "completed":
                raise ValueError("Source is not available for this instance")
        rows = self.list(pid)
        previous = None
        if data["id"]:
            previous = self.db.get(pid, data["id"])
            if (not self._current(pid, previous)
                    or previous["state"] == "disabled" or previous["version"] != data["version"]):
                raise ValueError("Unavailable skill")
            if previous["source_run"] == data["source_run"]:
                raise ValueError("Already reviewed")
        elif data["version"] or len(rows) >= 60:
            raise ValueError("Invalid new skill")
        if any((r["title"].casefold() == data["title"].casefold() or r["source_run"] == data["source_run"])
               and r["id"] != data["id"] and r["state"] != "stale" for r in rows):
            raise ValueError("Duplicate skill")
        return self.db.save(pid, dict(data, state="candidate", uses=[],
            profile_instance=instance,
            method_revision=_revision(previous, data), event_kind="revised" if previous else "proposed"))

    def control(self, pid, item, version, op, values):
        row = self.db.get(pid, item)
        if not self._current(pid, row):
            raise ValueError("Source unavailable")
        if version != row["version"]:
            raise ValueError("Stale edit")
        row.setdefault("method_revision", 1)
        if op == "disable":
            row.update(state="disabled", event_kind="disabled")
        elif op == "enable":
            row.update(state="candidate", event_kind="enabled")
        elif op in ("edit", "restore"):
            if op == "restore":
                prior = self.db.get(pid, item, values["version"])
                values = {k: prior.get(k, "") for k in Method.model_fields}
                if not self._current(pid, prior):
                    raise ValueError("Source unavailable")
                row["source_run"] = prior["source_run"]
            state = "disabled" if row["state"] == "disabled" else "candidate"
            data = Method.model_validate(values).model_dump()
            if "topic" not in values:
                data["topic"] = row.get("topic", "")
            row.update(data, state=state, method_revision=_revision(row, data), event_kind="revised")
        else:
            raise ValueError("Invalid command")
        return self.db.save(pid, row)

    def directory(self, pid, query=""):
        if not self.enabled(pid):
            return []
        records = self.db.items(pid)
        hidden = self.runtime.store.hidden_project_runs(pid, [s["source_run"] for s in records])
        rows = [r for r in records if r["state"] in ("candidate", "verified")
                and self._current(pid, r, hidden)]
        for row in rows:
            row.setdefault("method_revision", 1)
        if query:
            # Rank short descriptions only; never send the full library for selection.
            def features(text):
                text = text.casefold()
                return {text[i:i+2] for i in range(len(text)-1) if text[i:i+2].isalnum()}
            wanted = features(query[-2000:])
            rows.sort(key=lambda r: len(features(" ".join((r["title"], r["when"], r.get("topic", ""))))
                                        & wanted), reverse=True)
        return [{k: r[k] for k in ("id", "version", "method_revision", "title", "when", "avoid", "state")}
                for r in rows[:8]]

    def file_state(self, pid, path):
        if not path:
            return None
        try:
            return hashlib.sha256(self.runtime.workspaces.read_bytes(pid, path)).hexdigest()
        except FileNotFoundError:
            return None

    def _view_state(self, run, target, mount):
        if not target:
            return None
        from src.agent.workspace import _parts
        parts = _parts(target)
        if mount is None:
            return self.file_state(run.profile_id, target)
        if (mount.store is not self.runtime.workspaces or mount.run_id != run.id
                or mount.profile != run.profile_id):
            raise ValueError("Wrong worker workspace")
        # The host copy still predates *all* worker edits. Use the mount's
        # ordinary-file reader with link, size and identity checks.
        mount.verify()
        try:
            data, _ = mount.store._migration_bytes(mount.path.joinpath(*parts))
        except FileNotFoundError:
            digest = None
        else:
            digest = hashlib.sha256(data).hexdigest()
        mount.verify()
        return digest

    def _published_state(self, run, target):
        # The worker has already been discarded. Bind the terminal hash to
        # this run's successful snapshot, never to a later workspace edit.
        store = self.runtime.workspaces
        for version in store.versions(run.profile_id, target):
            if version["run_id"] == run.id:
                data = store.read_version(run.profile_id, target, version["id"])
                return hashlib.sha256(data).hexdigest()
        return None

    def view(self, run, args):
        pid = run.profile_id
        row = self.db.get(pid, args.skill_id)
        if (not self._run_current(run) or row["state"] == "disabled" or row["version"] != args.version
                or not self._current(pid, row)):
            raise ValueError("Unavailable skill")
        mount = getattr(run, "worker_mount", None)
        receipt = dict(receipt_id=uuid.uuid4().hex, at=time.time(), run=run.id, status="read",
                       applied=False, target=args.target, mounted=mount is not None,
                       before=self._view_state(run, args.target, mount),
                       after=None, method_revision=row.get("method_revision", 1), version=row["version"])
        with self.db.write() as db:
            if self.db.get(pid, row["id"], db=db)["version"] != row["version"]:
                raise ValueError("Skill changed")
            self.db.receipt(db, pid, row["id"], receipt)
        run.skill_reads.setdefault(row["id"], []).append(receipt)
        return {"ok": True, "method": {k: row.get(k, "") for k in Method.model_fields},
                "notice": "Reference only. User instructions and permissions take priority."}

    def settle(self, run, state):
        pid = run.profile_id
        if not self._run_current(run):
            return
        paths = {a["path"] for a in run.artifacts}
        for key, reads in run.skill_reads.items():
            hashes = {}
            for read in reads:
                target = read["target"]
                if target in paths and target not in hashes:
                    hashes[target] = (self._published_state(run, target) if read["mounted"]
                                      else self.file_state(pid, target))
            with self.db.write() as db:
                row = self.db.get(pid, key, db=db)
                if not self._current(pid, row) or row["state"] == "disabled":
                    continue
                used = set()
                for read in reads:
                    target = read["target"]
                    after = hashes.get(target)
                    applied = bool(target and after and after != read["before"] and target not in used
                                   and state == "completed" and run.id != row["source_run"]
                                   and row["version"] == read["version"])
                    receipt = dict(read, status=state, applied=applied, after=after)
                    if self.db.receipt(db, pid, key, receipt) and applied:
                        used.add(target)
                if used:
                    row.update(state="verified", event_kind="applied", applied_run=run.id)
                    self.db.save(pid, row, db=db)
