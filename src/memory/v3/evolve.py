"""Character-initiated change. The character asks, reads its own past and decides.

The author owns the original and anchor. Each revision stores a complete current body.
Earlier additive versions are materialized without rewriting the history.
Drafts share the v3_cognition table under their own kind, so the interval-based
evolution history stays intact and takes over again when this is switched off.
"""
import asyncio
from contextlib import closing
from copy import deepcopy
from . import attribution
from datetime import datetime
from hashlib import sha256
import json
import logging
import sqlite3
from string import Template
import time

from src.config.prompt_loader import get_locale, get_prompt
from src.memory.engine import StaleEngine
from src.prompt.macros import build_macro_table, expand_macros
from src.utils.persona_context import authored_persona, resolve_user_name, self_body
from ..extraction_batches import message_hash
from ..source_policy import SourcePolicy
from . import activity, cognition, diary, host, specialist, visibility
from .budget import BudgetDenied
from .transport import SendError

log = logging.getLogger(__name__)

KIND = "self"
FIELDS = ("anchor", "self")
REVIEW_CALLS = 3  # Account, creative draft, final edit.
_PATIENCE = 300     # Seconds. Reasoning models think before they write.
_EMPTY = dict(fields={}, refs=[], authored="")


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def init(db):
    cognition.init(db)
    db.execute("""CREATE TABLE IF NOT EXISTS v3_self_checkpoint(
        id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER, authored TEXT, manifest TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS v3_self_runs(
        id INTEGER PRIMARY KEY, started REAL, finished REAL, origin TEXT, about TEXT,
        status TEXT, version INTEGER, reason TEXT, requests INTEGER DEFAULT 0)""")


# ── Store ────────────────────────────────────────────────────────────────────

def _authored(profile):
    return sha256(_json([profile.get(k) or "" for k in ("base_prompt", "style_constraint")]).encode()).hexdigest()


def _enabled(m, profile):
    return bool(m._cfg.get("enabled") and m._cfg.get("v3_self_evolution_enabled") is True
                and cognition._enabled(m, profile, "evolution"))


def _versions(db, allowed, verify, scope, *, history=False):
    """Newest first, with the versions whose sources can still be used."""
    rows = [dict(version=r["version"], draft=json.loads(r["draft"]), prior=json.loads(r["prior"]),
                 action=r["action"], reason=r["reason"], created=r["created"], job=r["job_id"])
            for r in db.execute("SELECT * FROM v3_cognition WHERE kind=? ORDER BY version DESC", (KIND,))]
    cited = {r["version"]: r["draft"]["refs"] for r in rows if r["draft"]["refs"]}
    valid = verify(cited) if cited and allowed and verify else set()
    for row in rows:
        row["usable"] = not row["draft"]["refs"] or row["version"] in valid
        if row["draft"].get("unlinked_scope") not in (None, scope):
            row["usable"] = False
    for i, entry in enumerate(rows if history else rows[:1]):
        if entry["usable"] or not allowed or entry["draft"].get("unlinked_scope") not in (None, scope):
            continue
        latest = attribution.inherit_history(entry["draft"], (rows[j]["prior"] for j in range(i, len(rows))))
        partial = attribution.project(latest, verify)
        # A wholly withdrawn generated revision restores its predecessor, including
        # the text it replaced. Independent surviving edits stay in force.
        if (partial and partial["fields"].get("self", "").strip()
                and (partial["refs"] or entry["action"] != KIND)):
            entry["partial"] = partial
    return rows


def _current(rows):
    if rows and "partial" in rows[0]:
        return dict(rows[0], draft=rows[0]["partial"], reason="")
    return next((r for r in rows if r["usable"]), None)


def _token(m, rows, current, scope):
    raw = [m.engine_version.token(), rows[0]["version"] if rows else 0,
           current["version"] if current else 0, scope, current["draft"]["refs"] if current else []]
    return sha256(_json(raw).encode()).hexdigest()


def _source_scope(m):
    policy = SourcePolicy(m._storage_root, m.engine_version.profile_instance, profile_id=m._profile_id)
    return policy.memory_version()


def _read(m, db, *, stored=True, history=False):
    scope = cognition._scope(m)
    init(db)
    rows = _versions(db, scope[2], cognition._verify(m, stored=stored), _source_scope(m), history=history)
    current = _current(rows)
    return rows, current, _token(m, rows, current, scope)


def _body(profile, draft):
    return self_body(profile, dict(draft["fields"], layered=draft.get("layered", False)))


