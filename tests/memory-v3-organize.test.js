'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const {strings,diff,component} = require('../static/js/memory-v3-settings.js');
const read = name => fs.readFileSync(__dirname+'/../static/'+name,'utf8');
const ctx = vm.createContext({window:new EventTarget(), AbortController, URLSearchParams, crypto, getBaseUrl:()=>''});
vm.runInContext(read('libs/vue.global.prod.js')+'\nconst SettingsMixin={};\n'+read('js/memory-v3.js'),ctx);
const center = ctx.window.SK_COMPONENTS['memory-v3-center'];
const render = ctx.Vue.compile(center.template,{decodeEntities:text=>text});
function screen(view) {
  const actions = {};
  function visit(node) {
    if (Array.isArray(node)) return node.map(visit).join(' ');
    if (typeof node==='string') return node;
    const key=node?.props?.['data-v3-action'];
    if (key && node.props.onClick) actions[key]=node.props.onClick.bind(view);
    return node?.children ? visit(node.children) : '';
  }
  return {text:visit(render(view,[])),actions};
}
function setup(locale,receipt) {
  const scope={version:{profile_id:'sample',engine:'v3'},key:'key',signal:new AbortController().signal};
  const view={locale,scope,$refs:{},$nextTick:fn=>fn()};
  Object.assign(view,center.data.call(view),center.methods);
  for(const [name,get] of Object.entries(center.computed)) Object.defineProperty(view,name,{get});
  const posts=[];
  ctx.fetch=async(url,opt)=>{
    const post=opt.method==='POST';
    if (post) posts.push({url,body:JSON.parse(opt.body)});
    const pending=Math.max(0,2-posts.length);
    const organization={total:5,covered:5-pending,pending,topics:1};
    const data=post ? receipt ?? {status:pending?'paused_budget':'completed',reason:pending?'max_requests':'',requests:1,organization}
      : url.endsWith('/overview') ? {revision:'rev'+posts.length,organization,can_manual:true}
      : {items:[],offset:0,total:0};
    return {ok:true,headers:{get:()=>scope.key},json:async()=>data};
  };
  let ready;
  const state=ctx.Vue.reactive(view);
  ctx.Vue.watch(()=>state.result,page=>{ready=center.watch.result.call(state,page);},{flush:'sync'});
  return {view:state,posts,loaded:()=>ready};
}
for (const locale of ['zh','en']) {
  const zh=locale==='zh';
  test(locale+' settings shortcut only opens a single-profile review',async()=>{
    for(const provider of ['local','openai_compat']){
      const {view,posts}=setup(locale);
      view.start='repair';
      view.go=async page=>{
        assert.equal(page,'advanced');
        view.route={page,kind:page};
        view.result={vector_provider:provider,can_repair:true,revision:'a'};
      };
      await center.mounted.call(view);
      assert.equal(posts.length,0);
      assert.equal(view.confirmation?.provider,provider);
      assert.ok(screen(view).actions['confirm-repair']);
    }
  });
  test(locale+' distinguishes valid facts, all pending documents and remote requests',()=>{
    const {view}=setup(locale);
    view.route={page:'advanced',kind:'advanced'};
    view.result={vector_provider:'gemini',can_repair:true,revision:'r',vector_count:13,
      vector_pending:65,vector_estimated_requests:2,vector_auto_paused:true};
    const page=screen(view);
    assert.match(page.text,zh?/有效事实向量\s+13.*待建总数.*65.*预计远程请求.*2/s:/Valid fact vectors\s+13.*Total pending.*65.*Estimated remote requests.*2/s);
    assert.match(page.text,zh?/自动补齐已暂停/:/Automatic indexing paused/);
    page.actions.repair();
    assert.match(screen(view).text,zh?/费用.*预计远程请求.*2/s:/charges.*Estimated remote requests.*2/s);
  });
  test(locale+' confirms remote rebuild only and reports unknown usage',async()=>{
    const {view,posts}=setup(locale,{status:'completed'});
    view.route={page:'advanced',kind:'advanced'};
    view.result={vector_provider:'openai_compat',can_repair:true,revision:'a',vector_status:'pending'};
    assert.match(screen(view).text,zh?/远程重建索引/:/Rebuild index remotely/);
    screen(view).actions.repair();
    assert.match(screen(view).text,zh?/有效记忆、主题及总结.*嵌入服务.*费用/:/active memories, topics and summaries.*embedding service.*charges/i);
    view.cancel();
    assert.equal(posts.length,0);
    screen(view).actions.repair();
    const confirm=screen(view).actions['confirm-repair'];
    await Promise.all([confirm(),confirm()]);
    assert.equal(posts.length,1);
    assert.match(posts[0].url,/\/advanced\/repair$/);
    assert.equal(posts[0].body.expected_revision,'a');
    assert.match(screen(view).text,zh?/用量.*未知/:/Usage.*Unknown/);
    assert.doesNotMatch(screen(view).text,/¥0/);
    view.result={vector_provider:'local',can_repair:true,revision:'b'};
    assert.match(screen(view).text,zh?/本地重建索引/:/Rebuild index locally/);
    await screen(view).actions.repair();
    assert.equal(posts.length,2);
  });
  test(locale+' separates organization and index outcomes and explains vector settings',async()=>{
    const {view,loaded}=setup(locale,{status:'completed',vector_status:'degraded',organization:{pending:0}});
    await view.go('advanced');
    await loaded();
    screen(view).actions.organize();
    const guidance=zh?/本地.*自动重建.*远程.*维护/:/local.*automatically.*remote.*Maintenance/i;
    assert.match(screen(view).text,guidance);
    assert.match(strings[locale].vectorHint,guidance);
    await screen(view).actions['confirm-organize']();
    assert.equal(view.notice.success,false);
    assert.match(screen(view).text,zh?/主题整理.*已完成.*索引不完整/:/Topic organization.*Completed.*Index degraded/);
    assert.match(screen(view).text,zh?/用量.*未知/:/Usage.*Unknown/);
    assert.match(strings[locale].vectorHint,zh?/远程.*嵌入服务.*费用/:/remote.*embedding service.*charges/i);
    assert.match(component.template,/v-if="k==='vector_enabled'"[^>]*>\s*{{ l.vectorHint }}/);
  });
  test(locale+' only offers local legacy index recovery with a verifiable baseline',async()=>{
    const {view,posts,loaded}=setup(locale,{status:'completed'});
    await view.go('advanced');
    await loaded();
    const info=view.result.overview;
    info.can_manual=false;
    Object.assign(info.organization,{legacy_index_missing:true,can_backfill:false});
    assert.match(screen(view).text,zh?/无可验证基线/:/no verifiable baseline/i);
    assert.equal(screen(view).actions.backfill,undefined);
    assert.equal(screen(view).actions.organize,undefined);
    info.organization.can_backfill=true;
    assert.match(screen(view).text,zh?/不调用模型.*不外发.*核验并恢复旧库索引/:/no model.*no data.*Verify and restore the legacy index/i);
    assert.equal(posts.length,0);
    const click=screen(view).actions.backfill;
    await Promise.all([click(),click()]);
    assert.equal(posts.length,1);
    assert.match(posts[0].url,/\/memory\/sample\/v3\/backfill$/);
    assert.equal(posts[0].body.expected_revision,'rev0');
    assert.ok(posts[0].body.request_id);
    await loaded();
    assert.equal(screen(view).actions.backfill,undefined);
    assert.ok(screen(view).actions.organize);
  });
  test(locale+' previews inherited topics and pending records without sending',()=>{
    const {view,posts}=setup(locale);
    view.scope.version.engine='classic';
    view.migration={mode:'migrate',data:{counts:{topic_members:31,topics:7,pending_topics:23}}};
    const {text,actions}=screen(view);
    assert.match(text,zh?/继承主题\D*7/:/Inherited topics\D*7/);
    assert.match(text,/31/);
    assert.match(text,/23/);
    assert.equal(actions.organize,undefined);
    assert.equal(posts.length,0);
  });
  test(locale+' keeps migration out of daily topics and empty stores',async()=>{
    const {view,posts,loaded}=setup(locale);
    await view.go('topics');
    await loaded();
    assert.equal(view.result.overview,undefined);
    assert.equal(screen(view).actions.organize,undefined);
    await view.go('advanced');
    await loaded();
    view.result.overview.organization={total:0,pending:0,legacy_index_missing:true,can_backfill:false};
    assert.equal(screen(view).actions.organize,undefined);
    assert.doesNotMatch(screen(view).text,/旧记忆主题|Old memory topics/);
    assert.equal(posts.length,0);
  });
  test(locale+' confirms each batch, refreshes revision and stops at zero',async()=>{
    const {view,posts,loaded}=setup(locale);
    await view.go('advanced');
    await loaded();
    assert.equal(strings[locale].organize,zh?'整理旧记忆主题':'Organize old memories');
    assert.match(screen(view).text,zh?/需模型整理\D*2/:/Need model review\D*2/);
    view.result.overview.organization.inherited_topics=0;
    assert.match(screen(view).text,zh?/继承主题 · 0/:/Inherited topics · 0/);
    screen(view).actions.organize();
    assert.match(screen(view).text,zh?/发送.*费用/:/send.*charges/i);
    view.cancel();
    assert.equal(posts.length,0);
    for (let i=0;i<2;i++) {
      screen(view).actions.organize();
      const confirm=screen(view).actions['confirm-organize'];
      await Promise.all([confirm(),confirm()]);
      await loaded();
      assert.equal(posts.length,i+1);
      assert.match(posts[i].url,/\/memory\/sample\/v3\/organize$/);
      assert.equal(posts[i].body.expected_revision,'rev'+i);
      assert.ok(posts[i].body.request_id);
      assert.match(screen(view).text,zh?/本次请求\D*1/:/Requests this run\D*1/);
      if (!i) assert.match(screen(view).text,zh?/请求上限.*继续/:/request limit.*Continue/);
    }
    assert.notEqual(posts[0].body.request_id,posts[1].body.request_id);
    assert.equal(screen(view).actions.organize,undefined);
  });
  test(locale+' explains degraded vector search',()=>{
    const {view}=setup(locale);
    view.route={kind:'advanced'};
    view.result={vector_provider:'local',vector_status:'degraded'};
    assert.match(screen(view).text,zh?/关键词/:/keyword/i);
    view.result={vector_provider:'gemini',vector_status:'untrusted_remote'};
    assert.match(screen(view).text,zh?/远程向量服务配置和授权/:/remote embedding service/);
    view.result.vector_status='paused_budget';
    assert.match(screen(view).text,zh?/检查预算/:/Check your budget/);
  });
  test(locale+' explains page failure and budget or capacity without claiming a charge',()=>{
    const {view}=setup(locale);
    view.notice={status:'failed',reason:'page_failed',requests:0};
    assert.match(screen(view).text,zh?/本页整理失败.*本次请求\D*0/:/Page failed.*Requests this run\D*0/);
    view.notice={status:'paused_budget',reason:'budget_or_capacity',requests:0};
    assert.match(screen(view).text,zh?/预算.*容量/:/budget.*capacity/i);
  });
}

