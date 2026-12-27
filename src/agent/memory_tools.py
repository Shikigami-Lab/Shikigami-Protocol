"""Agent edits share fact versions, optimistic commits and per-call receipts."""
from typing import Any, Literal
import time

from pydantic import Field

from src.agent.diary_tools import Arguments, manager_for
from src.agent.tool_registry import BusinessToolSpec, register_business_tool
from src.memory.extraction_batches import message_hash
from src.memory.long_term_store import LongTermFact, fact_action_revision, valid_category


class Change(Arguments):
    note: str = Field(min_length=1, max_length=1200)
    message_id: int | None = Field(default=None, ge=1, le=2**53 - 1)


class Add(Change):
    subject: Literal["self", "shared", "user"]
    category: str = Field(default="other", min_length=1, max_length=48)
    weight: float = Field(default=1., ge=0.1, le=2)


class Update(Change):
    fact_id: str = Field(min_length=1, max_length=128)
    revision: str = Field(pattern="^[0-9a-f]{64}$")


def writable(fact):
    return (len(fact.contextual_content()) <= 1200 and not fact.is_manual and fact.source != "manual" and not fact.pinned
            and not fact.curation_protected and fact.is_active() and not fact.review_note)


def _evidence(run, subject, message_id):
    if message_id is None and subject == "self":
        return []
    if not run.access.get("history_enabled") or message_id not in run.memory_sources:
        raise ValueError("First verify the original user message with history_search or history_context")
    row = run.session.conversation_store.get_memory_source_message(message_id)
    if not row or row["role"] != "user" or row["timestamp"] != run.memory_sources[message_id]:
        raise ValueError("Message changed or unavailable")
    return [dict(source="single", id=message_id, speaker_role="user", timestamp=row["timestamp"],
                 content_hash=message_hash(row["content"]))]


def _commit(store, run, args):
    revision, cursors, facts = store.extraction_snapshot()
    if isinstance(args, Update):
        fact = next((f for f in facts if f.id == args.fact_id), None)
        if (not fact or not writable(fact) or run.memory_revisions.get(fact.id) != args.revision
                or args.revision != fact_action_revision(fact)):
            raise ValueError("Protected or changed memory. Search again before updating")
        if fact.content == args.note:
            return {"ok": True, "id": fact.id, "changed": False}
        fact.versions.append(fact.snapshot())
        fact.timeline = {}
        fact.content = args.note
        fact.updated_at = time.time()
    else:
        if not valid_category(args.category):
            raise ValueError("Invalid category")
        fact = LongTermFact(content=args.note, is_manual=False, subject=args.subject,
                            category=args.category, weight=args.weight, recorded_at=time.time())
        facts.append(fact)
    for existing in facts:
        if (existing.id != fact.id and existing.subject == fact.subject
                and existing.content.strip().casefold() == fact.content.casefold()):
            if isinstance(args, Add) and existing.is_active():
                return {"ok": True, "id": existing.id, "changed": False}
            raise ValueError("Duplicate or archived memory")
    fact.source = "agent"
    sources = _evidence(run, fact.subject, args.message_id)
    # Revising a personal note without a new message does not withdraw its earlier sources.
    if sources:
        fact.evidence = sources
    if not store.apply_extraction(revision, facts, cursors):
        raise ValueError("Memory changed during write. Search again")
    return {"ok": True, "id": fact.id, "changed": True}


def write(runtime, run, name, args, request_id):
    with runtime._state_lock:
        runtime._authorize(run)
        manager = manager_for(runtime.app, run.session)
        value = (Add if name == "memory_add" else Update).model_validate(args)
        call_id = "mcp:" + str(request_id)
        receipt = runtime.store.claim_action(run.id, call_id, name, value.model_dump())
        if receipt["status"] == "done":
            return receipt["result"], None
        if receipt["status"] != "new":
            raise ValueError("Prior memory write uncertain. Check current memory")
        try:
            result = _commit(manager.facts, run, value)
        except Exception:
            runtime.store.fail_action(run.id, call_id, "Memory write not confirmed")
            raise
        runtime.store.complete_action(run.id, call_id, result)
        return result, manager if result["changed"] else None


def add_wrapper(call):
    from mcp.server.fastmcp import Context

    async def memory_add(ctx: Context, note: str, subject: Literal["self", "user", "shared"],
                         category: str = "other", weight: float = 1., message_id: int | None = None) -> dict[str, Any]:
        """Retain a durable new insight after checking memory_search. For self, record only your
        own perspective. For user/shared cite a user message_id retrieved in this run, never a guess."""
        args = Add(note=note, subject=subject, category=category, weight=weight, message_id=message_id)
        return await call("memory_add", args.model_dump(), ctx.request_id)
    return memory_add


def update_wrapper(call):
    from mcp.server.fastmcp import Context

    async def memory_update(ctx: Context, fact_id: str, revision: str, note: str,
                            message_id: int | None = None) -> dict[str, Any]:
        """Revise one editable fact returned by memory_search this run. Supply its id and revision,
        complete replacement text and for user/shared a verified original user message_id. Preserve dates."""
        args = Update(fact_id=fact_id, revision=revision, note=note, message_id=message_id)
        return await call("memory_update", args.model_dump(), ctx.request_id)
    return memory_update


async def execute_bound(runtime, run, name, value, request_id):
    import asyncio
    import logging

    result, manager = await asyncio.to_thread(write, runtime, run, name, value, request_id)
    if manager:
        run.memory_matches.pop(result["id"], None)
        try:
            await manager.reembed_fact(result["id"])
        except Exception as exc:
            logging.getLogger(__name__).warning("Memory saved; index refresh deferred (%s)", type(exc).__name__)
    return result


async def unbound(app, session, args):
    raise ValueError("A live run is required")


for name, model, wrapper in (("memory_add", Add, add_wrapper), ("memory_update", Update, update_wrapper)):
    register_business_tool(BusinessToolSpec(name=name, capability="memory_write_enabled",
        args_model=model, handler=unbound, run_handler=execute_bound, wrapper_factory=wrapper, read_only=False, idempotent=False))
