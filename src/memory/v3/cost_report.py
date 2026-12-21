"""Per-run input estimates and scoped summaries of the durable budget ledger.

All amounts use the ledger's integer micro-units. Nothing here authorizes a send.
"""
from collections import Counter, defaultdict
from hashlib import sha256
from math import ceil


class InputMeter:
    """One per job, not per request. No prompts or fingerprints in the result."""

    sections = ("persona", "catalog", "mandates", "source", "tools")

    def __init__(self):
        self._seen = set()

    def measure(self, sections):
        from src.memory.recall_service import estimate

        counts, repeated = {}, 0
        for key, text in sections.items():
            if key not in self.sections or not isinstance(text, str):
                raise ValueError("Invalid prompt section")
            counts[key] = estimate(text)
            signature = (key, sha256(text.encode()).digest())
            if signature in self._seen:
                repeated += counts[key]
            self._seen.add(signature)
        return {"sections": counts, "repeated": repeated, "total": sum(counts.values())}


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError("Expected non-negative count")
    return value


class CostReport:
    """Caller filters ledger rows by profile and billing window before observing."""

    def __init__(self):
        self._rows = {}
        self._times = []
        self._changes = 0
        self._no_change = 0

    @classmethod
    def for_job(cls, ledger, profile_id, job_id):
        if not profile_id or not job_id:
            raise ValueError("Missing report scope")
        report = cls()
        for row in ledger.rows(profile_id=profile_id, job_id=job_id):
            report.observe(row)
        return report

    def record(self, key, feature, incoming, outgoing, *, charge=None, risk=0):
        self.observe(dict(attempt_id=key, purpose=feature,
                          state="settled" if charge is not None else "unknown",
                          input_tokens=incoming, output_tokens=outgoing,
                          cost=charge, reserved_cost=risk))

    def observe(self, row):
        state, key = row["state"], row["attempt_id"]
        if state not in ("reserved", "released", "sending", "unknown", "settled"):
            raise ValueError("Unknown attempt state")
        old = self._rows.get(key)
        if old and old["state"] in ("settled", "released"):
            if old["state"] != state or old["cost"] != row.get("cost"):
                raise ValueError("Inconsistent terminal receipt")
            return
        parts = row.get("parts") or {}
        counts = {field: _count(row.get(field) or 0) for field in
                  ("input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens", "vector_tokens")}
        self._rows[key] = dict(state=state, purpose=row["purpose"], cost=row.get("cost"),
                               risk=row.get("reserved_cost"), retry=bool(row.get("retry")),
                               parts={k: _count(parts.get(k, 0)) for k in InputMeter.sections},
                               repeated=_count(parts.get("repeated", 0)), counts=counts)

    def finish_job(self, *, latency_ms, changed, no_change):
        if changed and no_change:
            raise ValueError("Ambiguous outcome")
        self._times.append(_count(latency_ms))
        self._changes += _count(changed)
        self._no_change += int(no_change)

    def summary(self, turns, *, pending_since=(), now=None):
        turns = _count(turns)
        times = tuple(pending_since)
        oldest = max(0, int(now - min(times))) if times else 0
        by_feature = defaultdict(Counter)
        totals = Counter()
        sections = Counter()
        for row in self._rows.values():
            state = row["state"]
            if state == "released":
                continue
            counts = Counter()
            if state == "settled" and row["cost"] is None:
                counts["unpriced"] = 1
            elif state == "settled":
                counts["settled"] = _count(row["cost"])
            else:
                counts["reserve"] = _count(row["risk"] or 0)
                counts["unknown_risk"] = int(row["risk"] is None)
                counts["pending"] = 1
            if state != "reserved":
                counts["sends"] = 1
                counts["unknown"] = int(state != "settled" or row["cost"] is None)
                counts["retries"] = int(row["retry"])
                counts.update(row["counts"])
                counts["repeated"] = row["repeated"]
                sections.update(row["parts"])
            by_feature[row["purpose"]].update(counts)
            totals.update(counts)

        durations = sorted(self._times)
        def percentile(p):
            return durations[ceil(len(durations) * p) - 1] if durations else None

        per_100 = None
        if turns and not totals["pending"] and not totals["unknown"]:
            per_100 = totals["settled"] * 100 / turns
        return dict(turns=turns, sends=totals["sends"], settled=totals["settled"],
                    oldest_wait_s=oldest, backlog=len(times),
                    reserve=totals["reserve"], unknown=totals["unknown"],
                    unknown_risk=totals["unknown_risk"], pending=totals["pending"],
                    retries=totals["retries"], cost_per_100_turns=per_100,
                    estimated_input=dict(sections),
                    repeated_ratio=totals["repeated"] / max(1, sum(sections.values())),
                    jobs=len(durations), no_change=self._no_change, changes=self._changes,
                    job_p50_ms=percentile(0.5), job_p95_ms=percentile(0.95),
                    by_feature={key: dict(value) for key, value in by_feature.items()})
