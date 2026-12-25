'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const ctx = vm.createContext({SettingsMixin:{},window:new EventTarget(), AbortController, URLSearchParams, crypto, getBaseUrl:()=>''});
for (const file of ['libs/vue.global.prod.js','js/memory-entries.js','js/memory-v3.js']) {
  vm.runInContext(fs.readFileSync(__dirname+'/../static/'+file,'utf8'),ctx);
}
const center = ctx.window.SK_COMPONENTS['memory-v3-center'];
const render = ctx.Vue.compile(center.template,{decodeEntities:s=>s});
ctx.Vue.compile(ctx.window.MemoryEntries.template,{decodeEntities:s=>s});

for (const locale of ['zh','en']) test(locale+' renders safe run reasons and diary notices',()=>{
  const view={locale,scope:{version:{engine:'v3'}},...center.data(),...center.methods};
  for (const [name,get] of Object.entries(center.computed)) Object.defineProperty(view,name,{get});
  view.route={page:'jobs',kind:'job'};
  view.result={cost:0,status:'paused_no_progress',reason:'missing_target_or_revision',
    rejections:[{op:'archive',status:'blocked',reason:'ineligible_review'}]};
  const text=screen(view).text;
  assert.match(text,locale==='zh'?/缺少目标记忆或版本/:/memory or its version is missing/);
  assert.match(text,locale==='zh'?/不符合本次审阅条件/:/cannot be reviewed/);
  for(const reason of ['internal_new_code','unknown','__proto__','/sensitive/path']){
    view.result.reason=reason;
    view.notice={status:'failed',reason};
    const shown=screen(view).text;
    assert.doesNotMatch(shown,/internal_new_code|unknown|未知|__proto__|sensitive|missing_target_or_revision|ineligible_review/i);
    assert.match(shown,locale==='zh'?/请刷新后核对/:/Refresh to check again/);
  }
  view.notice={status:'paused_budget',diaryMessage:'2030-01-02 · 2/2'};
  assert.ok(screen(view).text.includes('2030-01-02 · 2/2'));
  assert.equal(view.reviewReason('A complete explanation.'),'A complete explanation.');
  assert.equal(view.reviewReason('ineligible_review'),view.label('ineligible_review'));
});

for (const locale of ['zh','en']) test(locale+' requires an explicit choice to set aside stalled work',()=>{
  const view={locale,scope:{version:{engine:'v3'}},...center.data(),...center.methods};
  for (const [name,get] of Object.entries(center.computed)) Object.defineProperty(view,name,{get});
  view.route={page:'jobs',kind:'job'};
  view.result={id:'batch',revision:'r',status:'paused_no_progress',can_resume:true,
    read_count:5,remaining_count:2,cognition_count:1,applied_count:8,review_count:5};
  const writes=[];
  view.write=(path,revision,params)=>writes.push([path,revision,params?.defer_remaining]);
  const first=screen(view);
  assert.equal(first.actions.defer,undefined);
  assert.match(first.text,locale==='zh'?/待补查 5.*待办 2.*待处理认知任务 1/:/Pending reads 5.*Pending tasks 2.*Pending cognition tasks 1/);
  first.actions.resume();
  view.result.can_defer=true;
  const stalled=screen(view);
  assert.match(stalled.text,locale==='zh'?/可能计费/:/may incur charges/);
  assert.match(stalled.text,locale==='zh'?/搁置全部剩余工作（不调用模型）/:/without calling the model/);
  assert.equal(writes.length,1);
  stalled.actions.defer();
  assert.deepEqual(writes,[['jobs/batch/resume','r',undefined],['jobs/batch/resume','r',true]]);
  Object.assign(view.result,{status:'partial',reason:'work_deferred',continued:true,deferred:true,
    can_defer:false,can_resume:false});
  const closed=screen(view);
  assert.equal(closed.actions.defer,undefined);
  assert.equal(closed.actions.resume,undefined);
  assert.match(closed.text,locale==='zh'?/已搁置认知任务 1.*已搁置继续请求/:/Cognition tasks set aside 1.*Continuation set aside/);
  assert.doesNotMatch(closed.text,/可能计费|may incur charges|Pending cognition tasks/);
});

function screen(view) {
  const actions = {};
  function visit(node) {
    if (Array.isArray(node)) return node.map(visit).join(' ');
    if (typeof node==='string') return node;
    const id=node?.props?.['data-v3-action'];
    if (id) actions[id]=node.props.onClick;
    return node?.children ? visit(node.children) : '';
  }
  return {actions,text:visit(render(view,[]))};
}

for (const locale of ['zh','en']) test(locale+' all active estimate, generate once, apply locally',async()=>{
  const scope={version:{profile_id:'fixture',engine:'v3'},key:'key',signal:new AbortController().signal};
  const view={locale,scope,$refs:{},$nextTick:fn=>fn(),...center.data(),...center.methods};
  for (const [name,get] of Object.entries(center.computed)) Object.defineProperty(view,name,{get});
  Object.assign(view,{route:{page:'advanced',kind:'advanced'},result:{}});
  const posts=[];
  view.request=async(path,signal,body)=>{
    if (body) {
      posts.push([path,body.expected_revision]);
      return {status:'completed',requests:1};
    }
    assert.equal(path,'classification');
    return {revision:'r'+posts.length,pending:posts.length?0:1,model:'local',
      ready:posts.length===1,saved:posts.length===1,can_generate:!posts.length,
      items:[{content:'Example',before:['A'],after:['B'],aliases:['other']}],cost:null};
  };
  await screen(view).actions.classification();
  assert.equal(posts.length,0);
  const review=screen(view);
  assert.match(review.text,locale==='zh'?/外发并计费/:/charges may apply/);
  assert.match(review.text,locale==='zh'?/费率或用量上限未知/:/Rate or usage bound unknown/);
  await Promise.all([review.actions['generate-preview'](),review.actions['generate-preview']()]);
  assert.deepEqual(posts,[['classification/generate','r0']]);
  view.query='other';
  assert.match(screen(view).text,/Example/);
  view.query='nomatch';
  assert.doesNotMatch(screen(view).text,/Example/);
  await screen(view).actions['apply-preview']();
  assert.deepEqual(posts[1],['classification/apply','r1']);
  for (const reason of ['page_capacity','daily_calls','daily_amount','rate_unknown','partial_assignment',
                        'ledger_unavailable','unknown_outcome','scope_changed','max_requests','/unsafe/secret']) {
    view.notice={status:'failed',reason};
    assert.ok(!screen(view).text.includes(reason));
  }
});

test('entry edit sends explicit clear to membership only',()=>{
  let saved;
  const entry={center:{write:(...args)=>{saved=args;}},$refs:{},$nextTick:fn=>fn(),...ctx.window.MemoryEntries.methods};
  entry.begin({id:'f1',content:'Keep',state:'active',revision:'r',topic_revision:'t',topics:['A','B']});
  entry.edit=entry.center.edit;
  Object.assign(entry.edit,{editingTopics:true,primary:'C',related:[]});
  entry.save();
  assert.deepEqual(JSON.parse(JSON.stringify(saved)),['facts/f1/membership','r',{topic_revision:'t',primary:'C',related:[]}]);
});
