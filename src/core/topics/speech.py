"""Keep optional topic attribution out of ASE chat, TTS and persisted replies."""

import re


_TAG = re.compile(r"<(/?)ase-topic\s*>", re.IGNORECASE)
_MARKERS = ("<ase-topic", "</ase-topic")


class TopicSpeech:
    """Only one complete, nonempty span acknowledges an optional proposal."""

    def __init__(self):
        self.used = False

    async def visible(self, tokens):
        pending = ""
        tags = []
        has_text = False
        async for token in tokens:
            pending += token
            while pending:
                start = pending.find("<")
                if start == 0:
                    lower = pending.lower()
                    if any(mark.startswith(lower) for mark in _MARKERS):
                        break  # Partial tag across two tokens.
                    if lower.startswith(_MARKERS):
                        end = pending.find(">")
                        if end < 0:
                            break
                        tag, pending = pending[:end + 1], pending[end + 1:]
                        match = _TAG.fullmatch(tag)
                        tags.append(match[1] if match else "invalid")
                        continue
                    start = pending.find("<", 1)  # Ordinary text, e.g. "a < b".
                end = len(pending) if start < 0 else start
                text, pending = pending[:end], pending[end:]
                if tags == [""] and text.strip():
                    has_text = True
                yield text
        # Never emit a truncated control tag, or credit a malformed pair.
        self.used = not pending and tags == ["", "/"] and has_text