def _active(m, profile, current):
    fields = current["draft"]["fields"] if current else {}
    has_body = fields.get("self") or (current and current["draft"].get("layered") and profile.get("base_prompt"))
    return bool(_enabled(m, profile) and fields.get("anchor") and has_body)


def active(m, profile):
    if not host.is_v3(m) or not _enabled(m, profile):
        return False
    with m.facts.transaction() as db:
        return _active(m, profile, _read(m, db)[1])


def project(m, db, profile, marker):
    """The texts in force and the evidence they rest on, or nothing while inactive."""
    if not _enabled(m, profile):
        return None, []
    current = _read(m, db)[1]
    if not _active(m, profile, current):
        return None, []
    draft = current["draft"]
    return dict(anchor=draft["fields"]["anchor"], self=_body(profile, draft), memory_generation=marker), draft["refs"]


def _append(db, rows, current, draft, action, reason="", template="", job=""):
    version = rows[0]["version"] if rows else 0
    cognition._append(db, KIND, version, current["draft"] if current else _EMPTY, draft,
                      action, reason, template, job)
    return version + 1


def _day_start(m):
    now = diary._local_time(time.time(), m._cfg.get("timezone"))
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _limit(m):
    return m._cfg.get("v3_self_evolution_daily", 3)


def _used(m, db):
    return db.execute("""SELECT count(*) FROM v3_self_runs WHERE started>=? AND origin <> 'manual'
                         AND (requests>0 OR status='running')""", (_day_start(m),)).fetchone()[0]


def _tasks(app):
    if not hasattr(app.state, "self_evolution_tasks"):
        app.state.self_evolution_tasks = {}
    return app.state.self_evolution_tasks


def _run_history(db, rows, *, current_only=False):
    # A trigger question has no independent source receipt. Never expose it
    # through this ledger. Only a verified result can supply free-form prose.
    versions = {row["version"]: row for row in rows if row["usable"] and row["action"] == KIND
                and row["draft"]["refs"]}
    runs = []
    for r in db.execute("""SELECT id,started,finished,origin,status,version,reason
                           FROM v3_self_runs ORDER BY id DESC LIMIT 50"""):
        item = dict(started=r["started"], finished=r["finished"], status=r["status"])
        version = versions.get(r["version"])
        if (r["status"] == "changed" and version
                and (version["job"] or "").startswith(f"self-{r['id']}-")):
            item.update(version=r["version"], origin=r["origin"])
            if not current_only:
                item["reason"] = version["reason"]
        elif r["status"] == "failed" and r["reason"] in {
            "interrupted", "invalid_reply", "unexplained_shortening", "source_changed", "budget",
            "no_history", "disabled", "missing_template", "unavailable", "invalid_usage", "model_mismatch",
            "invalid_response", "settlement_failed", "content_filter", "empty_response", "response_truncated",
            "provider_interrupted", "timeout", "network_error",
        }:
            # Public status codes only, never a model-written reason.
            item["reason"] = r["reason"]
        runs.append(item)
    return runs


