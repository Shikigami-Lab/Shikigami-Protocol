"""Character-initiated change. The character asks, reads its own past and decides.

Three texts replace the authored persona once the user has confirmed the split:
core (only the user edits it), now and story (the character rewrites them).
Drafts share the v3_cognition table under their own kind, so the interval-based
evolution history stays intact and takes over again when this is switched off.
"""
import asyncio
from collections import defaultdict
from contextlib import closing
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from itertools import zip_longest
import json
import logging
import math
import re
import sqlite3
from string import Template
import time

from src.config.prompt_loader import get_locale, get_prompt
from src.memory.engine import StaleEngine
from src.prompt.macros import build_macro_table, expand_macros
from src.utils.persona_context import persona_prompt_parts, resolve_user_name
from ..extraction_batches import message_hash
from ..source_policy import SourcePolicy
from . import cognition, diary, host, specialist, visibility
from .budget import BudgetDenied
from .transport import SendError

log = logging.getLogger(__name__)

KIND = "self"
FIELDS = ("core", "now", "story")
MAX_ABOUT = 300
_LIMITS = {"core": 20000, "now": 4000, "story": 3000}
_ROWS = 24          # Rows the character reads.
_FOUND = 100        # Rows the memory agent chooses from.
_ROW_CHARS = 600
_OUTPUT = 4096      # Chat presets often cap replies below one rewritten persona.
_PATIENCE = 300     # Seconds. Reasoning models think before they write.
_EMPTY = dict(fields={}, refs=[], authored="")


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def init(db):
    cognition.init(db)
    db.execute("""CREATE TABLE IF NOT EXISTS v3_self_runs(
        id INTEGER PRIMARY KEY, started REAL, finished REAL, origin TEXT, about TEXT,
        status TEXT, version INTEGER, reason TEXT, requests INTEGER DEFAULT 0)""")


# ── Store ────────────────────────────────────────────────────────────────────

def _authored(profile):
    return sha256(_json([profile.get(k) or "" for k in ("base_prompt", "style_constraint")]).encode()).hexdigest()


def _enabled(m, profile):
    return bool(m._cfg.get("enabled") and m._cfg.get("v3_self_evolution_enabled") is True
                and cognition._enabled(m, profile, "evolution"))


def _versions(db, allowed, verify):
    """Newest first, with the versions whose sources can still be used."""
    rows = [dict(version=r["version"], draft=json.loads(r["draft"]), prior=json.loads(r["prior"]),
                 action=r["action"], reason=r["reason"], created=r["created"])
            for r in db.execute("SELECT * FROM v3_cognition WHERE kind=? ORDER BY version DESC", (KIND,))]
    cited = {r["version"]: r["draft"]["refs"] for r in rows if r["draft"]["refs"]}
    valid = verify(cited) if cited and allowed and verify else set()
    for row in rows:
        row["usable"] = not row["draft"]["refs"] or row["version"] in valid
    return rows


def _current(rows):
    # A withdrawn source retires the drafts that rest on it, never the ones before it.
    return next((r for r in rows if r["usable"]), None)


def _token(m, rows, current, scope):
    raw = [m.engine_version.token(), rows[0]["version"] if rows else 0,
           current["version"] if current else 0, scope]
    return sha256(_json(raw).encode()).hexdigest()


def _read(m, db, *, stored=True):
    scope = cognition._scope(m)
    init(db)
    rows = _versions(db, scope[2], cognition._verify(m, stored=stored))
    current = _current(rows)
    return rows, current, _token(m, rows, current, scope)


def _active(m, profile, current):
    fields = current["draft"]["fields"] if current else {}
    return bool(_enabled(m, profile) and fields.get("core") and fields.get("now"))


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
    return dict(draft["fields"], memory_generation=marker), draft["refs"]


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
    return db.execute("""SELECT count(*) FROM v3_self_runs WHERE started>=?
                         AND (requests>0 OR status='running')""", (_day_start(m),)).fetchone()[0]


