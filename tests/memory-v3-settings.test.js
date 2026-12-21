'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {fromYuan, toYuan, component, strings} = require('../static/js/memory-v3-settings.js');

test('nanoyuan round trip without rounding or invented prices', () => {
  for (const n of [1, 100000001, 1234567890, Number.MAX_SAFE_INTEGER]) {
    assert.equal(fromYuan(toYuan(n)), n);
  }
  assert.equal(toYuan(null), '');
  assert.equal(fromYuan(''), null);
  for (const text of ['0', '1.0000000001', '-2', '2e3', '9007200', 'NaN']) {
    assert.throws(() => fromYuan(text));
  }
});

function view() {
  const vm = Object.assign(component.data(), component.methods, {
    pid: 'unit', locale: 'en', generation: 0, $emit() {},
  });
  for (const [name, get] of Object.entries(component.computed)) {
    Object.defineProperty(vm, name, {get});
  }
  return vm;
}

test('language edits and reset patch only the edited language', () => {
  const {diff} = require('../static/js/memory-v3-settings.js');
  const snapshot={values:{v3_prompts:{management:'Base',mandates:{en:'M'}}}};
  assert.deepEqual(diff(snapshot,{}, {management:{zh:'Base',en:'New'},mandates:{en:'',zh:''}}),
    {v3_prompts:{management:{en:'New'},mandates:{en:null}}});
});

test('switching languages retains drafts and selects the matching preview', () => {
  const ctx = view();
  ctx.snapshot = {prompts_by_locale:{en:{management:{effective:'EN'}},zh:{management:{effective:'ZH'}}}};
  assert.equal(ctx.dailyPrompts.management.effective,'EN');
  ctx.prompts.management.en = 'Edited';
  ctx.promptLang = 'zh';
  assert.equal(ctx.dailyPrompts.management.effective,'ZH');
  ctx.prompts.management.zh = '修改';
  component.watch.locale.call(ctx);
  assert.equal(ctx.language,'en');
  assert.deepEqual(ctx.prompts.management,{en:'Edited',zh:'修改'});
  ctx.locale = 'zh';
  ctx.snapshot.prompts_by_locale.zh.organize = {default:'迁移'};
  assert.equal(ctx.migrationPrompt.default,'迁移');
});

test('Chinese and English labels cover controls and pause reasons', () => {
  assert.deepEqual(Object.keys(strings.en).sort(), Object.keys(strings.zh).sort());
  for (const key of ['pricing_unknown', 'v3_daily_cost', 'management', 'mandates', 'day_summary_enabled', 'model_missing']) {
    assert.ok(strings.en[key] && strings.zh[key] && strings.en[key] !== strings.zh[key]);
  }
});

test('ignore a late load from an earlier generation and reject stale save receipt', async t => {
  const vm = view();
  const reply = (key, value) => ({ok:true, headers:{get: () => key}, json: async () => ({
    values:{v3_min_turns:value}, effective:{v3_min_turns:value}, revision:key,
    version:{profile_id:'unit',engine:'v3'}, prompts:{}, sources:{}, status:'applied'
  })});
  let release;
  t.mock.method(globalThis, 'fetch', () => new Promise(resolve => { release = resolve; }));
  const old = vm.load();
  vm.generation++;
  globalThis.fetch = async () => reply('new', 10);
  await vm.load();
  release(reply('old', 15));
  await old;
  assert.equal(vm.snapshot.revision, 'new');
  vm.draft.v3_min_turns = '12';
  let calls = 0;
  globalThis.fetch = async (_, options) => {
    calls++;
    assert.equal(options.headers['X-Memory-Version'], 'new');
    assert.deepEqual(JSON.parse(options.body).changes, {v3_min_turns:12});
    return reply('different', 12);
  };
  await vm.save();
  assert.equal(calls, 1);
  assert.equal(vm.status, 'conflict');
  assert.equal(vm.snapshot.revision, 'new');
});

const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const read = file => fs.readFileSync(path.join(__dirname,'../static',file),'utf8');