def state(app, m, profile, *, current_only=False):
    """Everything the editor shows. Reading never starts a model request."""
    if not host.is_v3(m):
        raise ValueError("invalid_scope")
    if not cognition._owner(m, profile):
        raise StaleEngine("profile_changed")
    running = m._profile_id in _tasks(app)
    with m.facts.transaction() as db:
        rows, current, revision = _read(m, db, history=not current_only)
        if not running:
            db.execute("UPDATE v3_self_runs SET status='failed',reason='interrupted',finished=? "
                       "WHERE status='running'", (time.time(),))
        runs = _run_history(db, rows, current_only=current_only)
        used = _used(m, db)
        has_history = bool(rows)
        latest = None
        if current_only and current:
            latest = dict(version=current["version"], updated_at=current["created"], triggered_by=current["action"])
            if current["reason"]:
                latest["reason"] = current["reason"]
        if current_only:
            rows = []
        usable = {r["version"]: r["usable"] for r in rows}
        entries = []
        for i, row in enumerate(rows):
            entry = dict(version=row["version"], updated_at=row["created"], triggered_by=row["action"])
            if "partial" in row:
                remaining = row["partial"]
                entries.append(dict(entry, status="partial", can_rollback=False,
                                    self_after=_body(profile, remaining), sources=remaining["refs"]))
                continue
            if not row["usable"]:
                entries.append(dict(entry, status="withdrawn", can_rollback=False))
                continue
            before = row["prior"]["fields"]
            # The prior draft is some earlier version. It must still be usable to return to it.
            source = next((r["version"] for r in rows[i + 1:] if r["draft"] == row["prior"]), None)
            open_ = source is None and not before or bool(source and usable[source])
            entry.update(status="applied", reason=row["reason"],
                         independent=row["draft"].get("independent", "") if row["action"] == KIND else "",
                         account=row["draft"].get("account", "") if row["action"] == KIND else "",
                         let_go=row["draft"].get("let_go", []) if row["action"] == KIND else [],
                         sources=row["draft"]["refs"],
                         can_rollback=bool(open_ and before))
            for name in FIELDS:
                entry[name + "_before"] = before.get(name, "") if open_ else ""
                entry[name + "_after"] = row["draft"]["fields"].get(name, "")
            entry["self_before"] = _body(profile, row["prior"]) if open_ and before else ""
            entry["self_after"] = _body(profile, row["draft"])
            entries.append(entry)
    fields = current["draft"]["fields"] if current else {}
    changed = bool(fields and current["draft"]["authored"] != _authored(profile))
    body = _body(profile, current["draft"]) if fields else ""
    active = _active(m, profile, current)
    result = dict(revision=revision, enabled=_enabled(m, profile), active=active,
                  current=dict(anchor=fields.get("anchor",""), self=body), entries=entries, runs=runs,
                  base=authored_persona(profile), running=running, used=used, limit=_limit(m), authored_changed=changed)
    if current_only:
        result["latest"] = latest
        result["has_history"] = has_history
    else:
        result["effective_body"] = body
    if not current_only or not active:
        result["suggested"] = _suggested(m, profile)
    return result


def _suggested(m, profile):
    """Seed an editable body from the active persona or the original."""
    evolved = cognition.effective(m, profile).get("persona_evolved") or {}
    return dict(anchor=(evolved.get("core_anchor") or "").strip(),
                self=authored_persona(evolved) or authored_persona(profile))


def _write(m, profile, expected, change):
    if not host.is_v3(m) or not cognition._owner(m, profile):
        return {"status": "conflict"}
    with m.facts.transaction() as db:
        rows, current, revision = _read(m, db)
        if revision != expected or not _enabled(m, profile):
            return {"status": "conflict"}
        result = change(rows, current)
        if result is None:
            return {"status": "conflict"}
        _append(db, rows, current, *result)
        return dict(status="applied", revision=_read(m, db)[2], latest=cognition.latest_change(db, KIND))


def edit(m, profile, changes, *, expected_revision):
    """The user confirms the starting texts or edits them later."""
    if (not isinstance(changes, dict) or not changes or not changes.keys() <= set(FIELDS)
            or any(not isinstance(v, str) for v in changes.values())):
        raise ValueError("invalid_edit")

    def change(rows, current):
        draft = deepcopy(current["draft"] if current else _EMPTY)
        if draft.get("layered"):
            draft["fields"]["self"] = _body(profile, draft)
            draft.pop("layered")
        draft["fields"].update({k: v.strip() for k, v in changes.items()})
        if not all(draft["fields"].get(k) for k in FIELDS):
            raise ValueError("invalid_edit")
        draft["authored"] = _authored(profile)
        attribution.attribute(current["draft"] if current else _EMPTY, draft, [])
        return draft, "manual"
    return _write(m, profile, expected_revision, change)


def keep(m, profile, *, expected_revision):
    """Acknowledge an edited original without starting over from it."""
    def change(rows, current):
        if not current or not current["draft"]["fields"]:
            return None
        return dict(deepcopy(current["draft"]), authored=_authored(profile)), "manual"
    return _write(m, profile, expected_revision, change)


def rollback(m, profile, version, *, expected_revision):
    if type(version) is not int or not 0 < version < 2**63:
        raise ValueError("invalid_version")

    def change(rows, current):
        index = next((i for i, r in enumerate(rows) if r["version"] == version), None)
        if index is None or not rows[index]["usable"]:
            return None
        prior = rows[index]["prior"]
        if not prior["fields"] or not any(r["usable"] and r["draft"] == prior for r in rows[index + 1:]):
            return None
        return prior, "rollback"
    return _write(m, profile, expected_revision, change)


def reset(m, profile, *, expected_revision):
    """Return to the original persona. History stays available."""
    return _write(m, profile, expected_revision, lambda rows, current: (_EMPTY, "reset") if current else None)


