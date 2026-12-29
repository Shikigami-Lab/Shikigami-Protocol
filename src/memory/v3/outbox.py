"""Restricted intents live in runner_jobs.pending until verified outside SQLite."""
from dataclasses import astuple
from hashlib import sha256
import json
import math

from ..extraction_batches import message_hash
from ..source_policy import SourcePolicy, intersects_mask
from .operations import _evidence, bind_message


class StaleEntry(ValueError):
    """The destination cannot be verified before submission."""


ACTIONS = {'record', 'propose_tracking'}
_COMMON = {'op', 'reason', 'resolves', 'evidence', 'quote', 'quote_start'}
_RECORD = {'commitment_id', 'version', 'values', 'entry_id', 'expected_version'}
_PROPOSAL = {'title', 'topic', 'instruction', 'fields'}


def _window_scope(manager, work):
    """All versions frozen for this source, including already covered pages."""
    if work.get("retry"):
        # Rehydration verifies the original key against the live log versions.
        return {m["id"]: m["version"] for m in work["mandates"]}
    with manager.facts._connection(write=False) as db:
        row = db.execute("SELECT pages FROM v3_windows WHERE id=? AND issued=?",
                         (work['window'], work['key'])).fetchone()
    if not row or not row[0]:
        raise ValueError('stale_window')
    page = json.loads(row[0])[0]
    return dict(page['done'] + page['pending'])


def check_statement(manager, work, intent):
    """Check the entire source turn, including text outside this page."""
    row = work['rows'][intent['evidence'][0]]
    ref, = intent['source_refs']
    text = row['content']
    if 'start_char' in row:
        from .visibility import _verify_stream
        if not getattr(manager, '_storage_root', None):
            raise ValueError('missing_original')
        version = manager.engine_version
        policy = SourcePolicy(manager._storage_root, version.profile_instance, profile_id=version.profile_id)
        record = _verify_stream(manager, policy, 'single', {row['id']}).get(row['id'])
        if not record or record[3] or record[:3] != (row['timestamp'], 'user', row['content_hash']):
            raise ValueError('changed_original')
        text = record[4]
        if text[row['start_char']:row['end_char']] != row['content']:
            raise ValueError('changed_slice')
    start, end = ref['start_char'], ref['end_char']
    if message_hash(text) != ref['content_hash'] or text[start:end] != intent['quote']:
        raise ValueError('changed_quote')
    if intersects_mask(row.get('masked_spans'), 0, len(text)):
        raise ValueError('masked_context')
    if intent['op'] == 'propose_tracking':
        return
    # A scheduled continuation includes the preceding authorized tail, not
    # necessarily the entire first page. Bind it to the same message boundary.
    if row['content'] != text:
        previous = work.get('state', {}).get('previous_page', ())
        prefix = ''.join(r['content'] for r in previous
                         if r['source'] == row['source'] and r['id'] == row['id'])
        if (not prefix or 'window' not in work or 'authorization' not in work
                or row['end_char'] != len(text) or not text[:row['start_char']].endswith(prefix)):
            raise ValueError('incomplete_context')
    if 'window' in work and 'authorization' in work:
        # Ephemeral host-only data. Removed before admission or file access.
        intent['_window_scope'] = _window_scope(manager, work)


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS entry_receipts(
        message_key TEXT, start_char INTEGER, end_char INTEGER, payload_hash TEXT NOT NULL,
        receipt TEXT, PRIMARY KEY(message_key,start_char,end_char))""")


def _hash(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _positive(value):
    return type(value) is int and value > 0


def _valid_value(value):
    """Validate storage format only. The exact quote anchors the model's interpretation."""
    return _text(value) or type(value) is int or (type(value) is float and math.isfinite(value))