test('missing index result is unverified, a paused index warns and a verified index shows reported usage',async()=>{
  for (const [index,message] of [[null,'Not reported'],['remote_pending','Rebuild it in Maintenance'],['paused_budget','Budget paused'],['ready','Ready']]) {
    const {view,loaded}=setup('en',{status:'completed',vector_status:index,usage:{calls:2,cost:250000000}});
    await view.go('advanced');
    await loaded();
    screen(view).actions.organize();
    await screen(view).actions['confirm-organize']();
    assert.equal(view.notice.success,index==='ready');
    assert.ok(screen(view).text.includes(message));
    assert.match(screen(view).text,/2 calls.*¥0\.25/);
  }
});

test('organization override and reset leave other prompts intact',()=>{
  const snapshot={values:{v3_prompts:{day:'Keep',organize:'Initial'}}};
  assert.deepEqual(diff(snapshot,{},{organize:' Updated '}),{v3_prompts:{organize:'Updated'}});
  assert.deepEqual(diff(snapshot,{},{organize:' '}),{v3_prompts:{organize:null}});
});

test('late overview cannot authorize a different page',async()=>{
  const {view,loaded}=setup('en');
  const request=view.request.bind(view);
  let release;
  view.request=(path,...args)=>path==='overview'?new Promise(resolve=>release=resolve):request(path,...args);
  await view.go('advanced');
  const pending=loaded();
  await view.go('jobs');
  release({revision:'old',organization:{pending:1}});
  await pending;
  assert.equal(view.result.overview,undefined);
  assert.equal(view.route.kind,'jobs');
});