# ── Asking ───────────────────────────────────────────────────────────────────

def _ready(app, session, *, manual=False):
    m = host.current_manager(app, session)
    if (not host._enabled(m, session) or getattr(session, "id", session.profile_id) != session.profile_id
            or session.profile_id in _tasks(app)):
        return None
    try:
        profile = host._profile(session)
        if not cognition._owner(m, profile) or not _enabled(m, profile):
            return None
        with m.facts.transaction() as db:
            if _active(m, profile, _read(m, db)[1]) and (manual or _used(m, db) < _limit(m)):
                return m
    except (StaleEngine, OSError, ValueError, FileNotFoundError) as exc:
        log.warning("Self review unavailable (%s)", type(exc).__name__)
    return None


def available(app, session):
    return _ready(app, session) is not None


def worth_another_look(m, session):
    """A reflection has nothing new to go on until they have talked again."""
    with m.facts.transaction() as db:
        init(db)
        last = db.execute("SELECT max(started) FROM v3_self_runs").fetchone()[0]
    return last is None or (getattr(session, "last_user_message_time", 0) or 0) > last


def start_review(app, session, origin, **options):
    about = ("回顾这段时间的经历，哪些改变值得融入现在的人格？" if get_locale() == "zh" else
             "Review your experiences. What lasting changes belong in your persona?")
    return start(app, session, about, origin, **options)


def start(app, session, about, origin, **options):
    """Run in the background. The conversation never waits for it."""
    about = " ".join(about.split()) if isinstance(about, str) else ""
    m = _ready(app, session, manual=origin == "manual") if about else None
    if m is None:
        return False
    with m.facts.transaction() as db:
        init(db)
        run_id = db.execute("INSERT INTO v3_self_runs(started,origin,about,status) VALUES(?,?,?,'running')",
                            (time.time(), origin, about)).lastrowid
    pid = session.profile_id
    tasks = _tasks(app)

    async def work():
        result = dict(status="failed", reason="interrupted")
        try:
            from . import revisit
            through = revisit.progress(m, host._profile(session))["through"]
            result = await run(app, session, m, about, run_id=run_id, **options)
            if result["status"] in ("changed", "unchanged"):
                revisit._mark(m, through, "applied" if result["status"] == "changed" else "unchanged")
        except Exception as exc:
            log.warning("Self review stopped (%s)", type(exc).__name__)
            result = dict(status="failed", reason="unavailable")
        finally:
            tasks.pop(pid, None)
            try:
                with m.facts.transaction() as db:
                    db.execute("UPDATE v3_self_runs SET finished=?,status=?,version=?,reason=? WHERE id=?",
                               (time.time(), result["status"], result.get("version"),
                                result.get("reason", ""), run_id))
            except (StaleEngine, OSError, ValueError) as exc:
                log.warning("Self review record incomplete (%s)", type(exc).__name__)
    tasks[pid] = asyncio.create_task(work())
    return True


class SelfCall:
    """Take the private line out of a streamed reply, wherever the model put it."""
    OPEN, CLOSE = "<evolve-self>", "</evolve-self>"

    def __init__(self):
        self.about = ""
        self._count = 0

    async def visible(self, tokens):
        pending, inside = "", False
        async for token in tokens:
            pending += token
            while pending:
                if inside:
                    raw, end, rest = pending.partition(self.CLOSE)
                    if not end:
                        break
                    self._count += 1
                    self.about = raw.strip() if self._count == 1 else ""
                    pending, inside = rest, False
                    continue
                at = pending.find(self.OPEN)
                if at >= 0:
                    # The blank line before the tag belongs to it.
                    if text := pending[:at].rstrip():
                        yield text
                    pending, inside = pending[at + len(self.OPEN):], True
                    continue
                # Hold back only what could still become the tag, with the space before it.
                hold = pending.rfind("<")
                if hold < 0 or not self.OPEN.startswith(pending[hold:]):
                    hold = len(pending)
                hold = len(pending[:hold].rstrip())
                if hold:
                    yield pending[:hold]
                    pending = pending[hold:]
                break
        if not inside and pending.strip():
            yield pending


# ── Looking back ─────────────────────────────────────────────────────────────

class _Stop(Exception):
    """End the run with a reason code. Never contains model or conversation text."""


def _reply(text):
    text = text.strip()
    start, end = text.find("{"), text.rfind("}")
    try:
        data = json.loads(text[start:end + 1]) if 0 <= start < end else None
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise _Stop("invalid_reply")
    return data


