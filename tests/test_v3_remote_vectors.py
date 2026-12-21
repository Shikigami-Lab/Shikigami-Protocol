"""Offline exchanges against the actual projection and budget stores."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from src.memory import embedding
from src.memory.engine import EngineRegistry
from src.memory.long_term_store import LongTermFact
from src.memory.memory_manager import MemoryManager
from src.memory.v3 import host, vectors
from src.memory.v3.budget import BudgetLedger, Limits, Rates
from src.memory.v3.store import save_facts


class RemoteVectors(unittest.TestCase):
    def setUp(self):
        from src.memory.v3 import remote_vectors
        self.bind = remote_vectors.bind
        self.enterContext(patch.dict(os.environ, {"GEMINI_API_KEY": "sample",
                                                "EMBEDDING_API_KEY": ""}))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "fixture"
        registry = EngineRegistry(root, "fixture")
        registry.activate(registry.ensure(), "v3", "d" * 32)
        cfg = dict(enabled=True, vector_enabled=True, embedding=dict(provider="gemini",
                   gemini_model="gemini-embedding-001"))
        self.m = MemoryManager("fixture", str(root), app_memory_cfg=cfg)
        self.addCleanup(self.m.shutdown)
        self.cfg = self.m._cfg["embedding"]
        self.fact = LongTermFact("ceramic", id="x")
        with self.m.facts.transaction() as db:
            save_facts(db, [self.fact])
        self.ledger = BudgetLedger(root / "cost.db", Limits(global_cost=10**8), namespace="sample:")
        self.enterContext(patch.object(host, "_ledger", return_value=self.ledger))
        self.requests = []
        self.data = {"data": [{"index": 0, "embedding": [3., 4.]}]}
        self.enterContext(patch("httpx.HTTPTransport", return_value=httpx.MockTransport(self.reply)))
        self.bind(self.m)

    def reply(self, request):
        self.requests.append(request)
        if self.data is None:
            raise httpx.ReadTimeout("fixture")
        return httpx.Response(200, json=self.data)

    def sync(self):
        return vectors.sync(self.m, allow_remote=True)["indexed"]

    def test_changed_ids_never_send_backlog_topics_or_archived(self):
        from src.memory.v3 import topics
        new = LongTermFact("tile", id="y")
        with self.m.facts.transaction() as db:
            tid = topics.assign(db, new, "kiln", [])
            save_facts(db, [self.fact, new, LongTermFact("sand", id="z", archived=True)])
        self.assertIn(("topic", tid), vectors._documents(self.m))
        for ids in ([], ["z", tid, "missing"]):
            result = vectors.sync(self.m, allow_remote=True, changed_ids=ids)
            self.assertEqual((result["requests"], result["status"]), (0, "pending"))
        options = dict(allow_remote=True, changed_ids=["y", "y", tid], job_id="parent")
        result = vectors.sync(self.m, **options)
        self.assertEqual((result["indexed"], result["requests"], result["status"]), (1, 1, "pending"))
        self.assertEqual(vectors.sync(self.m, **options)["requests"], 0)
        self.assertEqual([json.loads(r.content)["input"] for r in self.requests], [["tile"]])
        self.assertEqual(self.ledger.rows()[0]["job_id"], "sample:parent")

    def test_upgrade_topic_change_at_send_gate_needs_new_confirmation(self):
        from src.memory.v3 import topics
        expected = vectors.upgrade_scope(self.m)
        embed = vectors._embed

        def race(*args, **kwargs):
            with self.m.facts.transaction() as db:
                topics.assign(db, self.fact, "New group", [])
            return embed(*args, **kwargs)

        with patch.object(vectors, "_embed", race):
            result = vectors.sync(self.m, allow_remote=True, expected_scope=expected)
        self.assertEqual(self.requests, [])
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(vectors.status(self.m)["vector_status"], "pending")

    def test_limit_counts_unknown_batches_and_resumes_only_missing(self):
        facts = [LongTermFact(f"item {i}", id=str(i)) for i in range(65)]
        with self.m.facts.transaction() as db:
            save_facts(db, facts)
        self.ledger.limits = Limits(global_calls=2)
        options = dict(allow_remote=True, changed_ids={f.id for f in facts}, job_id="batch")
        result = vectors.sync(self.m, **options, max_requests=0)
        self.assertEqual((result["status"], result["requests"]), ("max_requests", 0))
        self.assertFalse(self.ledger.rows())
        self.data["data"] = [{"index": i, "embedding": [1, 0]} for i in range(64)]
        result = vectors.sync(self.m, **options, max_requests=1)
        self.assertEqual((result["status"], result["indexed"], result["requests"]), ("max_requests", 64, 1))
        self.data["data"] = [{"index": 0, "embedding": [0, 1]}]
        result = vectors.sync(self.m, **options, max_requests=1)
        self.assertEqual((result["status"], result["indexed"], result["requests"]), ("ready", 1, 1))
        self.assertEqual(vectors.sync(self.m, **options, max_requests=0)["requests"], 0)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(len(self.ledger.rows(job_id="sample:batch")), 2)

    def test_updated_fact_only_sends_current_version(self):
        self.assertEqual(self.sync(), 1)
        self.fact.versions.append(self.fact.snapshot())
        self.fact.content = "porcelain"
        with self.m.facts.transaction() as db:
            save_facts(db, [self.fact, LongTermFact("silica", id="old")])
        result = vectors.sync(self.m, allow_remote=True, changed_ids={"x"}, max_requests=1)
        self.assertEqual((result["indexed"], result["requests"], result["status"]), (1, 1, "pending"))
        self.assertEqual(json.loads(self.requests[-1].content)["input"], ["porcelain"])

    def test_remote_filters_do_not_limit_local_projection(self):
        self.cfg.update(provider="local", local_model="fixture")
        with patch.object(vectors, "_local") as model:
            model.return_value.embed.return_value = [[1, 0]]
            result = vectors.sync(self.m, changed_ids=[], max_requests=0)
        self.assertEqual((result["indexed"], result["requests"], result["status"]), (1, 0, "ready"))
        self.assertFalse(self.requests)

    def test_timeout_charged_to_parent_no_replay_across_jobs(self):
        self.data = None
        for job, expected in (("one", 1), ("two", 0), (None, 0)):
            result = vectors.sync(self.m, allow_remote=True, job_id=job, max_requests=1)
            self.assertEqual(result["requests"], expected)
            self.assertIn(result["status"], ("pending", "paused_budget"))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.ledger.rows()[0]["job_id"], "sample:one")

    def test_released_reservation_is_not_a_request(self):
        self.m.v3_vector_current = lambda: not self.ledger.rows()
        result = vectors.sync(self.m, allow_remote=True, job_id="one", max_requests=1)
        self.assertEqual(result["requests"], 0)
        self.assertFalse(self.requests)
        self.assertEqual(self.ledger.rows()[0]["state"], "released")

    def test_missing_usage_keeps_risk_and_usable_projection(self):
        vectors.sync(self.m)
        self.assertFalse(self.requests)
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.sync(), 0)
        self.assertEqual(vectors.hits(self.m, "tile", [self.fact]), [])
        self.assertEqual(vectors.hits(self.m, "tile", [self.fact], allow_remote=True), ["x"])
        # A successful unpriced query is reusable, but never a second billable send.
        self.assertEqual(vectors.hits(self.m, "tile", [self.fact], allow_remote=True), ["x"])
        self.assertEqual(vectors.hits(self.m, "tile", [self.fact]), [])
        self.assertEqual(len(self.requests), 2)
        for request, row in zip(self.requests, self.ledger.rows(), strict=True):
            self.assertEqual(str(request.url), embedding.GEMINI_EMBEDDING_URL + "embeddings")
            self.assertEqual(request.headers["authorization"], "Bearer sample")
            self.assertEqual(json.loads(request.content)["model"], "gemini-embedding-001")
            self.assertEqual(row["state"], "unknown")
            self.assertIsNone(row["cost"])
            self.assertEqual(row["reserved_cost"], 1500 * row["input_bound"])

    def test_actual_usage(self):
        self.data["usage"] = {"prompt_tokens": 3, "total_tokens": 3}
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.ledger.rows()[0]["cost"], 4500)

    def compat(self):
        self.cfg.update(provider="openai_compat", base_url="https://unit.invalid/v1",
                        api_key="bound", model="example")
        embedding.bind_legacy_embedding_config(self.cfg)
        self.bind(self.m)

    def test_no_price_requires_count_mode(self):
        self.compat()
        self.assertEqual(self.sync(), 0)
        self.assertFalse(self.requests)
        self.ledger.strict = False
        self.ledger.limits = Limits(global_calls=1)
        self.data["usage"] = {"prompt_tokens": 2}
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.ledger.rows()[0]["vector_tokens"], 2)
        self.assertEqual(vectors.hits(self.m, "tile", [self.fact], allow_remote=True), [])
        self.assertEqual(len(self.requests), 1)

    def test_custom_rate_and_binding(self):
        self.compat()
        self.m.v3_vector_rates = lambda **kw: (Rates(9, 0), 100)
        self.data["usage"] = {"prompt_tokens": 2}
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.requests[0].headers["authorization"], "Bearer bound")
        self.assertEqual(self.ledger.rows()[0]["cost"], 18)

    def test_timeout_no_replay_after_rebind(self):
        self.data = None
        self.assertEqual(self.sync(), 0)
        self.bind(self.m)
        self.assertEqual(self.sync(), 0)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(vectors.status(self.m)["vector_count"], 0)
        self.assertEqual(self.ledger.rows()[0]["error"], "timeout")

    def test_invalid_index_and_endpoint(self):
        self.data["data"][0]["index"] = False
        self.assertEqual(self.sync(), 0)
        self.assertEqual(len(self.requests), 1)
        self.compat()
        self.m.v3_vector_rates = lambda **kw: (Rates(9, 0), 100)
        self.cfg["base_url"] = "https://other.invalid/"
        self.bind(self.m)
        self.assertEqual(self.sync(), 0)
        self.assertEqual(len(self.requests), 1)

    def test_rotated_key_before_dispatch(self):
        start = self.ledger.start

        def rotate(key):
            start(key)
            os.environ["GEMINI_API_KEY"] = "replacement"

        with patch.object(self.ledger, "start", rotate):
            self.assertEqual(self.sync(), 0)
        self.assertFalse(self.requests)
        self.assertEqual(self.ledger.rows()[0]["state"], "released")

    def test_manager_replaced_after_reservation(self):
        self.m.v3_vector_current = lambda: not self.ledger.rows()
        self.assertEqual(self.sync(), 0)
        self.assertFalse(self.requests)
        self.assertEqual(self.ledger.rows()[0]["state"], "released")

    def test_manager_replaced_in_flight_discards_paid_result(self):
        self.m.v3_vector_current = lambda: not self.requests
        self.data["usage"] = {"prompt_tokens": 4}
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.ledger.rows()[0]["cost"], 6000)
        self.assertEqual(vectors.status(self.m)["vector_count"], 0)

    def test_failed_increment_does_not_replace_existing_projection(self):
        self.assertEqual(self.sync(), 1)
        with self.m.facts.transaction() as db:
            save_facts(db, [self.fact, LongTermFact("glaze", id="y")])
        self.data = None
        self.assertEqual(self.sync(), 0)
        self.assertEqual(vectors.status(self.m)["vector_count"], 1)
        self.assertEqual(vectors.status(self.m)["vector_pending"], 1)

    def test_exact_reservation_and_switches(self):
        limit = 2048 * 1500
        self.ledger.limits = Limits(profile_cost=limit - 1)
        self.assertEqual(self.sync(), 0)
        self.ledger.limits = Limits(profile_cost=limit)
        for field in ("enabled", "vector_enabled"):
            with patch.dict(self.m._cfg, {field: False}):
                self.assertEqual(self.sync(), 0)
        with patch.dict(self.cfg, offline=True):
            self.assertEqual(self.sync(), 0)
        self.assertFalse(self.requests)
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.ledger.rows()[0]["reserved_cost"], limit)

    def test_only_endpoint_bound_environment_key(self):
        self.cfg.update(provider="openai_compat", model="example", base_url="https://unit.invalid",
                        _key_resolved=True, api_key="unbound")
        self.m.v3_vector_rates = lambda **kw: (Rates(1, 0), 99)
        os.environ[embedding.EMBEDDING_KEY_ENV] = "sample-key"
        os.environ.pop(embedding.EMBEDDING_ENDPOINT_ENV, None)
        self.bind(self.m)
        self.assertEqual(self.sync(), 0)
        self.assertFalse(self.requests)
        os.environ[embedding.EMBEDDING_ENDPOINT_ENV] = embedding.embedding_key_binding(self.cfg, "sample-key")
        self.bind(self.m)
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.requests[0].headers["authorization"], "Bearer sample-key")

    def test_out_of_order_batch_and_singleton_without_index(self):
        other = LongTermFact("glaze", id="y")
        with self.m.facts.transaction() as db:
            save_facts(db, [self.fact, other])
        self.data["data"] = [{"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]}]
        self.assertEqual(self.sync(), 2)
        first = json.loads(self.requests[0].content)["input"][0]
        self.data["data"] = [{"embedding": [1, 0]}]
        self.assertEqual(vectors.hits(self.m, "tile", [self.fact, other], allow_remote=True),
                         ["x" if "ceramic" in first else "y"])