def prepare(op, work, targets=()):
    """Derive authority and absolute source identity. Never forward model-supplied keys."""
    if 'evidence' not in op:
        op = bind_message(op, work['rows'])
    refs = op.get('evidence')
    if not isinstance(refs, list) or len(refs) != 1 or not _text(refs[0]):
        raise ValueError('invalid_evidence')
    row = work['rows'].get(refs[0])
    if not row or row.get('source') != 'single' or row.get('role') != 'user' or any(
            row.get(flag) for flag in ('foreign_speaker', 'no_record', 'denied', 'withdrawn')):
        raise ValueError('invalid_speaker')
    anchor, evidence = _evidence(op, work['rows'])
    if op['op'] == 'record':
        task = next((t for t in work['mandates'] if t['id'] == op.get('commitment_id')), None)
        if (not task or task.get('status') != 'active' or not _positive(op.get('version'))
                or op['version'] != task['version'] or op.keys() - _COMMON - _RECORD):
            raise ValueError('invalid_mandate')
        if 'entry_id' in op or 'expected_version' in op:
            if not _text(op.get('entry_id')) or not _positive(op.get('expected_version')):
                raise ValueError('invalid_target')
            if not targets or [task['id'], op['entry_id'], op['expected_version']] not in targets:
                raise ValueError('hidden_entry')
        values = op.get('values')
        if not isinstance(values, dict) or values.keys() - set(task['fields']):
            raise ValueError('invalid_fields')
        values = {k: v for k, v in values.items() if v is not None and v != ''}
        if not values or not all(_valid_value(v) for v in values.values()):
            raise ValueError('invalid_values')
        intent = {k: op[k] for k in _RECORD if k in op}
        intent['values'] = values
    elif op['op'] == 'propose_tracking':
        fields = op.get('fields')
        if (op.keys() - _COMMON - _PROPOSAL or not isinstance(fields, list) or not fields
                or not all(map(_text, fields)) or len(set(fields)) != len(fields)
                or not all(_text(op.get(k)) for k in ('title', 'topic', 'instruction'))):
            raise ValueError('invalid_proposal')
        intent = {k: op[k] for k in _PROPOSAL}
    else:
        raise ValueError('invalid_command')
    source = _hash(astuple(anchor))
    if work.get('direct_chat') and op['op'] == 'record' and not op.get('entry_id'):
        # Native tools receive the whole turn. Distinguish its individual
        # appends without inventing text offsets or depending on call order.
        item = _hash(intent['values'])
        evidence[0]['item'] = item
        source = _hash([source, item])
    key = _hash([op['op'], op.get('commitment_id'), source, op.get('entry_id')])
    return dict(intent, op=op['op'], operation_id=key, source_id=source, source_refs=evidence,
                quote=op.get('quote', row['content']), evidence=refs)


def _span(intent, *, alternate=False):
    ref, = intent['source_refs']
    scope = [intent.get('commitment_id'), ref['source'], ref['id'], ref['content_hash']]
    if intent.get('entry_id'):
        scope.append(intent['entry_id'])
    elif intent['op'] == 'record':
        item = ref.get('item')
        if alternate:
            item = None if item else _hash(intent['values'])
        if item:
            scope.append(item)
    key = _hash(scope)
    return key, ref['start_char'], ref['end_char']


def _payload_hash(intent):
    return _hash({k: v for k, v in intent.items() if k in _RECORD or k in _PROPOSAL})


def conflicts(intents):
    """Do not let model order choose between incompatible readings of one span."""
    spans = sorted((*_span(intent), oid) for oid, intent in intents.items())
    blocked = set()
    previous_key, right, previous_oid = None, 0, None
    for key, start, end, oid in spans:
        if key == previous_key and start < right:
            blocked.update((previous_oid, oid))
            if end <= right:
                continue
        previous_key, right, previous_oid = key, end, oid
    return blocked


def previous(db, intent):
    key, start, end = _span(intent)
    # A later background extraction can cite a span of a whole-turn append.
    alternate, _, _ = _span(intent, alternate=True)
    rows = db.execute("""SELECT * FROM entry_receipts
                      WHERE message_key IN (?,?) AND start_char<? AND end_char>?""",
                      (key, alternate, end, start)).fetchall()
    if rows:
        if len(rows) != 1 or rows[0]['payload_hash'] != _payload_hash(intent):
            raise ValueError('entry_conflict')
        row = rows[0]
        if row['receipt']:
            return json.loads(row['receipt'])
        # A different span produces a different service idempotency key.
        # Only the exact original can safely reconcile a missing receipt.
        if (start, end) != (row['start_char'], row['end_char']):
            raise ValueError('entry_pending')


