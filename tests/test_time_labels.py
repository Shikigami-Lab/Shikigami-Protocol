"""Offline tests: copied host labels never reach speech, storage or control frames."""
import unittest
from datetime import datetime

from src.agent.chat_routing import route_chat_reply
from src.llm.time_labels import strip_time_labels, without_time_labels
from src.prompt.segments.history import _current_label, _result_with_time_sources, _stamp

NOW = datetime(2026, 5, 4, 9, 30)
EARLIER = datetime(2026, 5, 3, 22, 10)
TASK = '<shikigami-task>{"goal":"list the files"}</shikigami-task>'


def labels():
    for english in (False, True):
        stamp = _stamp(NOW, english)
        yield f"[{stamp}]"
        yield f"[{_stamp(None, english)}]"
        yield f"[{stamp}, generation_status=cancelled]"
        yield _current_label(NOW, None, english)
        yield _current_label(NOW, EARLIER, english)
    yield f"[{_stamp(NOW, False)}，用户没有发言，你主动开口]"
    yield f"[{_stamp(NOW, True)}, you spoke proactively without user input]"
    yield "<time>2026-05-04 09:30</time>"
    yield '<time generation_status="failed">unknown</time>'


async def stream(parts):
    for part in parts:
        yield part


class TimeLabelTests(unittest.IsolatedAsyncioTestCase):
    async def filtered(self, parts, quoted=""):
        return [token async for token in without_time_labels(stream(parts), quoted)]

    async def test_every_host_label_is_removed_at_any_chunk_size(self):
        for label in labels():
            for text in (f"{label}\nThe kettle is on.", f"{label}\n\n{label}\nThe kettle is on."):
                self.assertEqual("The kettle is on.", strip_time_labels(text))
                for size in (1, 3, 7, len(text)):
                    chunks = [text[i:i + size] for i in range(0, len(text), size)]
                    self.assertEqual("The kettle is on.", "".join(await self.filtered(chunks)), (label, size))
            self.assertEqual("", strip_time_labels(label))
            self.assertEqual([], await self.filtered(list(label)))

    async def test_ordinary_speech_is_unchanged(self):
        for text in (
            "It is 09:30 already.", "[smiles] Hello", "[2026 plans]\nPaint the shed", "<b>Hi</b>", "< 3", "[", "<t",
            "[2026-05-04 周一 09:30] 修剪树篱\n[2026-05-05 周二 10:00] 还梯子",
            "Like this:\n[2026-05-04 Mon 09:30]\nRight?", "[2026-05-04 Mon 09:30, dentist]\nOK", "  \n Hello ",
        ):
            self.assertEqual(text, strip_time_labels(text))
            for size in (1, 5, len(text)):
                parts = [text[i:i + size] for i in range(0, len(text), size)]
                self.assertEqual(text, "".join(await self.filtered(parts)), (text, size))

    async def test_label_quoted_by_the_user_can_be_repeated(self):
        text = "[2026-05-04 Mon 09:30]\nThat line?"
        question = "Copy [2026-05-04 Mon 09:30] back to me"
        self.assertEqual(text, strip_time_labels(text, question))
        self.assertEqual(text, "".join(await self.filtered(list(text), question)))

    async def test_ordinary_tokens_are_not_delayed(self):
        self.assertEqual(["Hel", "lo [", "x"], await self.filtered(["Hel", "lo [", "x"]))

    async def test_provider_error_remains_its_own_token(self):
        error = "[LLM Error: offline]"
        self.assertEqual([error], await self.filtered([error]))
        self.assertEqual([error], await self.filtered(["[2026-05-04 Mon 09:30]", error]))
        self.assertEqual(["[2026", error], await self.filtered(["[2026", error]))

    async def test_task_after_a_label_is_still_routed(self):
        for separator in ("\n", ""):
            text = f"[{_stamp(NOW, True)}]{separator}{TASK}"
            for size in (1, 9, len(text)):
                parts = [text[i:i + size] for i in range(0, len(text), size)]
                routed = [item async for item in route_chat_reply(without_time_labels(stream(parts)))]
                self.assertEqual([("", "list the files")], routed)

    async def test_native_control_frames_do_not_authorize_actions_or_become_speech(self):
        native = '<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="example">private</｜｜DSML｜｜ calls>'
        for enabled in (False, True):
            for size in (1, 4, len(native)):
                parts = [native[i:i+size] for i in range(0, len(native), size)]
                self.assertEqual([], [item async for item in route_chat_reply(stream(parts), enabled=enabled)])
            result = [item async for item in route_chat_reply(stream(["Hello" + native]), enabled=enabled)]
            self.assertEqual(result, [("Hello", None)])

    async def test_structural_retry_ignores_spacing_and_never_executes_tracking(self):
        from unittest.mock import AsyncMock
        retry = AsyncMock(return_value="Reassess the current request")
        broken = '<shikigami-task> { "goal" : "bad" </shikigami-task>'
        self.assertEqual([row async for row in route_chat_reply(stream([broken]), retry=retry)],
                         [("", "Reassess the current request")])
        retry.assert_awaited_once()
        retry.reset_mock()
        with self.assertRaises(ValueError):
            async for _ in route_chat_reply(stream([broken]), retry=retry, allow_tracking=True):
                self.fail("invalid tracking frame reached speech")
        retry.assert_not_awaited()

    async def test_no_control_output_in_speech_channels(self):
        from src.agent.chat_routing import speech_only
        for chunk in (1, 9, len(TASK)):
            parts = [TASK[i:i+chunk] for i in range(0, len(TASK), chunk)]
            with self.assertRaises(ValueError):
                async for _ in speech_only(stream(parts)):
                    self.fail("task frame reached speech")
        with self.assertRaises(RuntimeError):
            async for _ in speech_only(stream(["[LLM", " Error: failed]"])):
                self.fail("provider error reached speech")
        text = "A checklist, a date, and a file name are ordinary conversation."
        self.assertEqual("".join([t async for t in speech_only(stream([text]))]), text)

    async def test_source_stream_is_closed(self):
        closed = []

        async def source():
            try:
                yield "Hello"
                yield "again"
            finally:
                closed.append(True)

        tokens = without_time_labels(source())
        self.assertEqual("Hello", await anext(tokens))
        await tokens.aclose()
        self.assertEqual([True], closed)

    def test_model_copy_of_old_reply_is_cleaned_without_changing_the_record(self):
        rows = [
            {"role": "user", "content": "Is it warm?", "timestamp": EARLIER.timestamp()},
            {"role": "assistant", "content": "<time>2026-05-03 22:10</time>\nYes.", "timestamp": EARLIER.timestamp()},
            {"role": "assistant", "content": "<time>2026-05-03 22:10</time>", "timestamp": EARLIER.timestamp()},
        ]
        formatted = [{"role": row["role"], "content": row["content"]} for row in rows]
        sent = _result_with_time_sources(formatted, rows, "And now?", now=NOW).messages
        self.assertEqual(["Yes.", "<time>2026-05-03 22:10</time>"],
                         [m["content"] for m in sent if m["role"] == "assistant"])
        self.assertTrue(rows[1]["content"].startswith("<time>"))
        self.assertTrue(formatted[1]["content"].startswith("<time>"))


if __name__ == "__main__":
    unittest.main()
