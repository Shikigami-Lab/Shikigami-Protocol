"""Exercise the shipped Vue template offline."""
from pathlib import Path
import subprocess
import unittest


class SettingsLayout(unittest.TestCase):
    def test_scope_actions(self):
        subprocess.run(["node", "-e", r"""
const assert = require('node:assert/strict');
const {component} = require('./static/js/memory-v3-settings.js');
const Vue = require('node:vm').runInNewContext(
  require('node:fs').readFileSync('static/libs/vue.global.prod.js','utf8') + ';Vue',{console});
const render = Vue.compile(component.template,{decodeEntities:s=>s});
for (const pid of ['sample','']) for (const locale of ['zh','en']) {
  const ctx = Object.assign(component.data(), component.methods, {
    pid, locale, refreshLegacy:async()=>true, status:'saved',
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
  assert.equal(count(ctx.l.save),1);
  assert.equal(count(ctx.l.saved),1);
  assert.equal(count(ctx.l.advanced),pid ? 1 : 0);
  assert.equal(count(ctx.l.preview),pid ? 1 : 0);
  assert.equal(count(ctx.l.title),pid ? 0 : 1);
  assert.ok(!items.some(t=>/V3|槽位|Prompt 事实/.test(t)));
  assert.ok(items.some(t=>t.includes('sample-model')));
  assert.equal(count(ctx.l.forgetOff),1);
  assert.equal(count(ctx.l.vectorHint),1);
  assert.equal(count(locale==='zh'?'记忆召回':'Memory recall'),1);
  assert.equal(count(ctx.l.rebuild),pid ? 1 : 0);
  for(const k of ['max_facts_in_prompt','diary_recent_days','diary_older_limit',
      'reflection_fact_limit','topic_summary_limit','topic_directory_limit','v3_auto_rebuild'])
    assert.equal(count(ctx.l[k]),1,k);
  assert.ok(items.some(t=>t.includes(ctx.l.global) && t.includes(ctx.l.on)));
  ctx.draft.enabled = false;
  assert.ok(!output().includes(ctx.l.saved));
  ctx.status = 'conflict';
  assert.equal(output().filter(t=>t===ctx.l.conflict).length,1);
  if (pid) {
    ctx.snapshot.version.engine = 'legacy';
    assert.ok(output().includes(ctx.l.legacySettings));
    assert.ok(!output().includes(ctx.l.save));
    assert.ok(output().includes(ctx.l.preview));
  }
  ctx.snapshot = null;
  assert.ok(output().includes(ctx.l.conflict));
}
"""], cwd=Path(__file__).resolve().parents[1], check=True)
