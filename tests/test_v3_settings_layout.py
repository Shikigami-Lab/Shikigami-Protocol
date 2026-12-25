"""Exercise the shipped Vue template offline."""
from pathlib import Path
import subprocess
import unittest


class SettingsLayout(unittest.TestCase):
    def test_vector_recall_copy(self):
        scripts = Path(__file__).resolve().parents[1] / "static" / "js"
        settings = (scripts / "memory-v3-settings.js").read_text(encoding="utf-8")
        panel = (scripts / "memory-v3.js").read_text(encoding="utf-8")
        hint = settings.split("vectorHint: [", 1)[1].split("]", 1)[0]
        warning = panel.split("'paused_budget'].includes(result.vector_status)", 1)[1].split("</p>", 1)[0]
        for copy in (hint, warning):
            self.assertIn("BM25", copy)
            self.assertNotIn("不会改用关键词检索", copy)
        self.assertIn("关闭向量或向量不可用时", hint)
        self.assertIn("when vectors are off or unavailable", hint)

    def test_diary_recall_copy(self):
        settings = Path(__file__).resolve().parents[1] / "static/js/memory-v3-settings.js"
        hint = settings.read_text(encoding="utf-8").split("recallHint: [", 1)[1].split("]", 1)[0]
        self.assertIn("近期随记从昨天往前按天完整引用", hint)
        self.assertIn("按来源日期引用较早的随记", hint)
        self.assertIn("不按关键词搜索随记", hint)
        self.assertIn("Recent diary entries are included in full", hint)
        self.assertIn("Earlier diaries follow the source dates of retrieved facts", hint)
        self.assertIn("Diary entries are never searched by keyword", hint)

    def test_scope_actions(self):
        subprocess.run(["node", "-e", r"""
const assert = require('node:assert/strict');
const {component} = require('./static/js/memory-v3-settings.js');
const Vue = require('node:vm').runInNewContext(
  require('node:fs').readFileSync('static/libs/vue.global.prod.js','utf8') + ';Vue',{console});
const render = Vue.compile(component.template,{decodeEntities:s=>s});
for (const pid of ['sample','']) for (const locale of ['zh','en']) {
  const ctx = Object.assign(component.data(), component.methods, {
    pid, locale, $slots:{}, refreshLegacy:async()=>true, status:'saved',
    snapshot:{version:{engine:'v3'},values:{},effective:{enabled:true},
      sources:{enabled:'global'},presets:[],model:{model:'sample-model'},prompts:{}}
  });
  for (const [key,get] of Object.entries(component.computed))
    Object.defineProperty(ctx,key,{get});
  function output() {
    const items = [];
    function walk(n) {
      if (Array.isArray(n)) return n.forEach(walk);
      if (!n || typeof n !== 'object') return;
      if (typeof n.children === 'string') items.push(n.children.trim());
      else walk(n.children);
    }
    walk(render(ctx,[]));
    return items;
  }
  const items = output();
  const count = s => items.filter(t=>t===s).length;
  assert.equal(count(ctx.l.reload),pid ? 0 : 1,'profile shell owns refresh');
  assert.ok(!items.some(t=>['保存设置','Save settings'].includes(t)));
  assert.equal(count(ctx.l.saved),1);
  assert.equal(count(ctx.l.advanced),pid ? 1 : 0);
  assert.equal(count(ctx.l.preview),pid ? 1 : 0);
  assert.equal(count(ctx.l.title),pid ? 0 : 1);
  assert.ok(!items.some(t=>t!==ctx.l.currentVersion && /V3|槽位|Prompt 事实/.test(t)));
  assert.ok(items.some(t=>t.includes('sample-model')));
  assert.equal(count(ctx.l.forgetOff),1);
  assert.equal(count(ctx.l.vectorHint),1);
  assert.equal(count(locale==='zh'?'记忆召回':'Memory recall'),1);
  assert.equal(count(ctx.l.rebuild),pid ? 1 : 0);
  for(const k of ['max_facts_in_prompt','diary_recent_days','diary_older_limit',
      'context_turns','link_seed_limit','linked_fact_limit','topic_member_limit',
      'reflection_fact_limit','topic_summary_limit','topic_directory_limit','v3_auto_rebuild'])
    assert.equal(count(ctx.l[k]),1,k);
  // Only a character's switch has a source to name. The global one is the source.
  assert.equal(items.includes([ctx.l.effective,ctx.l.on,ctx.l.global].join(' · ')),!!pid);
  assert.equal(items.includes([ctx.l.effective,ctx.l.on].join(' · ')),!pid);
  ctx.draft.enabled = false;
  assert.ok(!output().includes(ctx.l.saved));
  ctx.status = 'conflict';
  assert.equal(output().filter(t=>t===ctx.l.conflict).length,1);
  if (pid) {
    ctx.snapshot.version.epoch = 0;
    assert.ok(!output().includes(ctx.l.preview));
    ctx.snapshot.version.engine = 'v2';
    assert.ok(output().includes(ctx.l.previousVersion));
    ctx.snapshot.version.engine = 'classic';
    assert.ok(output().includes(ctx.l.legacySettings));
    assert.ok(!output().some(t=>['保存设置','Save settings'].includes(t)));
    assert.ok(output().includes(ctx.l.upgradePreview));
  }
  ctx.snapshot = null;
  assert.ok(output().includes(ctx.l.conflict));
}
"""], cwd=Path(__file__).resolve().parents[1], check=True)
