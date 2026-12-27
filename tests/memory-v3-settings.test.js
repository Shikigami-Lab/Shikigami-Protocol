'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {fromYuan, toYuan, component, editor, strings} = require('../static/js/memory-v3-settings.js');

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

const base=component;
test('total follows edited slots, zero and cleared profile overrides', () => {
  const vm = view();
  vm.snapshot={effective:{},inherited_quotas:{semantic_fact_quota:20,recent_fact_quota:10,topic_member_limit:5}};
  vm.draft={semantic_fact_quota:'15',recent_fact_quota:'5'};
  assert.deepEqual(vm.recallCounts,[15,5,5]);
  vm.draft.recent_fact_quota='0';
  vm.draft.semantic_fact_quota='';
  assert.deepEqual(vm.recallCounts,[20,0,5]);
});
function view(component=base) {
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
  const ctx = view(editor);
  ctx.snapshot = {prompts_by_locale:{en:{management:{effective:'EN'}},zh:{management:{effective:'ZH'}}}};
  assert.equal(ctx.rules.management.effective,'EN');
  ctx.prompts.management.en = 'Edited';
  ctx.promptLang = 'zh';
  assert.equal(ctx.rules.management.effective,'ZH');
  ctx.prompts.management.zh = '修改';
  component.watch.locale.call(ctx);
  assert.equal(ctx.language,'en');
  assert.deepEqual(ctx.prompts.management,{en:'Edited',zh:'修改'});
  ctx.locale = 'zh';
  ctx.snapshot.prompts_by_locale.zh.organize = {default:'迁移'};
  assert.equal(ctx.rules.organize.default,'迁移');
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
      effective:{v3_allow_forget:false,v3_auto_enabled:false,v3_daily_cost:1,daily_run_at_hour:0,daily_run_at_minute:5},
      values:{v3_daily_cost:1}};
    const walk = n => typeof n === 'string' ? n : Array.isArray(n) ? n.map(walk).join(' ') : n?.children ? walk(n.children) : '';
    const text = walk(render(ctx, []));
    assert.ok(text.includes(strings[locale].pricing_unknown));
    assert.ok(text.includes(strings[locale].forgetHint));
    assert.ok(text.includes(strings[locale][ctx.pid?'forgetInherit':'forgetDefault']));
    assert.ok(!Object.hasOwn(ctx.groups,'forgetHint'));
    ctx.snapshot.paused_reason='new_internal_reason';
    const paused=walk(render(ctx, []));
    assert.ok(paused.includes(strings[locale].generationPaused));
    assert.ok(!paused.includes('new_internal_reason'));
    assert.ok(!component.template.includes('v3_prompts'));
    assert.ok(!text.includes(strings[locale].management));
    assert.ok(!text.includes('Merged'));
    assert.ok(!text.includes(strings[locale].legacy));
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
      assert.deepEqual(body.changes,{enabled:false,extraction_llm_preset:'',v3_daily_cost:1});
      assert.equal(opts.headers['X-Memory-Version'],'current');
    }
    return {ok:true,headers:{get:()=> 'current'},json:async()=>body ? {...snapshot,
      status:'applied',revision:'r2',request_id:body.request_id, values:{...body.changes,v3_prompts:{topics:'Keep'}}} : snapshot};
  });
  await ctx.load();
  assert.equal(ctx.dirty,false);
  Object.assign(ctx.draft,{enabled:false,extraction_llm_preset:'',v3_daily_cost:'0.000000001'});
  assert.deepEqual(ctx.prompts,{});
  await ctx.save();
  assert.equal(ctx.status,'saved');
  assert.equal(saved.revision,'r2');
  assert.equal(ctx.dirty,false);
});

