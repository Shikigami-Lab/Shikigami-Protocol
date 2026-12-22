"""Offline rollback against frozen sources. One recovery DB per instance/trial.

Call plan_delta at source changes and again under the cutover freeze. The
append-only metadata journal compensates for missed notifications by comparing
every surviving row, including the prefix before each legacy cursor. Source
writers must retain deletion/permission records outside the engine generation.
No chat bodies, proposed operations or tool payloads go into this journal.
"""
from contextlib import ExitStack, closing
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3

from src.memory.source_policy import group_legacy_end
from src.memory.extraction_batches import MAX_SLICE_CHARS, is_memory_turn, message_hash


@dataclass(frozen=True)
class Source:
    instance: str
    path: str | Path | None
    allowed: bool = True


@dataclass(frozen=True)
class Part:
    stream: str
    mid: int
    version: int
    kind: str
    start: int = 0
    end: int = 0
    event: str = ""
    sequence: int = 0


@dataclass
class Plan:
    watermarks: dict
    expected: set
    processed: set
    excluded: set
    pending: list
    blockers: list


def _legacy(root):
    path = Path(root) / "long_term_facts.json"
    data = json.loads(path.read_text(encoding="utf8"))
    cursors = data.get("source_cursors", {})
    offsets = {name: {k: off[k] for k in ("id", "offset", "content_hash")}
               for name, off in data.get("source_offsets", {}).items()}
    if not isinstance(data["facts"], list) or any(type(c) is not int or c < 0 for c in cursors.values()):
        raise ValueError("Invalid legacy snapshot")
    return cursors, offsets, legacy_pending_gaps(data.get("curation", {}))


def legacy_pending_gaps(curation):
    """Validate pending references at signing and replay. Replay also checks live rows and bounds."""
    extraction = curation.get("extraction", {}) if isinstance(curation, dict) else None
    pending = extraction.get("pending", {}) if isinstance(extraction, dict) else None
    if not isinstance(pending, dict):
        raise ValueError("Invalid legacy pending state")
    gaps = {}
    for item in pending.values():
        if not isinstance(item, dict):
            raise ValueError("Invalid legacy pending item")
        if item.get("status", "pending") != "pending":
            continue
        refs = item.get("sources")
        if not isinstance(refs, list) or not refs:
            raise ValueError("Unlocated legacy gap")
        for ref in refs:
            if (not isinstance(ref, dict) or not isinstance(ref.get("source"), str)
                    or not ref["source"].strip() or type(ref.get("id")) is not int or ref["id"] <= 0):
                raise ValueError("Unlocated legacy gap")
            start = ref.get("start_char", 0)
            if (type(start) is not int or start < 0 or
                    ("end_char" in ref and (type(ref["end_char"]) is not int or ref["end_char"] <= start))):
                raise ValueError("Invalid legacy gap")
            gaps.setdefault(ref["source"], []).append(
                {k: ref[k] for k in ("id", "content_hash", "start_char", "end_char") if k in ref})
    return gaps


def _read(source):
    return closing(sqlite3.connect(Path(source.path).resolve().as_uri() + "?mode=ro", uri=True))


def _rows(db, name, instance, audience):
    """Read legacy speech and R07 provenance in one SQLite snapshot."""
    db.row_factory = sqlite3.Row
    if name == "reflection":
        yield from db.execute("SELECT id, timestamp, content, 'assistant' role FROM thoughts ORDER BY id")
        return
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "v3_identity" in tables:
        if db.execute("SELECT instance FROM v3_identity WHERE singleton=1").fetchone()[0] != instance:
            raise ValueError("Source instance replaced")
    boundary = group_legacy_end(db) if name.startswith("group:") else None
    if "v3_turns" not in tables:
        yield from db.execute("SELECT * FROM messages ORDER BY id")
        return
    for row in db.execute("""
        WITH links(mid,turn_id) AS (
            SELECT user_id,turn_id FROM v3_turns WHERE user_id IS NOT NULL
            UNION ALL SELECT message_id,turn_id FROM v3_replies JOIN v3_attempts ON attempt=id
        )
        SELECT m.*, t.turn_id, c.seq,
               (t.source=? AND a.instance IS NOT NULL) AS authorized
        FROM messages m LEFT JOIN links l ON l.mid=m.id
        LEFT JOIN v3_turns t ON t.turn_id=l.turn_id
        LEFT JOIN v3_closed c ON c.turn_id=t.turn_id
        LEFT JOIN v3_audience a ON a.turn_id=t.turn_id AND a.instance=?
        ORDER BY m.id""", (name, audience)):
        if boundary is not None and row["id"] > boundary and not row["turn_id"]:
            raise ValueError("Missing group turn association")
        yield row


