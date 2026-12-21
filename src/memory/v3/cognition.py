"""On-demand portrait and persona revisions. Only the generation DB owns V3 edits."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time

from src.config.prompt_loader import get_locale, get_prompt
from src.core.persona_evolution import _validate_evolution_output
from src.core.user_portrait import (_normalize_portrait_payload, _resolve_user_intro,
                                    recent_context_status, recent_context_ttl_hours)
from src.memory.engine import StaleEngine
from src.memory.source_guard import epoch
from src.memory.source_policy import SourcePolicy
from src.prompt.macros import build_macro_table, expand_macros
from src.utils.persona_context import persona_prompt_parts, resolve_user_name
from . import host, operations, scheduler, specialist, visibility
from .budget import BudgetDenied
from .transport import SendError

_KEYS = {"portrait": "user_portrait", "evolution": "persona_evolved"}
_EDIT = {"portrait": {"content"}, "evolution": {"base_prompt", "style_constraint", "core_anchor"}}
_DERIVED = {"portrait": {"content", "recent_context", "contextual_details", "address_forms",
                         "last_input_signature", "refresh_count", "updated_at"},
            "evolution": {"base_prompt", "style_constraint", "core_anchor", "memory_generation",
                          "evolved_at", "evolution_count", "change_summary", "reason"}}


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _digest(value):
    return sha256(_json(value).encode()).hexdigest()


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS v3_cognition(
        kind TEXT, version INTEGER, prior TEXT NOT NULL, draft TEXT NOT NULL,
        action TEXT, reason TEXT, created REAL, template TEXT, job_id TEXT,
        PRIMARY KEY(kind,version))""")
    db.execute("""CREATE TABLE IF NOT EXISTS v3_cognition_receipts(
        job_id TEXT, purpose TEXT, status TEXT, PRIMARY KEY(job_id,purpose))""")


def _enabled(m, card, kind):
    key = "user_portrait_config" if kind == "portrait" else "persona_evolved"
    flag = m._cfg.get("v3_" + kind + "_enabled")
    return (card.get(key) or {}).get("enabled", True) if flag is None else flag


def _owner(m, profile):
    root = Path(m._storage_root).absolute()
    return (m.engine_version.profile_id == m._profile_id and m.engine_version == m.facts.version
            and profile.get("profile_id", m._profile_id) == m._profile_id
            and root == Path(getattr(profile, "memory_root", root)).absolute()
            and root == m.engine_registry.root)


def _scope(m):
    version = m.engine_version
    policy = SourcePolicy(m._storage_root, version.profile_instance, profile_id=m._profile_id)
    marker = epoch(m._storage_root)
    allow = policy.permits_projection() and marker is not None
    if allow:
        policy.track({}, (), marker)
    return marker, allow and marker == "" and policy.version() == 0, allow


def _origin(profile, kind):
    # A style edit must not retire a user's portrait. Legacy switches and
    # cadence settings are not authored content, nor are loader defaults.
    block = profile.get(_KEYS[kind]) or {}
    inputs = {k: block[k] for k in _DERIVED[kind] if block.get(k)}
    if kind == "evolution":
        inputs["authored"] = [profile.get(k) or "" for k in
                              ("base_prompt", "style_constraint", "code_expression_constraint")]
    else:
        inputs["user"] = profile.get("user_persona") or {}
    return _digest(inputs)


def _baseline(profile, kind, inherit):
    block = profile.get(_KEYS[kind]) or {}
    fields = {k: v for k, v in block.items() if k in _DERIVED[kind]}
    legacy = bool(any(fields.values()))
    if not inherit or fields.get("memory_generation"):
        fields, legacy = {}, False
    return dict(fields=fields, refs=[], legacy=legacy, origin=_origin(profile, kind), proof=_digest([]))


def _usable(draft, origin, scope, verify):
    if draft["origin"] != origin or (draft["legacy"] and not scope[1]):
        return False
    refs = draft.get("refs")
    if not isinstance(refs, list) or _digest(refs) != draft.get("proof"):
        return False
    return not refs or (scope[2] and verify is not None and 0 in verify({0: refs}))


