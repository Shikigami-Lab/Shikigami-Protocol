"""Read only material visible to a private persona review. No model or writes here."""
from collections import defaultdict, deque
from datetime import datetime
from hashlib import sha256
import json
import time

from . import diary, host, recall, topics, visibility
from ..extraction_batches import message_hash


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _spread(items):
    """Visit endpoints and bisect intervals, without over-weighting busy dates."""
    if items:
        yield items[0]
    if len(items) > 1:
        yield items[-1]
    pending = deque([(1, len(items) - 1)])
    while pending:
        left, right = pending.popleft()
        if left < right:
            i = (left + right) // 2
            yield items[i]
            pending.extend(((left, i), (i + 1, right)))


def exchanges(corpus):
    """Keep turns together. For pre-ledger history keep contiguous speaker pairs."""
    days = defaultdict(list)
    last = None
    for ref, offset, text in corpus:
        day = datetime.fromtimestamp(ref["timestamp"]).date().isoformat()
        turn = ref.get("turn_id")
        groups = days[day]
        if (not groups or turn != last or
                (not turn and ref["speaker_role"] == "user")):
            groups.append([])
        groups[-1].append(dict(ref, content=text, start_char=offset, end_char=offset + len(text),
                               quote_hash=message_hash(text)))
        last = turn
    return days


def sample(days, seen, page, *, dates=(), ids=(), after=None):
    """Read another page of whole exchanges. Never cut a message at the page edge."""
    pending = deque()
    for date in _spread(sorted(days)):
        if dates and not any(date == key or date[:7] == key for key in dates):
            continue
        groups = [g for g in days[date] if (not ids or any(r["id"] in ids for r in g))
                  and (after is None or any(r["id"] > after for r in g))
                  and any((r["id"], r["start_char"]) not in seen for r in g)]
        if groups:
            pending.append(iter(_spread(groups)))
    result = []
    while pending and page > 0:
        cursor = pending.popleft()
        group = next(cursor, None)
        if group:
            for r in group:
                key = r["id"], r["start_char"]
                if key not in seen:
                    result.append(r)
                    seen.add(key)
                    page -= len(r["content"])
            pending.append(cursor)
    return result


def _days(m):
    if not hasattr(m, "day_store") or not m._cfg.get("day_summary_enabled"):
        return {}
    return {r["date"]: r for r in diary._read(m, single_only=True, include_proof=True)[0]
            if r["status"] == "completed" and (r["summary"] or r["diary"])}


class Reading:
    """One fixed library per review, with a checkpoint only after successful settlement."""
    def __init__(self, m, corpus, previous, history=None, *, manual=True):
        self.history = history
        self.m = m
        self.page = host.options(m)["page_chars"]
        self.days = exchanges(corpus)
        self.seen = set()
        self.visible = visibility.authorized(m, active=True)
        self.facts = {f.id: f for f in self.visible if f.kind != "address"
                      and all(r["source"] == "single" for r in f.evidence)}
        with m.facts._connection(write=False) as db:
            self.topics = topics.visible_memberships(db, self.facts.values())
        self.journals = _days(m)
        self.material = {}
        self.sources = {}
        self.fact_keys = {}
        for fid, f in self.facts.items():
            key = "m" + str(len(self.fact_keys) + 1)
            self.fact_keys[fid] = key
            self.material[key] = [f.event_date or "", self.topics[fid], f.content, f.emotional_note or ""]
            self.sources[key] = f.evidence
        for date, r in self.journals.items():
            key = "d" + date
            self.material[key] = [r["summary"], r["diary"]]
            self.sources[key] = r["sources"]
        keys = {key: fid for fid, key in self.fact_keys.items()}
        hashes = {keys.get(k, k): _digest(v) for k, v in self.material.items()}
        last = previous.get("messages", 0)
        newest = max((r["id"] for r, _, _ in corpus), default=last)
        self.months = sorted(set(previous.get("months", [])) | {date[:7] for date in self.days})
        self.checkpoint = dict(items=hashes, messages=newest, months=self.months,
                               at=datetime.now().astimezone().isoformat())
        self.shown = {k for k in self.material if not previous or
                      previous["items"].get(keys.get(k, k)) != hashes[keys.get(k, k)]}
        self.changes = dict(first=not previous, last_review=previous.get("at"),
                            added_or_updated=sorted(self.shown) if previous else [],
                            removed=len(previous.get("items", {}).keys() - hashes.keys()),
                            new_messages=sum(1 for r, _, _ in corpus if r["id"] > last))
        self.initial = sample(self.days, self.seen, self.page, after=last if previous else None)
        if manual and previous and not self.initial and not self.shown:
            self._load_history()
            self.initial = sample(self.days, self.seen, self.page)
            self.shown.update(self.material)

    def _load_history(self):
        if self.history is not None:
            self.days = exchanges(self.history())
            self.history = None

    def valid(self):
        return ((not self.visible or self.visible.recheck())
                and all(f.expires_at is None or f.expires_at > time.time() for f in self.facts.values())
                and self.journals == _days(self.m))

    def context(self):
        return dict(review=self.changes, months=self.months,
                    memories={k: v for k, v in self.material.items() if k in self.shown and k.startswith("m")},
                    days={k: v for k, v in self.material.items() if k in self.shown and k.startswith("d")},
                    without_quotes=[k for k in self.material if k in self.shown and not self.sources[k]])

    def read(self, requests):
        """An agent can open dates, follow a source, or use V3 local retrieval."""
        if not isinstance(requests, list) or not requests or not all(isinstance(q,str) and q.strip() for q in requests):
            raise ValueError("invalid look")
        self._load_history()
        dates, keys = set(), set()
        for q in dict.fromkeys(requests):
            if q == "library":
                keys.update(self.material)
            elif q in self.material:
                keys.add(q)
            elif q in self.days or q in self.months or "d" + q in self.material:
                dates.add(q)
                keys.update(k for k in self.material if k.startswith("d" + q))
            else:
                hits = recall.select(self.m, q, limit=self.m._cfg.get("max_facts_in_prompt", 30))
                keys.update(self.fact_keys[f.id] for f in hits if f.id in self.fact_keys)
        self.shown.update(keys)
        ids = {r["id"] for k in keys for r in self.sources[k] if r["source"] == "single"}
        rows = sample(self.days, self.seen, self.page, ids=ids) if ids else []
        if dates:
            rows.extend(sample(self.days, self.seen, self.page, dates=dates))
        return rows, sorted(keys)