def _message(row, rules, policy):
    text = row["content"]
    mid = row["id"]
    # Adding turn tables cannot change the identity of pre-ledger speech.
    fields = [row.get(key) or None for key in ("role", "sender", "agent_run_id", "generation_status")]
    info = dict(size=len(text), digest=message_hash(text), timestamp=row["timestamp"],
                signature=message_hash(json.dumps(fields)), turn=row.get("turn_id"))
    if (not is_memory_turn(row) or not text.strip() or
            (info["turn"] and not row["authorized"]) or policy._filter(rules, mid, text) is None):
        return dict(info, denied=True)
    # Use the same policy decision as extraction but retain original Unicode
    # coordinates. Never concatenate the two sides of a restricted interval.
    info["hidden"] = sorted([start, end] for _, start, end in rules[1].get(mid, ()))
    return info


def _pieces(mark, mid, info, baseline):
    """Disjoint absolute intervals. Only unchanged baseline rows inherit progress."""
    size = info["size"]
    if info.get("denied"):
        return [["invalidate", 0, 0], ["excluded", 0, size]]
    hidden = info["hidden"]
    parts = [["invalidate", 0, 0]] if hidden or info.get("changed") or info.get("event") else []
    if info.get("event"):
        return parts + ([["excluded", 0, size]] if hidden else [["correct", 0, 0]])
    spans = []
    if not baseline or mid > mark["cursor"] or hidden:
        start = 0
        off = mark["offset"]
        if baseline and not hidden and off and off["id"] == mid and info["digest"] == off["content_hash"]:
            start = off["offset"]
            if type(start) is not int or not 0 <= start < size:
                raise ValueError("Invalid legacy offset")
        spans.append((start, size))
    if baseline:
        for gap in mark["gaps"]:
            if gap["id"] == mid:
                if gap.get("content_hash") != info["digest"]:
                    spans.append((0, size))
                else:
                    spans.append((gap.get("start_char", 0), gap.get("end_char", size)))
    for start, end in spans:
        if not 0 <= start < end <= size:
            raise ValueError("Invalid legacy gap")
    edges = sorted({n for pair in [*hidden, *spans] for n in pair})
    for a, b in zip(edges, edges[1:]):
        if any(lo <= a < hi for lo, hi in hidden):
            parts.append(["excluded", a, b])
        elif any(lo <= a < hi for lo, hi in spans):
            for start in range(a, b, MAX_SLICE_CHARS):
                parts.append(["extract", start, min(b, start + MAX_SLICE_CHARS)])
    return parts