def _block(profile, kind, draft, marker):
    block = {k: v for k, v in (profile.get(_KEYS[kind]) or {}).items() if k not in _DERIVED[kind]}
    block.update(draft["fields"])
    if kind == "portrait":
        ttl = recent_context_ttl_hours(profile.get("user_portrait_config"))
        if recent_context_status(block, ttl, time.time())["expired"]:
            block.pop("recent_context", None)
    elif block.get("base_prompt") or block.get("core_anchor"):
        block["memory_generation"] = marker
    return block


def _head(db, m, profile, kind, scope, verify):
    row = db.execute("SELECT version,draft FROM v3_cognition WHERE kind=? ORDER BY version DESC LIMIT 1",
                     (kind,)).fetchone()
    baseline = _baseline(profile, kind, scope[1])
    draft = json.loads(row["draft"]) if row else baseline
    usable = _usable(draft, baseline["origin"], scope, verify)
    if not usable:
        draft = baseline
    version = row["version"] if row else 0
    revision = _digest([m.engine_version.token(), kind, version, draft["origin"], scope, usable])
    return version, draft, revision


def _verify(m):
    # The generation transaction fences the store. Resolve only the draft's
    # citations through the same verifier as visibility.authorized().
    version, store = m.engine_version, m.facts
    policy = SourcePolicy(m._storage_root, version.profile_instance, profile_id=m._profile_id)
    stamp = epoch(m._storage_root)
    keys = ("enabled", "group_chat_merge_into_history", "reflection_history_enabled")
    permissions = tuple(m._cfg.get(k) for k in keys)

    def current():
        return (stamp is not None and epoch(m._storage_root) == stamp
                and m.engine_version == version and m.facts is store
                and permissions[0] and permissions == tuple(m._cfg.get(k) for k in keys)
                and policy.permits_projection())

    return lambda evidence: visibility._verify(m, policy, evidence, current, stamp) if current() else set()


def effective(m, profile):
    """Project a fresh card inside the caller's source guard. Never save this copy."""
    if not host.is_v3(m):
        return profile
    if not _owner(m, profile):
        raise StaleEngine("profile_changed")
    card = deepcopy(profile)
    scope = _scope(m)
    verify = _verify(m)
    with m.facts.transaction() as db:
        init(db)
        for kind, field in _KEYS.items():
            enabled = bool(m._cfg.get("enabled") and _enabled(m, profile, kind) and scope[2])
            _, draft, _ = _head(db, m, profile, kind, scope, verify)
            if not enabled:
                draft = _baseline(profile, kind, False)
            card[field] = _block(profile, kind, draft, scope[0])
            if kind == "portrait":
                card["user_portrait_config"] = dict(profile.get("user_portrait_config") or {}, enabled=enabled)
            else:
                card[field]["enabled"] = enabled
    if scope != _scope(m):
        raise StaleEngine("source_changed")
    return card


def _entry(row, profile, kind, scope, verify):
    old, new = json.loads(row["prior"]), json.loads(row["draft"])
    origin = _origin(profile, kind)
    entry = dict(version=row["version"], updated_at=row["created"], triggered_by=row["action"],
                 can_rollback=False)
    if not _usable(new, origin, scope, verify):
        return dict(entry, status="withdrawn")
    allowed = _usable(old, origin, scope, verify)
    before = _block(profile, kind, old, scope[0]) if allowed else {}
    after = _block(profile, kind, new, scope[0])
    entry.update(can_rollback=allowed, reason=row["reason"], template_version=row["template"],
                 sources=new["refs"], status="applied")
    if kind == "portrait":
        entry.update(content_before=before.get("content", ""), content_after=after.get("content", ""),
                     portrait_before=before, portrait_after=after)
    else:
        entry.update(evolved_at=row["created"], change_summary=row["reason"])
        for name in _EDIT[kind]:
            entry[name + "_before"] = before.get(name) or (profile.get(name, "") if allowed else "")
            entry[name + "_after"] = after.get(name) or profile.get(name, "")
    return entry


