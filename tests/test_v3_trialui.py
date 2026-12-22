"""Offline browser contract for engine changes. No service or profile directory."""
import unittest
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

STATIC = Path(__file__).resolve().parents[1] / "static"
HEADER = "X-Memory-Version"
HTML = """
<meta charset="utf-8">
<div id="root"><memory-v3-center v-if="memoryScope" ref="memoryCenter"
 :key="memoryViewGeneration" :scope="memoryScope" :locale="locale" :start="memoryStart"></memory-v3-center></div>
<script>function getBaseUrl(){return ''}</script>
<script src="/libs/vue.global.prod.js"></script><script src="/js/settings.js"></script>
<script src="/js/memory-history.js"></script><script src="/js/memory-entries.js"></script>
<script src="/js/memory-journal.js"></script><script src="/js/memory-v3.js"></script><link rel="stylesheet" href="/css/memory-v3.css">
<script>
const app=Vue.createApp({
  mixins:[SettingsMixin.mixins.at(-1)],
  data:()=>({...SettingsMixin.data(),memoryProfileId:'p',settingsOpen:true,
    memoryStart:'migration',isMemoryBrowser:true,locale:location.hash.slice(1)}),
  methods:{...SettingsMixin.methods,showToast(msg){window.lastToast=msg},
    loadMemoryStatus(){},loadMemoryFacts(){},loadMemoryVectors(){},loadMemorySummaries(){},
    loadChatHistory(){},loadMemoryChangelog(){}},
  mounted(){this.loadMemoryData('p')}
});
for(const [name,c] of Object.entries(window.SK_COMPONENTS)) app.component(name,c);
window.host=app.mount('#root');
</script>"""


