"""Keep the host's time labels out of character speech.

The history segment puts labels such as "[2026-05-04 Mon 09:30]" on their own line before
user messages. A model sometimes copies one to the start of its reply, where it would be shown,
spoken and stored, or would hide a task handoff that has to come first.

Only labels in the exact host format, alone on a line at the very start of a reply, are removed.
The older <time> tag is included because stored replies may still contain it. A time mentioned
anywhere else is ordinary speech, as is a label the user has just quoted.
"""
import re

_STAMP = (
    r"(?:\d{4}-\d{2}-\d{2} (?:周[一二三四五六日]|Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{2}:\d{2}"
    r"|时间未知|time unknown)"
)
_NOTE = (
    r"(?:(?:，上一条消息在|，用户没有发言|, previous message: |, you spoke proactively|, generation_status=)"
    r"[^\]\n]{0,100})?"
)
_BODY = (
    rf"\s*(?:\[(?:现在 |Now )?{_STAMP}{_NOTE}\]"
    r'|<time(?: generation_status="\w+")?>(?:\d{4}-\d{2}-\d{2} \d{2}:\d{2}|unknown)</time>)[ \t]*'
)
# A control frame may follow on the same line. Other text there makes the label part of the speech.
_LABEL = re.compile(_BODY + r"(?:\r?\n\s*|(?=<))")
_FINAL_LABEL = re.compile(_BODY + r"(?:\r?\n\s*|(?=<)|\Z)")
_POSSIBLE_START = re.compile(r"\[(?:\Z|\d|现|时|N|t)|<(?:\Z|t\Z|ti\Z|tim\Z|time)")
_MAX_HELD = 200
_ERROR = "[LLM Error:"


def _strip(text, quoted, pattern):
    while (match := pattern.match(text)) and match.group().strip() not in quoted:
        text = text[match.end():]
    return text


def strip_time_labels(text: str, quoted: str = "") -> str:
    """Clean a complete reply. quoted is the user message, whose own labels may be repeated."""
    return _strip(text, quoted or "", _FINAL_LABEL)


async def without_time_labels(tokens, quoted: str = ""):
    """Streaming version. Ordinary replies pass through without delay; provider errors stay intact."""
    quoted = quoted or ""
    held = ""
    speaking = False
    try:
        async for token in tokens:
            if speaking:
                yield token
                continue
            if token.startswith(_ERROR):
                if held := _strip(held, quoted, _FINAL_LABEL):
                    yield held
                held, speaking = "", True
                yield token
                continue
            held = _strip(held + token, quoted, _LABEL)
            head = held.lstrip()
            if not head or ("\n" not in head and len(head) < _MAX_HELD and _POSSIBLE_START.match(head)
                            and not _is_speech(head)):
                continue
            speaking = True
            yield held
            held = ""
        if held := _strip(held, quoted, _FINAL_LABEL):
            yield held
    finally:
        close = getattr(tokens, "aclose", None)
        if close:
            await close()


def _is_speech(head):
    """A closed bracket or tag followed by more text on the same line cannot be a label."""
    closing = "]" if head[0] == "[" else "</time>"
    _, closed, rest = head.partition(closing)
    return bool(closed and rest.strip())