test('shipping Vue compiles the settings panel and renders both locales', () => {
  const vue = vm.runInNewContext(read('libs/vue.global.prod.js') + ';Vue', {console});
  const html = read('index.html');
  const panel = html.slice(html.indexOf('<div v-else class="memory-panel-settings">'),
    html.indexOf('</div><!-- end memory-canvas-body -->')).replace('v-else', '');
  assert.ok(panel.includes('memory-v3-settings'));
  const compile = template => vue.compile(template, {decodeEntities:s=>s});
  assert.equal(typeof compile(panel),'function');
  const render = compile(component.template);
  for (const locale of ['zh','en']) {
    const ctx = view();
    ctx.locale = locale;
    ctx.snapshot = {model:{strict:true},paused_reason:'pricing_unknown',sources:{},
      version:{engine:'v3'},presets:['fake'],prompts:{anchor:{},management:{merged:'Merged',source:'default'},mandates:{},organize:{}},
      effective:{v3_auto_enabled:false,v3_daily_cost:1,daily_run_at_hour:0,daily_run_at_minute:5},
      values:{v3_daily_cost:1}};
    const walk = n => typeof n === 'string' ? n : Array.isArray(n) ? n.map(walk).join(' ') : n?.children ? walk(n.children) : '';
    const text = walk(render(ctx, []));
    assert.ok(text.includes(strings[locale].pricing_unknown));
    assert.deepEqual(Object.keys(ctx.dailyPrompts), ['management','mandates']);
    assert.ok(text.includes(strings[locale].management));
    assert.ok(text.includes('Merged'));
    assert.ok(text.includes(strings[locale].legacy));
    assert.ok(!ctx.groups.cognition.includes('v3_diary_enabled'));
    assert.ok(text.includes('¥0.000000001'));
    assert.ok(text.includes('00:05'));
  }
});

test('profile autosave drops a queued edit after invalidation and excludes V3 switches', async () => {
  const sent = [];
  const mixin = vm.runInNewContext(read('js/settings.js') + ';SettingsMixin', {
    console, clearTimeout, setTimeout: () => 1, getBaseUrl: () => '',
    API_PATHS:{profileMemoryConfig:id => id}, fetch: async (url, options) => {
      if (options) sent.push(options);
      return {ok:true, headers:{get:key => key === 'X-Memory-Version' ? 'fence' : 'v3'},
              json:async () => options ? {ok:true} : {memory_config:{enabled:true}}};
    }
  });
  const m = Object.assign(mixin.data(),mixin.methods,{memoryProfileId:'unit'});
  await m.loadMemoryTabProfileConfig('unit');
  m.memoryTabProfileForm.max_history_turns = 45;
  await m.saveMemoryTabProfileConfig(true,false);
  assert.equal(sent[0].headers['X-Memory-Version'],'fence');
  const changes = JSON.parse(sent[0].body);
  assert.equal(changes.max_history_turns,45);
  for (const key of ['enabled','day_summary_enabled','memory_v2_enabled']) assert.ok(!(key in changes));
  m.saveMemoryTabProfileConfig(true,true);
  assert.equal(m.settingsWriteTimers.size,1);
  m.invalidateMemorySettings({detail:{profileId:'unit'}});
  assert.equal(m.settingsWriteTimers.size,0);
  assert.equal(sent.length,1);
});

test('sparse PATCH preserves an explicit false, active model and one-nanoyuan budget', async t => {
  const ctx = view();
  const snapshot = {revision:'r1',version:{profile_id:'unit',engine:'v3'},
    effective:{enabled:true,v3_daily_cost:null,extraction_llm_preset:'chosen'},
    values:{v3_prompts:{management:{en:'Local'},topics:'Keep'}}};
  let saved;
  ctx.$emit = (name, data) => { if (name === 'saved') saved = data; };
  t.mock.method(globalThis,'fetch',async (_,opts) => {
    const body = opts.body && JSON.parse(opts.body);
    if (body) {
      assert.deepEqual(body.changes,{enabled:false,extraction_llm_preset:'',v3_daily_cost:1,v3_prompts:{management:{en:null}}});
      assert.equal(opts.headers['X-Memory-Version'],'current');
    }
    return {ok:true,headers:{get:()=> 'current'},json:async()=>body ? {...snapshot,
      status:'applied',revision:'r2',request_id:body.request_id, values:{...body.changes,v3_prompts:{topics:'Keep'}}} : snapshot};
  });
  await ctx.load();
  assert.equal(ctx.dirty,false);
  Object.assign(ctx.draft,{enabled:false,extraction_llm_preset:'',v3_daily_cost:'0.000000001'});
  ctx.prompts.management.en = '';
  await ctx.save();
  assert.equal(ctx.status,'saved');
  assert.equal(saved.revision,'r2');
  assert.equal(ctx.dirty,false);
});

