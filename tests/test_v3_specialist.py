"""Memory assistants must share one admission policy and the same profile scope."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
import httpx

from src.memory.v3 import host
from src.memory.v3.budget import BudgetDenied, BudgetLedger, Limits
from src.memory.engine import EngineVersion


class Specialty(IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("src.utils.paths.get_project_root",return_value=str(self.home)))
        self.m = NS(_cfg={"enabled":True,"extraction_llm_preset":"memory","v3_daily_cost":2000000000},
            _global_memory_cfg={}, engine_version=EngineVersion('test','b'*32,'v3','c'*32,1))
        self.calls = []
        self.preset = dict(model="deepseek-flash",base_url="https://api.deepseek.com",api_key="unit",max_tokens=20)
        self.app = NS(state=NS(config=NS(get_llm_preset=lambda k: self.preset if k=='memory' else None)))
        self.kw = dict(purpose="portrait",job_id="same",system="Persona",prompt="Source",
                       transport=httpx.MockTransport(self.reply),valid=lambda:True)

    def reply(self,r):
        self.calls.append(json.loads(r.content))
        return httpx.Response(200,json={"model":"deepseek-flash","choices":[{"message":{"content":"result"}}],
               "usage":{"prompt_tokens":6,"completion_tokens":3,"total_tokens":9}})

    async def test_uncapped_reasoning_has_room_for_reply_and_is_billed(self):
        from src.memory.v3.specialist import generate, price
        self.app.state.memory_rate_policy = price
        del self.preset["max_tokens"]
        self.m._cfg.pop("v3_daily_cost")
        def respond(req):
            body = json.loads(req.content)
            self.assertNotIn("max_tokens", body)
            self.assertNotIn("max_completion_tokens", body)
            return httpx.Response(200,json={"model":"deepseek-flash","choices":[{"message":{"content":"record"}}],
                "usage":{"prompt_tokens":6,"completion_tokens":5310,"total_tokens":5316,
                         "completion_tokens_details":{"reasoning_tokens":5100}}})
        self.kw.update(transport=httpx.MockTransport(respond))
        self.assertEqual(await generate(self.app,self.m,**self.kw),"record")
        row, = host._ledger(self.m).rows()
        self.assertEqual((row["state"],row["output_tokens"],row["reasoning_tokens"]),("settled",210,5100))
        self.assertIsNone(row["output_bound"])
        self.assertEqual(row["cost"],6*2000+5310*8000)

    async def test_no_silent_spending_when_amount_cannot_be_reserved(self):
        from src.memory.v3.specialist import generate, price
        self.app.state.memory_rate_policy = price
        del self.preset["max_tokens"]
        with self.assertRaises(BudgetDenied):
            await generate(self.app,self.m,**self.kw)
        self.assertEqual(self.calls,[])
        self.preset["max_tokens"]=16384
        self.assertEqual(await generate(self.app,self.m,**self.kw),"result")
        self.assertEqual(self.calls[0]["max_tokens"],16384)

    async def test_budget_view_is_read_only_and_counts_same_owner(self):
        from src.memory.v3.specialist import generate, price
        self.app.state.memory_rate_policy = price
        before = host.budget_snapshot(self.m)
        self.assertFalse((self.home/"data").exists())
        self.assertEqual(before["daily_cost"],2000000000)
        self.assertEqual(await generate(self.app,self.m,**self.kw),"result")
        self.assertEqual(self.calls[0]["max_tokens"],20)
        self.assertNotIn("max_completion_tokens",self.calls[0])
        detail = host.budget_snapshot(self.m,"same")
        self.assertEqual((detail["calls"],detail["cost"]),(1,36000))
        self.assertEqual(host.budget_snapshot(self.m)["remaining_cost"],2000000000-36000)
        self.m.engine_version=EngineVersion("test","d"*32,"v3","a"*32,2)
        self.assertEqual(host.budget_snapshot(self.m,"same")["calls"],0)
        self.assertEqual(host.budget_snapshot(self.m)["remaining_cost"],2000000000-36000)

    async def test_scope_and_unpriced_provider_blocked(self):
        from src.memory.v3.specialist import generate, price
        self.app.state.memory_rate_policy = price
        self.kw["valid"]=lambda:False
        with self.assertRaises(PermissionError):
            await generate(self.app,self.m,**self.kw)
        self.kw["valid"]=lambda:True
        self.preset["base_url"]="https://api.deepseek.com.example.invalid"
        with self.assertRaises(BudgetDenied):
            await generate(self.app,self.m,**self.kw)
        self.assertFalse(self.calls)
