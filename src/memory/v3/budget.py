"""Host-wide V3 ledger. Integer money units, one trusted policy and billing clock per file."""
import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from uuid import uuid4


class BudgetDenied(RuntimeError):
    """Pause the caller. Never retry a dispatch on a ledger error."""


@dataclass(frozen=True)
class Limits:
    profile_calls: int | None = None
    global_calls: int | None = None
    profile_cost: int | None = None
    global_cost: int | None = None


@dataclass(frozen=True)
class Rates:
    """Per token. Input is the cache miss rate, output excludes reasoning."""
    input: int
    output: int
    cached: int | None = None
    reasoning: int | None = None

    def prices(self):
        return (self.input, self.output, self.input if self.cached is None else self.cached,
                self.output if self.reasoning is None else self.reasoning)


@dataclass(frozen=True)
class Call:
    """A missing generation bound delegates output length to the provider."""
    profile_id: str
    job_id: str
    purpose: str
    model: str
    input_bound: int | None
    output_bound: int | None
    rates: Rates | None
    attempt_id: str = field(default_factory=lambda: uuid4().hex)
    retry: int = 0
    parts: dict = field(default_factory=dict)
    vector_key: str | None = None


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0  # includes cache hits
    output_tokens: int = 0  # excludes reasoning
    cached_tokens: int = 0  # subset of input_tokens or, for embeddings, vector_tokens
    reasoning_tokens: int = 0
    vector_tokens: int = 0


def _check(*numbers):
    if any(type(n) is not int or not 0 <= n < 2**63 for n in numbers):
        raise BudgetDenied('missing or invalid bound, rate or counter')


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9_.:/@+-]{1,200}', value):
        raise BudgetDenied('invalid identifier')
    return value