def _corpus(m, session, app, profile, *, after=0, cutoff=None):
    """Every direct message that memory may read, oldest first, including imported history."""
    rows = []
    for _, entries in diary._sources(m, session, app, profile, (0, 0, None), cutoff or time.time(), set(),
                                    manual=True, single_after=after):
        rows.extend(e for e in entries if e[0]["source"] == "single")
    return rows


def _thoughts(m):
    """Recent private reflections, when the user keeps that history."""
    path = visibility._path(m, "reflection") if getattr(m, "reflections", None) else None
    if not path or not path.is_file() or path.is_symlink():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        ids = [r[0] for r in db.execute("SELECT id FROM thoughts ORDER BY id DESC LIMIT 12")]
    policy = SourcePolicy(m._storage_root, m.engine_version.profile_instance, profile_id=m._profile_id)
    found = visibility._verify_stream(m, policy, "reflection", ids)
    return [dict(source="reflection", id=mid, timestamp=stamp, speaker_role=role,
                 content_hash=digest, content=text, start_char=0, end_char=len(text),
                 quote_hash=message_hash(text))
            for mid, (stamp, role, digest, masks, text, _) in sorted(found.items()) if text and not masks]


def _show(rows):
    return {key: dict(date=datetime.fromtimestamp(r["timestamp"]).strftime("%Y-%m-%d %H:%M"),
                      who="me" if r["speaker_role"] == "assistant" else "them", text=r["content"])
            for key, r in rows.items()}


def _refs(rows):
    return [{k: v for k, v in r.items() if k not in ("content", "speaker", "role", "reference")} for r in rows]


def _label(rows, taken=0):
    ordered = sorted(rows, key=lambda r: (r["timestamp"], r["id"]))
    return {f"r{i}": r for i, r in enumerate(ordered, taken + 1)}


class _Review:
    def __init__(self, app, session, m, run_id=None, ledger=None, transport=None):
        self.app, self.session, self.m = app, session, m
        self.run_id, self.ledger, self.transport = run_id, ledger, transport
        self.locale = get_locale()
        self.profile = host._profile(session)
        self.authored, self.version = _authored(self.profile), m.engine_version
        self.scope = cognition._scope(m)
        with m.facts.transaction() as db:
            rows, self.current, _ = _read(m, db)
        self.head = rows[0]["version"] if rows else 0
        self.job = f"self-{run_id or 0}-{time.time_ns()}"
        self.supplied = []
        self.reading = None
        self.previous = {}
        with m.facts._connection(write=False) as db:
            trigger = db.execute("SELECT origin FROM v3_self_runs WHERE id=?", (run_id,)).fetchone()
            self.manual = not trigger or trigger[0] == "manual"
            row = db.execute("SELECT manifest FROM v3_self_checkpoint WHERE version=? AND authored=?",
                             (self.head, self.authored)).fetchone()
            if row and self.current and self.current["version"] == self.head:
                self.previous = json.loads(row[0])
        self.remaining = None
        self.portrait_version = None
        self.activities = []

    def valid(self):
        """The same settings, texts and permissions as when the character asked."""
        m = self.m
        if (host.current_manager(self.app, self.session) is not m or not host._enabled(m, self.session)
                or m.engine_registry.inspect() != self.version or cognition._scope(m) != self.scope):
            return False
        profile = host._profile(self.session)
        if _authored(profile) != self.authored or not _enabled(m, profile):
            return False
        if self.reading and not self.reading.valid():
            return False
        if self.activities and not activity.check(m, self.session, self.app, self.activities):
            return False
        if self.portrait_version is not None and cognition.history(m, profile, "portrait")["revision"] != self.portrait_version:
            return False
        with m.facts.transaction() as db:
            head = db.execute("SELECT max(version) FROM v3_cognition WHERE kind=?", (KIND,)).fetchone()[0] or 0
        # Retained provenance can attest to an existing draft, never to raw
        # messages read for this run. Explicit withdrawal invalidates both.
        stored = self.current["draft"]["refs"]
        return (head == self.head
                and (not stored or 0 in cognition._verify(m, stored=True)({0: stored}))
                and (not self.supplied or 0 in cognition._verify(m)({0: self.supplied})))

    def checkpoint(self, db, version):
        db.execute("INSERT OR REPLACE INTO v3_self_checkpoint VALUES(1,?,?,?)",
                   (version, self.authored, _json(self.reading.checkpoint)))

    def unchanged(self, reason):
        if not self.valid():
            raise _Stop("source_changed")
        with self.m.facts.transaction() as db:
            saved, current, _ = _read(self.m, db)
            if current != self.current or saved[0]["version"] != self.head:
                raise _Stop("source_changed")
            self.checkpoint(db, self.head)
        return dict(status="unchanged", reason=reason)

    async def ask(self, system, data, *, own_voice=False):
        if self.remaining is not None:
            if self.remaining <= 0:
                raise BudgetDenied("review budget")
            self.remaining -= 1
        # The memory model looks things up. Only the character's own model writes for the character.
        options = dict(preset="", timeout=_PATIENCE) if own_voice else {}
        if self.run_id and self.ledger is None:
            self.ledger = host._ledger(self.m)
        try:
            text = await specialist.generate(self.app, self.m, purpose="evolution", job_id=self.job, system=system,
                                             prompt=json.dumps({"input": data}, ensure_ascii=False, separators=(",", ":")),
                                             valid=self.valid, ledger=self.ledger,
                                             transport=self.transport, **options)
        finally:
            if self.run_id:
                attempts = self.ledger.rows(profile_id=self.m._profile_id, job_id=self.ledger.namespace + self.job)
                sent = sum(r["state"] in ("sending", "settled", "unknown") for r in attempts)
                with self.m.facts.transaction() as db:
                    db.execute("UPDATE v3_self_runs SET requests=? WHERE id=?", (sent, self.run_id))
        return _reply(text)

    def macros(self, card):
        return build_macro_table(card.get("display_name") or "", resolve_user_name(card, self.app),
                                 (card.get("user_persona") or {}).get("introduction") or "")