def history(m, profile, kind):
    if not host.is_v3(m) or kind not in _KEYS:
        raise ValueError("invalid_scope")
    if not _owner(m, profile):
        raise StaleEngine("profile_changed")
    scope, verify = _scope(m), _verify(m)
    with m.facts.transaction() as db:
        init(db)
        _, draft, revision = _head(db, m, profile, kind, scope, verify)
        entries = [_entry(row, profile, kind, scope, verify) for row in db.execute(
            "SELECT * FROM v3_cognition WHERE kind=? ORDER BY version DESC", (kind,))]
    if scope != _scope(m):
        raise StaleEngine("source_changed")
    editable = bool(scope[2] and m._cfg.get("enabled") and _enabled(m, profile, kind))
    return dict(revision=revision, current=_block(profile, kind, draft, scope[0]), entries=entries,
                editable=editable)


def _append(db, kind, version, prior, draft, action, reason="", template="", job=""):
    db.execute("INSERT INTO v3_cognition VALUES(?,?,?,?,?,?,?,?,?)",
               (kind, version + 1, _json(prior), _json(draft), action, reason, time.time(), template, job))


def _change(m, profile, kind, expected, *, changes=None, target=None):
    if not host.is_v3(m) or kind not in _KEYS or not _owner(m, profile):
        return {"status": "conflict"}
    scope, verify = _scope(m), _verify(m)
    with m.facts.transaction() as db:
        init(db)
        seq, prior, current = _head(db, m, profile, kind, scope, verify)
        if current != expected or not scope[2] or not m._cfg.get("enabled") or not _enabled(m, profile, kind):
            return {"status": "conflict"}
        if changes is not None:
            if (not isinstance(changes, dict) or not changes or not changes.keys() <= _EDIT[kind]
                    or any(not isinstance(v, str) for v in changes.values())):
                raise ValueError("invalid_edit")
            draft = deepcopy(prior)
            draft["fields"].update({k: v.strip() for k, v in changes.items()})
            draft["fields"]["updated_at" if kind == "portrait" else "evolved_at"] = time.time()
            action = "manual"
        else:
            row = db.execute("SELECT * FROM v3_cognition WHERE kind=? AND version=?", (kind, target)).fetchone()
            if not row or not _entry(row, profile, kind, scope, verify)["can_rollback"]:
                return {"status": "conflict"}
            draft, action = json.loads(row["prior"]), "rollback"
        if scope != _scope(m):
            return {"status": "conflict"}
        _append(db, kind, seq, prior, draft, action)
        revision = _head(db, m, profile, kind, scope, verify)[2]
    return dict(status="applied", revision=revision)


def manual_edit(m, profile, kind, changes, *, expected_revision):
    return _change(m, profile, kind, expected_revision, changes=changes)


def rollback(m, profile, kind, version, *, expected_revision):
    if type(version) is not int or not 0 < version < 2**63:
        raise ValueError("invalid_version")
    return _change(m, profile, kind, expected_revision, target=version)


def _rules(m, profile, purpose, locale):
    for cfg in (profile.get("memory_config") or {}, m._global_memory_cfg):
        text = (cfg.get("v3_prompts") or {}).get(purpose)
        if isinstance(text, str) and text.strip():
            break
    else:
        text = get_prompt("memory_cognition." + purpose, locale=locale)
    if not text.strip():
        raise ValueError("missing_template")
    if purpose == "anchor":
        return text.strip() + '\nJSON {"core_anchor":"..."}'
    protocol = get_prompt("memory_cognition.evidence", locale=locale)
    if not protocol:
        raise ValueError("missing_protocol")
    schema = ({"content": "...", "recent_context": "..."} if purpose == "portrait" else
              {"core_anchor": "...", "anchor_preserved": True, "style_preserved": True,
               "base_prompt": "...", "style_constraint": "..."})
    return "\n".join((text.strip(), protocol, _json(dict(schema, reason="...", evidence=["..."],
                                                         quote="...", quotes={}))))


