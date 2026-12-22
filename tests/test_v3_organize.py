"""Offline legacy transfer, real budget ledger and synthetic model responses."""
import json
from datetime import datetime
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import httpx

from src.core.session import Session
from src.memory.engine import EngineRegistry
from src.memory.extraction_batches import message_hash
from src.memory.source_policy import SourcePolicy
from src.memory.long_term_store import LongTermFact
from src.memory.memory_manager import MemoryManager
from src.memory.source_guard import revoke
from src.config.memory_v3 import prompt_preview
from src.memory.v3 import host, importer, organize, recall, specialist, store, topics, visibility
from src.memory.v3.budget import BudgetLedger, Limits, Rates
from src.memory.v3.turns import TurnLedger


def answer(page):
    ids = [f["id"] for f in page["facts"]]
    return dict(items=[dict(id=i, primary="Tiles", related=["Colors"]) for i in ids],
                summaries=[dict(topic=k, members=ids, summary="Blue tiles") for k in ("Tiles", "Colors")])


class Organize(unittest.IsolatedAsyncioTestCase):
    def test_prior_decisions_are_scoped_and_cannot_displace_records(self):
        rows = [LongTermFact("Blue tile", id="t")]
        catalog = {"Tile samples": "Old", "Tiles": "Current"}
        prior = {"Tiles", "Hidden"}
        _, prompt = organize._page(rows, catalog, 4096, preferred=prior)
        data = json.loads(prompt)
        self.assertEqual(data["preferred"], ["Tiles"])
        self.assertEqual(data["topics"], list(catalog))
        _, minimal = organize._page(rows, list(catalog), 4096)
        _, compact = organize._page(rows, catalog, len(minimal), preferred=prior)
        self.assertEqual(compact, minimal)

    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = base / "profiles" / "fixture"
        self.session = Session("fixture", "fixture", "Fixture", str(self.root))
        self.addCleanup(self.session.shutdown)
        self.app = NS(state=NS(memory_snapshot_root=base / "vault", memory_snapshot_key=b"x"*32,
            config=NS(get_llm_preset=lambda k: dict(model=k, type="openai_compat",
                       base_url="https://fixture.invalid/v1", api_key="fixture"))))
        self.app.state.memory_rate_policy = lambda **kw: (Rates(2, 3), 32000)
        self.card = dict(profile_id="fixture", base_prompt="Sort mosaics.", style_constraint="Be precise.",
                         code_expression_constraint="Use letters.", memory_config={})
        self.enterContext(patch.object(host, "_profile", return_value=self.card))
        self.ledger = BudgetLedger(base / "ledger.db", Limits(global_calls=12), namespace="test:")
        self.sent = []
        self.reply = answer

    def migrate(self, n, *, cited=False, category=None):
        registry = EngineRegistry(self.root, "fixture")
        old = registry.ensure()
        chat = self.session.conversation_store
        turns = TurnLedger(chat)
        cfg = dict(enabled=True, vector_enabled=False, extraction_llm_preset="memory")
        legacy = MemoryManager("fixture", str(self.root), cfg)
        self.addCleanup(legacy.shutdown)
        rows = [LongTermFact(f"Blue tile {i}", id=f"t{i:03}", source="auto", is_manual=False).to_dict()
                for i in range(n)]
        if category:
            rows[0]["category"] = category
        if cited:
            rows[1]["content"] = "Blue tile 1 continues blue tile 0."
            for row in rows:
                text = row["content"]
                turn = turns.accept("single", [turns.instance], row["id"], {"text": text})
                mid = chat.append("user", text, turn=turn)
                turn.finish("completed")
                row["evidence"] = [dict(source="single", id=mid, speaker_role="user",
                    timestamp=chat.get_memory_source_message(mid)["timestamp"],
                    start_char=0, end_char=len(text), content_hash=message_hash(text))]
        rows.append(LongTermFact("Hidden", id="hidden", archived=True).to_dict())
        (self.root / "long_term_facts.json").write_text(json.dumps(dict(facts=rows)), encoding="utf8")
        importer.stage(self.app, self.session, legacy, "b"*32)
        registry.activate(old, "v3", "b"*32)
        self.m = MemoryManager("fixture", str(self.root), cfg)
        self.addCleanup(self.m.shutdown)
        self.app.state.memory_managers = {"fixture": self.m}

    async def click(self, **kwargs):
        def respond(req):
            messages = json.loads(req.content)["messages"]
            self.sent.append(messages)
            data = self.reply(json.loads(messages[-1]["content"]))
            return httpx.Response(200, json={"id": req.headers["x-attempt-id"], "model": "memory",
                "choices": [{"message": {"content": json.dumps(data)}}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40}})
        return await organize.process(self.app, self.session, self.m, ledger=self.ledger,
                                      transport=httpx.MockTransport(respond), **kwargs)

    def fingerprint(self):
        return organize.fingerprint(self.app, self.session, self.m)

    async def test_numbered_groups_keep_gaps_and_conflicts_pending(self):
        self.migrate(40)
        before = self.snapshot()
        self.reply = lambda page: {"groups": {"Tiles": [*range(1, 40), "1", 99], "Glaze": [2]}}
        result = await self.click(expected_fingerprint=self.fingerprint())
        self.assertEqual((result["covered"], result["pending"], result["requests"]), (38, 2, 1))
        self.reply = lambda page: {"groups": {"Tiles": [1, 2]}, "summaries": {"Tiles": "Blue tiles"}}
        self.assertEqual((await self.click())["status"], "completed")
        page = json.loads(self.sent[-1][-1]["content"])
        self.assertEqual([(f["n"], f["id"]) for f in page["facts"]], [(1, "t001"), (2, "t039")])
        self.assertEqual(page["examples"]["Tiles"], "Blue tile 0")
        self.assertEqual(before, self.snapshot())

    async def test_gap_uses_spare_capacity_on_already_needed_page(self):
        self.migrate(41)
        self.reply = lambda page: {"groups": {"Tiles": list(range(1, 40)) if len(self.sent) == 1 else [1, 2]}}
        result = await self.click()
        self.assertEqual((result["status"], result["requests"], result["covered"]), ("completed", 2, 41))
        last = json.loads(self.sent[1][-1]["content"])
        self.assertEqual([f["id"] for f in last["facts"]], ["t040", "t039"])

    async def test_category_is_not_a_catalog_topic(self):
        self.migrate(2, category="Materials")
        self.reply = lambda page: {"groups": {"Materials": [1, 2]}}
        result = await self.click()
        self.assertNotIn("Materials", json.loads(self.sent[0][-1]["content"])["topics"])
        self.assertEqual(result["pending"], 2, result)

    async def test_related_retained_with_missing_summary(self):
        self.migrate(2)
        facts = visibility.authorized(self.m, active=True)
        with self.m.facts.transaction() as db:
            topics.assign(db, facts[0], "Tiles", ["Patterns"])
        self.reply = lambda page: {"groups":{"Tiles":[1,2]}, "related":{"Colors":[1,2]},
                                   "summaries":{"Colors":"Blue samples"}}
        self.assertEqual((await self.click())["status"], "completed")
        with self.m.facts._connection(write=False) as db:
            self.assertEqual(topics.for_fact(db, facts[0].id), ["Tiles", "Patterns", "Colors"])
            by_name = {t["name"]:t["summary"] for t in topics.directory(db, facts=facts)}
            self.assertEqual(by_name["Colors"], "Blue samples")

    async def test_existing_vectors_group_across_import_boundary(self):
        from array import array
        from src.memory.v3 import vectors
        self.migrate(41)
        self.m._cfg.update(vector_enabled=True, embedding={"provider":"local", "local_model":"fixture"})
        docs = vectors._facts(visibility.authorized(self.m, active=True))
        with self.m.facts.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS v3_vectors(kind,id,stamp,value,PRIMARY KEY(kind,id))")
            for key, doc in docs.items():
                value = array("f", [1, 0] if key[1] in ("t000", "t040") else [0, 1]).tobytes()
                stamp = vectors._stamp(vectors._route(self.m), key, doc, value)
                db.execute("INSERT OR REPLACE INTO v3_vectors VALUES(?,?,?,?)", (*key, stamp, value))
        self.reply = lambda page: {"groups":{"Tiles":list(range(1, len(page["facts"])+1))}}
        with patch.object(vectors, "_embed", side_effect=AssertionError) as embed:
            result = await self.click()
            embed.assert_not_called()
        first = json.loads(self.sent[0][-1]["content"])
        self.assertEqual([f["id"] for f in first["facts"][:2]], ["t000", "t040"])
        self.assertEqual((result["status"], result["requests"]), ("completed", 2))

    async def test_missing_legacy_index_is_not_completion(self):
        self.migrate(1)
        self.assertFalse(organize.status(self.m)["legacy_index_missing"])
        with self.m.facts.transaction() as db:
            db.execute("DROP TABLE v3_legacy_ids")
        self.assertTrue(organize.status(self.m)["legacy_index_missing"])
        result = await self.click(expected_fingerprint=self.fingerprint())
        self.assertNotEqual(result["status"], "completed")
        self.assertEqual((result["reason"], self.sent), ("legacy_index_missing", []))

    async def test_stale_confirmation_never_sends(self):
        self.migrate(41)
        self.card["base_prompt"] += " {{date}} {{time}}"
        with patch.object(organize, "datetime") as clock:
            clock.now.return_value = datetime(2090, 1, 1, 23, 59)
            first = self.fingerprint()
            clock.now.return_value = datetime(2090, 1, 2)
            self.assertEqual(first, self.fingerprint())
        for change in (
            lambda: self.card.update(style_constraint="Describe edges."),
            lambda: self.card["memory_config"].update(v3_prompts={"organize":"Sort by color."}),
            lambda: setattr(self.app.state.config, "get_llm_preset", lambda k: dict(
                model=k, type="openai_compat", base_url="https://other.invalid/v1", api_key="fixture")),
            lambda: self.m._cfg.update(reflection_history_enabled=True),
            lambda: self.m._cfg.update(enabled=False),
        ):
            prior = self.fingerprint()
            change()
            result = await self.click(expected_fingerprint=prior)
            self.assertEqual((result["status"], result["requests"]), ("conflict", 0))
        self.assertFalse(self.sent)

    async def test_last_page_changed_before_click(self):
        self.migrate(41)
        prior = self.fingerprint()
        with self.m.facts.transaction() as db:
            db.execute("DELETE FROM v3_legacy_ids WHERE fact_id='t040'")
        result = await self.click(expected_fingerprint=prior)
        self.assertEqual((result["status"], self.sent), ("conflict", []))

    async def test_pending_set_changes_at_send_guard(self):
        self.migrate(41)
        prior = self.fingerprint()
        def change(**kwargs):
            with self.m.facts.transaction() as db:
                db.execute("DELETE FROM v3_legacy_ids WHERE fact_id='t040'")
            return Rates(2, 3), 32000
        self.app.state.memory_rate_policy = change
        result = await self.click(expected_fingerprint=prior)
        self.assertEqual((result["status"], result["requests"], self.sent), ("conflict", 0, []))

    async def test_confirmation_tracks_own_progress_only(self):
        self.migrate(41)
        prior = self.fingerprint()
        result = await self.click(expected_fingerprint=prior)
        self.assertEqual((result["status"], result["requests"]), ("completed", 2))
        self.assertNotEqual(prior, self.fingerprint())
        self.assertEqual((await self.click(expected_fingerprint=prior))["status"], "conflict")
        self.assertEqual(len(self.sent), 2)

    async def test_model_changed_after_first_commit(self):
        self.migrate(41)
        prior = self.fingerprint()
        apply = organize._apply
        def switch(*args):
            apply(*args)
            self.app.state.config.get_llm_preset = lambda k: dict(
                model="new", type="openai_compat", base_url="https://fixture.invalid/v1", api_key="fixture")
        with patch.object(organize, "_apply", switch):
            result = await self.click(expected_fingerprint=prior)
        self.assertEqual((result["status"], len(self.sent), result["covered"]), ("conflict", 1, 40))

    def snapshot(self):
        with self.m.facts._connection(write=False) as db:
            return [list(map(tuple, db.execute("SELECT * FROM " + t))) for t in
                    ("v3_facts", "v3_fact_state", "v3_legacy_inheritance")]

    async def test_pages_no_repeat_no_fact_writes(self):
        self.migrate(41)
        self.m._cfg["v3_max_requests"] = 1
        self.card["memory_config"]["v3_prompts"] = {"organize": "Group by pattern."}
        before = self.snapshot()
        self.assertEqual(organize.status(self.m)["pending"], 41)
        first = await self.click()
        self.assertEqual((first["status"], first["covered"], first["requests"]), ("paused_budget", 40, 1))
        for part in ("Sort mosaics.", "Be precise.", "Use letters.", "Group by pattern."):
            self.assertIn(part, self.sent[0][0]["content"])
        self.assertEqual((await self.click())["status"], "completed")
        self.assertEqual((await self.click())["requests"], 0)
        self.assertEqual(len(self.sent), 2)
        second = json.loads(self.sent[1][-1]["content"])
        self.assertEqual(second["facts"][0]["id"], "t040")
        self.assertIn("Tiles", second["topics"])
        self.assertEqual(before, self.snapshot())
        facts = visibility.authorized(self.m, active=True)
        self.assertEqual(len(facts), 41)
        with self.m.facts._connection(write=False) as db:
            self.assertFalse(topics.edges(db, "t000"))
            directory = topics.directory(db, facts=facts)
            self.assertEqual(len(directory), 2)
            self.assertTrue(all(t["summary"].count("Blue tiles") == 2 for t in directory))
            self.assertTrue(all(t["summary"] == "Blue tiles" for t in topics.directory(db, facts=facts[1:])))
        with self.m.facts.transaction() as db:
            rows = store.load_facts(db)
            rows[0].content = "Changed"
            store.save_facts(db, rows)
        with self.m.facts._connection(write=False) as db:
            self.assertFalse(db.execute("SELECT 1 FROM topic_digest WHERE NOT stale AND id IN "
                "(SELECT digest_id FROM topic_coverage WHERE fact_id='t000')").fetchone())

    async def test_legacy_missing_summary_keeps_assignments(self):
        self.migrate(2)
        self.reply = lambda page: {"items": answer(page)["items"]}
        self.assertEqual((await self.click())["covered"], 2)

    async def test_invalid_page_is_atomic_retry_only_on_click(self):
        self.migrate(2)
        def broken(page):
            result = answer(page)
            result["summaries"][-1]["members"] = ["unknown"]
            return result
        self.reply = broken
        result = await self.click()
        self.assertEqual((result["status"], result["requests"], result["topics"]), ("failed", 1, 0))
        self.assertEqual(organize.status(self.m)["pending"], 2)
        self.assertEqual(len(self.sent), 1)
        self.reply = answer
        self.assertEqual((await self.click())["covered"], 2)

    async def test_global_limit_no_send(self):
        self.migrate(1)
        self.ledger = BudgetLedger(self.root / "limited.db", Limits(global_calls=0))
        result = await self.click()
        self.assertEqual((result["status"], result["requests"], self.sent), ("paused_budget", 0, []))

    async def test_timeout_keeps_first_page_and_excludes_new_facts(self):
        self.migrate(41)
        with self.m.facts.transaction() as db:
            store.save_facts(db, store.load_facts(db) + [LongTermFact("New tile", id="extra")])

        def timeout(page):
            if len(self.sent) == 2:
                raise httpx.ReadTimeout("fixture")
            return answer(page)

        self.reply = timeout
        result = await self.click()
        self.assertEqual((result["status"], result["requests"], result["pending"]), ("failed", 2, 1))
        self.assertEqual(organize.status(self.m)["covered"], 40)
        self.assertEqual(len(self.sent), 2)
        self.reply = answer
        result = await self.click()
        self.assertEqual((result["status"], result["requests"], result["covered"]), ("completed", 1, 41))
        self.assertEqual(self.sent[1][-1]["content"], self.sent[2][-1]["content"])
        self.assertNotIn("New tile", str(self.sent))

    async def test_revoke_in_flight(self):
        self.migrate(2)
        def withdraw(page):
            revoke(self.root)
            return answer(page)
        self.reply = withdraw
        result = await self.click()
        self.assertEqual((result["status"], result["requests"]), ("conflict", 1))
        self.assertEqual(organize.status(self.m)["total"], 0)
        with self.m.facts._connection(write=False) as db:
            self.assertFalse(db.execute("SELECT 1 FROM topic_digest").fetchone())

    async def test_prompt_preview_and_profile_limit(self):
        self.migrate(1)
        for lang, marker in (("en", "older memories"), ("zh", "旧记忆")):
            self.assertIn(marker, prompt_preview({}, {}, lang)["organize"]["default"])
        self.m._global_memory_cfg = {"v3_prompts": {"organize": "Read patterns."}}
        self.ledger = BudgetLedger(self.root / "profile.db", Limits(profile_calls=0))
        self.assertEqual((await self.click())["requests"], 0)
        self.ledger = BudgetLedger(self.root / "open.db", Limits(profile_calls=1))
        self.assertEqual((await self.click())["requests"], 1)
        self.assertIn("Read patterns.", self.sent[0][0]["content"])

    async def test_concurrent_click_and_uncited_topic_only(self):
        self.migrate(2)
        original = specialist.generate
        async def nested(*args, **kwargs):
            self.assertEqual((await self.click())["status"], "busy")
            return await original(*args, **kwargs)
        def suggest(page):
            data = answer(page)
            data["edges"] = [{"from":"t001", "to":"t000", "relation":"related_to", "quote":"Blue tile 1"}]
            return data
        self.reply = suggest
        with patch.object(specialist, "generate", nested):
            self.assertEqual((await self.click())["status"], "completed")
        self.assertEqual(len(self.sent), 1)
        with self.m.facts._connection(write=False) as db:
            self.assertFalse(topics.edges(db, "t001"))
            self.assertEqual(topics.for_fact(db, "t001"), ["Tiles", "Colors"])

    async def test_verified_span_expands_recall_until_withdrawal(self):
        self.migrate(2, cited=True)
        def suggest(page):
            data = answer(page)
            data["edges"] = [{"from":"t001", "to":"t000", "relation":"continues",
                              "quote":"Blue tile 1 continues blue tile 0."}]
            return data
        self.reply = suggest
        self.assertEqual((await self.click())["status"], "completed")
        facts = {f.id:f for f in visibility.authorized(self.m, active=True)}
        target = facts["t000"].evidence[0]["id"]
        with self.m.facts._connection(write=False) as db:
            trace = {"links": {}}
            recall._neighbors(db, facts, ["t001"], trace)
            self.assertEqual(trace["links"], {"t000":{"anchor":"t001", "via":"continues"}})
        SourcePolicy.for_session(self.session).restrict("single", target, "no_record")
        facts = {f.id:f for f in visibility.authorized(self.m, active=True)}
        self.assertNotIn("t000", facts)
        with self.m.facts._connection(write=False) as db:
            trace = {"links": {}}
            recall._neighbors(db, facts, ["t001"], trace)
            self.assertFalse(trace["links"])
            self.assertFalse(any(t["summary"] for t in topics.directory(db, facts=list(facts.values()))))

    async def test_matching_noun_is_not_the_verified_relation_span(self):
        self.migrate(2, cited=True)
        def suggest(page):
            data = answer(page)
            data["edges"] = [{"from":"t001", "to":"t000", "relation":"continues", "quote":"Blue"}]
            return data
        self.reply = suggest
        self.assertEqual((await self.click())["status"], "completed")
        with self.m.facts._connection(write=False) as db:
            self.assertFalse(topics.edges(db, "t001"))