class Replay:
    def __init__(self, db, policy, trial_id):
        if db.in_transaction or getattr(db, "autocommit", False) is True:
            raise ValueError("Use an idle transactional connection")
        if not (policy.profile and policy.instance and trial_id):
            raise ValueError("Unbound replay")
        self.db, self.policy = db, policy
        db.execute("CREATE TABLE IF NOT EXISTS replay_state (id INTEGER PRIMARY KEY, scope TEXT, state TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS replay_changes (version INTEGER PRIMARY KEY, "
                   "stream TEXT, mid INTEGER, data TEXT)")
        db.execute("CREATE INDEX IF NOT EXISTS replay_source ON replay_changes(stream,mid,version)")
        db.execute("CREATE TABLE IF NOT EXISTS replay_done (version,kind,start,end,"
                   "PRIMARY KEY(version,kind,start,end))")
        scope = json.dumps([policy.profile, policy.instance, trial_id])
        with db:
            db.execute("INSERT OR IGNORE INTO replay_state VALUES(1,?,NULL)", (scope,))
            if db.execute("SELECT scope FROM replay_state WHERE id=1").fetchone()[0] != scope:
                raise ValueError("Wrong replay target")

    def _state(self):
        value = self.db.execute("SELECT state FROM replay_state WHERE id=1").fetchone()[0]
        return json.loads(value) if value else None

    def capture_snapshot(self, legacy_root, sources):
        """Capture once from an immutable legacy directory and complete source registry."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self._state() is not None:
                raise ValueError("Already captured")
            cursors, offsets, gaps = _legacy(legacy_root)
            if (cursors.keys() | offsets.keys() | gaps.keys()) - sources.keys():
                raise ValueError("Missing legacy stream")
            state = dict(marks={}, receipts={})
            for name, source in sorted(sources.items()):
                state["marks"][name] = dict(instance=source.instance, cursor=cursors.get(name, 0),
                                            offset=offsets.get(name), gaps=gaps.get(name, []))
            plan = self._scan(state, sources, {}, baseline=True)
            if plan.blockers:
                raise ValueError(plan.blockers)
            return plan.watermarks

    def plan_delta(self, sources, *, corrections=None, receipts=None):
        """Reconcile under a source freeze. Supply only opaque correction and action IDs.

        Map (stream, mid) to (positive sequence, opaque replacement event ID).
        Use the authoritative correction sequence, never delivery order. An exact
        retry is harmless. Older or conflicting updates abort the transaction.
        The replacement value stays with the host. Unknown action
        outcomes block replay until reconciled, never dispatch the action here.
        """
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            state = self._state()
            if state is None:
                raise ValueError("No baseline")
            for change in (corrections or {}).values():
                if (not isinstance(change, (tuple, list)) or len(change) != 2
                        or type(change[0]) is not int or change[0] < 1
                        or not isinstance(change[1], str) or not change[1].strip()):
                    raise ValueError("Invalid correction sequence or event")
            state["receipts"].update(receipts or {})
            return self._scan(state, sources, dict(corrections or {}))

    def _inventory(self, name, source, mark, blockers):
        if not source.allowed:
            return {}
        if not source.path or not Path(source.path).is_file():
            blockers.append(("missing database", name))
            return None
        with self.policy._read() as rules_db:
            rules = self.policy._rules(rules_db, name, "extract")
        with _read(source) as db:
            db.execute("BEGIN")
            table = "thoughts" if name == "reflection" else "messages"
            seq = db.execute("SELECT coalesce(max(seq),0) FROM sqlite_sequence WHERE name=?", (table,)).fetchone()[0]
            rev = (0 if name == "reflection" else
                   db.execute("SELECT revision FROM memory_source_state").fetchone()[0])
            if seq < mark.get("sequence", 0) or rev < mark.get("source_revision", 0):
                blockers.append(("older database", name))
                return None
            mark.update(sequence=seq, source_revision=rev)
            mark.setdefault("initial_revision", rev)
            current = {}
            for record in _rows(db, name, source.instance, self.policy.instance):
                row = dict(record)
                mid = row["id"]
                if row.get("turn_id") and row["authorized"] and row["seq"] is None:
                    blockers.append(("open", name, mid))
                current[mid] = _message(row, rules, self.policy)
            return current

    def _scan(self, state, sources, corrections, *, baseline=False):
        if state is None:
            raise ValueError("No baseline")
        marks = state["marks"]
        blockers = [("action", key) for key, status in state["receipts"].items()
                    if status not in ("confirmed", "cancelled")]
        plan = Plan(marks, set(), set(), set(), [], blockers)
        done = {tuple(row) for row in self.db.execute("SELECT * FROM replay_done")}
        order = {}
        with self.policy._read() as ledger:
            origins = [] if baseline else self.policy.group_origins(ledger)
            for name, origin in origins:
                if name in sources and sources[name].instance == origin:
                    continue
                if self.policy._rules(ledger, name, "extract") is not None:
                    blockers.append(("missing or replaced group", name))
        versions = self.policy.stream_versions([*marks, *sources, *(name for name, _ in origins), "@merge"])
        for name in sorted(marks.keys() | sources.keys()):
            source = sources.get(name)
            if source is None and name.startswith("group:"):
                # Only an effective, scoped whole-stream denial explains a
                # vanished source. A later join or individual deletion cannot.
                with self.policy._read() as ledger:
                    if self.policy._rules(ledger, name, "extract") is None:
                        source = Source(marks[name]["instance"], None, allowed=False)
            if not source or not source.instance:
                blockers.append(("missing", name))
                continue
            mark = marks.setdefault(name, dict(instance=source.instance, cursor=0, offset=None, gaps=[],
                                              upper=0, first=None))
            if (source.instance != mark["instance"] or versions[name] < mark.get("policy", 0)
                    or versions["@merge"] < mark.get("merge", 0)
                    or (name == "single" and source.instance != self.policy.instance)):
                blockers.append(("identity or policy", name))
                continue
            mark.update(policy=versions[name], allowed=source.allowed, merge=versions["@merge"])
            mark.setdefault("initial_policy", versions[name])
            mark.setdefault("initial_allowed", source.allowed)
            old = {mid: (v, json.loads(data)) for mid, v, data in self.db.execute(
                "SELECT mid,max(version),data FROM replay_changes WHERE stream=? GROUP BY mid", (name,))}
            current = self._inventory(name, source, mark, blockers)
            if current is None:
                continue
            if baseline:
                mark.update(upper=max(current, default=0), first=min(current, default=None))
                required = [g["id"] for g in mark["gaps"]]
                if mark["offset"]:
                    required.append(mark["offset"]["id"])
                if set(required) - current.keys():
                    blockers.append(("missing gap", name))
            if current and mark["first"] is None:
                mark["first"] = min(current)
            mark.update(tail=max(current, default=0), first_allowed=None)
            # Merge streams chronologically without reversing IDs on clock rollback.
            stream_time = float("-inf")
            for mid in sorted(old.keys() | current.keys()):
                version, previous = old.get(mid, (None, {}))
                prior = previous.get("info", {})
                info = current.get(mid)
                if info is None or prior.get("deleted"):
                    info = dict(size=prior["size"], denied=True, deleted=True)
                if mark["first_allowed"] is None and not info.get("denied"):
                    mark["first_allowed"] = mid
                last = prior.get("sequence", 0)
                previous_event = prior.get("event", "")
                if previous_event and not last:
                    raise ValueError("Unsequenced correction requires reconciliation")
                sequence, event = corrections.pop((name, mid), (last, previous_event))
                if sequence < last or (sequence == last and event != previous_event):
                    raise ValueError("Stale or conflicting correction", name, mid, sequence, last)
                if event:
                    info.update(event=event, sequence=sequence)
                    if info.get("hidden"):
                        blockers.append(("restricted correction", name, mid))
                if info != prior:
                    parts = _pieces(mark, mid, dict(info, changed=bool(prior)), baseline)
                    version = self.db.execute(
                        "INSERT INTO replay_changes(stream,mid,data) VALUES(?,?,?)",
                        (name, mid, json.dumps(dict(info=info, parts=parts)))).lastrowid
                else:
                    parts = previous["parts"]
                mark["revision"] = max(mark.get("revision", 0), version)
                stream_time = max(stream_time, info.get("timestamp", stream_time))
                for kind, start, end in parts:
                    part = Part(name, mid, version, kind, start, end, event, sequence)
                    plan.expected.add(part)
                    if kind == "excluded":
                        plan.excluded.add(part)
                    elif (version, kind, start, end) in done:
                        plan.processed.add(part)
                    else:
                        order[part] = (("invalidate", "correct", "extract").index(kind),
                                       stream_time, name, mid, start)
                        plan.pending.append(part)
        if corrections:
            raise ValueError("Unknown correction target")
        if self.policy.stream_versions(versions) != versions:
            raise RuntimeError("Source policy changed")
        plan.pending.sort(key=order.get)
        self.db.execute("UPDATE replay_state SET state=? WHERE id=1", (json.dumps(state),))
        return plan

    def _excerpt(self, db, part):
        """Fetch only the selected body, verifying it against the planned revision."""
        info = json.loads(self.db.execute("SELECT data FROM replay_changes WHERE version=?",
                                         (part.version,)).fetchone()[0])["info"]
        query = ("SELECT content,'assistant','',timestamp,NULL,NULL FROM thoughts WHERE id=?"
                 if part.stream == "reflection" else
                 "SELECT content,role,sender,timestamp,agent_run_id,generation_status FROM messages WHERE id=?")
        row = db.execute(query, (part.mid,)).fetchone()
        if (not row or message_hash(row[0]) != info["digest"] or row[3] != info["timestamp"]
                or message_hash(json.dumps([row[1], row[2] or None, row[4], row[5]])) != info["signature"]):
            raise RuntimeError("Source changed")
        return dict(source=part.stream, id=part.mid, role=row[1], sender=row[2], timestamp=row[3],
                    turn_id=info["turn"], content_hash=info["digest"], start_char=part.start,
                    end_char=part.end, content=row[0][part.start:part.end])

    def resume(self, sources, apply, *, limit):
        """Apply a bounded prefix to the same SQLite transaction as its receipts.

        Caller freezes source writes, verifies engine/lease and supplies a local
        memory-only reducer. True acknowledges a durable change or explicit skip.
        No network, files, tools or independent commits inside the callback.
        """
        if type(limit) is not int or limit < 0:
            raise ValueError("Invalid allowance")
        with self.db, ExitStack() as stack:
            self.db.execute("BEGIN IMMEDIATE")
            readers = {}
            stamp = self.policy.stream_stamp()
            plan = self._scan(self._state(), sources, {})
            if plan.blockers:
                return 0
            count = 0
            for part in plan.pending[:limit]:
                row = None
                if part.kind == "extract":
                    if part.stream not in readers:
                        readers[part.stream] = stack.enter_context(_read(sources[part.stream]))
                    row = self._excerpt(readers[part.stream], part)
                if self.policy.stream_stamp() != stamp:
                    raise RuntimeError("Source policy changed")
                if apply(self.db, part, row) is not True:
                    raise ValueError("Unacknowledged replay part")
                self.db.execute("INSERT INTO replay_done VALUES(?,?,?,?)",
                                (part.version, part.kind, part.start, part.end))
                count += 1
            if count:
                checked = self._scan(self._state(), sources, {})
                if (checked.blockers or checked.expected != plan.expected
                        or checked.watermarks != plan.watermarks):
                    raise RuntimeError("Replay inputs changed")
            return count
