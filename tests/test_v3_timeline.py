"""Offline queries over temporary V3 databases and synthetic lab readings."""
import asyncio
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from src.agent.business_tools import call_business_tool
from src.core.session import Session
from src.memory.day_store import DaySummaryStore
from src.memory.engine import EngineRegistry
from src.memory.extraction_batches import message_hash
from src.memory.long_term_store import LongTermFact, fact_action_revision
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import operations, topics, visibility
from src.memory.v3.store import V3Store, save_facts
from src.usage.context import scope


class Timeline(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "profiles" / "sample"
        self.session = Session("sample", "sample", "Sample", str(self.root))
        self.addCleanup(self.session.shutdown)
        self.chat = self.session.conversation_store
        reg = EngineRegistry(self.root, "sample")
        self.version = reg.activate(reg.ensure(), "v3", "a"*32)
        self.store = V3Store(reg, self.version)
        self.m = NS(_profile_id="sample", _storage_root=self.root, _cfg={"enabled": True},
                    facts=self.store, engine_version=self.version, engine_registry=reg,
                    rolling=NS(get=lambda: None))
        self.rights = dict(memory_enabled=True, history_enabled=True)
        self.app = NS(state=NS(memory_managers={"sample": self.m}, agent_runtime=NS(
            tools_allowed=lambda pid: True, access_for=lambda pid: self.rights)))
        self.policy = SourcePolicy(self.root, self.version.profile_instance)

    def query(self, q="Tray", **kw):
        from src.memory.v3.queries import timeline
        return timeline(self.m, q, **kw)

    def tool(self, name="memory_search", **kw):
        return asyncio.run(call_business_tool(self.app, self.session, name, kw))

    def insert(self, text="2021-04-03 tray 7 ml", **fields):
        mid = self.chat.append("user", text)
        row = dict(self.chat.get_memory_source_message(mid), source="single",
                   reference=f"single:{mid}", content_hash=message_hash(text))
        op = dict(dict(op="add", kind="event", event_status="completed", topic="Tray",
                       activity="fill", content=text, evidence=["r"], quote=text), **fields)
        if op["kind"] == "event":
            op.update(event_date="2021-04-03", date_basis="explicit")
        with self.store.transaction() as db:
            result, = operations.apply(db, [op], {"r": row})
        self.assertEqual(result["status"], "applied", result)
        return self.store.get_by_id(result["id"])

    def test_correction_replay_original_evidence_and_withdrawal(self):
        first = self.insert(metrics=[dict(name="volume", value=7, unit="ml")])
        other = self.insert()
        text = "2021-04-03 correction: tray filled with 6 L"
        mid = self.chat.append("user", text)
        row = dict(self.chat.get_memory_source_message(mid), source="single",
                   reference=f"single:{mid}", content_hash=message_hash(text))
        edit = dict(op="update", id=first.id, expected_revision=fact_action_revision(first),
                    event_date="2021-04-03", date_basis="explicit",
                    content="6 L", topic="Tray", activity="fill", event_status="completed",
                    evidence=["r"], quote=text,
                    metrics=[dict(name="volume", value=6, unit="L")])
        with self.store.transaction() as db:
            for status in ("applied", "unchanged"):
                result, = operations.apply(db, [edit], {"r": row})
                self.assertEqual(result["status"], status)
        page = self.query()
        self.assertEqual(page["total"], 2)
        corrected = next(r for r in page["items"] if r["id"] == first.id)
        self.assertEqual(corrected["revision"], fact_action_revision(self.store.get_by_id(first.id)))
        self.assertEqual(corrected["source_message_ids"], [mid])
        self.assertEqual(corrected["content"], "6 L")
        self.assertEqual(page["measurement_sums"], edit["metrics"])
        self.assertEqual(corrected["change_type"], "correction")
        self.assertEqual(self.tool("history_context", message_id=mid, before=0, after=0)
                         ["messages"][0]["content"], text)
        self.chat.delete_by_id(mid)
        self.assertEqual(len(self.query(history=True)["visible_ids"]), 2)
        self.assertFalse(self.tool("history_context", message_id=mid)["ok"])
        self.chat._read_scope()[0].restrict("single", mid, "deny_model")
        self.assertEqual(self.query(history=True)["visible_ids"], [other.id])
        self.assertFalse(self.tool("history_context", message_id=mid)["ok"])

    def test_internal_read_follows_the_same_cursor_as_the_timeline(self):
        from src.memory.v3 import decision, host, runner
        for index in range(10):
            self.insert(f"Fill tray {index}")
        read = dict(name="timeline", query="Tray")
        first = host.memory_read(self.m, self.session, read)
        self.assertTrue(first["cursor"])
        read["cursor"] = first["cursor"]
        parsed = decision._parse(json.dumps(dict(operations=[], reads=[read])))
        batch = runner._decision(parsed, {"allow_forget":False}, [first])
        self.assertEqual(batch["next_pages"], [first["cursor"]])
        changed = dict(parsed, reads=[dict(read, query="Another display")])
        self.assertEqual(runner._decision(changed, {"allow_forget":False}, [first])["next_pages"], [])
        self.assertEqual(runner._decision(parsed, {"allow_forget":False}, [])["next_pages"], [])
        selected = batch["reads"][0]
        second = host.memory_read(self.m, self.session, selected)
        self.assertEqual(len(second["items"]), 2)
        self.assertFalse(set(first["visible_ids"]) & set(second["visible_ids"]))
        with self.assertRaises(ValueError):
            host.memory_read(self.m, self.session, dict(read, query="Other"))
        with self.assertRaises(ValueError):
            decision._parse(json.dumps(dict(operations=[], reads=[dict(read, name="history_search")])))

    def test_event_sources_cover_all_visible_details(self):
        a = self.insert("First reading", metrics=[dict(name="volume", value=5, unit="ml")])
        b = self.insert("Elapsed time", metrics=[dict(name="duration", value=7, unit="s")])
        b.timeline["id"] = a.timeline["id"]
        with self.store.transaction() as db:
            save_facts(db, [a,b])
        event, = self.query()["items"]
        self.assertEqual(len(event["metrics"]), 2)
        self.assertCountEqual(event["source_message_ids"], [1,2])
        self.policy.restrict("single",2,"deny_model")
        remaining, = self.query()["items"]
        self.assertEqual(len(remaining["metrics"]), 1)
        self.assertEqual(remaining["source_message_ids"], [1])

    def test_five_years_full_population_and_measurements_before_paging(self):
        facts = []
        rows = []
        def sample(i, day, name):
            stamp = datetime.fromisoformat(day).timestamp()
            text = f"run {i}"
            rows.append((i, text, stamp))
            ref = dict(source="single", id=i, speaker_role="user", timestamp=stamp,
                       content_hash=message_hash(text), start_char=0, end_char=len(text),
                       quote_hash=message_hash(text))
            return LongTermFact(content=text, id=str(i), source="auto", is_manual=False, kind="event",
                                event_date=day, event_status="completed", date_basis="explicit",
                                timeline=dict(id=f"e{i}", topic=name, activity="fill"), evidence=[ref])
        for i in range(1, 10001):
            facts.append(sample(i, f"{2019+i%5}-01-01", "Blank"))
        expected = []
        for i in range(10):
            f = sample(i+10001, f"{2019+i//2}-06-21", "Tray")
            f.timeline["metrics"] = [dict(name="volume", value=i+1, unit="ml" if i < 9 else "l")]
            if i == 0:
                f.archived, f.archive_reason = True, "consolidated"
            expected.append(f.id)
            facts.insert(0, f)
        # Same event and reading, second detail. Only one measurement counts.
        facts.append(replace(facts[0], id="extra"))
        facts.append(replace(sample(10011, "2020-06-21", "Tray"), event_status="planned"))
        facts.append(replace(sample(10012, "2021-06-21", "Tray"), subject="self"))
        with self.chat._conn as db:
            db.executemany("INSERT INTO messages(id,role,content,timestamp) VALUES(?,'user',?,?)", rows)
        with self.store.transaction() as db:
            save_facts(db, facts)
            for f in facts:
                if f.timeline["topic"] == "Tray":
                    topics.assign(db, f, "Tray", ["Fluid"], aliases=["Pan"])
        cursor, seen = "", []
        for _ in range(4):
            page = self.query("Pan", activity="fill", limit=3, cursor=cursor)
            self.assertEqual((page["total"], page["completed"], page["days"]), (10, 10, 5))
            self.assertEqual({m["unit"]:m["value"] for m in page["measurement_sums"]}, {"ml":45,"l":10})
            seen.extend(str(x["source_message_ids"][0]) for x in page["items"])
            cursor = page["cursor"]
        self.assertFalse(cursor)
        self.assertEqual(seen, expected)
        page = self.query("Fluid", start="2020-01-01", end="2021-01-01", kind="event")
        self.assertEqual((page["total"], page["completed"], page["by_kind"]), (3, 2, {"event":3}))
        self.assertEqual(self.query("2021-06")["total"], 0)
        self.assertEqual(self.query("Tray", start="2021-06-01", end="2021-07-01")["completed"], 2)
        json.dumps(page, allow_nan=False)

    def test_stale_cursor_query_generation_and_inflight_revocation(self):
        f = self.insert()
        self.insert()
        cursor = self.query(limit=1)["cursor"]
        for q, kw in [("tray 7", {}), ("Tray", {"history":True}), ("Tray", {"start":"2020-01-01"}),
                      ("Tray", {"kind":"event"}), ("Tray", {"cursor":"broken"})]:
            with self.assertRaises(ValueError):
                self.query(q, **dict({"cursor":cursor}, **kw))
        original = visibility.authorized
        def revoke(manager, **kw):
            facts = original(manager, **kw)
            self.policy.restrict("single", f.evidence[0]["id"], "deny_model")
            return facts
        with patch.object(visibility, "authorized", revoke):
            self.assertFalse(self.tool(query="Tray", timeline=True)["ok"])
        with self.assertRaises(ValueError):
            self.query(cursor=cursor)
        self.assertEqual(self.query()["total"], 1)
        self.store.registry.activate(self.version, "classic", "legacy")
        self.assertFalse(self.tool(query="Tray", timeline=True)["ok"])

    def test_history_requires_user_and_live_grant_and_never_returns_forgotten(self):
        active, archived, forgotten = self.insert(), self.insert(), self.insert()
        archived.archived, archived.archive_reason = True, "archived"
        forgotten.archived, forgotten.archive_reason = True, "forgotten"
        with self.store.transaction() as db:
            save_facts(db, [active, archived, forgotten])
        self.assertEqual(self.tool(query="Tray", activity="fill")["visible_ids"], [active.id])
        for order in ("oldest", "relevance"):
            hits = self.tool("history_search", query="tray", order=order)["messages"]
            self.assertEqual([r["id"] for r in hits], [active.evidence[0]["id"]])
        anchor = self.tool("history_context", message_id=active.evidence[0]["id"])
        self.assertEqual(len(anchor["messages"]), 1)
        args = dict(query="Tray", timeline=True, history=True)
        with scope("sample", "tools_reflection"):
            self.assertFalse(self.tool(**args)["ok"])
        with scope("sample", "chat"):
            # A chat model inventing a flag during small talk cannot self-authorize.
            self.assertFalse(self.tool(**args)["ok"])
            self.assertFalse(self.tool(**args, approved_history=True)["ok"])
            from src.agent.business_tools import approved_history
            with approved_history(self.app, self.session, query="Tray"):
                self.assertCountEqual(self.tool(**args)["visible_ids"], [active.id, archived.id])
                self.assertFalse(self.tool("history_context", message_id=forgotten.evidence[0]["id"])["ok"])
                self.assertFalse(self.tool(**dict(args, query="7 ml"))["ok"])
                with scope("sample", "chat"):
                    self.assertFalse(self.tool(**args)["ok"])
            self.assertFalse(self.tool(**args)["ok"])
            with approved_history(self.app, self.session, query="Tray", start_date="2021-04-03"):
                self.assertFalse(self.tool(**args)["ok"])
                self.assertTrue(self.tool(**args, start_date="2021-04-03")["ok"])
                self.rights["history_enabled"] = False
                self.assertFalse(self.tool(**args, start_date="2021-04-03")["ok"])
            self.assertFalse(self.tool("history_search", query="tray")["ok"])
        self.rights["memory_enabled"] = False
        self.assertFalse(self.tool(query="Tray", timeline=True)["ok"])

    def test_diary_and_memory_bound_to_current_session(self):
        f = self.insert()
        day = "2021-04-03"
        DaySummaryStore(self.root).add_summary(day, "sample reading", experience_ids=[f.id])
        self.assertTrue(self.tool("summary_read", entry_id=day)["ok"])
        self.policy.restrict("single", f.evidence[0]["id"], "no_record")
        self.assertFalse(self.tool("summary_read", entry_id=day)["ok"])
        self.assertFalse(self.tool("summary_search", query="reading")["entries"])
        self.session.storage_root = str(self.root.parent / "different")
        for name, args in [("summary_search", {}), ("history_search", {}),
                           ("memory_search", dict(query="Tray", timeline=True))]:
            self.assertFalse(self.tool(name, **args)["ok"])

    def test_ranked_search_respects_order_and_drops_late_results(self):
        a, b = self.insert(), self.insert()
        with patch("src.memory.v3.recall.select", return_value=[b,a]) as select:
            result = self.tool(query="Tray", limit=2)
            select.assert_called_once_with(self.m, "Tray", limit=2, allow_remote=True)
            self.assertEqual([r["id"] for r in result["facts"]], [b.id, a.id])
            def swap(*args, **kw):
                self.app.state.memory_managers["sample"] = NS()
                return [a]
            select.side_effect = swap
            self.assertFalse(self.tool(query="Tray")["ok"])

    def test_internal_lookup_and_real_ranked_tool_use_projection_revision(self):
        from src.memory.v3.host import memory_read
        f = self.insert()
        f.versions = [dict(f.snapshot(), content="superseded sample")]
        with self.store.transaction() as db:
            save_facts(db, [f])
        page = memory_read(self.m, self.session, dict(name="timeline", query="Tray"))
        self.assertEqual([r["id"] for r in self.tool(query="Tray")["facts"]], [f.id])
        ranked = self.tool(query=f.id)
        for row in (page["items"][0], ranked["facts"][0]):
            self.assertEqual(row["revision"], fact_action_revision(f))
            self.assertNotIn("superseded", str(row))
        self.assertEqual(self.query(f.timeline["id"])["visible_ids"], [f.id])
        self.assertEqual(self.query(f.id)["visible_ids"], [f.id])
        self.assertFalse(self.query("7 ml")["visible_ids"])

    def test_wrong_persona_and_cursor_after_switch_back(self):
        self.insert()
        self.insert()
        cursor = self.query(limit=1)["cursor"]
        with scope("other", "chat"):
            self.assertFalse(self.tool(query="Tray", timeline=True)["ok"])
        with patch.object(self.m, "_profile_id", "other"):
            self.assertFalse(self.tool(query="Tray")["ok"])
        with self.policy.snapshot("group:synthetic").capture():
            self.assertFalse(self.tool("history_search", query="tray")["ok"])
        with patch.dict(self.app.state.memory_managers, {}, clear=True):
            self.assertFalse(self.tool("history_search", query="tray")["ok"])
        reg = self.store.registry
        away = reg.activate(self.version, "classic", "legacy")
        back = reg.activate(away, "v3", self.version.generation)
        self.m.engine_version = back
        self.m.facts = V3Store(reg, back)
        self.assertEqual(self.query()["total"], 2)
        with self.assertRaises(ValueError):
            self.query(cursor=cursor)

    def test_refusal_before_paging_anchors_and_rolling_excerpt(self):
        f = self.insert()
        anchor = f.evidence[0]["id"]
        private = self.chat.append("user", "withheld batch")
        data = dict(source_revision=self.chat.source_revision, covered_up_to_id=private,
                    summary="withheld batch")
        self.m.rolling.get = lambda: data
        self.assertEqual(len(self.tool("summary_search", source="rolling")["entries"]), 1)
        self.policy.restrict("single", private, "deny_model")
        self.assertNotIn("withheld", str(self.tool("history_context", message_id=anchor)))
        self.assertFalse(self.tool("summary_search", source="rolling")["entries"])
        self.assertFalse(self.tool("history_search", query="withheld")["messages"])

    def test_archived_span_hidden_without_hiding_unrelated_original(self):
        f = self.insert("2021-04-03 tray 7 ml. Lamp amber.", quote="tray 7 ml", content="tray 7 ml")
        f.archived, f.archive_reason = True, "archived"
        with self.store.transaction() as db:
            save_facts(db, [f])
        hits = self.tool("history_search", query="Lamp")["messages"]
        self.assertIn("Lamp amber", hits[0]["content"])
        self.assertNotIn("tray", hits[0]["content"])
        self.assertFalse(self.tool("history_search", query="tray")["messages"])

    def test_unknown_dates_outside_bounded_counts_and_stale_fact_cursor(self):
        f = self.insert()
        self.insert("pending tray", kind="stable", event_status="")
        page = self.query(limit=1)
        self.assertEqual((page["total"], page["undated"], page["completed"]), (2, 1, 1))
        self.assertEqual(self.query(start="2021-04-03")["total"], 1)
        self.assertEqual(self.query(end="2021-04-03")["total"], 0)
        with self.assertRaises(ValueError):
            self.query(start="2021-02-30")
        with self.store.transaction() as db:
            facts = self.store.get_all()
            next(x for x in facts if x.id == f.id).content = "revised"
            save_facts(db, facts)
        with self.assertRaises(ValueError):
            self.query(cursor=page["cursor"])

    def test_archive_grant_expires_during_child_task(self):
        from src.agent.business_tools import approved_history
        self.insert()

        async def read_late():
            with scope("sample", "tools_user", "synthetic-turn"):
                with approved_history(self.app, self.session, query="Tray"):
                    pending = asyncio.create_task(call_business_tool(
                        self.app, self.session, "memory_search", dict(query="Tray", history=True)))
                return await pending
        self.assertFalse(asyncio.run(read_late())["ok"])

    def test_exact_topic_addresses_only_and_withdrawal(self):
        f = self.insert()
        with self.store.transaction() as db:
            topics.assign(db, f, "Tray", [], aliases=["Glass vessel"])
            tid = topics.directory(db)[0]["id"]
        self.m._cfg["vector_enabled"] = True
        with patch("src.memory.v3.vectors.hits", return_value=[]) as vectors:
            for q in ("TRAY", "Glass  Vessel", tid, f.id, topics._event(f)):
                self.assertEqual([f.id], self.query(q)["visible_ids"])
            vectors.assert_not_called()
            for q in ("Tra", "Glass", "vessel", "tray 7 ml", f.content, "2021-04"):
                self.assertFalse(self.query(q)["items"])
            self.policy.restrict("single", f.evidence[0]["id"], "deny_model")
            vectors.return_value = [f.id]
            for q in ("Tray", "Glass vessel", tid, f.id):
                self.assertFalse(self.query(q)["items"])
