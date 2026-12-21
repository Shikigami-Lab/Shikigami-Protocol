"""Cost-accounting gates. Fake units, fixed workloads, no model or network."""
from itertools import product
import json
import unittest

from src.memory.v3.cost_report import CostReport, InputMeter


def observation(days, turns, persona_size, assignments, vectors, *, idle=False):
    """Accounting reference only. P5 must measure real page sizes, policy and intervals."""
    report = CostReport()
    pairs = requests = 0
    for _ in range(days):
        for start in range(0, turns, 60):
            size = min(turns - start, 60)
            # Fixed synthetic input tokens, 20 commitments per page, no cache.
            for first in range(0, assignments, 20):
                count = min(assignments - first, 20)
                pairs += size * count
                tokens = persona_size + size * 40 + count * 24
                requests += 1
                report.record(str(requests), "memory", tokens, 24, charge=tokens * 2 + 24 * 4)
            if vectors:
                requests += 1
                report.record(str(requests), "embedding", 40, 0, charge=40)
            report.finish_job(latency_ms=1, changed=0 if idle else 1, no_change=idle)
    return dict(report.summary(days * turns), synthetic=True, reviewed_pairs=pairs,
                uncovered=days * turns * assignments - pairs)


class CostAccounting(unittest.TestCase):
    def test_baseline_real_templates_metered_against_same_synthetic_ceiling(self):
        """Freeze the original request *shapes*, not a predicted V3 win."""
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        import httpx
        from src.memory.memory_manager import MemoryManager
        from src.memory.recall_service import estimate
        from src.memory.v3.budget import BudgetDenied, BudgetLedger, Call, Limits, Rates
        from src.memory.v3.transport import BudgetTransport

        history = [{"source": "single", "id": i, "timestamp": 1720000000 + i,
                    "role": "user" if i % 2 else "assistant", "content": f"Sample {i}."}
                   for i in range(1, 121)]
        cap = Limits(global_calls=2, global_cost=300_000)
        with TemporaryDirectory() as directory:
            for mode in ("classic", "v2"):
                root = Path(directory) / mode
                root.mkdir()
                mgr = MemoryManager("lab", str(root), {"enabled": True, "memory_v2_enabled": mode == "v2"})
                self.addCleanup(mgr.shutdown)
                ledger = BudgetLedger(root / "trial.db", cap)
                received = {}

                def provider(request):
                    prompt = json.loads(request.content)["messages"][0]["content"]
                    key = request.headers["x-attempt-id"]
                    received[key] = estimate(prompt)
                    return httpx.Response(200, json={
                        "id": key, "choices": [{"message":{"content":"[]"}}],
                        "usage": {"prompt_tokens": received[key], "completion_tokens": 2}})

                for idx in (0, 60, 0):
                    messages = mgr._extraction_messages(history[idx:idx+60], {"base_prompt": "Test."},
                                                        SimpleNamespace(state=SimpleNamespace()))
                    self.assertIn(f"Sample {idx+1}.", messages[-1]["content"])
                    text = json.dumps(messages, ensure_ascii=False)
                    item = Call("lab", mode, "memory", "fixture", len(text.encode()) + 128,
                                16, Rates(2, 4))
                    client = BudgetTransport(ledger, transport=httpx.MockTransport(provider))
                    with self.subTest(mode=mode, page=idx):
                        args = dict(provider="openai", url="https://unit.invalid/generate", api_key="", prompt=text)
                        if len(received) == 2:
                            with self.assertRaises(BudgetDenied):
                                client.generate(item, **args)
                        else:
                            client.generate(item, **args)
                report = CostReport.for_job(ledger, "lab", mode).summary(60)
                self.assertEqual(set(received), {r['attempt_id'] for r in ledger.rows()})
                self.assertEqual(report["sends"], 2)
                self.assertEqual(report["settled"], sum(received.values())*2 + 16)

    def test_old_and_new_dispatch_envelopes_share_the_same_fixed_limits(self):
        # Synthetic shapes only: no real provider or effectiveness claims.
        # Same 60 turns, 30-turn legacy cadence vs. two pages of a frozen range.
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import httpx
        from src.memory.v3.budget import BudgetDenied, BudgetLedger, Call, Limits, Rates
        from src.memory.v3.transport import BudgetTransport
        results = {}
        with TemporaryDirectory() as directory:
            for mode in ("classic", "v2", "paged", "migration", "resume"):
                sent = []
                def echo(request):
                    key = request.headers["x-attempt-id"]
                    sent.append(key)
                    return httpx.Response(200, json={
                        "id":key, "choices":[{"message":{"content":"[]"}}],
                        "usage":{"prompt_tokens":60,"completion_tokens":2,"total_tokens":62}})
                limits = Limits(global_calls=2, global_cost=500)
                path = Path(directory) / (mode + ".db")
                ids = ("first", "second") if mode != "resume" else ("first", "first", "second")
                for attempt in ids + ("over",):
                    ledger = BudgetLedger(path, limits)
                    client = BudgetTransport(ledger, transport=httpx.MockTransport(echo))
                    call = Call("scope", mode, "migration" if mode=="migration" else "memory",
                                "fixture", 100, 10, Rates(2, 4), attempt_id=attempt)
                    start = 30 if attempt == "second" else 0
                    prompt = json.dumps(list(range(start, start + 30)))
                    if mode == "paged":
                        prompt = "page " + attempt
                    def send():
                        return client.generate(call, provider="openai", url="https://unit.invalid/generate",
                                               api_key="test", prompt=prompt)
                    if attempt in sent or attempt == "over":
                        with self.assertRaises(BudgetDenied):
                            send()
                    else:
                        send()
                self.assertEqual(sent, ["first", "second"])
                self.assertEqual(sent, [r["attempt_id"] for r in ledger.rows()])
                stats = CostReport.for_job(ledger, "scope", mode)
                results[mode] = stats.summary(60, pending_since=[100, 120], now=190)
                self.assertEqual(results[mode]["oldest_wait_s"], 90)
                self.assertEqual(results[mode]["settled"], 256)
                self.assertEqual(results[mode]["sends"], 2)
                self.assertEqual(stats.summary(60)["oldest_wait_s"], 0)

    def test_provider_attempts_equal_ledger_across_features_and_restart(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import httpx
        from src.memory.v3.budget import BudgetDenied, BudgetLedger, Call, Limits, Rates
        from src.memory.v3.transport import BudgetTransport
        captured = []

        def reply(request):
            key = request.headers['x-attempt-id']
            captured.append(key)
            body = json.loads(request.content)
            self.assertEqual(body["messages"][0]["content"], "alpha")
            if len(captured) == 3:
                return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "ok"}}], "id": key,
                "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12}})

        with TemporaryDirectory() as directory:
            db = Path(directory) / "cost.sqlite3"
            ledger = BudgetLedger(db, Limits(global_cost=120))
            meter = InputMeter()
            for attempt, purpose in enumerate(("memory", "portrait", "evolution", "retry")):
                measured = meter.measure({"persona": "alpha"})
                parts = dict(measured["sections"], repeated=measured["repeated"])
                item = Call("one", "job", purpose, "fixture", 10, 5, Rates(2, 4),
                            parts=parts, attempt_id=f"attempt-{attempt}")
                transport = BudgetTransport(ledger, transport=httpx.MockTransport(reply))
                args = dict(url="https://unit.invalid/generate", provider="openai",
                            api_key="test", prompt="alpha")
                if attempt < 3:
                    transport.generate(item, **args)
                else:
                    with self.assertRaises(BudgetDenied):
                        transport.generate(item, **args)
                ledger = BudgetLedger(db, Limits(global_cost=120))
            self.assertEqual([row["attempt_id"] for row in ledger.rows()], captured)
            result = CostReport.for_job(ledger, "one", "job").summary(30)
            self.assertEqual((result["sends"], result["settled"], result["reserve"]), (3, 64, 40))
            self.assertIsNone(result["cost_per_100_turns"])
            self.assertAlmostEqual(result["repeated_ratio"], 2 / 3)

    def test_unknown_attempts_stay_visible_and_late_settlement_is_unique(self):
        report = CostReport()
        report.record("reqA", "memory", 80, 12, charge=42)
        report.record("reqA", "memory", 80, 12, charge=42)
        report.record("reqB", "memory", 170, None, risk=60)
        report.record("reqC", "embedding", 17, 0, charge=6)
        result = report.summary(10)
        self.assertEqual(result["sends"], 3)
        self.assertEqual(result["settled"], 48)
        self.assertEqual(result["unknown"], 1)
        self.assertEqual(result["reserve"], 60)
        self.assertIsNone(result["cost_per_100_turns"])
        self.assertEqual(result["by_feature"]["embedding"]["sends"], 1)
        report.record("reqB", "memory", 170, 7, charge=50)
        result = report.summary(10)
        self.assertEqual(result["sends"], 3)
        self.assertEqual(result["reserve"], 0)
        self.assertEqual(result["cost_per_100_turns"], 980)
        with self.assertRaises(ValueError):
            report.record("reqB", "memory", 170, 7, charge=51)

    def test_cross_job_overlap_is_not_cache_and_input_never_leaves_meter(self):
        meter = InputMeter()
        first = meter.measure({"persona": "unique-marker", "source": "other-marker"})
        second = meter.measure({"persona": "unique-marker", "source": "new-marker"})
        self.assertEqual(first["repeated"], 0)
        self.assertEqual(second["repeated"], first["sections"]["persona"])
        self.assertNotIn("marker", str(vars(meter)))
        self.assertNotIn("marker", json.dumps(second))
        self.assertEqual(InputMeter().measure({"persona": "unique-marker"})["repeated"], 0)
        with self.assertRaises(ValueError):
            meter.measure({"secret-field": "private"})
        self.assertEqual(meter.measure({})["total"], 0)

    def test_empty_period_and_separate_latency_coverage(self):
        report = CostReport()
        self.assertIsNone(report.summary(0)["cost_per_100_turns"])
        for elapsed in range(1, 101):
            report.record(str(elapsed), "memory", 80, 3, charge=12)
            report.finish_job(latency_ms=elapsed, changed=elapsed % 2, no_change=elapsed % 2 == 0)
        result = report.summary(100)
        self.assertEqual(result["job_p95_ms"], 95)
        self.assertEqual(result["no_change"], 50)
        self.assertEqual(result["changes"], 50)
        self.assertEqual(result["jobs"], 100)
        self.assertEqual(result["cost_per_100_turns"], 1200)
        with self.assertRaises(ValueError):
            report.finish_job(latency_ms=0, changed=1, no_change=True)

    def test_matrix_covers_each_workload(self):
        # This verifies the test harness, not extraction quality or actual costs.
        for turns, persona_size, assignments, vectors in product(
                (10, 60, 180), (300, 2000), (1, 20, 200), (False, True)):
            with self.subTest(turns=turns, size=persona_size, count=assignments, vectors=vectors):
                result = observation(30, turns, persona_size, assignments, vectors)
                self.assertEqual(result["turns"], 30 * turns)
                self.assertEqual(result["uncovered"], 0)
                self.assertEqual(result["reviewed_pairs"], 30 * turns * assignments)
                self.assertTrue(result["synthetic"])
                self.assertEqual(result["sends"], result["jobs"] * ((assignments + 19)//20 + int(vectors)))
                self.assertGreater(result["settled"], 0)

    def test_zero_activity_does_not_trigger_jobs(self):
        for turns in (0, 10):
            res = observation(10, turns, 300, 1, False, idle=True)
            self.assertEqual(res["jobs"], 10 if turns else 0)
            self.assertEqual(res["no_change"], res["jobs"])
            self.assertEqual(res["changes"], 0)
            self.assertEqual(res["sends"], res["jobs"])

    def test_ledger_rollup_not_telemetry_and_no_double_counting(self):
        report = CostReport()
        row = dict(attempt_id="aa", purpose="portrait", state="settled", cost=51,
                   input_tokens=13, cached_tokens=5, output_tokens=2, reasoning_tokens=2,
                   vector_tokens=0, reserved_cost=98, retry=0, parts={"persona": 7, "repeated": 3})
        for entry in [row, row, dict(row, state="reserved", attempt_id="bb", cost=None),
                      dict(row, state="released", attempt_id="cc", cost=None),
                      dict(row, state="unknown", attempt_id="dd", cost=None, retry=1)]:
            report.observe(entry)
        summary = report.summary(20)
        self.assertEqual(summary["sends"], 2)
        self.assertEqual(summary["unknown"], 1)
        self.assertEqual(summary["reserve"], 196)
        self.assertEqual(summary["retries"], 1)
        self.assertEqual(summary["by_feature"]["portrait"]["settled"], 51)
        self.assertEqual(summary["repeated_ratio"], 3 / 7)

    def test_unpriced_settlement_and_missing_telemetry_do_not_mean_free(self):
        report = CostReport()
        report.observe(dict(attempt_id="a", state="settled", purpose="diary", cost=None,
                            input_tokens=17, output_tokens=1))
        result = report.summary(100)
        self.assertEqual(result["unknown"], 1)
        self.assertEqual(result["pending"], 0)
        self.assertIsNone(result["cost_per_100_turns"])

    def test_billing_scope_includes_only_the_selected_profile_and_operation(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from src.memory.v3.budget import BudgetLedger, Call, Limits, Rates, Usage
        with TemporaryDirectory() as directory:
            ledger = BudgetLedger(Path(directory) / "meter.db", Limits(global_calls=4))
            for attempt, profile, job in (("a", "one", "batch"), ("b", "other", "batch"),
                                          ("c", "one", "backfill")):
                call = Call(profile, job, "memory", "sample", 100, 10, Rates(2, 4),
                            attempt_id=attempt, parts={"persona": 3, "source": 4})
                ledger.reserve(call, "openai")
                ledger.start(attempt)
                ledger.settle(attempt, "receipt-" + attempt, Usage(input_tokens=15, output_tokens=4))
            result = CostReport.for_job(ledger, "one", "batch").summary(1)
            self.assertEqual((result["sends"], result["settled"]), (1, 46))
            self.assertEqual(result["by_feature"]["memory"]["input_tokens"], 15)