def _tasks(app):
    if not hasattr(app.state, "self_evolution_tasks"):
        app.state.self_evolution_tasks = {}
    return app.state.self_evolution_tasks


def state(app, m, profile):
    """Everything the editor shows. Reading never starts a model request."""
    if not host.is_v3(m):
        raise ValueError("invalid_scope")
    if not cognition._owner(m, profile):
        raise StaleEngine("profile_changed")
    running = m._profile_id in _tasks(app)
    with m.facts.transaction() as db:
        rows, current, revision = _read(m, db)
        if not running:
            db.execute("UPDATE v3_self_runs SET status='failed',reason='interrupted',finished=? "
                       "WHERE status='running'", (time.time(),))
        runs = [dict(r) for r in db.execute("""SELECT started,finished,origin,about,status,version,reason
                                               FROM v3_self_runs ORDER BY id DESC LIMIT 50""")]
        used = _used(m, db)
        usable = {r["version"]: r["usable"] for r in rows}
        entries = []
        for i, row in enumerate(rows):
            entry = dict(version=row["version"], updated_at=row["created"], triggered_by=row["action"])
            if not row["usable"]:
                entries.append(dict(entry, status="withdrawn", can_rollback=False))
                continue
            before = row["prior"]["fields"]
            # The prior draft is some earlier version. It must still be usable to return to it.
            source = next((r["version"] for r in rows[i + 1:] if r["draft"] == row["prior"]), None)
            open_ = source is None and not before or bool(source and usable[source])
            entry.update(status="applied", reason=row["reason"], sources=row["draft"]["refs"],
                         can_rollback=bool(open_ and before))
            for name in FIELDS:
                entry[name + "_before"] = before.get(name, "") if open_ else ""
                entry[name + "_after"] = row["draft"]["fields"].get(name, "")
            entries.append(entry)
    fields = current["draft"]["fields"] if current else {}
    return dict(revision=revision, enabled=_enabled(m, profile), active=_active(m, profile, current),
                current={k: fields.get(k, "") for k in FIELDS}, entries=entries, runs=runs,
                running=running, used=used, limit=_limit(m),
                authored_changed=bool(fields and current["draft"]["authored"] != _authored(profile)))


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
        return dict(status="applied", revision=_read(m, db)[2])


def edit(m, profile, changes, *, expected_revision):
    """The user confirms the division or edits any part of it."""
    if (not isinstance(changes, dict) or not changes or not changes.keys() <= set(FIELDS)
            or any(not isinstance(v, str) or len(v) > _LIMITS[k] for k, v in changes.items())):
        raise ValueError("invalid_edit")

    def change(rows, current):
        draft = deepcopy(current["draft"] if current else _EMPTY)
        draft["fields"].update({k: v.strip() for k, v in changes.items()})
        if not draft["fields"].get("core") or not draft["fields"].get("now"):
            raise ValueError("invalid_edit")
        if "core" in changes or not draft["authored"]:
            draft["authored"] = _authored(profile)
        return draft, "manual"
    return _write(m, profile, expected_revision, change)


def keep_core(m, profile, *, expected_revision):
    """Acknowledge an edited original without dividing it again."""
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

def _ready(app, session):
    m = host.current_manager(app, session)
    if (not host._enabled(m, session) or getattr(session, "id", session.profile_id) != session.profile_id
            or session.profile_id in _tasks(app)):
        return None
    try:
        profile = host._profile(session)
        if not cognition._owner(m, profile) or not _enabled(m, profile):
            return None
        with m.facts.transaction() as db:
            if _active(m, profile, _read(m, db)[1]) and _used(m, db) < _limit(m):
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


def start(app, session, about, origin):
    """Run in the background. The conversation never waits for it."""
    about = " ".join(about.split()) if isinstance(about, str) else ""
    m = _ready(app, session) if 0 < len(about) <= MAX_ABOUT else None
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
            result = await run(app, session, m, about, run_id=run_id)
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