def _paragraphs(body):
    """Number the nonempty lines of this snapshot, preserving original offsets."""
    pos, ranges = 0, {}
    for line in body.splitlines(keepends=True):
        text = line.rstrip("\r\n")
        if text.strip():
            ranges[str(len(ranges) + 1)] = (pos, pos + len(text))
        pos += len(line)
    return ranges


def _edit_spans(body, edits):
    """Resolve the model's paragraph references in one immutable snapshot."""
    paragraphs = _paragraphs(body)

    def locate(number):
        span = paragraphs.get(str(number))
        if not span:
            raise _Stop("invalid_reply")
        return span

    for edit in edits:
        if not isinstance(edit, dict):
            raise _Stop("invalid_reply")
        op, new = edit.get("op"), edit.get("after")
        if op == "delete" and set(edit) == {"op", "paragraph"}:
            yield (*locate(edit["paragraph"]), "", "delete")
            continue
        if not isinstance(new, str) or not new.strip():
            raise _Stop("invalid_reply")
        if op == "merge" and set(edit) == {"op", "paragraphs", "after"}:
            numbers = edit["paragraphs"]
            if not isinstance(numbers, list) or len(numbers) < 2:
                raise _Stop("invalid_reply")
            first, *others = sorted(locate(n) for n in numbers)
            yield (*first, new, "replace")
            for span in others:
                yield (*span, "", "delete")
            continue
        if op not in ("replace", "add"):
            raise _Stop("invalid_reply")
        if set(edit) == {"op", "paragraph", "after"}:
            start, end = locate(edit["paragraph"])
        elif set(edit) == {"op", "before", "after"}:
            # Older templates address a unique sub-paragraph passage.
            old = edit["before"]
            if not isinstance(old, str) or not old.strip():
                raise _Stop("invalid_reply")
            start = body.find(old)
            if start < 0 or body.find(old, start + 1) >= 0:
                raise _Stop("invalid_reply")
            end = start + len(old)
        else:
            raise _Stop("invalid_reply")
        yield (start, end, new, op)


def _apply_edits(body, edits, *, changes=None):
    if not isinstance(edits, list) or not edits:
        raise _Stop("invalid_reply")
    pos, parts = 0, []
    preserved = False
    for start, end, text, op in sorted(_edit_spans(body, edits)):
        if start < pos:
            raise _Stop("invalid_reply")
        if op == "add":
            start = end
            text = "\n\n" + text
            preserved = True
        elif op == "delete":
            # Remove one paragraph separator, keeping the other in the original style.
            end = len(body) - len(body[end:].lstrip("\r\n"))
            if end == len(body):
                start = pos + len(body[pos:start].rstrip("\r\n"))
        if changes is not None and text != body[start:end]:
            changes.append((start, end, text))
        preserved = preserved or bool(body[pos:start].strip())
        parts.extend((body[pos:start], text))
        pos = end
    if not preserved and not body[pos:].strip():
        raise _Stop("invalid_reply")
    return "".join([*parts, body[pos:]])


