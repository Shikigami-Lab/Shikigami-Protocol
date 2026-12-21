"""Offline Vue component contracts with synthetic rows."""
import unittest
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

STATIC = Path(__file__).resolve().parents[1] / 'static'


@unittest.skipUnless(sync_playwright, "requires local Playwright")
class EntriesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        runtime = sync_playwright().start()
        cls.addClassCleanup(runtime.stop)
        if not Path(runtime.chromium.executable_path).exists():
            raise unittest.SkipTest("requires local Chromium")
        cls.browser = runtime.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        p = self.p = self.browser.new_page(viewport={'width': 340, 'height': 760})
        self.addCleanup(p.close)
        p.set_content('<div id="app" class="mv3"><memory-entries :center="center" :locale="locale"/></div>')
        p.evaluate('window.SettingsMixin = {}')
        for asset in ['libs/vue.global.prod.js', 'js/icons.js', 'js/memory-v3.js', 'js/memory-entries.js']:
            p.add_script_tag(path=STATIC / asset)
        for style in ['settings', 'memory-v3', 'memory-entries']:
            p.add_style_tag(path=STATIC / 'css' / (style + '.css'))
        p.evaluate("""() => {
          window.calls = [];
          const center = {
            route:{kind:'facts',path:'facts',page:'topics',offset:20,snapshot:'old',filters:{category:'glass'}},
            result:{revision:'list',categories:['glass'],items:[
              {id:'a/b',revision:'row',category:'glass',content:'Prism',weight:0.7,date:'2040-01-02',
               sources:[{allowed:false,quote:'hidden'}, {allowed:true,quote:'visible'}]}]},
            edit:null, label:k=>k, discard:()=>true
          };
          for (const name of ['load','preview','write','drill','go'])
            center[name]=(...args)=>calls.push([name,...args]);
          const app=Vue.createApp({data:()=>({center,locale:'en'})});
          app.component('app-icon',SK_ICONS.component);
          app.component('memory-v3-sources',SK_COMPONENTS['memory-v3-sources']);
          app.component('memory-entries',MemoryEntries);
          window.vm=app.mount('#app');
        }""")
        p.set_default_timeout(1800)

    def click(self, action):
        self.p.locator(f'[data-v3-action="{action}"]').click()

    def last(self):
        return self.p.evaluate('calls.at(-1)')

    def test_filter_snapshot_and_sources(self):
        p = self.p
        p.locator('summary').click()
        self.assertIn('visible', p.inner_text('body'))
        self.assertNotIn('hidden', p.inner_text('body'))
        self.assertIn('0.7', p.inner_text('body'))
        p.get_by_label('Search', exact=True).fill(' prism ')
        p.get_by_label('With emotion').check()
        p.get_by_label('Sort by').select_option('weight')
        self.click('search')
        name, route = self.last()
        self.assertEqual((name, route['q'], route['offset'], route['snapshot']), ('load','prism',0,None))
        self.assertEqual(route['filters'], dict(category='glass', emotional=True, sort='weight', order='desc'))
        self.assertTrue(p.evaluate('document.body.scrollWidth <= innerWidth'))

    def test_revision_and_edit(self):
        for action in ['delete','archive']:
            self.click(action)
            self.assertEqual(self.last(), ['preview',action,'facts/a%2Fb/'+action,'row'])
        self.click('correct')
        self.p.locator('textarea').fill(' Lens ')
        self.click('save')
        self.assertEqual(self.last(), ['write','facts/a%2Fb/correct','row',{'content':'Lens'}])
        self.click('cancel')
        self.click('add')
        self.p.locator('textarea').fill('Quartz')
        self.click('save')
        self.assertEqual(self.last()[:3], ['write','facts','list'])

    def test_timeline_and_versions(self):
        p = self.p
        p.evaluate("""vm.center.route={kind:'timeline'};vm.center.result.items[0].state='archived'""")
        self.click('unarchive')
        self.assertEqual(self.last(), ['preview','unarchive','facts/a%2Fb/unarchive','row'])
        self.click('versions')
        self.assertEqual(self.last()[:3], ['drill','versions','facts/a%2Fb/versions'])
        p.evaluate("""vm.center.route={kind:'versions',subject:calls.at(-1)[3]};
                      vm.center.result.items=[{index:0,content:'Sand'}]""")
        self.click('restore-version')
        self.assertEqual(self.last(), ['preview','restoreVersion','facts/a%2Fb/restore','row',{'index':0}])

    def test_legacy_and_zero_weight(self):
        p = self.p
        p.evaluate("Object.assign(vm.center.result.items[0],{legacy_uncited:true,state:'active',sources:[]})")
        self.click('pin')
        self.assertEqual(self.last(), ['write','facts/a%2Fb/pin','row',{'pinned':True}])
        self.click('correct')
        p.locator('textarea').fill('Cube')
        self.click('save')
        self.assertEqual(self.last(), ['write','facts/a%2Fb/correct','row',{'content':'Cube'}])
        self.click('cancel')
        p.evaluate("vm.center.result.items[0].state='archived'")
        self.assertEqual(p.locator('[data-v3-action="pin"],[data-v3-action="correct"]').count(), 0)
        p.evaluate("vm.center.result.items[0].state='active'")
        self.click('delete')
        self.click('archive')
        self.click('add')
        p.locator('textarea').fill('Opaque')
        weight = p.get_by_label('Weight', exact=True)
        weight.fill('1.1')
        self.assertFalse(weight.evaluate('el=>el.checkValidity()'))
        weight.fill('0')
        self.click('save')
        self.assertEqual(self.last()[3]['weight'], 0)

    def test_timeline_url(self):
        p = self.p
        p.evaluate("""() => {
          Object.assign(vm.center, {
            route:{kind:'timeline',page:'topics',path:'topics/1/timeline',filters:{experience:true}},
            scope:{signal:{aborted:false}}, begin:()=>null, current:()=>true, $nextTick:()=>{},
            load:SK_COMPONENTS['memory-v3-center'].methods.load,
            request:async url=>{
              calls.push(Object.fromEntries(new URL(url,'https://example.invalid').searchParams));
              return {items:[],offset:0};
            }
          });
        }""")
        p.get_by_label('Search', exact=True).fill('sand')
        p.get_by_label('Search', exact=True).press('Enter')
        self.assertEqual(self.last().get('q'), 'sand')
        self.assertEqual(self.last()['experience'], 'true')
        self.assertEqual(p.get_by_label('Search', exact=True).input_value(), 'sand')

    def test_vectors(self):
        p = self.p
        p.evaluate("""vm.locale='zh';vm.center.route={kind:'vectors',filters:{kind:'topic'}};
          vm.center.result={revision:'vec',obsolete:2,items:[{kind:'topic',id:'q',dimension:128,content:'晶体'}]}""")
        self.assertIn('128',p.inner_text('body'))
        self.click('search')
        self.assertEqual(self.last()[1]['filters']['kind'],'topic')
        self.click('prune')
        self.assertEqual(self.last(),['preview','prune','vectors/prune','vec'])
        self.click('rebuild')
        self.assertEqual(self.last(),['go','advanced'])
