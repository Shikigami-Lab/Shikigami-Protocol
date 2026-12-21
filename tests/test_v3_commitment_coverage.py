"""R12 via host, real budget admissions and an offline HTTP responder."""
from collections import Counter
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import httpx

from src.core.session import Session
from src.memory.engine import EngineRegistry
from src.memory.memory_manager import MemoryManager
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import host, scheduler
from src.memory.v3.budget import BudgetLedger, Limits
from src.memory.v3.turns import TurnLedger
from test_v3_scheduler import ScheduleCase


def _reply(request):
    """Stateless. The only possible antecedent is in this actual request."""
    data = json.loads(json.loads(request.content)["messages"][-1]["content"])
    ref, row = next(iter(data["rows"].items()))
    prior = (data.get("state") or {}).get("previous_page", [])
    operations = []
    for item in data["mandates"]:
        if (prior and prior[-1]["content"].endswith("Test batch: " + item["field"] + "\n")
                and row["content"] == "Its score is 03."):
            operations.append(dict(op="record", commitment_id=item["id"], version=item["version"],
                                   evidence=[ref], quote=row["content"], values={"score":"03"}))
            operations.append(dict(op="add", content=item["field"] + " scored 03",
                                   evidence=[ref], quote=row["content"], topic="scores"))
        else:
            operations.append(dict(op="skip_tracking", commitment_id=item["id"], version=item["version"],
                                   reason="unrelated"))
    return httpx.Response(200, json={
        "id": request.headers["x-attempt-id"], "model": "fixture",
        "choices": [{"message": {"content": json.dumps({"operations": operations})}}],
        "usage": {"prompt_tokens": 90, "completion_tokens": 10, "total_tokens": 100}})


_FIRST = "".join(f"Trial {n} completed.\n" for n in range(200)) + "Test batch: blue\n"