def _strings(value, limit, size=80):
    if not isinstance(value, list):
        return []
    items = [" ".join(v.split())[:size] for v in value if isinstance(v, str) and v.strip()]
    return list(dict.fromkeys(items))[:limit]


def _corpus(m, session, app, profile):
    """Every direct message that memory may read, oldest first, including imported history."""
    rows = []
    for _, entries in diary._sources(m, session, app, profile, (0, 0, None), time.time(), set(), manual=True):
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
    return [_row((dict(source="reflection", id=mid, timestamp=stamp, speaker_role=role, content_hash=digest), 0, text), 0)
            for mid, (stamp, role, digest, masks, text, _) in sorted(found.items()) if text and not masks]


def _search(corpus, queries, limit):
    """Literal matches spread over months, each with the lines around it."""
    texts = [text.casefold() for _, _, text in corpus]
    scores, places = defaultdict(float), {}
    for query in queries:
        for term in dict.fromkeys(query.casefold().split()):
            found = [i for i, text in enumerate(texts) if term in text]
            if not found:
                continue
            weight = math.log(1 + len(texts) / len(found))
            for i in found:
                # What the other person said is short and seldom repeats itself.
                scores[i] += weight * (1.5 if corpus[i][0]["speaker_role"] == "user" else 1)
                places.setdefault(i, texts[i].find(term))
    best = sorted(scores, key=scores.get, reverse=True)
    months = defaultdict(list)
    for i in best:
        months[datetime.fromtimestamp(corpus[i][0]["timestamp"]).strftime("%Y-%m")].append(i)
    # Alternate the strongest matches overall with the strongest of each month in turn,
    # so one intense evening cannot hide how things were earlier.
    spread = [i for layer in zip_longest(*(months[k] for k in sorted(months))) for i in layer if i is not None]
    chosen = {}
    for i in (i for pair in zip(best, spread) for i in pair):
        for j in (i, i - 1, i + 1):
            if (0 <= j < len(corpus) and len(chosen) < limit and j not in chosen
                    and abs(corpus[j][0]["timestamp"] - corpus[i][0]["timestamp"]) < 1800):
                chosen[j] = places.get(j, 0)
        if len(chosen) >= limit:
            break
    return chosen


