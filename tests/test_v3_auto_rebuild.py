"""Synthetic V3 maintenance with real SQLite, ASGI and a fake embedding transport."""
import json
import os
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
import test_v3_api as api
from src.memory.long_term_store import LongTermFact
from src.memory.v3 import host, remote_vectors, vectors
from src.memory.v3.budget import BudgetLedger, Limits
from src.memory.v3.store import save_facts


class Rebuild(IsolatedAsyncioTestCase):
    seed = api.CenterTests.seed
    call = api.CenterTests.call
    write = api.CenterTests.write

    async def asyncSetUp(self):
        await api.CenterTests.asyncSetUp(self)
        self.enterContext(patch.dict(os.environ, {"GEMINI_API_KEY": "fixture", "EMBEDDING_API_KEY": ""}))
        self.m._cfg.update(vector_enabled=True, v3_max_requests=1,
                           embedding=dict(provider="gemini", gemini_model="gemini-embedding-001"))
        remote_vectors.bind(self.m)
        self.ledger = BudgetLedger(Path(self.session.storage_root) / "budget.db", Limits(global_calls=5))
        self.enterContext(patch.object(host, "_ledger", return_value=self.ledger))
        self.enterContext(patch.object(host, "_profile", return_value={}))
        self.enterContext(patch.object(host, "capture", return_value=None))
        self.sent = []
        self.timeout = False
        self.enterContext(patch("httpx.HTTPTransport", return_value=httpx.MockTransport(self.reply)))

    def reply(self, request):
        batch = json.loads(request.content)["input"]
        self.sent.append(batch)
        if self.timeout:
            raise httpx.ReadTimeout("fixture")
        return httpx.Response(200, json={"data": [dict(index=i, embedding=[1, 2]) for i in range(len(batch))]})

    async def tick(self, due=True):
        if due:
            self.m.v3_next_index_check = 0
        return await host.process(self.app, self.session)

    async def test_confirmed_manual(self):
        self.seed("Shapes", "Triangle")
        await self.tick()
        self.assertFalse(self.sent)
        info = await self.call("advanced")
        self.assertTrue(info["can_repair"])
        body = self.write(info)
        for _ in range(2):
            self.assertEqual((await self.call("advanced/repair", body))["status"], "completed")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual((info["vector_pending"], info["vector_estimated_requests"]), (2, 1))
        self.assertEqual((await self.call("advanced"))["vector_count"], 1)

    async def test_chat_wakeup_does_not_dispatch_history_or_delay_timer(self):
        from src.core import daily_memory_job as daily
        self.seed("Shapes", "Cube")
        self.m._cfg["v3_auto_rebuild"] = True
        host.schedule(self.app, self.session, "auto")
        await next(iter(self.app.state.memory_v3_tasks.values()))
        self.assertFalse(self.sent)
        with patch.object(daily, "_get_manager_for_session", return_value=self.m), \
                patch.object(daily, "_run_v3_day"), patch.object(host, "scheduled_review"):
            await daily._run_scheduled_curation(self.session, self.app)
            await daily._run_scheduled_curation(self.session, self.app)
        self.assertEqual(len(self.sent), 1)

    async def test_policy_recovery_reenables_confirmation(self):
        self.seed("Shapes", "Hexagon")
        self.m.v3_vector_policy = None
        self.assertEqual(vectors.sync(self.m)["status"], "untrusted_remote")
        self.assertFalse((await self.call("advanced"))["can_repair"])
        remote_vectors.bind(self.m)
        self.assertTrue((await self.call("advanced"))["can_repair"])
        self.assertFalse(self.sent)

    async def test_bounded_and_resumable(self):
        with self.m.facts.transaction() as db:
            save_facts(db, [LongTermFact(f"shape {i}", id=str(i)) for i in range(65)])
        self.m._cfg["v3_auto_rebuild"] = True
        self.assertEqual((await self.tick())["vector_status"], "max_requests")
        await self.tick(False)
        self.assertEqual(list(map(len, self.sent)), [64])
        self.m._cfg["v3_auto_rebuild"] = False
        await self.tick()
        self.assertEqual(len(self.sent), 1)
        self.m._cfg["v3_auto_rebuild"] = True
        await self.tick()
        await self.tick()
        self.assertEqual(list(map(len, self.sent)), [64, 1])
        self.assertEqual(vectors.status(self.m)["vector_count"], 65)

    async def test_failed_batch_not_repacked_after_new_fact(self):
        self.seed("Shapes", "Square")
        self.m._cfg["v3_auto_rebuild"] = self.timeout = True
        await self.tick()
        self.timeout = False
        new = self.seed("Shapes", "Circle")
        await self.m.reconcile_v3_index(allow_remote=True, changed_ids=[new.id])
        self.seed("Colors", "Blue")
        from src.memory.memory_manager import MemoryManager
        self.m = MemoryManager("fixture", self.session.storage_root, self.m._cfg)
        self.addCleanup(self.m.shutdown)
        self.app.state.memory_managers["fixture"] = self.m
        remote_vectors.bind(self.m)
        self.assertTrue(self.m._cfg["v3_auto_rebuild"])
        await self.tick()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[-1], ["Circle"])
        info = await self.call("advanced")
        self.assertTrue(info["vector_auto_paused"])
        await self.call("advanced/repair", self.write(info))
        self.seed("Colors", "Green")
        await self.tick()
        self.assertEqual(len(self.sent), 4)

    async def test_budget_and_revocation_at_admission(self):
        self.seed("Shapes", "Oval")
        self.m._cfg["v3_auto_rebuild"] = True
        self.ledger.limits = Limits(global_calls=0)
        self.assertEqual((await self.tick())["vector_status"], "paused_budget")
        self.ledger.limits = Limits(global_calls=2)
        original = vectors._embed

        def revoke(*args, **kwargs):
            self.m._cfg["v3_auto_rebuild"] = False
            return original(*args, **kwargs)

        with patch.object(vectors, "_embed", side_effect=revoke) as embed:
            await self.tick()
            embed.assert_called_once()
        self.assertFalse(self.sent)
