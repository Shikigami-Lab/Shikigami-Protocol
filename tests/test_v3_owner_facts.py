"""Offline owner actions against a temporary generation."""
from unittest import IsolatedAsyncioTestCase, TestCase
from uuid import uuid4

import test_v3_api as api
import test_v3_return_path as rollback
from src.memory.long_term_store import LongTermFact
from src.memory.source_guard import epoch, revoke
from src.memory.v3 import vectors, visibility, management, owner_facts, recall
from src.memory.v3.store import save_facts


class OwnerFacts(IsolatedAsyncioTestCase):
    asyncSetUp = api.CenterTests.asyncSetUp
    call = api.CenterTests.call
    seed = api.CenterTests.seed
    write = api.CenterTests.write

    async def test_inventory_counts_are_records_and_do_not_restore_recall(self):
        from src.memory.v3.store import load_facts
        from src.memory.v3 import topics
        a=self.seed("Paper","Blue paper")
        b=self.seed("Paper","Green paper")
        c=self.seed("Stone","Old stone")
        with self.m.facts.transaction() as db:
            rows=load_facts(db)
            rows[1].timeline["id"]=rows[0].timeline["id"]
            rows[2].expires_at=1
            topics.assign(db,rows[1],"Paper",["Design"])
            save_facts(db,rows)
        await self.confirm("facts/"+a.id+"/archive",await self.call("facts/"+a.id))
        view=await self.call("facts")
        self.assertEqual(view["inventory"],dict(all=3,active=1,archived=1,expired=1))
        self.assertEqual(view["total"],3)
        expired,=(await self.call("facts?state=expired"))["items"]
        self.assertEqual(expired["content"],"Old stone")
        self.assertTrue(expired["read_only"])
        tid=next(i["id"] for i in view["topics"] if i["name"]=="Design")
        self.assertEqual([r["id"] for r in (await self.call("facts?topic="+tid))["items"]],[b.id])
        self.assertEqual([f.id for f in visibility.authorized(self.m,active=True)],[b.id])
        self.assertEqual((await self.call("overview"))["inventory"],view["inventory"])

    async def test_manual_topic_can_differ_from_category(self):
        page=await self.call("facts")
        await self.call("facts", self.write(page,content="A sample",topic="Ceramics",category="hobby"))
        result=await self.call("facts")
        self.assertEqual(result["items"][0]["topics"],["Ceramics"])
        self.assertEqual(result["items"][0]["category"],"hobby")
        self.assertEqual((await self.call("facts?topic=unassigned"))["total"],0)
        self.assertEqual(result["inventory"]["active"],1)

    async def confirm(self, path, item):
        body = self.write(item)
        plan = await self.call(path + "/preview", {"expected_revision": item["revision"]})
        self.assertTrue(plan["can_apply"])
        body["signature"] = plan["signature"]
        result = await self.call(path, body)
        self.assertEqual(await self.call(path, body), result)
        return result

    async def test_create_filters_detail_and_stale(self):
        self.seed("Glass", "Clear bead")
        page = await self.call("facts")
        data = self.write(page, content="Amber bead", category="Glass", kind="experience",
                          event_date="2031-03-02", emotional_note="Bright", weight=0.4)
        key, = (await self.call("facts", data))["changed_ids"]
        await self.call("facts", dict(data, request_id=str(uuid4())), 409)
        page = await self.call("facts?category=Glass&experience=true&emotional=true&min_weight=0.4"
                               "&max_weight=0.4&date_from=2031-03-02&date_to=2031-03-02")
        row, = page["items"]
        self.assertEqual(row, await self.call("facts/" + key))
        self.assertEqual(row["source"], "manual")
        self.assertEqual(row["emotional_note"], "Bright")
        self.assertEqual((await self.call("facts?sort=weight&order=asc"))["items"][0]["id"], key)
        for bad in ({"weight": True}, {"event_date": "2031-02-31"}, {"source": "auto"}):
            await self.call("facts", self.write(page, content="Grey bead", **bad), 422)
        await self.call("facts?min_weight=1&max_weight=0.5", code=422)

    async def test_visibility_and_recovery(self):
        f = self.seed("Shapes", "Copper triangle")
        path = "facts/" + f.id
        item = await self.call(path)
        self.assertEqual([r.id for r in recall.select(self.m, f.id)], [f.id])
        await self.confirm(path + "/archive", item)
        self.assertFalse(recall.select(self.m, f.id))
        self.assertFalse(visibility.authorized(self.m))
        await self.call(path + "/delete/preview", {"expected_revision": item["revision"]}, 409)
        await self.confirm(path + "/unarchive", await self.call(path))
        self.assertTrue(visibility.authorized(self.m))
        await self.confirm(path + "/delete", await self.call(path))
        await self.call(path, code=404)
        row, = (await self.call("recovery"))["items"]
        await self.confirm("recovery/" + f.id + "/restore", row)
        self.assertEqual([r.id for r in recall.select(self.m, f.id)], [f.id])
        self.assertEqual(visibility.authorized(self.m)[0].content, f.content)

    async def test_experience_interval_and_sort(self):
        with self.m.facts.transaction() as db:
            save_facts(db, [LongTermFact("Field sample", kind="experience",
                                        occurred_from="2030-06-01", occurred_to="2030-06-04"),
                            LongTermFact("Box", category="case", emotional_note="Calm")])
        page = await self.call("facts?date_from=2030-06-03&date_to=2030-06-06")
        self.assertEqual([r["content"] for r in page["items"]], ["Field sample"])
        for sort, expected in (("category", "Field sample"), ("emotional", "Box"),
                               ("experience", "Field sample"), ("date", "Field sample")):
            rows = (await self.call("facts?sort=" + sort))["items"]
            self.assertEqual(rows[0]["content"], expected)

    async def test_imported_portrait_survives_corrections_but_not_forgetting(self):
        from src.memory.source_guard import bind_card
        from src.memory.v3 import cognition
        first, second, third = "floor", "cat", "coriander"
        self.import_uncited([first, second, third])
        profile = bind_card(dict(profile_id=self.m._profile_id, base_prompt="Keep a bookshop.",
                                 user_portrait={"content": "Has an orange cat."},
                                 persona_evolved={"core_anchor": "Loves cats."}), self.m._storage_root)

        def seen():
            card = cognition.effective(self.m, profile)
            return card["user_portrait"].get("content"), card["persona_evolved"].get("core_anchor")
        kept = ("Has an orange cat.", "Loves cats.")
        self.assertEqual(seen(), kept)
        for fact, text in ((first, "Moved to the ground floor"), (third, "Likes coriander now")):
            before = epoch(self.m._storage_root)
            with self.m.facts.transaction() as db:
                rows = {f.id: f for f in self.m.facts.get_all()}
                rows[fact].content = text
                save_facts(db, [rows[fact]], incremental=True)
            self.assertNotEqual(epoch(self.m._storage_root), before)
            self.assertEqual(seen(), kept)
        await self.confirm("facts/" + second + "/archive", await self.call("facts/" + second))
        self.assertEqual(seen(), (None, None))
        # A later correction cannot bring the withdrawn text back.
        with self.m.facts.transaction() as db:
            rows = {f.id: f for f in self.m.facts.get_all()}
            rows[first].content = "Lives by the canal"
            save_facts(db, [rows[first]], incremental=True)
        self.assertEqual(seen(), (None, None))

    async def test_revoked_source_retires_an_imported_portrait(self):
        from src.memory.source_guard import bind_card
        from src.memory.v3 import cognition
        self.import_uncited(["Has an orange cat"])
        profile = bind_card(dict(profile_id=self.m._profile_id, user_portrait={"content": "Has an orange cat."}),
                            self.m._storage_root)
        self.assertTrue(cognition.effective(self.m, profile)["user_portrait"].get("content"))
        revoke(self.m._storage_root)
        self.assertFalse(cognition.effective(self.m, profile)["user_portrait"].get("content"))

    def import_uncited(self, names):
        facts = [LongTermFact(s, id=s, source="auto", is_manual=False) for s in names]
        v = self.version
        with self.m.facts.transaction() as db:
            save_facts(db, facts)
            db.execute("CREATE TABLE v3_legacy_inheritance(fact_id,revision,policy_version,"
                       "source_epoch,instance,generation,epoch)")
            for f in facts:
                db.execute("INSERT INTO v3_legacy_inheritance VALUES(?,?,?,?,?,?,?)",
                           (f.id, visibility.revision(f), 0, epoch(self.m._storage_root),
                            v.profile_instance, v.generation, self.registry.generation_epoch(v)))

    async def test_unrelated_changes_preserve_imported_days_until_source_revocation(self):
        from src.memory.v3 import diary
        from src.memory.v3.store import load_facts
        self.import_uncited(['first','second'])
        self.m.day_store._summaries = [dict(date='2024-03-22',summary='A long walk.')]
        self.assertEqual(diary.get_day(self.m,'2024-03-22')['status'],'completed')
        await self.confirm('facts/first/archive', await self.call('facts/first'))
        self.assertEqual(diary.get_day(self.m,'2024-03-22')['status'],'completed')
        with self.m.facts.transaction() as db:
            rows=load_facts(db)
            rows.append(LongTermFact("Book",id="manual"))
            save_facts(db,rows)
        with self.m.facts.transaction() as db:
            rows=load_facts(db)
            rows[-1].content="Two books"
            save_facts(db,rows)
        self.assertIn("second",[f.id for f in visibility.authorized(self.m)])
        self.assertEqual(diary.get_day(self.m,'2024-03-22')['status'],'completed')
        revoke(self.m._storage_root)
        self.assertNotIn("second",[f.id for f in visibility.authorized(self.m)])
        self.assertEqual(diary.get_day(self.m,'2024-03-22')['status'],'withdrawn')

    async def test_many_imports_keep_other_grants_and_fence_pages(self):
        self.import_uncited(f"sample{i}" for i in range(800))
        first = await self.call("facts?limit=1")
        self.assertEqual(first["total"], 800)
        target, = first["items"]
        await self.confirm("facts/" + target["id"] + "/delete", target)
        self.assertEqual(len(visibility.authorized(self.m)), 799)
        self.assertEqual((await self.call("advanced"))["forgotten"], 1)
        await self.call("facts", params={"snapshot": first["snapshot"], "offset": 1}, code=409)
        self.assertEqual((await self.call("facts"))["total"], 799)

    async def test_owner_only_import_changes(self):
        self.import_uncited(["tile", "sand"])
        path = "facts/tile"
        item = await self.call(path)
        for action, fields in (("pin", dict(pinned=True)), ("correct", dict(content="Blue tile"))):
            with self.assertRaises(management.Blocked), self.m.facts.transaction() as db:
                management.apply(db, visibility.authorized(self.m), action, "tile",
                                 self.write(item, **fields))
            body = self.write(item, **fields)
            receipt = await self.call(path + "/" + action, body)
            self.assertEqual(receipt["changed_ids"], ["tile"])
            self.assertEqual(await self.call(path + "/" + action, body), receipt)
            await self.call(path + "/" + action, dict(body, request_id=str(uuid4())), 409)
            item = await self.call(path)
        self.assertTrue(item["legacy_uncited"] and item["pinned"])
        self.assertEqual(item["content"], "Blue tile")
        self.assertEqual(len(visibility.authorized(self.m)), 2)
        await self.call(path + "/pin", self.write(item, pinned=False))
        item = await self.call(path)
        self.assertFalse(item["pinned"])
        revoke(self.m._storage_root)
        await self.call(path + "/correct", self.write(item, content="Red tile"), 404)
        await self.call(path + "/pin", self.write(item, pinned=True), 404)
        self.assertFalse(visibility.authorized(self.m))

    async def test_inherited_restore_requires_original_live_grant(self):
        self.import_uncited(["flint", "chalk"])
        path = "facts/flint"
        item = await self.call(path)
        await self.call(path + "/pin", self.write(item, pinned=True))
        await self.call(path + "/correct", self.write(await self.call(path), content="Grey flint"))
        item = await self.call(path)
        await self.confirm(path + "/archive", item)
        self.assertEqual([f.id for f in visibility.authorized(self.m)], ["chalk"])
        archived, = (await self.call("facts?state=archived"))["items"]
        await self.call(path + "/pin", self.write(archived, pinned=False), 404)
        await self.call(path + "/correct", self.write(archived, content="Stone"), 404)
        self.assertFalse((await self.call(path + "/versions"))["items"])
        await self.confirm(path + "/delete", archived)
        row, = (await self.call("recovery"))["items"]
        await self.confirm("recovery/flint/restore", row)
        archived, = (await self.call("facts?state=archived"))["items"]
        await self.confirm(path + "/unarchive", archived)
        self.assertEqual(await self.call(path), item)
        await self.confirm(path + "/delete", item)
        row, = (await self.call("recovery"))["items"]
        await self.confirm("recovery/flint/restore", row)
        await self.confirm(path + "/delete", item)
        row, = (await self.call("recovery"))["items"]
        preview = await self.call("recovery/flint/restore/preview", {"expected_revision": row["revision"]})
        revoke(self.m._storage_root)
        await self.call("recovery/flint/restore", self.write(row, signature=preview["signature"]), 404)
        self.assertFalse((await self.call("recovery"))["items"])
        await self.call("recovery/flint/restore/preview", {"expected_revision": row["revision"]}, 404)

    async def test_deleted_archive_preserves_history(self):
        f = self.seed("Shell", "Oval shell")
        path = "facts/" + f.id
        await self.confirm(path + "/archive", await self.call(path))
        await self.confirm(path + "/delete", await self.call(path))
        self.assertTrue(self.m.facts.get_by_id(f.id).versions[-1]["archived"])
        row, = (await self.call("recovery"))["items"]
        await self.confirm("recovery/" + f.id + "/restore", row)
        self.assertEqual((await self.call(path))["state"], "archived")
        self.assertFalse(visibility.authorized(self.m))

    async def test_prune_only_obsolete_and_recheck(self):
        self.seed("Shell", "Round shell")
        self.m._cfg["vector_enabled"] = True
        docs = vectors._documents(self.m)
        with self.m.facts.transaction() as db:
            db.execute("CREATE TABLE v3_vectors(kind,id,stamp,value,PRIMARY KEY(kind,id))")
            for key, doc in docs.items():
                blob = b"abcd"
                stamp = vectors._stamp(vectors._route(self.m), key, doc, blob)
                db.execute("INSERT INTO v3_vectors VALUES(?,?,?,?)", (*key, stamp, blob))
            db.execute("INSERT INTO v3_vectors VALUES('fact','lost',0,0)")
        page = await self.call("vectors?sort=content&order=asc")
        self.assertEqual(page["total"], len(docs))
        self.assertEqual(page["obsolete"], 1)
        self.assertNotIn("lost", str(page))
        plan = await self.call("vectors/prune/preview", {"expected_revision": page["revision"]})
        self.assertEqual(plan["vectors_removed"], 1)
        with self.m.facts.transaction() as db:
            db.execute("INSERT INTO v3_vectors VALUES('fact','removed',0,0)")
        await self.call("vectors/prune", self.write(page, signature=plan["signature"]), 409)
        await self.confirm("vectors/prune", await self.call("vectors"))
        fresh = await self.call("vectors")
        self.assertEqual((fresh["total"], fresh["obsolete"]), (len(docs), 0))
        fact, = (await self.call("facts"))["items"]
        await self.confirm("facts/" + fact["id"] + "/archive", fact)
        self.assertFalse((await self.call("vectors"))["items"])
        self.assertFalse(vectors._documents(self.m))
        self.m._cfg["vector_enabled"] = False


