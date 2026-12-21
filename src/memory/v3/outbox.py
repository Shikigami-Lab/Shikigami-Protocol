"""Restricted intents live in runner_jobs.pending until verified outside SQLite."""
from dataclasses import astuple
from hashlib import sha256
import json
import re
from unicodedata import normalize

from ..extraction_batches import message_hash
from ..source_policy import SourcePolicy, intersects_mask
from .operations import _evidence


class StaleEntry(ValueError):
    """A correction target changed before submission, with no matching write."""


ACTIONS = {'record', 'propose_tracking'}
_COMMON = {'op', 'reason', 'resolves', 'evidence', 'quote', 'quote_start'}
_RECORD = {'commitment_id', 'version', 'values', 'entry_id', 'expected_version'}
_PROPOSAL = {'title', 'topic', 'instruction', 'fields'}
_BOUNDARY = re.compile(r'[。！!；;]|\.(?!\d)')
_PREPARATION_NOTE = re.compile(r'[,，][^,，。！？!?；;]*(?:是|属于|算作)准备(?:工作|阶段|环节)(?:而已)?[。.!！]?\s*$')
_UNCERTAIN = re.compile(
    r'[?？没沒未不]|别记|禁止|'
    r'猜|推测|以为|可能|也许|似乎|大概|估计|应该|听说|假如|如果|计划|打算|将要|希望|明天|下次|吗|'
    r"\b(?:no|not|never|neither|without|maybe|perhaps|probably|guess|think|believe|suspect|"
    r"might|may|would|could|should|will|if|plan(?:ned)?|tomorrow|suppose|unsure)\b|n['’]t\b", re.I)
_OTHER = re.compile(
    r'他|她|别人|对方|朋友|同事|同学|同伴|队友|家人|邻居|你|有人|据说|转述|'
    r'(?:说|表示|写道|告诉我|提到)\s*[:,“"]|看到|看见|目睹|'
    r'\b(?:he|she|they|him|her|them|you|your|his|their|friend|colleague|someone|another)\b', re.I)
_ACTION = re.compile(r'完成|做了|做完|参加|跑|骑行|徒步|提交|进行了|执行了|观测|观察|测量|测了|看了|记录了|练习|测试')
_QUANTIFIED_ACTION = re.compile(r'[了过]\s*(?:\d|[零一二两三四五六七八九十百千])')
_BARE_MEASURE = re.compile(
    r'(?<![\u4e00-\u9fff])([\u4e00-\u9fff]+)\s*\d+(?:\.\d+)?\s*(?:公里|千米|米|次|趟|圈|组|遍|小时|分钟)')
_SELF_CONTEXT = re.compile(
    r'我本人|自己|本人|我|今天|昨天|昨晚|今晚|今早|昨早|早上|上午|中午|下午|晚上|'
    r'刚刚?|已经|一共|总计|共|又|也|才|已|\s')
_OTHER_ACTION = re.compile(
    r'\b(?!I\b|we\b|already\b|just\b|have\b)\w+\s+'
    r'(?:completed|finished|performed|ran|submitted|did|observed|measured|recorded|counted)\b', re.I)


def check_statement(manager, work, intent):
    """Check the sentence enclosing the quote, including text outside this page."""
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
        if not record or record[:3] != (row['timestamp'], 'user', row['content_hash']):
            raise ValueError('changed_original')
        text = record[4]
        if text[row['start_char']:row['end_char']] != row['content']:
            raise ValueError('changed_slice')
    start, end = ref['start_char'], ref['end_char']
    if message_hash(text) != ref['content_hash'] or text[start:end] != intent['quote']:
        raise ValueError('changed_quote')
    # A later measurement cannot override an explicit refusal elsewhere
    # in the same turn, even if a model cites only the measurement.
    whole = normalize("NFKC", text).casefold()
    if any(mark in whole for mark in ("不要记录", "不要记", "不许记", "别记录", "别记", "不用记",
            "不要帮我记", "do not record", "don't record", "don’t record", "don't log",
            "don’t log", "do not log", "do not track", "don't track", "don’t track")):
        raise ValueError("declined_tracking")
    left = 0
    for match in _BOUNDARY.finditer(text, 0, start):
        left = match.end()
    stop = _BOUNDARY.search(text, end - 1)
    right = stop.end() if stop else len(text)
    if intersects_mask(row.get('masked_spans'), left, right):
        raise ValueError('masked_context')
    sentence = normalize('NFKC', text[left:right])
    sentence = re.sub(r'(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])', '', sentence)
    if intent['op'] == 'propose_tracking':
        if re.search(r'不要|别记|禁止|拒绝|\bnot\b|n[’\x27]t\b', sentence, re.I):
            raise ValueError('declined_tracking')
        return
    if _UNCERTAIN.search(sentence) or _OTHER.search(sentence):
        raise ValueError('uncertain_statement')
    if '准备' in sentence:
        # A trailing classification can explain an exclusion, never supply the
        # recorded value. Use original offsets even when the quote spans both.
        note = _PREPARATION_NOTE.search(text, left, right)
        if not note or sentence.count('准备') != 1:
            raise ValueError('uncertain_statement')
        fact_quote = text[start:min(end, note.start())]
        if not all(_supported(value, fact_quote) for value in intent['values'].values()):
            raise ValueError('unsupported_values')
    # A named actor before an action is not an implicit first-person report.
    for clause in re.split(r'[,，而但]', sentence):
        action = _ACTION.search(clause)
        if action and _SELF_CONTEXT.sub('', clause[:action.start()]):
            raise ValueError('unclear_actor')
        # With an unfamiliar predicate, a leading noun could be another actor.
        # Do not infer self from the speaker or from a cropped quantity alone.
        if not action and (marker := _QUANTIFIED_ACTION.search(clause)):
            lead = clause[:marker.start()].strip()
            if '我' not in lead and '本人' not in lead and len(_SELF_CONTEXT.sub('', lead)) > 1:
                raise ValueError('unclear_actor')
        elif not action and (measure := _BARE_MEASURE.search(clause)):
            if len(_SELF_CONTEXT.sub('', measure[1])) > 2:
                raise ValueError('unclear_actor')
        if _OTHER_ACTION.search(clause):
            raise ValueError('unclear_actor')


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


def _supported(value, quote):
    if type(value) in (int, float):
        return re.search(r'(?<![\d.+-])' + re.escape(str(value)) + r'(?!\d|\.\d)', quote)
    return _text(value) and value in quote


def prepare(op, work, targets=()):
    """Derive authority and absolute source identity. Never forward model-supplied keys."""
    refs = op.get('evidence')
    if not isinstance(refs, list) or len(refs) != 1 or not _text(refs[0]):
        raise ValueError('invalid_evidence')
    row = work['rows'].get(refs[0])
    if not row or row.get('source') != 'single' or row.get('role') != 'user' or row.get('foreign_speaker'):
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
        if not values or not all(_supported(v, op['quote']) for v in values.values()):
            raise ValueError('unsupported_values')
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
    key = _hash([op['op'], op.get('commitment_id'), source, op.get('entry_id')])
    return dict(intent, op=op['op'], operation_id=key, source_id=source, source_refs=evidence,
                quote=op['quote'], evidence=refs)


def _span(intent):
    ref, = intent['source_refs']
    key = _hash([intent.get('commitment_id'), ref['source'], ref['id'], ref['content_hash']])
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
    rows = db.execute("""SELECT * FROM entry_receipts
                      WHERE message_key=? AND start_char<? AND end_char>?""", (key, end, start)).fetchall()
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
            if change['source_id'] != source:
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
        if task not in service.active(*owner):
            raise PermissionError()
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
