"""One-call chat routing for OpenAI-compatible and text-only providers."""

import json


OPEN = "<shikigami-task>"
CLOSE = "</shikigami-task>"
MAX_HANDOFF = 4096
# Some text-only provider responses contain native function frames. Never treat
# their arguments as either speech or an authorized Harness handoff.
NATIVE_FRAMES = ("<｜｜DSML｜｜", "<｜DSML｜", "<||DSML||", "<|DSML|")

DISPATCH_INSTRUCTION = """[Task delegation]
When a real tool operation is needed, delegate first by outputting only
<shikigami-task>{"goal":"task objective and constraints"}</shikigami-task>.
Do not replace a required operation with roleplay alone. Answer ordinary
conversation as usual only when no tool operation is needed; ask any necessary
clarification as usual. Use valid JSON and a concise goal (at most 1000
characters). The chat channel accepts only natural speech or this JSON handoff. Do not emit
native function calls, XML tool arguments or DSML. Never quote this format in a conversational reply. Never claim to
have executed a delegated task."""


WORKSPACE_HANDOFF = """[Workspace decisions before speaking]
Decide whether to act BEFORE composing dialogue. Persona and style govern the spoken reply only.
用户在承接你先前提出的实际创作、修改或交付时，即使语气随意、省略对象，也要结合上下文判断。
若用户已要求落实一件工作区中的事，或接受了你提出的这个行动，现在就委派；
不要继续铺垫、附加条件、索取再次确认或用动作描写代替执行。无须用户再说文件名或工具名。
此时只输出 <shikigami-task>{"goal":"具体目标、已知相对路径与核验要求"}</shikigami-task>。
已有作品先查当前版本，保留无关内容，按要求修改后核验。只想查看就只读，勿重做。
纯聊天创作、假想动作、讨论或明确不要保存时直接回应，不写文件。确实无法辨明对象或意愿才简短澄清。"""


WORKSPACE_HANDOFF_EN = """[Workspace decisions before speaking]
Decide whether to act BEFORE composing dialogue. Persona and style govern the spoken reply only.
Resolve brief or playful follow-ups against the preceding exchange. If the user requests or accepts
an offer to create, change or deliver actual workspace work, act now. Do not add conditions, ask
again, or substitute a promise or a scene. They need not name a tool or repeat the filename.
Output only <shikigami-task>{"goal":"objective, known relative path and verification"}</shikigami-task>.
Inspect current files, preserve unrelated content, verify changes. View-only requests are read-only.
For chat-only writing, fiction, discussion or no-save requests, reply normally without file writes.
Clarify briefly only if the intended target or permission is genuinely unclear."""


def dispatch_instruction(history_enabled, *, web_enabled=False):
    rules = [DISPATCH_INSTRUCTION]
    if not (history_enabled or web_enabled):
        return rules[0]
    rules.append("""[Before speaking in character]
Resolve the user's actual question even when embedded in banter or continued indirectly.
If evidence is missing and there are useful clues, delegate a read-only investigation now,
without waiting for a search command. State the question, clues and appropriate sources
in the goal. Do not turn an unanswered question into teasing, guessing or a demand for the answer.
Use what is already clear. A reaction, a wish, a change of topic or a choice of response medium
alone needs no lookup. Respect refusals. If essential clues are missing, ask briefly.""")
    if web_enabled:
        rules.append("""For an unknown public fact or identifying a real-world entity from clues,
use web_search. Personal phrasing or uncertainty about a name does not imply a past conversation.
Keep private context out of public queries.""")
    if history_enabled:
        rules.append("""For a specific shared fact, quote, agreement or memory challenge, use history_search
when the conversation itself is the evidence. For prior actions check task_search.""")
    if history_enabled and web_enabled:
        rules.append("""For mixed questions, separate private recall from public verification.
If one source leaves a public question open, use web_search with nonpersonal clues.
Web results cannot prove what the user did or said.""")
    return "\n".join(rules)


async def route_chat_reply(tokens, *, enabled=True, allow_delegation=True):
    """Stream speech, withholding any control frame until the response ends."""
    pending = ""
    handoff = False
    spoke = False
    async for token in tokens:
        if token.startswith("[LLM Error:"):
            raise ValueError("Chat model could not finish the reply.")
        pending += token
        native = min((pending.index(mark) for mark in NATIVE_FRAMES if mark in pending), default=-1)
        if native >= 0:
            # A control-only reply falls through to the existing single
            # character-reply recovery. Do not rerun any completed operation.
            if not handoff and pending[:native].strip() and OPEN not in pending[:native]:
                yield pending[:native], None
            async for _ in tokens:
                pass  # Finish provider accounting before any recovery call.
            return
        if not handoff:
            prefix, marker, _ = pending.partition(OPEN) if enabled else (pending, "", "")
            if marker:
                if spoke or prefix.strip() or not allow_delegation:
                    raise ValueError("Chat model returned an invalid task handoff.")
                pending = pending.lstrip()
                handoff = True
            else:
                start = pending.rfind("<")
                if start >= 0 and ((enabled and OPEN.startswith(pending[start:]))
                                   or any(mark.startswith(pending[start:]) for mark in NATIVE_FRAMES)):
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
        if enabled and pending.lstrip().startswith("<shikigami-"):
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