def _messages(app, profile, card, work, purpose, rules):
    _, intro = _resolve_user_intro(profile, app)
    macros = build_macro_table(profile.get("display_name"), resolve_user_name(profile, app), intro)
    identity = dict(profile, persona_evolved={}) if purpose == "anchor" else card
    persona = "\n".join(persona_prompt_parts(identity))
    system = expand_macros(persona + "\n\n" + rules, macros)
    data = {"original": profile.get("base_prompt", ""), "style": profile.get("style_constraint", "")}
    if purpose != "anchor":
        data["rows"] = {key: {k: row[k] for k in ("role", "content", "timestamp", "foreign_speaker")
                              if k in row} for key, row in work["rows"].items()}
        if purpose == "portrait":
            data.update(user_introduction=intro, current=card["user_portrait"].get("content", ""))
        else:
            data["core_anchor"] = card["persona_evolved"]["core_anchor"]
    return system, _json(data)


def _text(data, name):
    value = data.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing_text")
    return value.strip()


def _candidate(reply, purpose, prior, profile, rows):
    from .decision import _unique
    data = json.loads(reply, object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError("invalid_reply")
    draft = deepcopy(prior)
    fields = draft["fields"]
    if purpose == "anchor":
        anchor = _text(data, "core_anchor")
        if len(anchor) > 2000 or not (profile.get("base_prompt") or "").strip():
            raise ValueError("invalid_anchor")
        fields["core_anchor"] = anchor
        return draft, ""
    if data.get("unchanged") is True and len(data) == 1:
        return None, ""
    reason = _text(data, "reason")
    if len(reason) > 500:
        raise ValueError("invalid_reason")
    _, refs = operations._evidence(data, rows)
    if purpose == "portrait":
        if any(r["speaker_role"] != "user" for r in refs):
            raise ValueError("wrong_speaker")
        if (not isinstance(data.get("recent_context", ""), str)
                or not isinstance(data.get("contextual_details", []), list)):
            raise ValueError("invalid_portrait")
        _text(data, "content")
        parsed = _normalize_portrait_payload(data)
        fields["content"] = parsed["content"]
        if "contextual_details" in data:
            fields["contextual_details"] = parsed["contextual_details"]
        if "recent_context" in data:
            recent = parsed["recent_context"]
            old = recent_context_status(fields, 0, time.time())
            if recent != old["content"]:
                fields["recent_context"] = dict(content=recent, updated_at=time.time()) if recent else {}
        if fields == prior["fields"]:
            return None, ""
        fields.update(updated_at=time.time(), refresh_count=int(fields.get("refresh_count", 0)) + 1)
    else:
        turns = {(r["source"], r["turn_id"]) for r in refs if r.get("turn_id")}
        if len(turns) < 2 or any(r["speaker_role"] != "assistant" for r in refs):
            raise ValueError("insufficient_turns")
        if (data.get("anchor_preserved") is not True or data.get("style_preserved") is not True
                or _text(data, "core_anchor") != fields.get("core_anchor")):
            raise ValueError("anchor_conflict")
        base = _text(data, "base_prompt")
        old_style = fields.get("style_constraint") or profile.get("style_constraint", "")
        ok, style, _ = _validate_evolution_output(
            profile.get("base_prompt", ""), base, old_style, data.get("style_constraint", ""))
        if not ok:
            raise ValueError("lost_structure")
        if base == (fields.get("base_prompt") or profile.get("base_prompt")) and style == old_style:
            return None, ""
        fields.update(base_prompt=base, style_constraint=style, evolved_at=time.time(),
                      evolution_count=int(fields.get("evolution_count", 0)) + 1)
    for ref in refs:
        if ref not in draft["refs"]:
            draft["refs"].append(ref)
    draft["proof"] = _digest(draft["refs"])
    return draft, reason


def _heads(db):
    return dict(db.execute("SELECT kind,max(version) FROM v3_cognition GROUP BY kind"))


async def process(app, session, m, work, requested, *, ledger=None, transport=None):
    """Resume a sealed page. Persist each successful substep before using another request."""
    results, requests = {}, 0

    def report(status, reason=""):
        return dict(status=status, reason=reason, requests=requests, results=results)

    if not host._enabled(m, session) or host.current_manager(app, session) is not m:
        return report("disabled")
    if not requested or not work or not work.get("rows"):
        return report("completed")
    job = work["key"]
    limit = work.get("requests_left", host.options(m)["max_requests"])
    version = m.engine_version
    locale = work.get("locale") or get_locale()
    try:
        profile = host._profile(session)
        if not _owner(m, profile):
            return report("conflict", "profile_changed")
        scope = _scope(m)
        if not scope[2]:
            return report("conflict", "source_denied")
        for kind in dict.fromkeys(requested):
            if kind not in _KEYS:
                return report("failed", "unknown_specialist")
            if not _enabled(m, profile, kind):
                results[kind] = "disabled"
                continue
            for purpose in (("anchor", "evolution") if kind == "evolution" else ("portrait",)):
                verify = _verify(m)
                with m.facts.transaction() as db:
                    init(db)
                    done = db.execute("SELECT status FROM v3_cognition_receipts WHERE job_id=? AND purpose=?",
                                      (job, kind)).fetchone()
                    if done:
                        results[kind] = done["status"]
                        break
                    heads = _heads(db)
                    seq, prior, _ = _head(db, m, profile, kind, scope, verify)
                if purpose == "anchor" and str(prior["fields"].get("core_anchor") or "").strip():
                    continue
                if requests >= limit:
                    return report("paused_budget", "request_limit")
                rules = _rules(m, profile, purpose, locale)
                card = effective(m, profile)
                system, prompt = _messages(app, profile, card, work, purpose, rules)
                admit = work.get("_admit_send")

                def valid():
                    if (host.current_manager(app, session) is not m or not host._enabled(m, session)
                            or m.engine_registry.inspect() != version or _scope(m) != scope
                            or host._profile(session) != profile or not _enabled(m, profile, kind)
                            or _rules(m, profile, purpose, locale) != rules):
                        return False
                    if admit is not None:
                        if admit() is not True:
                            return False
                    elif not scheduler.valid(work, session, app, profile, config=host._live_options(app, session, m)):
                        return False
                    with m.facts.transaction() as db:
                        return _heads(db) == heads

                ledger = ledger or host._ledger(m)
                attempts = ledger.rows(profile_id=m._profile_id, job_id=ledger.namespace + job)
                # A completed, unpriced request also has state 'unknown', but has a receipt.
                if any(r["purpose"] == purpose and not r["receipt_id"] and r["state"] in ("unknown", "sending")
                       for r in attempts):
                    return report("interrupted", "unknown_outcome")
                requests += 1
                raw = await specialist.generate(app, m, purpose=purpose, job_id=job, system=system,
                                                prompt=prompt, valid=valid, ledger=ledger, transport=transport)
                draft, reason = _candidate(raw, purpose, prior, profile, work["rows"])
                if not valid():
                    return report("conflict", "source_changed")
                verify = _verify(m)
                with m.facts.transaction() as db:
                    if (_heads(db) != heads or _scope(m) != scope or host._profile(session) != profile
                            or (draft and not _usable(draft, prior["origin"], scope, verify))):
                        return report("conflict", "source_changed")
                    status = "applied" if draft else "unchanged"
                    if draft:
                        _append(db, kind, seq, prior, draft, purpose, reason, _digest(rules), job)
                    if purpose != "anchor":
                        db.execute("INSERT INTO v3_cognition_receipts VALUES(?,?,?)", (job, kind, status))
                    results[purpose] = status
        return report("completed")
    except BudgetDenied:
        return report("paused_budget", "budget")
    except (PermissionError, StaleEngine, FileNotFoundError):
        return report("conflict", "source_changed")
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return report("failed", "invalid_cognition")
    except SendError as exc:
        if str(exc) == "timeout":
            return report("interrupted", "timeout")
        return report("failed", "network_error")
    except (sqlite3.Error, OSError):
        return report("failed", "cognition_unavailable")