class ReturnExclusions(TestCase):
    setUp = rollback.ReturnTest.setUp
    enter = rollback.ReturnTest.enter
    inherit = rollback.ReturnTest.inherit

    def edit_import(self):
        self.inherit()
        for action, fields in (("correct", dict(content="White ceramic")), ("pin", dict(pinned=True))):
            allowed = visibility.authorized(self.m, history=True)
            with self.m.facts.transaction() as db:
                management.apply(db, allowed, action, "glaze",
                                 dict(expected_revision=visibility.revision(allowed[0]), **fields),
                                 owner_store=self.m.facts)
        return rollback.route.preview(*self.args)

    def test_owner_edit_returns_without_transcript(self):
        plan = self.edit_import()
        self.assertTrue(plan["ready"], plan)
        self.assertTrue(rollback.route.stage(*self.args, "b"*32, plan)["ready"])
        row, = rollback.LongTermStore(str(self.target)).get_all()
        self.assertEqual((row.content, row.pinned, row.source), ("White ceramic", True, "auto"))
        self.assertFalse(row.is_manual or row.evidence)
        self.assertFalse(any(version.get("evidence") for version in row.versions))
        self.assertEqual(self.original.read_bytes(), self.before)

    def test_revoked_edit_blocks_return(self):
        plan = self.edit_import()
        self.assertTrue(plan["ready"], plan)
        revoke(self.m._storage_root)
        self.assertFalse(rollback.route.stage(*self.args, "b"*32, plan)["ready"])
        fresh = rollback.route.preview(*self.args)
        self.assertFalse(fresh["ready"])
        self.assertEqual(fresh["counts"]["inherited"], 0)
        self.assertEqual(self.original.read_bytes(), self.before)

    def test_pinned_import_excluded_on_return(self):
        self.inherit(pinned=True, curation_protected=True)
        allowed = owner_facts.history(self.m)
        with self.m.facts.transaction() as db:
            management.edit(db, allowed, "archive", "glaze",
                            {"expected_revision": visibility.revision(allowed[0])})
        plan = rollback.route.preview(*self.args)
        self.assertTrue(plan["ready"], plan)
        self.assertTrue(rollback.route.stage(*self.args, "b"*32, plan)["ready"])
        self.assertEqual(rollback.LongTermStore(str(self.target)).get_all(), [])
        self.assertEqual(self.original.read_bytes(), self.before)
