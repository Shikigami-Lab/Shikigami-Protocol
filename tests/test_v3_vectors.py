"""Synthetic V3 projections with real SQLite and no external models."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx

from src.memory.conversation_store import ConversationStore
from src.memory.engine import EngineRegistry
from src.memory.extraction_batches import message_hash
from src.memory.long_term_store import LongTermFact
from src.memory.memory_manager import MemoryManager
from src.memory.source_guard import revoke
from src.memory.v3 import host, topics, vectors, visibility
from src.memory.v3.budget import BudgetLedger, Limits, Rates
from src.memory.v3.store import save_facts
from src.memory.v3.transport import BudgetTransport


def encode(texts):
    return [[0, 1] if "clay" in t else [3, 2] if "sand" in t else [1, 0] for t in texts]


class VectorTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "kiln"
        reg = EngineRegistry(root, "kiln")
        reg.activate(reg.ensure(), "v3", "c" * 32)
        cfg = dict(enabled=True, vector_enabled=True, embedding=dict(provider="local", local_model="sample"))
        self.m = MemoryManager("kiln", str(root), app_memory_cfg=cfg)
        self.addCleanup(self.m.shutdown)
        self.model = self.enterContext(patch.object(vectors, "_local")).return_value
        self.model.embed.side_effect = encode
        self.a = LongTermFact("sand", id="a")
        self.b = LongTermFact("silica", id="b")
        self.c = LongTermFact("clay", id="c")
        self.save(self.a, self.b, self.c)

    def test_v3_tags_are_not_retrieval_input(self):
        self.a.tags = ["silica"]
        self.assertEqual(vectors._facts([self.a])["fact", self.a.id][1], "sand")

    def test_portrait_never_uses_substrings_or_remote_fallback(self):
        from types import SimpleNamespace
        from src.prompt.segments.user_persona import _portrait_details
        ctx = SimpleNamespace(user_msg="education")
        portrait = {"contextual_details": [{"keywords": ["cat"], "summary": "clay"}]}
        with patch("src.prompt.segments.user_persona._matching_contextual_details",
                   side_effect=AssertionError("legacy matcher called")):
            self.assertEqual(_portrait_details(ctx, self.m, portrait), [])
            ctx.user_msg = "clay"
            self.assertEqual(_portrait_details(ctx, self.m, portrait), ["clay"])
            self.m._cfg["vector_enabled"] = False
            self.assertEqual(_portrait_details(ctx, self.m, portrait), [])

    def test_comparison_candidates_do_not_relax_chat_threshold(self):
        vectors.sync(self.m)
        active = visibility.authorized(self.m, active=True)
        self.m._cfg["semantic_distance"] = .01
        self.model.embed.side_effect = lambda texts: [[0.45, -0.89] for _ in texts]
        self.assertEqual(vectors.hits(self.m, "sample query", active), [])
        ids, _ = vectors.recall_hits(self.m, "sample query", active, compare=True)
        self.assertEqual(ids, [self.b.id])
        self.assertEqual(vectors.hits(self.m, "sample query", active), [])

    def test_profile_cannot_replace_global_embedding(self):
        other = MemoryManager("kiln", self.m._storage_root,
                              profile_memory_cfg={"embedding": {"provider": "gemini"}, "vector_enabled": False},
                              app_memory_cfg=self.m._cfg)
        self.addCleanup(other.shutdown)
        self.assertFalse(other._cfg["vector_enabled"])
        self.assertEqual(other._cfg["embedding"], {"provider": "local", "local_model": "sample"})

    def save(self, *facts):
        with self.m.facts.transaction() as db:
            save_facts(db, list(facts))

    def test_incremental_restart_ranking_and_version(self):
        m = self.m
        self.assertEqual(vectors.sync(m)["indexed"], 3)
        reopened = MemoryManager("kiln", m._storage_root, app_memory_cfg=m._cfg)
        self.addCleanup(reopened.shutdown)
        self.assertEqual(vectors.sync(reopened)["indexed"], 0)
        self.assertEqual(self.model.embed.call_count, 1)
        old = m.facts.get_active()
        self.assertEqual(vectors.hits(m, "quartz", old), ["b", "a"])
        self.assertEqual(vectors.hits(m, "quartz", [self.a]), ["a"])
        self.a.versions.append(self.a.snapshot())
        self.save(self.a, self.b, self.c)
        self.assertEqual(vectors.hits(m, "quartz", old), ["b"])
        self.assertEqual(vectors.sync(m)["indexed"], 1)
        self.model.embed.assert_called_with(["sand"])
        self.assertEqual(vectors.hits(m, "quartz", old), ["b"])
        self.assertEqual(vectors.hits(m, "quartz", m.facts.get_active()), ["b", "a"])
        m._cfg["embedding"]["local_model"] = "sample2"
        self.assertEqual(vectors.hits(m, "quartz", old), [])
        self.assertEqual(vectors.sync(m)["indexed"], 3)

    def test_ineligible_and_changed_rows_disappear_before_repair(self):
        m = self.m
        old = m.facts.get_active()
        vectors.sync(m)
        self.a.expires_at = 1
        self.b.archived, self.b.archive_reason = True, "forgotten"
        self.save(self.a, self.b)
        self.assertEqual(vectors.hits(m, "quartz", old), [])
        self.assertEqual(vectors.hits(m, "clay", old), [])
        self.assertEqual(vectors.sync(m)["removed"], 3)
        self.assertEqual(self.model.embed.call_count, 1)
        self.save(self.c)
        vectors.sync(m)
        self.c.content = "silica"
        self.save(self.c)
        self.model.embed.side_effect = RuntimeError("fixture")
        self.assertEqual(vectors.sync(m)["status"], "degraded")
        self.model.embed.side_effect = encode
        self.assertEqual(vectors.hits(m, "clay", old), [])
        self.assertEqual(vectors.sync(m)["indexed"], 1)

    def test_summary_and_topic_are_not_active_facts(self):
        m = self.m
        chat = ConversationStore(m._storage_root)
        self.addCleanup(chat.close)
        facts = [LongTermFact("clay", id=str(i), kind="event", event_status="completed",
                              is_manual=False, source="auto", timeline={"id": str(i)}) for i in (1, 2)]
        for f in facts:
            mid = chat.append("user", f.content)
            f.evidence = [dict(source="single", id=mid, timestamp=chat.get_all()[-1].timestamp,
                               speaker_role="user", content_hash=message_hash(f.content))]
        with m.facts.transaction() as db:
            # The setup replaces the initial sample corpus. Persist authorized
            # membership sources before attaching the shared topic.
            save_facts(db, facts)
            for f in facts:
                tid = topics.assign(db, f, "clay", [])
            topics.consolidate(db, facts, ["1", "2"], "quartz")
            for f in facts:
                f.versions.append(f.snapshot())
                f.archived, f.archive_reason = True, "consolidated"
            save_facts(db, facts)
        self.assertEqual(vectors.sync(m)["indexed"], 2)
        self.assertEqual(vectors.hits(m, "clay", facts), [])
        self.assertEqual(vectors.topic_hits(m, "quartz"), [tid])
        self.assertEqual(vectors.topic_hits(m, "clay"), [tid])
        self.save(facts[0])
        self.assertEqual(vectors.topic_hits(m, "quartz"), [])
        self.assertEqual(vectors.sync(m)["removed"], 1)

    def test_revoked_during_query_and_stale_generation(self):
        m = self.m
        vectors.sync(m)
        old = m.facts.get_active()
        self.assertEqual(vectors.hits(m, "quartz", old), ["b", "a"])

        def revoke(texts):
            self.b.evidence = [{"source": "single", "id": 8}]
            self.save(self.b)
            return encode(texts)

        self.model.embed.side_effect = revoke
        self.assertEqual(vectors.hits(m, "quartz", old), [])
        m.engine_registry.activate(m.engine_version, "v3", "d" * 32)
        self.assertEqual(vectors.sync(m)["indexed"], 0)
        self.assertEqual(vectors.hits(m, "quartz", old), [])
        other = MemoryManager("kiln", m._storage_root, app_memory_cfg=m._cfg)
        self.addCleanup(other.shutdown)
        with other.facts.transaction() as db:
            save_facts(db, old)
        self.assertEqual(vectors.hits(other, "quartz", old), [])

    def test_disabled_missing_policy_or_offline_remote_never_sends(self):
        m = self.m
        m._cfg["vector_enabled"] = False
        self.assertEqual(vectors.sync(m)["status"], "disabled")
        self.model.embed.assert_not_called()
        m._cfg.update(vector_enabled=True, embedding=dict(provider="gemini", model="fixture"))
        with patch.object(host, "_ledger") as ledger:
            self.assertEqual(vectors.sync(m)["status"], "untrusted_remote")
            m._cfg["embedding"]["offline"] = True
            m.v3_vector_policy = Mock()
            self.assertEqual(vectors.sync(m)["status"], "untrusted_remote")
            m.v3_vector_policy.assert_not_called()
            ledger.assert_not_called()

    def test_status_preview_and_prune_are_model_free_even_when_disabled(self):
        m = self.m
        vectors.sync(m)
        self.a.expires_at = 1
        self.save(self.a, self.b)
        self.model.embed.reset_mock()
        self.assertEqual(vectors.status(m)["vector_count"], 1)
        plan = dict(active=1, expired=1, vectors_removed=2)
        self.assertEqual(vectors.preview(m), plan)
        m._cfg["vector_enabled"] = False
        self.assertFalse(vectors.status(m)["vector_ok"])
        self.assertEqual(vectors.prune(m), plan)
        self.assertEqual(vectors.preview(m)["vectors_removed"], 0)
        self.assertEqual(vectors.hits(m, "quartz", [self.b]), [])
        self.model.embed.assert_not_called()

    def test_1001_eligible_facts_increment_then_cleanup(self):
        rows = [LongTermFact("clay", id=str(i)) for i in range(1001)]
        self.save(*rows)
        self.assertEqual(vectors.sync(self.m)["indexed"], 1001)
        self.save(*rows, self.a)
        self.assertEqual(vectors.sync(self.m)["indexed"], 1)
        self.assertEqual(vectors.status(self.m)["vector_count"], 1002)
        self.assertEqual(vectors.hits(self.m, "quartz", rows + [self.a]), ["a"])
        self.save(rows[0])
        self.assertEqual(vectors.prune(self.m)["vectors_removed"], 1001)
        self.assertEqual(vectors.hits(self.m, "clay", rows), ["0"])

    def test_manager_sync_local_preview_and_prune(self):
        m = self.m
        self.assertEqual(asyncio.run(m.sync_facts_to_vectors()), 3)
        self.assertEqual(m.status()["vector_count"], 3)
        self.save(self.a)
        self.assertEqual(m.preview_fact_index()["vectors_removed"], 2)
        self.assertEqual(asyncio.run(m.maintain_fact_index())["vectors_removed"], 2)
        self.assertEqual(self.model.embed.call_count, 1)

    def test_local_catchup_after_reenable_failure_and_expiry(self):
        m = self.m
        m._cfg["vector_enabled"] = False
        self.assertEqual(vectors.sync(m)["status"], "disabled")
        m._cfg["vector_enabled"] = True
        self.assertEqual(vectors.status(m)["vector_status"], "pending")
        self.model.embed.side_effect = RuntimeError("unavailable")
        self.assertEqual(vectors.sync(m)["status"], "degraded")
        self.a.expires_at = 1
        self.b.archived, self.b.archive_reason = True, "archived"
        self.save(self.a, self.b, self.c)
        self.model.embed.side_effect = encode
        self.assertEqual(vectors.status(m)["vector_pending"], 1)
        self.assertEqual(vectors.sync(m)["status"], "ready")
        self.model.embed.assert_called_with(["clay"])
        self.assertEqual(vectors.status(m)["vector_pending"], 0)

    def test_vector_error_preserves_bm25(self):
        from src.memory.v3 import recall
        m = self.m
        vectors.sync(m)
        self.assertEqual([f.id for f in recall.select(m, "quartz", limit=1)], ["b"])
        self.model.embed.side_effect = RuntimeError("model offline")
        self.assertEqual([f.id for f in recall.select(m, "silica", limit=1)], ["b"])
        self.assertEqual(vectors.status(m)["vector_status"], "degraded")

    def test_corrupt_value_never_ranks_and_is_repaired_alone(self):
        m = self.m
        vectors.sync(m)
        with m.facts.transaction() as db:
            db.execute("UPDATE v3_vectors SET value=(SELECT value FROM v3_vectors WHERE id='c') WHERE id='b'")
        self.assertEqual(vectors.hits(m, "clay", [self.b, self.c]), ["c"])
        self.assertEqual(vectors.sync(m)["indexed"], 1)
        self.model.embed.assert_called_with(["silica"])

    def test_local_file_loader_always_offline(self):
        library = Mock()
        with patch.dict(sys.modules, sentence_transformers=library), patch.object(
                vectors.embedding, "_ensure_pretrained_model_on_transformers"):
            vectors._Offline(dict(provider="local", local_model=self.m._storage_root, device="cpu"))
        library.SentenceTransformer.assert_called_once_with(
            self.m._storage_root, device="cpu", local_files_only=True)

    def test_bad_batch_no_partial_write_and_no_cross_generation_response(self):
        m = self.m
        self.model.embed.side_effect = lambda texts: [[1, 0], [0, 0], [1, 2]]
        self.assertEqual(vectors.sync(m)["status"], "degraded")
        self.assertEqual(vectors.status(m)["vector_count"], 0)
        self.model.embed.side_effect = encode
        self.assertEqual(vectors.sync(m)["indexed"], 3)
        old = visibility.authorized(m, active=True)

        def switch(texts):
            version = m.engine_registry.activate(m.engine_version, "v3", "e" * 32)
            m.engine_version = version
            m.facts = type(m.facts)(m.engine_registry, version)
            self.save(*old)
            return encode(texts)

        self.model.embed.side_effect = switch
        self.assertEqual(vectors.hits(m, "quartz", old), [])

    def test_explicit_expiry_even_on_a_dated_event(self):
        self.a.kind, self.a.event_date, self.a.expires_at = "event", "2032-04-01", 1
        self.save(self.a)
        self.assertEqual(vectors.preview(self.m)["expired"], 1)
        self.assertEqual(vectors.sync(self.m)["indexed"], 0)
        self.model.embed.assert_not_called()

    def test_source_epoch_changed_while_encoding_same_text(self):
        m = self.m
        vectors.sync(m)
        old = visibility.authorized(m, active=True)

        def rotate(texts):
            revoke(Path(m._storage_root))
            return encode(texts)

        self.model.embed.side_effect = rotate
        self.assertEqual(vectors.hits(m, "quartz", old), [])
        self.save(self.a, self.b, self.c, LongTermFact("feldspar"))
        self.assertEqual(vectors.sync(m)["indexed"], 0)
        self.assertEqual(vectors.status(m)["vector_count"], 3)

    def remote(self):
        m = self.m
        m._cfg["embedding"] = dict(provider="openai_compat", model="fake", api_key="fixture",
                                   base_url="https://example.invalid/v1")
        m.v3_vector_policy = lambda **kw: (Rates(1, 0), 40)
        ledger = BudgetLedger(m.facts.path.parent / "cost.db", Limits(global_calls=1))
        self.enterContext(patch.object(host, "_ledger", return_value=ledger))
        self.requests = []

        def reply(request):
            self.requests.append(json.loads(request.content))
            data = [dict(index=i, embedding=v) for i, v in enumerate(encode(self.requests[-1]["input"]))]
            return httpx.Response(200, json={"data": data, "usage": {"prompt_tokens": 4}})

        client = BudgetTransport(ledger, transport=httpx.MockTransport(reply))
        self.enterContext(patch.object(vectors, "BudgetTransport", return_value=client))
        return ledger

    def test_shared_ledger_limits_remote_query(self):
        ledger = self.remote()
        self.assertEqual(vectors.sync(self.m)["indexed"], 0)
        self.assertEqual(self.requests, [])
        self.assertEqual(vectors.sync(self.m, allow_remote=True)["indexed"], 3)
        self.assertEqual(vectors.sync(self.m, allow_remote=True)["indexed"], 0)
        self.assertEqual(vectors.hits(self.m, "quartz", [self.a]), [])
        self.assertEqual(vectors.hits(self.m, "quartz", [self.a], allow_remote=True), [])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(ledger.rows()[0]["vector_tokens"], 4)
        self.assertEqual(self.m.v3_vector_status, "paused_budget")

    def test_missing_or_invalid_terms_and_offline_never_dispatch(self):
        ledger = self.remote()
        m = self.m
        for terms in (None, (None, 8), (Rates(1, 0), 0)):
            m.v3_vector_policy = Mock(return_value=terms)
            self.assertEqual(vectors.sync(m, allow_remote=True)["indexed"], 0)
        m.v3_vector_policy = Mock(return_value=(Rates(1, 0), 40))
        m._cfg["embedding"]["offline"] = True
        self.assertEqual(vectors.sync(m, allow_remote=True)["status"], "untrusted_remote")
        m.v3_vector_policy.assert_not_called()
        self.assertEqual(self.requests, [])
        self.assertFalse(ledger.rows())

    def test_revoked_after_ledger_start_before_http(self):
        ledger = self.remote()
        start = ledger.start

        def revoke(key):
            start(key)
            self.save()

        with patch.object(ledger, "start", revoke):
            self.assertEqual(vectors.sync(self.m, allow_remote=True)["indexed"], 0)
        self.assertEqual(self.requests, [])
        self.assertEqual(ledger.rows()[0]["state"], "released")