class HostCoverageTests(unittest.IsolatedAsyncioTestCase):
    def attach_log(self, app, session):
        app.state.agent_runtime = NS(tools_allowed=lambda _: True)
        tasks = host.get_mandates(app, session)
        if not tasks:
            return
        for t in tasks:
            t.setdefault("status", "active")
            t["fields"] = ["score"]
        def preview(pid, instance, key):
            return dict(task=next(t for t in tasks if t["id"] == key), rows=self.logged.get(key, []))
        def write(pid, instance, intent):
            key = intent["commitment_id"]
            self.logged.setdefault(key, []).append(dict(entry_id="line", version=1,
                source_id=intent["source_id"], values=intent["values"]))
            return dict(id=key, version=1, entry_id="line", entry_version=1, status="recorded")
        app.state.memory_commitments = NS(active=lambda *_: [t for t in tasks if t["status"] == "active"],
                                          apply=write, preview=preview)

    async def test_empty_or_partial_decision_does_not_ack_ten_tasks(self):
        from unittest.mock import AsyncMock
        from src.memory.v3 import runner
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "profiles" / "sample"
        registry = EngineRegistry(root, "sample")
        registry.activate(registry.ensure(), "v3", "c" * 32)
        m = MemoryManager("sample", str(root), dict(enabled=True))
        self.addCleanup(m.shutdown)
        tasks = [dict(id=str(i), version=1, field=str(i)) for i in range(10)]
        skips = [dict(op="skip_tracking", commitment_id=t["id"], version=1,
                      reason="unrelated") for t in tasks]
        ack = self.enterContext(patch.object(scheduler, "ack", return_value=True))
        for count in (0, 1):
            work = dict(key=str(count), rows={}, mandates=tasks)
            async def step(ops):
                return await runner.run(m, work, decide=AsyncMock(return_value=dict(operations=ops)),
                                        validate=lambda: True, read=None)
            partial = await step(skips[:count])
            self.assertEqual(ack.call_count, count)
            self.assertEqual({r["id"] for r in partial["unresolved"]},
                             {t["id"] for t in tasks[count:]})
            self.assertEqual((await step(skips[count:]))["status"], "completed")
        self.assertEqual(ack.call_count, 2)

    async def run_page(self, root, cfg, step, *, revoke=None):
        """Recreate the session, engine, store, budget and transport from disk."""
        with ExitStack() as stack:
            session = Session("sample", "sample", "Sample", str(root))
            stack.callback(session.shutdown)
            if step == 0:
                self.logged = {}
                chat = session.conversation_store
                turns = TurnLedger(chat)
                registry = EngineRegistry(root, "sample")
                registry.activate(registry.ensure(), "v3", "c" * 32)
                text = _FIRST + "Its score is 03."
                turn = turns.accept("single", [turns.instance], "r", {"message": text})
                chat.append("user", text, turn=turn)
                turn.finish("failed")
            manager = MemoryManager("sample", str(root), cfg)
            stack.callback(manager.shutdown)
            preset = dict(model="fixture", type="openai_compat", base_url="https://unit.invalid/v1",
                          api_key="fixture")
            app = NS(state=NS(memory_managers={"sample": manager}, config=NS(get_active_llm_preset=lambda: preset)))
            self.attach_log(app, session)
            ledger = BudgetLedger(root / "usage.db", Limits(global_calls=step + 1), strict=False)

            def respond(request):
                response = _reply(request)
                if revoke:
                    revoke()
                return response

            send = Mock(side_effect=respond)
            transport = httpx.MockTransport(send)
            result = await host.process(app, session, reason="auto" if step else "manual",
                                        ledger=ledger, transport=transport)
            if result["status"] == "idle":
                send.assert_not_called()
                self.assertEqual(["blue scored 03"], [f.content for f in manager.facts.get_active()])
                self.assertEqual([{"score":"03"}], [r["values"] for rows in self.logged.values() for r in rows])
                self.assertEqual(step, len(ledger.rows()))
                return None
            send.assert_called_once()
            data = json.loads(json.loads(send.call_args.args[0].content)["messages"][-1]["content"])
            if revoke:
                self.assertEqual(("conflict", "scope_changed"), (result["status"], result["reason"]), result)
                self.assertFalse(manager.facts.get_active())
                return data
            left = data["coverage_remaining"] - max(1, len(data["mandates"]))
            self.assertEqual("completed", result["page_status"], result)
            self.assertEqual(left, result["uncovered"], result)
            self.assertEqual("partial" if left else "completed", result["status"], result)
            if step == 0:
                paused = await host.process(app, session, ledger=ledger, transport=transport)
                self.assertEqual("paused_budget", paused["status"], paused)
                self.assertEqual(left, paused["uncovered"])
                send.assert_called_once()
            return data

    async def test_host_counts_ordinary_pages_without_mandates(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "profiles" / "sample"
        cfg = dict(enabled=True, vector_enabled=False, v3_max_requests=1, v3_page_chars=len(_FIRST))
        self.enterContext(patch.object(host, "_profile", return_value={"profile_id": "sample", "memory_config": cfg}))
        for step in (0, 1):
            data = await self.run_page(root, cfg, step)
            self.assertEqual([], data["mandates"])
            self.assertEqual(2 - step, data["coverage_remaining"])

    async def test_revocation_during_http_reissues_only_surviving_mandate(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "profiles" / "sample"
        cfg = dict(enabled=True, vector_enabled=False, v3_max_requests=1, v3_page_chars=len(_FIRST))
        mandates = [{"id": "a", "version": 1, "field": "red"},
                    {"id": "b", "version": 1, "field": "blue"}]
        self.enterContext(patch.object(host, "_profile", return_value={"profile_id": "sample", "memory_config": cfg}))
        self.enterContext(patch.object(host, "get_mandates", return_value=mandates))
        await self.run_page(root, cfg, 0)
        stale = await self.run_page(root, cfg, 1, revoke=lambda: mandates[0].update(status="revoked"))
        self.assertEqual(["a", "b"], [m["id"] for m in stale["mandates"]])
        retried = await self.run_page(root, cfg, 2)
        self.assertEqual(stale["rows"], retried["rows"])
        self.assertEqual((["b"], 1), ([t["id"] for t in retried["mandates"]], retried["coverage_remaining"]))
        self.assertIsNone(await self.run_page(root, cfg, 3))
        self.assertEqual(list(self.logged), ["b"])

    async def test_tail_match_once_across_restarts_and_revocation(self):
        for size in (1, 20, 200):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as folder:
                root = Path(folder) / "profiles" / "sample"
                cfg = dict(enabled=True, vector_enabled=False, v3_max_requests=1,
                           v3_page_chars=len(_FIRST), v3_mandate_page_size=12)
                card = dict(profile_id="sample", base_prompt="Evaluate test batches.", memory_config=cfg)
                mandates = [{"id": str(i), "version": 1, "field": str(i)} for i in range(size)]
                mandates[-1]["field"] = "blue"
                seen = Counter()
                with patch.object(host, "_profile", return_value=card), \
                        patch.object(host, "get_mandates", return_value=mandates):
                    for step in range(2 * size + 1):
                        data = await self.run_page(root, cfg, step)
                        if data is None:
                            break
                        self.assertEqual(1, data["requests_left"])
                        row, = data["rows"].values()
                        self.assertEqual(size * 2 - len(seen) - (2 if step and size > 1 else 0),
                                         data["coverage_remaining"])
                        if row["start_char"]:
                            prior, = data["state"]["previous_page"]
                            self.assertEqual(_FIRST[-1200:], prior["content"])
                        seen.update((row["start_char"], m["id"]) for m in data["mandates"])
                        if step == 0 and size > 1:
                            mandates[-2]["status"] = "revoked"
                            mandates.append({"id": "new", "version": 1, "field": "blue"})
                    else:
                        self.fail("coverage did not drain")
                self.assertEqual(Counter((offset, str(i)) for offset in (0, len(_FIRST))
                                         for i in range(size) if i != size - 2), seen)
                self.assertEqual(list(self.logged), [str(size-1)])


class CoverageTests(ScheduleCase):
    def test_uncovered_ordinary_pages_and_rollback(self):
        self.config["page_chars"] = 3
        self.turn("abcdefgh")
        work = self.prepare("manual")
        window = work["window"]
        self.assertEqual(3, scheduler.uncovered(self.db, window))
        scheduler.ack(self.db, work)
        self.assertEqual(2, scheduler.uncovered(self.db, window))
        self.db.rollback()
        self.assertEqual(3, scheduler.uncovered(self.db, window))
        for remaining in (2, 1, 0):
            self.ack(self.prepare())
            self.reopen()
            self.assertEqual(remaining, scheduler.uncovered(self.db, window))

    def test_revoked_last_pending_mandate_keeps_previous_context_for_survivor(self):
        mandates = [{"id": "a", "version": 1}, {"id": "b", "version": 1}]
        self.config.update(page_chars=4, mandates=mandates, mandate_page_size=1)
        self.turn("abcdefgh")
        self.ack(self.prepare("manual"))
        stale = self.prepare()
        mandates.pop()
        live = self.prepare()
        self.assertEqual(mandates, live["mandates"])
        self.assertEqual("abcd", live["state"]["previous_page"][0]["content"])
        self.assertFalse(scheduler.ack(self.db, stale))
        self.assertEqual(1, scheduler.uncovered(self.db, live["window"]))
        self.ack(live)
        self.assertEqual(0, scheduler.uncovered(self.db, live["window"]))

    def test_preceding_context_is_rechecked_before_send_and_ack(self):
        self.config.update(page_chars=16, mandates=[{"id": "a", "version": 1}])
        first = self.turn("Test batch: blue")
        self.turn("Its score is 03.")
        self.ack(self.prepare("manual"))
        self.reopen()
        second = self.prepare()
        self.assertEqual("Test batch: blue", second["state"]["previous_page"][0]["content"])
        SourcePolicy(self.root).restrict("single", first, "no_record")
        self.assertFalse(scheduler.valid(second, self.session, self.app, {}, config=self.config))
        live = self.prepare()
        self.assertNotEqual(second["key"], live["key"])
        self.assertNotIn("blue", json.dumps(live))
        self.assertFalse(scheduler.ack(self.db, second))
        self.ack(live)

    def test_revoke_in_flight_and_capacity(self):
        self.turn()
        items = [{"id": "a", "version": 1}, {"id": "b", "version": 1}]
        self.config.update(mandates=items, mandate_chars=1)
        with self.assertRaisesRegex(ValueError, "capacity"):
            self.prepare("manual")
        self.config["mandate_chars"] = 256
        work = self.prepare("manual")
        items[0]["status"] = "revoked"
        self.assertEqual("active", work["mandates"][0].get("status", "active"))
        self.assertFalse(scheduler.valid(work, self.session, self.app, {}, config=self.config))
        live = self.prepare()
        self.assertEqual([items[1]], live["mandates"])
        self.assertNotEqual(work["key"], live["key"])
        self.assertFalse(scheduler.ack(self.db, work))
        self.assertEqual(live, self.prepare())
        self.ack(live)
        self.assertIsNone(self.prepare("manual"))