test('settings directory distinguishes legacy controls from the V3 basics', () => {
  const html = read('index.html');
  assert.equal(strings.zh.basics,'基础设置');
  assert.equal(strings.en.basics,'Basic settings');
  assert.ok(!Object.values(view().groups).flat().includes('recall_budget'));
  assert.match(html, /@rebuild="openMemoryAdvanced\(memoryProfileId, 'repair'\)"/);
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

test('one V3 editor per scope, sparse recall overrides and no legacy thresholds', () => {
  const {diff} = require('../static/js/memory-v3-settings.js');
  for (const pid of ['', 'unit']) {
    const ctx = view();
    ctx.pid = pid;
    const keys = Object.values(ctx.groups).flat();
    assert.equal(new Set(keys).size, keys.length);
    for (const k of ['curation_active_limit','curation_interval_days','curation_batch_size',
      'recent_days','recent_fact_quota','semantic_fact_quota','topic_member_limit','semantic_distance','rolling_summary_enabled']) {
      assert.ok(keys.includes(k), k);
      assert.ok(strings.zh[k] && strings.en[k]);
    }
    assert.ok(!keys.includes('extraction_weight_threshold') && !keys.includes('vector_dedup_distance_threshold'));
  }
  assert.deepEqual(diff({values:{recent_days:2}}, {recent_days:'',semantic_distance:'0.35',recent_fact_quota:'0'}, {}),
    {recent_days:null,semantic_distance:0.35,recent_fact_quota:0});
  const snapshot={values:{diary_older_limit:2,recall_budget:512}, recall_bounds:{diary_recent_days:[0,365]}};
  assert.deepEqual(diff(snapshot,{diary_recent_days:'0',diary_older_limit:'',v3_auto_rebuild:false},{}),
    {diary_recent_days:0,diary_older_limit:null,v3_auto_rebuild:false});
  assert.throws(()=>diff(snapshot,{diary_recent_days:'366'},{}),/invalid/);
});

test('switching editors refreshes shared state, and scheduled review follows permission', async () => {
  const ctx = view();
  ctx.pid = '';
  ctx.snapshot = {values:{},effective:{v3_auto_enabled:true,v3_allow_forget:false}};
  ctx.prompts = {};
  ctx.refreshLegacy = async () => false;
  await ctx.switchEditor();
  assert.equal(ctx.legacyMode, false);
  ctx.refreshLegacy = async () => true;
  await ctx.switchEditor();
  assert.equal(ctx.legacyMode, true);
  assert.equal(ctx.status, '');
  let loads = 0;
  ctx.load = async () => loads++;
  await ctx.switchEditor();
  assert.equal(loads, 1);
  assert.equal(ctx.legacyMode, false);
  assert.match(ctx.dependency('curation_interval_days'), /forget/i);
  Object.assign(ctx.snapshot.effective, {v3_auto_enabled:false,v3_allow_forget:true});
  assert.equal(ctx.dependency('curation_interval_days'), '');
});

test('global and profile V3 forms autosave without a save button and fold technical fields', () => {
  const vue = vm.runInNewContext(read('libs/vue.global.prod.js') + ';Vue', {console});
  const render = vue.compile(component.template, {decodeEntities:s=>s});
  for (const pid of ['', 'unit']) {
    const ctx = view();
    ctx.pid = pid;
    ctx.refreshLegacy = async () => true;
    ctx.snapshot = {version:{engine:'v3'},values:{},effective:{enabled:false,v3_allow_forget:false},
      sources:{},presets:[],model:{},prompts:{}};
    const fields = new Map();
    let saves = 0;
    function visit(n, folded=false) {
      if (Array.isArray(n)) return n.forEach(child => visit(child, folded));
      if (!n || typeof n !== 'object') return;
      if (n.type === 'button' && ['保存设置','Save settings'].includes(n.children)) saves++;
      if (n.props?.name) {
        assert.ok(!fields.has(n.props.name));
        fields.set(n.props.name, folded);
      }
      visit(n.children, folded || n.type === 'details');
    }
    visit(render(ctx, []));
    assert.equal(saves, 0);
    assert.equal(fields.get('curation_active_limit'), false);
    assert.equal(fields.has('max_facts_in_prompt'), false);
    for (const k of ['semantic_fact_quota','topic_member_limit','diary_recent_days','diary_older_limit',
        'topic_summary_limit','topic_directory_limit','v3_auto_rebuild']) assert.equal(fields.get(k),false);
    assert.equal(fields.has('reflection_fact_limit'), false);
    assert.equal(fields.get('semantic_distance'), true);
    assert.equal(fields.has('group_chat_merge_into_history'), !!pid);
    assert.equal(fields.has('daily_run_at_hour'), !pid);
  }
});

function autosaveFixture(t) {
  const ctx = view();
  const sent = [];
  let reply;
  ctx.key='scope';
  ctx.snapshot={revision:'r0',values:{},effective:{enabled:true,context_turns:2}};
  ctx.draft={enabled:null,context_turns:null};
  t.mock.method(globalThis,'fetch',(url, options) => new Promise(resolve=>{
    const payload=JSON.parse(options.body);
    sent.push({url,...payload});
    reply=(status=200)=>resolve({ok:status===200,status,headers:{get:()=>ctx.key},json:async()=>({
      version:{profile_id:'unit',engine:'v3'},revision:'r'+sent.length,
      request_id:payload.request_id,status:'applied',values:{...ctx.snapshot.values,...payload.changes},
      effective:ctx.snapshot.effective
    })});
  }));
  return {ctx,sent,reply:status=>reply(status)};
}

test('autosave coalesces numbers, flushes on leave and preserves the next edit in flight', async t=>{
  const {ctx,sent,reply}=autosaveFixture(t);
  ctx.draft.context_turns='1';
  ctx.scheduleSave(500);
  ctx.draft.context_turns='12';
  ctx.scheduleSave(500);
  assert.equal(sent.length,0);
  let left=false;
  const leaving=ctx.leaveWith(()=>{ left=true; });
  assert.equal(sent.length,1);
  assert.deepEqual(sent[0].changes,{context_turns:12});
  ctx.draft.enabled=false;
  ctx.draft.context_turns=null;
  ctx.scheduleSave();
  assert.equal(sent.length,1);
  reply();
  await new Promise(r=>setImmediate(r));
  assert.equal(left,false);
  assert.equal(sent[1].revision,'r1');
  assert.deepEqual(sent[1].changes,{enabled:false,context_turns:null});
  reply();
  await leaving;
  assert.equal(left,true);
  assert.equal(ctx.dirty,false);
  assert.equal(ctx.status,'saved');
});

test('a conflict stops queued writes and preserves the local draft',async t=>{
  const {ctx,sent,reply}=autosaveFixture(t);
  ctx.draft.enabled=false;
  const done=ctx.scheduleSave();
  ctx.draft.context_turns='9';
  ctx.scheduleSave(500);
  reply(409);
  await done;
  assert.equal(ctx.status,'conflict');
  assert.equal(ctx.draft.context_turns,'9');
  assert.equal(ctx.saveTimer,null);
  ctx.scheduleSave();
  assert.equal(sent.length,1);
});

test('invalid values stay editable and invalidated profiles cannot send a pending timer',async t=>{
  const {ctx,sent}=autosaveFixture(t);
  ctx.draft.context_turns='-1';
  ctx.scheduleSave();
  assert.equal(ctx.status,'invalid');
  ctx.draft.context_turns='1';
  ctx.scheduleSave(500);
  ctx.invalidate({detail:{profileId:ctx.pid}});
  ctx.flushAuto();
  assert.equal(sent.length,0);
  assert.equal(ctx.snapshot,null);
});