def _select_sources(reply, available):
    keys = reply.get("evidence", [])
    if not isinstance(keys, list) or not all(isinstance(k, str) and k in available for k in keys):
        raise _Stop("invalid_reply")
    return {k: available[k] for k in keys}


def _prose(reply, field):
    text = reply.get(field)
    if not isinstance(text, str) or not text.strip():
        raise _Stop("invalid_reply")
    return text.strip()


async def _stage(review, rows, thoughts, instructions, data, reserve):
    """Let any writer open the same authorized library while reserving the remaining stages."""
    book = review.reading
    while True:
        can_read = review.remaining > reserve + 1
        system = instructions
        if can_read:
            system += "\n\n" + get_prompt("self_evolution.write_look", locale=review.locale).strip()
        review.supplied = _refs([*rows.values(), *thoughts])
        reply = await review.ask(system, data, own_voice=True)
        if "look" not in reply or reply.keys() & {"account", "draft", "edits", "op"}:
            return reply
        if not can_read:
            raise _Stop("invalid_reply")
        # A passage read by an earlier writer may not appear in this writer's packet.
        # Reopen it under its existing key instead of inventing a duplicate citation.
        known = {(r["id"], r["start_char"]): key for key, r in rows.items()}
        book.seen = {span for span, key in known.items() if key in data["rows"]}
        try:
            extra, matches = await asyncio.to_thread(book.read, reply["look"])
        except ValueError as exc:
            raise _Stop("invalid_reply") from exc
        opened = {}
        for row in extra:
            key = known.get((row["id"], row["start_char"]))
            if key is None:
                key = f"r{len(rows) + 1}"
                rows[key] = row
            opened[key] = row
        data["rows"].update(_show(opened))
        if "memories" in data:
            data.update(book.context())
        else:
            data["rows"].update({k: book.material[k] for k in matches})
            data["without_quotes"] = [k for k in data["rows"] if k in book.sources and not book.sources[k]]
        data["last_read"] = dict(matches=matches, added_rows=len(extra))


async def _compose(review, rows, anchor, about, card, macros):
    """Separate self-understanding, creative writing and editorial decisions."""
    book = review.reading
    locale = review.locale

    def rule(key, **values):
        text = get_prompt("self_evolution." + key, locale=locale).strip()
        if not text:
            raise _Stop("missing_template")
        return Template(text).safe_substitute(values)

    heading = rule("heading") + "\n\n" + anchor
    account_rules = rule("account", about=about)
    write_rules, settle_rules = rule("write"), rule("settle")
    thoughts = _thoughts(review.m)
    review.activities = activity.ingest(review.m, review.session, review.app)
    data = dict(identity=card.get("display_name", ""), thoughts=[r["content"] for r in thoughts],
                activities=[{k: row[k] for k in ("title", "state", "event_kind", "occurred_at")}
                            for row in review.activities if row["visibility"] == "visible"])
    if (card.get("user_portrait_config") or {}).get("enabled"):
        data["portrait"] = (card.get("user_portrait") or {}).get("content", "")
    data.update(book.context(), rows=_show(rows))
    first = await _stage(review, rows, thoughts, heading + "\n\n" + account_rules, data, reserve=2)
    account = _prose(first, "account")
    cited = _select_sources(first, {**data["rows"], **data["memories"], **data["days"]})
    if not cited:
        raise _Stop("invalid_reply")

    # Supply the author's voice and actual exchanges independently of the first selection.
    original = {k: expand_macros(review.profile.get(k) or "", macros)
                for k in ("base_prompt", "style_constraint")}
    writing = dict(original=original, account=account, rows={**data["rows"], **data["days"], **cited},
                   months=book.months, without_quotes=[k for k in cited if k in book.sources and not book.sources[k]])
    second = await _stage(review, rows, thoughts, heading + "\n\n" + write_rules, writing, reserve=1)
    independent = _prose(second, "draft")
    cited.update(_select_sources(second, writing["rows"]))

    body = _body(review.profile, review.current["draft"])
    current = {key: body[a:b] for key, (a, b) in _paragraphs(body).items()}
    editing = dict(original=original, current=current, account=account, draft=independent,
                   rows=dict(cited), months=book.months, previous_review=book.changes["last_review"],
                   without_quotes=[k for k in cited if k in book.sources and not book.sources[k]])
    settled = await _stage(review, rows, thoughts, heading + "\n\n" + settle_rules, editing, reserve=0)
    cited.update(_select_sources(settled, editing["rows"]))
    settled.pop("evidence", None)
    template = sha256("\n".join((account_rules, write_rules, settle_rules)).encode()).hexdigest()
    return account, independent, settled, body, cited, thoughts, template