def reserve(db, intent):
    db.execute('INSERT OR IGNORE INTO entry_receipts VALUES(?,?,?,?,NULL)',
               (*_span(intent), _payload_hash(intent)))


def release_stale(db, intent):
    """Only after StaleEntry, in the same transaction as retiring the pending intent."""
    return db.execute("""DELETE FROM entry_receipts WHERE message_key=? AND start_char=?
                      AND end_char=? AND payload_hash=? AND receipt IS NULL""",
                      (*_span(intent), _payload_hash(intent))).rowcount


def confirm(db, intent, receipt):
    if not db.execute("""UPDATE entry_receipts SET receipt=? WHERE message_key=? AND start_char=?
                      AND end_char=? AND payload_hash=? AND (receipt IS NULL OR receipt=?)""",
                      (json.dumps(receipt), *_span(intent), _payload_hash(intent), json.dumps(receipt))).rowcount:
        raise ValueError('entry_conflict')


def _check_target(rows, intent):
    """Return the exact committed revision if this is a lost-receipt replay."""
    target, expected = intent['entry_id'], intent['expected_version']
    source = intent['source_id']
    current = next((row for row in rows if row['entry_id'] == target), None)
    # A later edit can hide a successful write whose receipt was lost. Only
    # complete, unrelated histories prove that it is safe to release the span.
    recovered = None
    for row in rows:
        history = row.get('history', [row])
        if (not _positive(row['version']) or len(history) != row['version']
                or row.get('source_id') != history[-1].get('source_id')):
            raise ValueError('entry_conflict')
        for index, change in enumerate(history, 1):
            if (not _positive(change.get('version')) or change['version'] != index
                    or not _text(change.get('source_id'))):
                raise ValueError('entry_conflict')
            if change['source_id'] != source or (current is not None and row is not current and index > 1):
                continue
            if (recovered or row is not current or index != expected + 1
                    or _hash(change.get('values')) != _hash(intent['values'])):
                raise ValueError('entry_conflict')
            recovered = index
    if recovered or current and current['version'] == expected:
        return recovered
    raise StaleEntry('stale_entry')


def deliver(service, version, work, intent, admit):
    """No open fact transaction. The service also enforces the grant at file replacement."""
    owner = version.profile_id, version.profile_instance
    record = intent['op'] == 'record'
    target = intent.get('entry_id')
    recovered = None
    if record:
        task = next(t for t in work['mandates'] if t['id'] == intent['commitment_id'])
        active = service.active(*owner)
        if task not in active:
            raise PermissionError()
        scope = intent.pop('_window_scope', None)
        if 'window' in work and (not scope or scope.get(task['id']) != task['version']):
            raise StaleEntry('stale_window')
        if target:
            view = service.preview(*owner, task['id'])
            if view['task'] != task:
                raise PermissionError()
            recovered = _check_target(view['rows'], intent)
    prior = admit(intent)
    if prior is not None:
        return prior, False
    if recovered:
        # Fresh local receipt only. Do not overwrite a later user edit.
        return dict(op='record', status='updated', id=task['id'], version=task['version'],
                    entry_id=target, entry_version=recovered), True
    receipt = service.apply(*owner, intent)
    status = ('updated' if target else 'recorded') if record else 'proposed'
    if (not isinstance(receipt, dict) or receipt.get('status') != status
            or not _text(receipt.get('id')) or not _positive(receipt.get('version'))):
        raise ValueError('missing_receipt')
    result = dict(op=intent['op'], status=status, id=receipt['id'], version=receipt['version'])
    if not record:
        return result, True
    entry = receipt.get('entry_id')
    revision = receipt.get('entry_version')
    if (receipt['id'] != task['id'] or receipt['version'] != task['version']
            or not _text(entry) or not _positive(revision)
            or target and (entry != target or revision != intent['expected_version'] + 1)):
        raise ValueError('wrong_receipt')
    view = service.preview(*owner, task['id'])
    row = next((r for r in view['rows'] if r['entry_id'] == entry), None)
    if (view['task'] != task or not row or row['version'] != revision
            or row['source_id'] != intent['source_id']
            or any(type(row['values'].get(k)) is not type(v) or row['values'][k] != v
                   for k, v in intent['values'].items())):
        raise ValueError('unverified_entry')
    return dict(result, entry_id=entry, entry_version=revision), True