class BudgetLedger:
    """Keep the SQLite file and its .initialized marker together outside engine generations."""

    def __init__(self, path, limits: Limits, *, day=lambda: date.today().isoformat(), strict=True,
                 create=True, namespace=''):
        self.namespace = namespace
        self.path = Path(path).absolute()
        self.marker = self.path.with_name(self.path.name + '.initialized')
        self.day, self.limits, self.strict = day, limits, strict
        _check(*(n for n in asdict(limits).values() if n is not None))
        fresh = not self.path.exists() and not self.marker.exists()
        if fresh and not create:
            raise FileNotFoundError(self.path)
        try:
            if fresh:
                # Only a new pair may create storage. Interrupted initialization fails closed.
                with self.marker.open('xb') as marker:
                    # R14 copies this exact 32-hex identity. Its low half is the dispatch sequence.
                    marker.write(uuid4().hex[:16].encode('ascii') + b'0' * 16)
                    marker.flush()
                    os.fsync(marker.fileno())
                self.path.touch(exist_ok=False)
            self._identity = self.marker.read_bytes()[:16]
        except OSError:
            raise BudgetDenied('cannot open ledger marker') from None
        with self._db(initialize=fresh) as db:
            if not fresh:
                return
            db.execute("""CREATE TABLE attempts(
                attempt_id TEXT PRIMARY KEY, profile_id TEXT, job_id TEXT, purpose TEXT,
                provider TEXT, model TEXT, day TEXT, retry INTEGER, parts TEXT, vector INTEGER,
                input_bound INTEGER, output_bound INTEGER, prices TEXT, reserved_cost INTEGER,
                state TEXT, receipt_id TEXT, cost INTEGER, input_tokens INTEGER, output_tokens INTEGER,
                cached_tokens INTEGER, reasoning_tokens INTEGER, vector_tokens INTEGER,
                elapsed_ms INTEGER, error TEXT, actual_model TEXT, UNIQUE(provider, receipt_id))""")
            db.execute('CREATE INDEX by_state_day ON attempts(state, day)')
            db.execute('CREATE INDEX by_profile_job ON attempts(profile_id, job_id)')
            db.execute('CREATE INDEX by_job ON attempts(job_id)')

    @contextmanager
    def _db(self, *, write=True, initialize=False):
        try:
            with closing(sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                marker = self.marker.read_bytes()
                if not re.fullmatch(rb'[0-9a-f]{32}\+?', marker) or marker[:16] != self._identity:
                    raise BudgetDenied('invalid ledger marker')
                used = int(marker[16:32], 16) != 0
                if used != marker.endswith(b'+'):
                    raise BudgetDenied('inconsistent ledger marker')
                if initialize:
                    db.execute('CREATE TABLE ledger_identity(id BLOB PRIMARY KEY)')
                    db.execute('INSERT INTO ledger_identity VALUES(?)', (marker,))
                else:
                    if [r[0] for r in db.execute('SELECT id FROM ledger_identity LIMIT 2')] != [marker[:32]]:
                        raise BudgetDenied('ledger identity or dispatch sequence mismatch')
                    if used and not db.execute('SELECT 1 FROM attempts LIMIT 1').fetchone():
                        raise BudgetDenied('used ledger is empty')
                yield db
        except sqlite3.IntegrityError:
            raise BudgetDenied('duplicate attempt or receipt') from None
        except (sqlite3.Error, OSError):
            raise BudgetDenied('ledger unavailable') from None

    def record_response_shape(self, attempt_id, finish, present, kind, chars):
        """Optional diagnostics, separate from billing and never a response dump."""
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS response_shapes(
                attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
                finish_reason TEXT NOT NULL, content_present INTEGER NOT NULL,
                content_type TEXT NOT NULL, content_chars INTEGER)""")
            db.execute("INSERT INTO response_shapes VALUES(?,?,?,?,?)",
                       (attempt_id, finish, int(present), kind, chars))

    def rows(self, *, profile_id=None, job_id=None):
        sql = 'SELECT * FROM attempts'
        filters, params = [], []
        if profile_id is not None:
            filters.append('profile_id=?')
            params.append(profile_id)
        if job_id is not None:
            filters.append('job_id=?')
            params.append(job_id)
        if filters:
            sql += ' WHERE ' + ' AND '.join(filters)
        with self._db(write=False) as db:
            rows = [dict(r) for r in db.execute(sql + ' ORDER BY rowid', params)]
        for row in rows:
            row['parts'] = json.loads(row['parts'])
        return rows

    def _check_limits(self, db, day, profile, bound):
        limits = self.limits
        for owner, calls, amount in ((None, limits.global_calls, limits.global_cost),
                                     (profile, limits.profile_calls, limits.profile_cost)):
            if calls is None and amount is None:
                continue
            # Carry all unsettled attempts, even those from earlier days or engine generations.
            count, priced, spent = db.execute("""
                SELECT count(*), count(charge), coalesce(sum(charge),0) FROM (
                    SELECT CASE WHEN state='settled' THEN cost ELSE reserved_cost END AS charge
                    FROM attempts WHERE (? IS NULL OR profile_id=?)
                    AND (state IN ('reserved','sending','unknown') OR (day=? AND state='settled'))
                )""", (owner, owner, day)).fetchone()
            if calls is not None and count >= calls:
                raise BudgetDenied('daily request limit')
            if amount is not None and (count != priced or bound is None or spent + bound > amount):
                raise BudgetDenied('daily amount unavailable')

    def reserve(self, call: Call, provider: str, *, vector=False):
        if self.namespace:
            from dataclasses import replace
            call = replace(call, job_id=self.namespace + call.job_id)
        for value in (call.attempt_id, call.profile_id, call.job_id, call.model, call.purpose, provider):
            _id(value)
        if set(call.parts) - {'persona', 'catalog', 'mandates', 'source', 'tools', 'repeated'}:
            raise BudgetDenied('invalid input categories')
        _check(call.retry, call.input_bound, *call.parts.values())
        if call.output_bound is not None:
            _check(call.output_bound)
        elif self.limits.global_cost is not None or self.limits.profile_cost is not None:
            raise BudgetDenied('strict spending requires a configured model output bound')
        if not call.input_bound or (call.output_bound == 0) != vector:
            raise BudgetDenied('missing input or output bound')
        prices = bound = None
        if call.rates is not None:
            prices = call.rates.prices()
            _check(*prices)
            incoming, outgoing, cached, thinking = prices
            if call.output_bound is not None:
                bound = (call.input_bound * max(incoming, cached)
                         + call.output_bound * max(outgoing, thinking))
                _check(bound)
        elif self.strict:
            raise BudgetDenied('missing trusted rates')
        with self._db() as db:
            today = date.fromisoformat(self.day()).isoformat()
            self._check_limits(db, today, call.profile_id, bound)
            if vector and call.vector_key is not None:
                # A parent job can own many batches. Serialize identical batches
                # across jobs, including older attempts named by fingerprint.
                key = _id(self.namespace + "vectors." + call.vector_key)
                db.execute("""CREATE TABLE IF NOT EXISTS vector_attempts(
                    profile_id TEXT, batch TEXT, attempt_id TEXT, PRIMARY KEY(profile_id,batch))""")
                if db.execute("""SELECT 1 FROM attempts
                        WHERE profile_id=? AND state IN ('reserved','sending','unknown')
                        AND (job_id=? OR attempt_id=(SELECT attempt_id FROM vector_attempts
                            WHERE profile_id=? AND batch=?)) LIMIT 1""",
                              (call.profile_id, key, call.profile_id, key)).fetchone():
                    raise BudgetDenied('unresolved embedding attempt')
                db.execute("INSERT OR REPLACE INTO vector_attempts VALUES(?,?,?)",
                           (call.profile_id, key, call.attempt_id))
            db.execute("""INSERT INTO attempts(attempt_id,profile_id,job_id,purpose,provider,model,
                          day,retry,parts,vector,input_bound,output_bound,prices,reserved_cost,state)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'reserved')""",
                       (call.attempt_id, call.profile_id, call.job_id, call.purpose, provider,
                        call.model, today, call.retry, json.dumps(call.parts), vector, call.input_bound,
                        call.output_bound, json.dumps(prices), bound))

    def start(self, attempt_id):
        with self._db() as db:
            if not db.execute("""UPDATE attempts SET state='sending'
                              WHERE attempt_id=? AND state='reserved' AND day=?""",
                              (attempt_id, self.day())).rowcount:
                raise BudgetDenied('not reserved for today')
            # Serialize both advances under BEGIN IMMEDIATE before HTTP. A crash
            # between fsync and commit leaves a mismatch, never permission to send.
            current = db.execute('SELECT id FROM ledger_identity').fetchone()[0]
            seq = int(current[16:], 16) + 1
            if seq >= 2**64:
                raise BudgetDenied('dispatch sequence exhausted')
            token = self._identity + b'%016x' % seq
            db.execute('UPDATE ledger_identity SET id=?', (token,))
            with self.marker.open('r+b') as marker:
                marker.write(token + b'+')
                marker.flush()
                os.fsync(marker.fileno())

    def release(self, attempt_id):
        with self._db() as db:
            if not db.execute("""UPDATE attempts SET state='released'
                              WHERE attempt_id=? AND state='reserved'""", (attempt_id,)).rowcount:
                raise BudgetDenied('cannot prove unsent')

    def recover(self):
        """Run only at exclusive host startup, before any worker is allowed to send."""
        with self._db() as db:
            db.execute("UPDATE attempts SET state='released' WHERE state='reserved'")
            db.execute("UPDATE attempts SET state='unknown', error='interrupted' WHERE state='sending'")

    def unknown(self, attempt_id, error, elapsed_ms, actual_model=None):
        _check(elapsed_ms)
        if actual_model is not None:
            try:
                _id(actual_model)
            except BudgetDenied:
                actual_model = None  # Invalid provider metadata cannot prevent the risk transition.
                error = 'model_mismatch'
        with self._db() as db:
            db.execute("""UPDATE attempts SET state='unknown',error=?,elapsed_ms=?,actual_model=?
                       WHERE state='sending' AND attempt_id=?""",
                       (_id(error), elapsed_ms, actual_model, attempt_id))

    def settle(self, attempt_id, receipt_id, usage: Usage, *, elapsed_ms=None, actual_model=None,
               error=None):
        """Reconcile one verified final usage record against the original price snapshot."""
        _id(receipt_id)
        if error is not None:
            _id(error)
        if actual_model is not None:
            _id(actual_model)
        if elapsed_ms is not None:
            _check(elapsed_ms)
        counts = asdict(usage)
        _check(*counts.values())
        with self._db() as db:
            row = db.execute('SELECT * FROM attempts WHERE attempt_id=?', (attempt_id,)).fetchone()
            if not row:
                raise BudgetDenied('attempt not pending')
            priced = row['model'].removeprefix('models/')
            observed = row['actual_model']
            if (row['error'] == 'model_mismatch' or
                    (observed is not None and observed.removeprefix('models/') != priced)):
                raise BudgetDenied('recorded model mismatch')
            if error == 'model_mismatch' or (
                    actual_model is not None and actual_model.removeprefix('models/') != priced):
                # A late receipt can itself be the first evidence of a mismatch.
                # Persist the hold before rejecting it, even if a later retry omits the model.
                db.execute("""UPDATE attempts SET state='unknown', error='model_mismatch', actual_model=?
                              WHERE attempt_id=? AND state IN ('sending','unknown')""",
                           (actual_model, attempt_id))
                db.commit()
                raise BudgetDenied('receipt model mismatch')
            if row['receipt_id'] == receipt_id and all(
                    row[k] == v for k, v in counts.items()):
                return False
            if row['receipt_id'] or row['state'] not in ('sending', 'unknown'):
                raise BudgetDenied('attempt not pending')
            incoming = usage.input_tokens + usage.vector_tokens
            outgoing = usage.output_tokens + usage.reasoning_tokens
            if (usage.cached_tokens > incoming or incoming > row['input_bound']
                    or (row['output_bound'] is not None and outgoing > row['output_bound']) or not incoming
                    or (usage.input_tokens if row['vector'] else usage.vector_tokens)):
                raise BudgetDenied('inconsistent usage or bound')
            prices = json.loads(row['prices'])
            cost = None
            if prices:
                prompt, output, cached, reasoning = prices
                cost = ((incoming - usage.cached_tokens) * prompt + usage.cached_tokens * cached
                        + usage.output_tokens * output + usage.reasoning_tokens * reasoning)
            state = 'settled' if prices else 'unknown'
            db.execute("""UPDATE attempts SET state=?,receipt_id=?,cost=?,input_tokens=?,
                       output_tokens=?,cached_tokens=?,reasoning_tokens=?,vector_tokens=?,
                       elapsed_ms=coalesce(?,elapsed_ms),actual_model=coalesce(?,actual_model),
                       error=coalesce(?,error)
                       WHERE attempt_id=?""",
                       (state, receipt_id, cost, *counts.values(), elapsed_ms, actual_model, error, attempt_id))
            return True
