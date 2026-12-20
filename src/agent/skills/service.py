"""Text methods proposed from completed work, with independent application receipts."""
import hashlib
import time

from pydantic import BaseModel, ConfigDict, Field

from src.agent.growth_store import Journal


class Method(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    title: str = Field(min_length=1, max_length=80)
    when: str = Field(min_length=1, max_length=240)
    avoid: str = Field(min_length=1, max_length=240)
    steps: str = Field(min_length=1, max_length=1800)
    lesson: str = Field(default="", max_length=300)


class Proposal(Method):
    source_run: str = Field(min_length=1, max_length=128)
    id: str = Field(default="", max_length=64)
    version: int = Field(default=0, ge=0)


class Skills:
    def __init__(self, runtime):
        self.runtime = runtime
        self.db = Journal(runtime.data_root / "growth.sqlite3", "skill")

    def enabled(self, pid):
        return self.runtime.tools_allowed(pid) and self.runtime.access_for(pid).get("skills_enabled")

    def list(self, pid):
        records = self.db.items(pid)
        for item in records:
            if not self.runtime.store.is_current(item["source_run"], pid):
                item["state"] = "stale"
        return records

    def propose(self, pid, raw, allowed):
        if not self.enabled(pid) or not self.runtime.autonomy_allowed(pid):
            raise ValueError("Learning disabled")
        data = Proposal.model_validate(raw).model_dump()
        if data["source_run"] not in allowed or not self.runtime.store.is_current(data["source_run"], pid):
            raise ValueError("Source not in this review")
        rows = self.list(pid)
        if data["id"]:
            previous = self.db.get(pid, data["id"])
            if (not self.runtime.store.is_current(previous["source_run"], pid)
                    or previous["state"] == "disabled" or previous["version"] != data["version"]):
                raise ValueError("Unavailable skill")
            if previous["source_run"] == data["source_run"]:
                raise ValueError("Already reviewed")
        elif data["version"] or len(rows) >= 60:
            raise ValueError("Invalid new skill")
        if any((r["title"].casefold() == data["title"].casefold() or r["source_run"] == data["source_run"])
               and r["id"] != data["id"] and r["state"] != "stale" for r in rows):
            raise ValueError("Duplicate skill")
        return self.db.save(pid, dict(data, state="candidate", uses=[]))

    def control(self, pid, item, version, op, values):
        row = self.db.get(pid, item)
        if not self.runtime.store.is_current(row["source_run"], pid):
            raise ValueError("Source unavailable")
        if version != row["version"]:
            raise ValueError("Stale edit")
        if op == "disable":
            row.update(state="disabled")
        elif op == "enable":
            row.update(state="candidate")
        elif op in ("edit", "restore"):
            if op == "restore":
                prior = self.db.get(pid, item, values["version"])
                values = {k: prior[k] for k in Method.model_fields}
                if not self.runtime.store.is_current(prior["source_run"], pid):
                    raise ValueError("Source unavailable")
                row["source_run"] = prior["source_run"]
            state = "disabled" if row["state"] == "disabled" else "candidate"
            row.update(Method.model_validate(values).model_dump(), state=state, uses=[])
        else:
            raise ValueError("Invalid command")
        return self.db.save(pid, row)

    def directory(self, pid, query=""):
        if not self.enabled(pid):
            return []
        rows = [r for r in self.list(pid) if r["state"] in ("candidate", "verified")]
        if query:
            # Rank short descriptions only; never send the full library for selection.
            def features(text):
                text = text.casefold()
                return {text[i:i+2] for i in range(len(text)-1) if text[i:i+2].isalnum()}
            wanted = features(query[-2000:])
            rows.sort(key=lambda r: len(features(r["title"] + " " + r["when"]) & wanted), reverse=True)
        return [{k: r[k] for k in ("id", "version", "title", "when", "avoid", "state")}
                for r in rows[:8]]

    def file_state(self, pid, path):
        if not path:
            return None
        try:
            return hashlib.sha256(self.runtime.workspaces.read_bytes(pid, path)).hexdigest()
        except FileNotFoundError:
            return None

    def view(self, run, args):
        pid = run.profile_id
        row = self.db.get(pid, args.skill_id)
        if (not self.enabled(pid) or row["state"] == "disabled" or row["version"] != args.version
                or not self.runtime.store.is_current(row["source_run"], pid)):
            raise ValueError("Unavailable skill")
        if args.target:
            from src.agent.workspace import _parts
            _parts(args.target)
        if args.target or row["id"] not in run.skill_reads:
            run.skill_reads[row["id"]] = (row["version"], args.target, self.file_state(pid, args.target))
        return {"ok": True, "method": {k: row[k] for k in Method.model_fields},
                "notice": "Reference only. User instructions and permissions take priority."}

    def settle(self, run, state):
        for key, (version, target, prior) in run.skill_reads.items():
            pid = run.profile_id
            row = self.db.get(pid, key)
            if (version != row["version"] or not self.enabled(pid)
                    or not self.runtime.store.is_current(row["source_run"], pid)):
                continue
            changed = any(a["path"] == target for a in run.artifacts)
            applied = bool(target and changed and state == "completed" and run.id != row["source_run"]
                           and prior != self.file_state(pid, target))
            receipt = dict(at=time.time(), run=run.id, status=state, applied=applied, target=target)
            row["uses"] = (row["uses"] + [receipt])[-10:]
            if applied:
                row["state"] = "verified"
            self.db.save(pid, row)