@unittest.skipUnless(sync_playwright, "requires local Playwright")
class TrialUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        if not Path(pw.chromium.executable_path).exists():
            raise unittest.SkipTest("requires local Chromium")
        cls.browser = pw.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.ctx = self.browser.new_context(viewport={"width": 340, "height": 720})
        self.addCleanup(self.ctx.close)
        self.ctx.set_default_timeout(2500)
        self.ctx.route("**/*", self.respond)
        self.calls, self.errors = [], []
        self.migration_bodies = []
        self.point = None
        self.key = "a"
        self.version = dict(profile_id="p", profile_instance="", engine="classic",
                            generation="legacy", epoch=0)
        self.plan = dict(simulation=False, scope=["8 records"], consequences=["retain files"],
                         warnings=[], blockers=[], can_apply=True, signature="review")
        self.conflict = None

    def respond(self, route):
        req = route.request
        path = req.url.split(".invalid/")[-1].split("#")[0]
        if not path:
            return route.fulfill(content_type="text/html", body=HTML)
        if path in ("libs/vue.global.prod.js", "js/settings.js", "js/memory-v3.js", "js/memory-history.js", "js/memory-entries.js", "js/memory-journal.js", "css/memory-v3.css"):
            return route.fulfill(path=STATIC / path)
        headers = {HEADER: self.key}
        if path == "memory/p/version":
            return route.fulfill(headers=headers, json={"version": self.version})
        op = path.removeprefix("memory/p/v3/").split("?")[0]
        self.calls.append(op)
        if req.headers.get(HEADER.lower()) != self.key or op == self.conflict:
            return route.fulfill(status=409, json={"detail": "refresh_memory"})
        if op in ("facts", "topics"):
            return route.fulfill(headers=headers, json=dict(items=[], offset=0, total=0, limit=20))
        if op in ("advanced", "overview", "history/cleanup"):
            return route.fulfill(headers=headers, json={})
        body = req.post_data_json
        if op.startswith("migration/"):
            self.migration_bodies.append(body)
            if self.version["engine"] == "v3":
                self.assertNotIn("legacy_vector_authoritative", body)
        if op == "migration/preview":
            self.assertEqual(body["mode"], "rollback" if self.version["engine"] == "v3" else "migrate")
            self.assertIn(body["locale"], ("en", "zh"))
            preview = dict(self.plan, mode=body["mode"], restore_point=self.point,
                           legacy_vector_authoritative=body.get("legacy_vector_authoritative", False))
            if body.get("legacy_vector_authoritative"):
                preview.update(scope=["3 records"], signature="vector-review")
            return route.fulfill(headers=headers, json=preview)
        self.assertTrue(body["request_id"])
        data = dict(ok=True, warnings=[])
        if op == "recovery-points/backup":
            data.update(files=[], warnings=["partial copy"])
        elif op == "recovery-points/create":
            self.point = dict(id="r", verified=False, verified_at=None)
            data.update(restore_point=self.point)
            if not self.version["profile_instance"]:
                self.version.update(profile_instance="1"*32)
                self.key = "b"
        elif op == "recovery-points/verify":
            self.assertEqual(body["point_id"], "r")
            self.point.update(verified=True, verified_at=123)
            data.update(restore_point=self.point)
        elif op in ("migration/apply", "migration/rollback"):
            self.assertIs(body["confirm"], True)
            self.assertEqual(body["signature"], "vector-review" if body.get("legacy_vector_authoritative") else "review")
            self.key, engine = ("c", "v3") if op.endswith("apply") else ("d", "classic")
            self.version.update(engine=engine, generation=self.key*32, epoch=self.version["epoch"]+1)
            self.point = None
            data.update(simulation=False)
        else:
            return route.abort()
        if self.key != headers[HEADER]:
            data.update(switched=True, version=self.version, version_key=self.key)
        route.fulfill(headers=headers, json=data)

    def tab(self, locale="en"):
        p = self.ctx.new_page()
        p.on("pageerror", lambda error: self.errors.append(str(error)))
        p.goto("https://trial.invalid/#" + locale)
        if self.plan.get("upgrade"):
            p.locator('[data-v3-action="upgrade"]').wait_for()
            p.locator(".mv3-upgrade-details summary").click()
        p.get_by_text("8 records", exact=True).wait_for()
        return p

    def click(self, p, action):
        p.locator(f'[data-v3-action="{action}"]').first.press("Enter")

    def test_upgrade_defaults_and_empty(self):
        self.plan.update(counts=dict(facts=8,eligible=7,topic_direct=5,topic_pending=2),
                         upgrade=dict(review="r",organize=True,vectors=True,remote=True,
                                      pages=1,batches=1,limit=1))
        page = self.tab()
        self.assertEqual(page.locator('[data-v3-action="upgrade"]').count(), 1)
        self.assertEqual(page.locator('input:checked').count(), 0)
        page.locator('[data-v3-option="organize"]').check()
        page.locator('[data-v3-option="index"]').check()
        self.assertIn("2 / Unknown", page.locator("body").inner_text())
        self.assertEqual(self.calls, ["migration/preview"])
        self.assertFalse(self.errors)
        self.plan["counts"]["facts"] = 0
        empty = self.tab("zh")
        self.assertEqual(empty.locator('[data-v3-option]').count(), 0)

    def test_binding_trial_return_and_real_broadcast(self):
        a, b = self.tab(), self.tab("zh")
        self.assertEqual(self.calls, ["migration/preview"]*2)
        self.click(a, "backup")
        a.get_by_text("partial copy").wait_for()
        self.click(a, "create")
        for p in (a, b):
            p.wait_for_function("host.memoryScope?.key==='b'")
        self.click(a, "verify")
        a.locator('[data-v3-action="switch"]').wait_for()
        self.click(b, "migrate")
        for p in (a, b):
            self.click(p, "switch")
            self.assertTrue(p.evaluate("document.documentElement.scrollWidth<=innerWidth"))
        self.click(a, "confirm-switch")
        for p in (a, b):
            p.wait_for_function("host.memoryScope?.key==='c'")
            self.assertFalse(p.locator('[data-v3-action="confirm-switch"]').count())
        self.assertEqual(a.evaluate("lastToast"), "Switched to V3")
        a.locator('[data-v3-page="advanced"]').click()
        self.click(a, "rollback")
        self.click(a, "create")
        self.click(a, "verify")
        self.click(a, "switch")
        self.click(a, "confirm-switch")
        b.wait_for_function("host.memoryScope?.key==='d'")
        self.assertEqual(self.calls.count("migration/apply"), 1)
        self.assertEqual(self.calls.count("migration/rollback"), 1)
        for body in self.migration_bodies:
            if body.get("mode") == "migrate":
                self.assertIs(body["legacy_vector_authoritative"], False)
        apply = next(body for body in self.migration_bodies if "signature" in body)
        self.assertIs(apply["legacy_vector_authoritative"], False)
        self.assertEqual(self.errors, [])

    def test_vector_choice_requires_new_preview_and_confirmation(self):
        p = self.tab()
        flag = p.get_by_role("checkbox", name="The old system used vector deletion", exact=False)
        self.assertFalse(flag.is_checked())
        self.assertIs(self.migration_bodies[-1]["legacy_vector_authoritative"], False)
        flag.check()
        self.click(p, "create")
        p.wait_for_function("host.memoryScope?.key==='b'")
        p.get_by_text("3 records", exact=True).wait_for()
        self.assertTrue(flag.is_checked())
        self.click(p, "verify")
        p.get_by_text("3 records", exact=True).wait_for()
        flag.uncheck()
        self.click(p, "switch")
        flag.check()
        p.get_by_text("3 records", exact=True).wait_for()
        self.assertFalse(p.locator('[data-v3-action="confirm-switch"]').count())
        self.click(p, "switch")
        flag.uncheck()
        p.get_by_text("8 records", exact=True).wait_for()
        self.assertIs(self.migration_bodies[-1]["legacy_vector_authoritative"], False)
        self.assertFalse(p.locator('[data-v3-action="confirm-switch"]').count())
        flag.check()
        self.click(p, "switch")
        self.click(p, "confirm-switch")
        p.wait_for_function("host.memoryScope?.key==='c'")
        self.assertIs(self.migration_bodies[-1]["legacy_vector_authoritative"], True)
        self.assertEqual(self.migration_bodies[-1]["signature"], "vector-review")
        self.assertEqual(self.errors, [])

    def test_unsafe_previews_and_failed_drill(self):
        self.version.update(profile_instance="1"*32)
        self.point = dict(id="r", verified=True, verified_at=123)
        for change in (dict(signature=None), dict(simulation=True), dict(can_apply=False)):
            original = self.plan.copy()
            self.plan.update(change)
            p = self.tab()
            self.assertFalse(p.locator('[data-v3-action="switch"]').count())
            p.close()
            self.plan = original
        p = self.tab()
        self.conflict = "recovery-points/verify"
        self.click(p, "verify")
        p.get_by_role("alert").wait_for()
        self.assertFalse(p.locator('[data-v3-action="switch"]').count())
        self.assertNotIn("migration/apply", self.calls)

    def test_late_preview_after_cancel_does_not_reinstall_signature(self):
        self.point = dict(id="r", verified=True, verified_at=123)
        p = self.tab()
        p.evaluate("""() => {
          const send=window.fetch;
          window.fetch=async (...args)=>{
            const response=await send(...args);
            await new Promise(done=>window.release=done);
            return response;
          };
        }""")
        self.click(p, "refresh-preview")
        p.wait_for_function("!!window.release")
        self.click(p, "cancel")
        p.evaluate("release()")
        p.evaluate("() => new Promise(requestAnimationFrame)")
        self.assertFalse(p.locator('[data-v3-review="migration"]').count())
        self.assertEqual(self.errors, [])

    def test_blocked_cancel_conflict_and_drill(self):
        self.version.update(engine="v3", generation="3"*32, profile_instance="1"*32, epoch=1)
        self.point = dict(id="r", verified=True, verified_at=123)
        self.plan.update(blockers=["source gap"])
        p = self.tab()
        p.get_by_text("source gap").wait_for()
        self.assertFalse(p.locator('[data-v3-action="switch"]').count())
        self.click(p, "cancel")
        self.click(p, "restore")
        self.click(p, "verify")
        p.get_by_text("8 records", exact=True).wait_for()
        self.assertFalse(p.get_by_text("retain files", exact=True).count())
        self.assertFalse(p.locator('[data-v3-action="switch"]').count())
        self.click(p, "cancel")
        self.plan.update(blockers=[])
        self.click(p, "rollback")
        self.click(p, "switch")
        self.click(p, "cancel")
        self.assertNotIn("migration/rollback", self.calls)
        self.click(p, "rollback")
        self.click(p, "switch")
        self.conflict = "migration/rollback"
        self.click(p, "confirm-switch")
        p.get_by_role("alert").first.wait_for()
        self.assertFalse(p.locator('[data-v3-action="confirm-switch"]').count())
        self.assertEqual(self.errors, [])

    def test_diagnostic_codes_and_mismatched_echo(self):
        self.plan.update(blockers=["unbound_profile","rehearsal_required"], warnings=["legacy_uncovered"])
        p = self.tab("zh")
        self.assertNotIn("unbound_profile", p.locator("body").inner_text())
        self.assertNotIn("legacy_uncovered", p.locator("body").inner_text())
        self.point = dict(id="r", verified=True, verified_at=123)
        self.plan.update(blockers=[])
        p.route("**/migration/preview", lambda r: r.fulfill(headers={HEADER:"different"},
                json=dict(self.plan, mode="migrate", restore_point=self.point)))
        self.click(p, "refresh-preview")
        p.get_by_role("alert").wait_for()
        self.assertFalse(p.locator('[data-v3-action="switch"]').count())

    def test_vector_warning_is_distinct_from_a_blocker_and_wrong_choice_is_rejected(self):
        self.point = dict(id="r", verified=True, verified_at=123)
        self.plan.update(warnings=["legacy_vector_inventory_unavailable"])
        p = self.tab("zh")
        self.assertNotIn("已阻止切换", p.locator("body").inner_text())
        p.locator('[data-v3-action="switch"]').wait_for()
        p.route("**/migration/preview", lambda r: r.fulfill(headers={HEADER:self.key},
                json=dict(self.plan, mode="migrate", restore_point=self.point,
                          legacy_vector_authoritative=False)))
        p.get_by_role("checkbox", name="旧系统曾用删除向量表示遗忘", exact=False).check()
        p.get_by_role("alert").wait_for()
        self.assertFalse(p.locator('[data-v3-action="switch"]').count())
