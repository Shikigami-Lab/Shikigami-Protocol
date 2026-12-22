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