def _row(entry, at):
    ref, offset, text = entry
    left = 0 if len(text) <= _ROW_CHARS else min(max(0, at - _ROW_CHARS // 3), len(text) - _ROW_CHARS)
    piece = text[left:left + _ROW_CHARS]
    return dict(ref, start_char=offset + left, end_char=offset + left + len(piece),
                quote_hash=message_hash(piece), content=piece)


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

    def valid(self):
        """The same settings, texts and permissions as when the character asked."""
        m = self.m
        if (host.current_manager(self.app, self.session) is not m or not host._enabled(m, self.session)
                or m.engine_registry.inspect() != self.version or cognition._scope(m) != self.scope):
            return False
        profile = host._profile(self.session)
        if _authored(profile) != self.authored or not _enabled(m, profile):
            return False
        with m.facts.transaction() as db:
            head = db.execute("SELECT max(version) FROM v3_cognition WHERE kind=?", (KIND,)).fetchone()[0] or 0
        return head == self.head and (not self.supplied or 0 in cognition._verify(m)({0: self.supplied}))

    async def ask(self, system, data, *, own_voice=False):
        if self.run_id:
            with self.m.facts.transaction() as db:
                db.execute("UPDATE v3_self_runs SET requests=requests+1 WHERE id=?", (self.run_id,))
        # The memory model looks things up. Only the character's own model writes for the character.
        options = dict(preset="", minimum_output=_OUTPUT, timeout=_PATIENCE) if own_voice else {}
        text = await specialist.generate(self.app, self.m, purpose="evolution", job_id=self.job, system=system,
                                         prompt=_json({"input": data}), valid=self.valid, ledger=self.ledger,
                                         transport=self.transport, **options)
        return _reply(text)

    def macros(self, card):
        return build_macro_table(card.get("display_name") or "", resolve_user_name(card, self.app),
                                 (card.get("user_persona") or {}).get("introduction") or "")


def _decision(data, rows, fields, locale):
    if data.get("changed") is not True:
        reason = data.get("reason")
        return None, reason.strip()[:300] if isinstance(reason, str) else ""
    now, story, reason = (data.get(k).strip() if isinstance(data.get(k), str) else "" for k in
                          ("now", "story", "reason"))
    evidence = _strings(data.get("evidence"), len(rows))
    room = 2 if locale == "zh" else 6   # Some slack over the length asked for.
    if (not now or not story or not reason or not evidence or not set(evidence) <= rows.keys()
            or len(now) > min(600 * room, _LIMITS["now"]) or len(story) > min(400 * room, _LIMITS["story"])):
        raise _Stop("invalid_reply")
    if now == fields["now"]:
        return None, reason[:300]
    return dict(now=now, story=story, evidence=evidence), reason[:300]


async def run(app, session, m, about, *, run_id=None, ledger=None, transport=None):
    """Search with the memory model, then let the character read and decide."""
    try:
        review = _Review(app, session, m, run_id, ledger, transport)
        if not _active(m, review.profile, review.current):
            return dict(status="failed", reason="disabled")
        locale, fields = review.locale, review.current["draft"]["fields"]

        def rule(key, **values):
            text = get_prompt("self_evolution." + key, locale=locale).strip()
            if not text:
                raise _Stop("missing_template")
            return Template(text).safe_substitute(values)

        corpus = await asyncio.to_thread(_corpus, m, session, app, review.profile)
        if not corpus:
            return dict(status="failed", reason="no_history")
        recent = [_row(e, 0) for e in corpus[-6:]]
        review.supplied = _refs(recent)
        found = await review.ask(rule("find"), dict(about=about, recent=list(_show(_label(recent)).values())))
        queries = _strings(found.get("queries"), 8)
        hits = await asyncio.to_thread(_search, corpus, queries, _FOUND)
        rows = _label([_row(corpus[i], at) for i, at in hits.items()])
        if len(rows) > _ROWS:
            review.supplied = _refs(rows.values())
            picked = await review.ask(rule("pick"), dict(about=about, rows=_show(rows)))
            keep = [k for k in _strings(picked.get("rows"), _ROWS) if k in rows]
            rows = _label([rows[k] for k in (keep or list(rows)[-_ROWS:])])
        seen = {(r["id"], r["start_char"]) for r in rows.values()}
        rows.update(_label([r for r in recent if (r["id"], r["start_char"]) not in seen], len(rows)))

        card = cognition.effective(m, review.profile)
        words = ("600 字", "400 字") if locale == "zh" else ("450 words", "300 words")
        persona = expand_macros("\n\n".join(persona_prompt_parts(card)), review.macros(card))
        task = rule("write", about=about, limit_now=words[0], limit_story=words[1])
        output = rule("write_output")
        thoughts = _thoughts(m)
        data = dict(now=fields["now"], story=fields.get("story", ""),
                    thoughts=[r["content"][:300] for r in thoughts])
        for look in (True, False):
            system = "\n\n".join([persona, task, *([rule("write_look")] if look else []), output])
            review.supplied = _refs([*rows.values(), *thoughts])
            reply = await review.ask(system, dict(data, rows=_show(rows)), own_voice=True)
            more = _strings(reply.get("look"), 4) if look and "changed" not in reply else []
            if not more:
                break
            hits = await asyncio.to_thread(_search, corpus, more, _ROWS)
            seen = {(r["id"], r["start_char"]) for r in rows.values()}
            extra = [r for r in (_row(corpus[i], at) for i, at in hits.items())
                     if (r["id"], r["start_char"]) not in seen]
            rows.update(_label(extra, len(rows)))
        change, reason = _decision(reply, rows, fields, locale)
        if change is None:
            return dict(status="unchanged", reason=reason)
        if not review.valid():
            return dict(status="failed", reason="source_changed")
        refs = _refs([rows[k] for k in change["evidence"]])
        with m.facts.transaction() as db:
            saved, current, _ = _read(m, db)
            if ((saved[0]["version"] if saved else 0) != review.head or not current
                    or 0 not in cognition._verify(m)({0: refs})):
                return dict(status="failed", reason="source_changed")
            draft = deepcopy(current["draft"])
            draft["fields"].update(now=change["now"], story=change["story"])
            # The new text grew out of the old one, so it also rests on the earlier sources.
            draft["refs"].extend(r for r in refs if r not in draft["refs"])
            version = _append(db, saved, current, draft, KIND, reason,
                              sha256(task.encode()).hexdigest(), review.job)
        return dict(status="changed", version=version, reason=reason)
    except _Stop as exc:
        return dict(status="failed", reason=str(exc))
    except BudgetDenied:
        return dict(status="failed", reason="budget")
    except SendError as exc:
        return dict(status="failed", reason=exc.public_reason())
    except (PermissionError, StaleEngine, FileNotFoundError):
        return dict(status="failed", reason="source_changed")


def _pieces(text):
    """Sentences and line breaks that join back into exactly the same text."""
    return [p for p in re.split(r"(?<=[。！？!?])(?=[^。！？!?”」』）)\n])|(?<=[.])(?= )|(\n+)", text) if p]


def _divide(pieces, moves):
    """Remove the chosen sentences. A heading goes only when nothing is left under it."""
    kept = "".join(p for i, p in enumerate(pieces, 1) if i not in moves)
    sections = re.split(r"(?m)^(?=[ \t]*(?:【[^】\n]{1,24}】|\[[^\]\n]{1,24}\]|#{1,6} )[^\n]*$)", kept)
    original = "".join(pieces)
    kept = "".join(s for s in sections if "\n" in s.strip() or s.strip() in original.splitlines()[-1:]
                   or not re.match(r"[ \t]*(?:【|\[|#)", s))
    return re.sub(r"\n{3,}", "\n\n", kept).strip()


async def split(app, session, m, *, ledger=None, transport=None):
    """Propose a division of the persona in use. Nothing is saved until the user confirms."""
    try:
        review = _Review(app, session, m, None, ledger, transport)
        if not _enabled(m, review.profile):
            return dict(status="failed", reason="disabled")
        changed = review.current and review.current["draft"]["authored"] != review.authored
        card = review.profile if changed else cognition.effective(m, review.profile)
        evolved = card.get("persona_evolved") or {}
        base = ((evolved.get("base_prompt") if evolved.get("enabled", True) and not changed else "")
                or review.profile.get("base_prompt") or "").strip()
        if not base:
            return dict(status="failed", reason="empty_persona")
        rule = get_prompt("self_evolution.split", locale=review.locale).strip()
        if not rule:
            return dict(status="failed", reason="missing_template")
        pieces = _pieces(base)
        sentences = {i: p.strip() for i, p in enumerate(pieces, 1) if p.strip()}
        data = await review.ask(rule, dict(persona=sentences), own_voice=True)
        moves, now = data.get("moves"), data.get("now")
        moves = ({int(i) for i in moves if type(i) is int or isinstance(i, str) and i.isdecimal()}
                 if isinstance(moves, list) else set())
        now = now.strip() if isinstance(now, str) else ""
        moved = sum(len(sentences.get(i, "")) for i in moves)
        core = _divide(pieces, moves)
        # A rewrite much shorter than what it replaces has lost part of the persona.
        if (not moves or not moves <= sentences.keys() or not core or len(now) < moved * 0.4
                or len(core) > _LIMITS["core"] or len(now) > _LIMITS["now"]):
            return dict(status="failed", reason="invalid_reply")
        return dict(status="completed", core=core, now=now)
    except _Stop as exc:
        return dict(status="failed", reason=str(exc))
    except BudgetDenied:
        return dict(status="failed", reason="budget")
    except SendError as exc:
        return dict(status="failed", reason=exc.public_reason())
    except (PermissionError, StaleEngine, FileNotFoundError):
        return dict(status="failed", reason="source_changed")
