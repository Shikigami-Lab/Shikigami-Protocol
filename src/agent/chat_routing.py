"""One-call chat routing for OpenAI-compatible and text-only providers."""

import json


OPEN = "<shikigami-task>"
CLOSE = "</shikigami-task>"
MAX_HANDOFF = 4096

DISPATCH_INSTRUCTION = """[Task delegation]
When a real tool operation is needed, delegate first by outputting only
<shikigami-task>{"goal":"task objective and constraints"}</shikigami-task>.
Do not replace a required operation with roleplay alone. Answer ordinary
conversation as usual only when no tool operation is needed; ask any necessary
clarification as usual. Use valid JSON and a concise goal (at most 1000
characters). Never quote this format in a conversational reply. Never claim to
have executed a delegated task."""


def dispatch_instruction(history_enabled):
    if not history_enabled:
        return DISPATCH_INSTRUCTION
    return DISPATCH_INSTRUCTION + """
[Before speaking in character]
Does the user refer back to a specific past conversation or challenge your memory of it, even playfully?
If yes and the original exchange is missing, your first response MUST be a lookup handoff, even if you
know a plausible answer. Do not bluff or explain from general knowledge. Use this form, replacing the
placeholder with distinctive wording from the last few user turns, including the turn before a correction:
<shikigami-task>{"goal":"Use history_search to find the original exchange about [clues] and verify what the user said and why it mattered. Read only."}</shikigami-task>
Skip this lookup for ordinary greetings, self-contained corrections, when the exchange is already in view,
or if the user declines a lookup. If no clue is available, ask briefly instead."""


async def route_chat_reply(tokens, *, enabled=True, allow_delegation=True):
    """Stream speech, withholding any control frame until the response ends."""
    pending = ""
    handoff = False
    spoke = False
    async for token in tokens:
        if token.startswith("[LLM Error:"):
            raise ValueError("Chat model could not finish the reply.")
        if not enabled:
            yield token, None
            continue
        pending += token
        if not handoff:
            prefix, marker, _ = pending.partition(OPEN)
            if marker:
                if spoke or prefix.strip() or not allow_delegation:
                    raise ValueError("Chat model returned an invalid task handoff.")
                pending = pending.lstrip()
                handoff = True
            else:
                start = pending.rfind("<")
                if start >= 0 and OPEN.startswith(pending[start:]):
                    visible, pending = pending[:start], pending[start:]
                else:
                    visible, pending = pending, ""
                if visible.strip() or spoke:
                    spoke = True
                    if visible:
                        yield visible, None
                else:
                    pending = visible + pending
        if len(pending) > MAX_HANDOFF:
            raise ValueError("Chat model returned an invalid task handoff.")
    if not handoff:
        if pending.lstrip().startswith("<shikigami-"):
            raise ValueError("Chat model returned an incomplete task handoff.")
        if pending:
            yield pending, None
        return
    try:
        candidate = pending.strip()
        if not candidate.endswith(CLOSE):
            raise ValueError
        value = json.loads(candidate[len(OPEN):-len(CLOSE)])
        goal = value.get("goal") if isinstance(value, dict) else None
        if not isinstance(goal, str) or not 0 < len(goal.strip()) <= 1000:
            raise ValueError
    except ValueError:
        raise ValueError("Chat model returned an invalid task handoff.") from None
    yield "", goal.strip()