test('settings directory distinguishes legacy controls from the V3 basics', () => {
  const html = read('index.html');
  assert.equal(strings.zh.basics,'基础设置');
  assert.equal(strings.en.basics,'Basic settings');
  assert.ok(view().groups.basics.includes('recall_budget'));
  for (const key of ['memSectLtm','memSectExtractLimits','memSectDailyForgetting']) {
    const heading = html.split('\n').find(line => line.includes("t('" + key + "')"));
    assert.match(heading, /旧版/);
    assert.match(heading, /Legacy/);
  }
});

test('queued legacy edits retain their own fields and never replay shared values after V3 saves', async () => {
  const writes = [];
  const shared = {enabled:true, vector_enabled:true, day_summary_enabled:true,
    recall_budget:600, daily_run_at_hour:6, daily_run_at_minute:20};
  const mixin = vm.runInNewContext(read('js/settings.js') + ';SettingsMixin', {
    console, getBaseUrl:()=>'', clearTimeout, setTimeout:()=>1, API_PATHS:{settingsMemory:()=>'/settings/memory'},
    fetch:async (_,options) => {
      if (options) writes.push({body:JSON.parse(options.body),header:options.headers['X-Memory-Settings']});
      return {ok:true,headers:{get:()=>options?'new':'old'},json:async()=>options ? {ok:true} : {enabled:false}};
    }
  });
  const m = Object.assign(mixin.data(),mixin.methods);
  await m.loadMemoryGlobalConfig();
  m.memoryGlobalForm.max_history_turns = 33;
  m.saveMemoryGlobalConfig(true,true);
  m.applyMemoryV3Global({effective:shared,shared_revision:'new'});
  await m.flushSettingsWrite('memory-global');
  assert.equal(writes[0].body.max_history_turns,33);
  assert.equal(writes[0].header,'new');
  for (const [k,v] of Object.entries(shared)) {
    assert.equal(m.memoryGlobalForm[k],v);
    assert.ok(!Object.hasOwn(writes[0].body,k),k);
  }
  m.memoryGlobalForm.enabled = false;
  await m.saveMemoryGlobalConfig(true);
  assert.equal(writes[1].body.enabled,false);
  assert.ok(!Object.hasOwn(writes[1].body,'vector_enabled'));
  await m.saveMemoryGlobalConfig(true);
  assert.ok(!Object.hasOwn(writes[2].body,'enabled'));
});

test('late legacy save response cannot replace the V3 revision or replay a switch', async () => {
  let finish;
  const reply = (revision,data) => ({ok:true,headers:{get:()=>revision},json:async()=>data});
  const mixin = vm.runInNewContext(read('js/settings.js') + ';SettingsMixin', {
    console, getBaseUrl:()=>'', clearTimeout, setTimeout:()=>1, API_PATHS:{settingsMemory:()=>'/settings/memory'},
    fetch:async (_,options) => options ? new Promise(resolve=>{finish=resolve;}) : reply('initial',{enabled:true})
  });
  const m = Object.assign(mixin.data(),mixin.methods);
  await m.loadMemoryGlobalConfig();
  m.memoryGlobalForm.enabled = false;
  const pending = m.saveMemoryGlobalConfig(true);
  await new Promise(resolve => setImmediate(resolve));
  m.applyMemoryV3Global({effective:{...m.memoryGlobalForm,enabled:true},shared_revision:'current'});
  finish(reply('obsolete',{ok:true}));
  await pending;
  assert.equal(m.memoryGlobalRevision,'current');
  assert.equal(m.memoryGlobalForm.enabled,true);
  assert.equal(m.memoryGlobalShared.enabled,true);
});