async def run(app, session, m, about, *, run_id=None, ledger=None, transport=None, limit=None):
    """Review lived experience, create a full character draft, then edit the active text."""
    try:
        review = _Review(app, session, m, run_id, ledger, transport)
        review.remaining = host.options(m)["max_requests"] if limit is None else limit
        if not _active(m, review.profile, review.current):
            return dict(status="failed", reason="disabled")
        locale, fields = review.locale, review.current["draft"]["fields"]

        from .persona_reading import Reading
        cutoff = time.time()

        def history(after=0):
            return _corpus(m, session, app, review.profile, after=after, cutoff=cutoff)

        def open_book():
            last = review.previous.get("messages", 0)
            return Reading(m, history(last), review.previous, history if last else None, manual=review.manual)

        book = review.reading = await asyncio.to_thread(open_book)
        rows = _label(book.initial)
        if not rows and not book.shown:
            if review.previous:
                return review.unchanged("没有新材料" if locale == "zh" else "No new material")
            return dict(status="failed", reason="no_history")
        review.supplied = _refs(rows.values())
        review.portrait_version = cognition.history(m, review.profile, "portrait")["revision"]
        card = cognition.effective(m, review.profile)
        macros = review.macros(card)
        if not review.valid():
            return dict(status="failed", reason="source_changed")
        if review.remaining < REVIEW_CALLS:
            raise BudgetDenied("review budget")
        anchor = expand_macros(fields["anchor"], macros)
        account, independent, settled, body, cited, thoughts, template = await _compose(
            review, rows, anchor, about, card, macros)
        reason = _prose(settled, "reason")
        if settled.get("op") == "unchanged" and set(settled) == {"op", "reason"}:
            return review.unchanged(reason)
        if set(settled) - {"edits", "reason", "let_go"}:
            raise _Stop("invalid_reply")
        changes = []
        text = _apply_edits(body, settled.get("edits"), changes=changes)
        let_go = settled.get("let_go", [])
        if not isinstance(let_go, list) or any(not isinstance(s, str) or not s.strip() for s in let_go):
            raise _Stop("invalid_reply")
        if text == body:
            return review.unchanged(reason)
        if not review.valid():
            return dict(status="failed", reason="source_changed")
        refs = _refs([*(rows[k] for k in cited if k in rows), *thoughts])
        inherited = {}
        for key in cited:
            for ref in book.sources.get(key, []):
                inherited[_json(ref)] = ref
        inherited = list(inherited.values())
        with m.facts.transaction() as db:
            saved, current, _ = _read(m, db)
            if ((saved[0]["version"] if saved else 0) != review.head or current != review.current
                    or 0 not in cognition._verify(m)({0: refs})
                    or 0 not in cognition._verify(m, stored=True)({0: inherited})):
                return dict(status="failed", reason="source_changed")
            draft = deepcopy(current["draft"])
            draft.pop("layered", None)
            draft["authored"] = review.authored
            draft["account"] = account
            draft["independent"] = independent
            draft["let_go"] = let_go
            base = deepcopy(current["draft"])
            if base.get("layered"):
                base["fields"]["self"] = body
                base.pop("parts", None)
                base.pop("self_lengths", None)
            if any(k in book.sources and not book.sources[k] for k in cited):
                draft["unlinked_scope"] = _source_scope(m)
            attribution.edited_body(base, draft, changes, refs + inherited)
            version = _append(db, saved, current, draft, KIND, reason, template, review.job)
            review.checkpoint(db, version)
        return dict(status="changed", version=version, reason=reason)
    except _Stop as exc:
        return dict(status="failed", reason=str(exc))
    except BudgetDenied:
        return dict(status="failed", reason="budget")
    except SendError as exc:
        return dict(status="failed", reason=exc.public_reason())
    except (PermissionError, StaleEngine, FileNotFoundError):
        return dict(status="failed", reason="source_changed")
