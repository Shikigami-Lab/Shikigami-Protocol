'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const read = file => fs.readFileSync(path.join(__dirname, '../static', file), 'utf8');
const version = {profile_id:'p', profile_instance:'i',engine:'v3',generation:'g',epoch:1};
const reply = (data, key='k', status=200) => ({ok:status===200,status,json:async()=>data,
  headers:{get:name=>name==='X-Memory-Version'?key:null}});
const page = (items=[], offset=0, total=items.length) => ({items,offset,total,limit:20,snapshot:'s&1'});
function harness(answer) {
  const calls = [];
  const win = new EventTarget();
  const ctx = vm.createContext({window:win, AbortController, URLSearchParams, CustomEvent, crypto,
    API_PATHS:{sessionBackup:pid=>'/sessions/'+pid+'/backup'},
    getBaseUrl:()=>'', console, fetch:async(url,opt={})=>{
      calls.push({url,...opt});
      return answer(url,opt);
    }});
  vm.runInContext(read('js/settings.js')+'\n'+read('js/memory-entries.js')+'\n'+read('js/memory-journal.js')+'\n'+read('js/memory-v3.js')+'\nwindow.mixin=SettingsMixin',ctx);
  const mix = win.mixin;
  const parent = Object.assign(mix.data(), mix.methods, {memoryProfileId:'p',settingsOpen:true,isMemoryBrowser:true,
    $refs:{}, $nextTick:fn=>Promise.resolve().then(fn), t:k=>k});
  const def = win.SK_COMPONENTS['memory-v3-center'];
  const scope = {version,key:'k',signal:new AbortController().signal};
  const view = {scope,locale:'en',start:'overview',$refs:{},$nextTick:parent.$nextTick,$emit(){}};
  Object.assign(view,def.methods,def.data.call(view));
  return {calls,parent,view,win,def};
}

test('the primary memory surface opens the topic directory and preserves filters across pages',async()=>{
  const {view,def,calls}=harness(url=>reply(url.endsWith('overview')?{counts:{}}:page([],url.includes('offset=20')?20:0,40)));
  view.start='';
  def.mounted.call(view);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(view.route.kind,'topics');
  await view.go('facts');
  assert.deepEqual(Array.from(view.pages),['topics','facts','vectors','days','history','advanced']);
  await view.load({...view.route,filters:{category:'music',sort:'weight',emotional:true}});
  await view.paginate(20);
  const url=calls.find(c=>c.url.includes('offset=20')).url;
  assert.match(url,/category=music/);
  assert.match(url,/sort=weight/);
  assert.match(url,/emotional=true/);
});

test('an occupied recovery file reports one actionable upgrade message in either language',async()=>{
  for(const [locale,hint] of [['zh',/文件.*占用/],['en',/file.*in use/i]]) {
    const {view,win,calls}=harness(()=>reply({},'k',423));
    const notices=[];
    win.addEventListener('memory-v3-invalidated',e=>notices.push(e.detail.receipt));
    view.locale=locale;
    view.scope.version={...view.scope.version,engine:'classic'};
    view.migration={key:'k',mode:'migrate',vectors:false,data:{
      simulation:false,legacy_vector_authoritative:false,blockers:[],upgrade:{review:'ok'}}};
    await view.upgrade(view.migration);
    assert.equal(calls.length,1);
    assert.equal(notices.length,1);
    assert.match(notices[0].message,hint);
    assert.doesNotMatch(notices[0].message,/内容已变化|Memory changed/);
  }
});

test('confirmation labels preserve mixed-case action names',()=>{
  const {view}=harness();
  assert.equal(view.label('undoRun'),'Undo run');
  view.locale='zh';
  assert.equal(view.label('restoreVersion'),'恢复旧版');
});

test('identity jumps prioritize the matching cognition card and expand its section, with old form fallback',async()=>{
  const {parent}=harness();
  parent.selectedProfileId='p';
  let expanded=false,focused=null;
  const heading={getAttribute:()=>String(expanded),click:()=>expanded=true,textContent:'secPersonaEvolution'};
  const portrait={closest:()=>portrait};
  const evolution={closest:()=>({previousElementSibling:heading})};
  const targets={'[data-cognition="portrait"]':portrait,'[data-cognition="evolution"]':evolution,'textarea[rows="12"]':{}};
  const panel={querySelector:s=>targets[s],querySelectorAll:()=>[heading]};
  parent.$refs.settingsBodyScroll={querySelector:()=>panel};
  parent.focusPreference=el=>focused=el;
  await parent.openMemoryIdentity('portrait');
  assert.equal(focused,portrait);
  await parent.openMemoryIdentity('evolution');
  assert.equal(parent.profileSubTab,'evolution');
  assert.equal(focused,heading);
  assert.equal(expanded,true);
  delete targets['[data-cognition="portrait"]'];
  await parent.openMemoryIdentity('portrait');
  assert.equal(focused,targets['textarea[rows="12"]']);
});

test('version first, no legacy reads for v3, new epoch cancels same-profile confirmations',async()=>{
  let epoch=1;
  const {parent,calls}=harness(()=>reply({version:{...version,epoch}},'k'+epoch));
  await parent.loadMemoryData('p');
  const first=parent.memoryScope;
  parent.confirmingAction={key:'backup',data:{profileId:'p'}};
  epoch++;
  await parent.loadMemoryData('p');
  assert.deepEqual(calls.map(x=>x.url),['/memory/p/version','/memory/p/version']);
  assert.equal(parent.memoryScope.version.epoch,2);
  assert.equal(first.signal.aborted,true);
  assert.equal(parent.confirmingAction,null);
});

test('late version after switching away and back cannot reinstall old scope',async()=>{
  let release;
  const {parent}=harness((url)=>!release ? new Promise(r=>release=r):reply({version:{...version,epoch:3}},'new'));
  const slow=parent.loadMemoryData('p');
  parent.selectMemoryProfile('q');
  parent.selectMemoryProfile('p');
  await parent.loadMemoryData('p');
  release(reply({version}));
  await slow;
  assert.equal(parent.memoryScope.key,'new');
});

test('a backup warning cannot produce a success toast and a switched profile discards its late receipt',async()=>{
  const toasts=[];
  const {parent}=harness(()=>reply({ok:true,files:['one'],warnings:['incomplete']}));
  parent.showToast=parent.showToastKey=(message,level)=>toasts.push(level);
  await parent._doBackupMemory('p');
  assert.deepEqual(toasts,['warning']);
  const late=parent._doBackupMemory('p');
  parent.selectMemoryProfile('q');
  await late;
  assert.deepEqual(toasts,['warning']);
});

test('a previous component still awaiting unmount cannot select the next profile’s page',async()=>{
  const {parent}=harness(()=>reply({version}));
  parent.$refs.memoryCenter={route:{page:'jobs'},scope:{signal:{aborted:true}}};
  await parent.loadMemoryData('p');
  assert.notEqual(parent.memoryStart,'jobs');
});

test('snapshot follows pagination, old page and old confirmation lose authority',async()=>{
  let release;
  const {view,calls}=harness(url=>url.endsWith('/preview')?reply({can_apply:true,signature:'s',conflicts:[]}):
    url.includes('offset=20')?new Promise(r=>release=r):reply(page([{id:'x'}],0,25)));
  await view.go('topics');
  await view.preview('merge','topics/x/merge','r',{target_id:'b',target_revision:'r2'});
  const old=view.confirmation;
  const late=view.paginate(20);
  assert.match(calls.at(-1).url,/snapshot=s%261/);
  await view.go('jobs');
  release(reply(page([{id:'old'}],20,25)));
  await late;
  await view.apply(old);
  assert.equal(view.route.page,'jobs');
  assert.equal(view.result.items[0].id,'x');
  assert.equal(calls.length,4);
});

test('undo uses original revision and signature, blocks conflicts and duplicate clicks',async()=>{
  let conflict=true;
  const {view,calls}=harness((url,opt)=>url.endsWith('/preview')?
    reply({can_apply:!conflict,changes:[{id:'x'}],conflicts:conflict?[{id:'x',reason:'external_effect'}]:[],signature:'signed'}):
    opt.method==='POST'?reply({status:'applied'}):reply(page()));
  await view.go('jobs');
  const preview=()=>view.preview('undo','jobs/j/undo','rev');
  await preview();
  await view.apply(view.confirmation);
  assert.equal(calls.length,2);
  conflict=false;
  await preview();
  const item=view.confirmation;
  await Promise.all([view.apply(item),view.apply(item)]);
  const writes=calls.filter(x=>x.url.endsWith('/undo'));
  assert.equal(writes.length,1);
  const body=JSON.parse(writes[0].body);
  assert.equal(body.signature,'signed');
  assert.equal(body.expected_revision,'rev');
  assert.match(body.request_id,/^[\da-f-]{36}$/);
  assert.equal(writes[0].headers['X-Memory-Version'],'k');
});

test('409 or mismatched response version clears data and never retries',async()=>{
  for(const status of [409,200]){
    const {view,calls}=harness(()=>reply({items:[{content:'stale'}]},'other',status));
    await view.go('days');
    assert.equal(view.result,null);
    assert.equal(view.error,'stale');
    assert.equal(calls.length,1);
  }
});

test('nano amounts preserve precision, pending and partial are not success',async()=>{
  const {view}=harness(()=>reply({status:'partial'}));
  assert.equal(view.money(1000000001),'¥1.000000001');
  assert.equal(view.money(0),'¥0');
  assert.equal(view.money(null),'Unknown');
  await view.write('manual','rev');
  assert.equal(view.notice.status,'partial');
  assert.equal(view.notice.success,false);
});

test('merge preview captures both revisions, then the undo action uses the merge receipt',async()=>{
  const {view,calls}=harness(url=>url.endsWith('preview')?
    reply({can_apply:true,signature:'exact',changes:[{op:'merge',id:'a',target_id:'b'}],conflicts:[]}):
    url.endsWith('merge')?reply({status:'applied',change_id:'tm_3',revision:'change'}):reply(page()));
  await view.go('topics');
  await view.preview('merge','topics/a/merge','r1',{target_id:'b',target_revision:'r2'});
  await view.apply(view.confirmation);
  const body=JSON.parse(calls[2].body);
  assert.equal(body.target_id,'b');
  assert.equal(body.expected_revision,'r1');
  assert.equal(body.target_revision,'r2');
  assert.equal(body.signature,'exact');
  await view.undo(view.mergeUndo);
  assert.equal(calls.at(-1).url,'/memory/p/v3/changes/tm_3/undo/preview');
  assert.equal(JSON.parse(calls.at(-1).body).expected_revision,'change');
});

test('partial results separate saved actions from rejected proposals and actual pauses',()=>{
  const {view}=harness();
  assert.match(view.jobCounts({status:'partial',applied_count:8,review_count:5}),/Applied 8.*For review 5/);
  assert.match(view.label('items_for_review'),/Later runs can proceed/);
  assert.match(view.label('missing_target_or_revision'),/not applied/);
  assert.match(view.label('paused_no_progress'),/Paused/);
  assert.doesNotMatch(view.jobCounts({status:'paused_no_progress',applied_count:1}),/For review/);
});

test('logs show verified timing and token counts, never arbitrary bodies or hidden fields',()=>{
  const {view}=harness();
  const line=view.logLine({purpose:'day',state:'settled',cost:1,elapsed_ms:128,input_tokens:444,
    output_tokens:333,reasoning_tokens:22,content:'do_not_show',checkpoint:'do_not_show'});
  for(const n of ['128','444','333','22','¥0.000000001']) assert.ok(line.includes(n));
  assert.ok(!line.includes('do_not_show'));
  assert.equal(view.amount({pricing_configured:false,spent_cost:0},'spent_cost'),'Unknown');
});

test('migration preview is injectable, scoped, read-only and discarded on navigation',async()=>{
  const {win,view,calls}=harness(()=>reply({}));
  let finish;
  win.MemoryV3.setMigrationPreview(({version,key,mode})=>{
    assert.equal(version.profile_id,'p');assert.equal(key,'k');assert.equal(mode,'rollback');
    return new Promise(r=>finish=r);
  });
  const pending=view.migrate('rollback');
  await view.go('overview');
  finish({scope:['a'],consequences:['b'],warnings:[],preview_id:'id'});
  await pending;
  assert.equal(view.migration,null);
  assert.deepEqual(calls.map(x=>x.url),['/memory/p/v3/overview']);
});

test('old tab invalidation cancels the captured write even if a new generation has the same ids',async()=>{
  const {parent,view,calls,win}=harness(url=>url.endsWith('/version')?reply({version}):
    reply({can_apply:true,changes:[],conflicts:[],signature:'s'}));
  const listener=win.mixin.mixins.at(-1);
  parent.memoryInvalidated=listener.methods.memoryInvalidated.bind(parent);
  listener.mounted.call(parent);
  await parent.loadMemoryData('p');
  view.scope=parent.memoryScope;
  await view.preview('recover','recovery/a/restore','r');
  const previous=view.confirmation;
  win.dispatchEvent(new CustomEvent('memory-v3-invalidated',{detail:{profileId:'p'}}));
  await view.apply(previous);
  assert.ok(view.scope.signal.aborted);
  assert.equal(calls.filter(c=>c.url.endsWith('/restore')).length,0);
  listener.beforeUnmount.call(parent);
});

test('legacy content requests use the original version, failed probes never fall back to old reads',async()=>{
  for(const engine of ['v2','classic','invalid']){
    const {parent,calls}=harness(url=>url.endsWith('/version')?reply({version:{...version,engine,generation:'legacy'}}):reply({facts:[]}));
    for (const name of ['loadMemoryFacts','loadMemoryVectors','loadMemorySummaries','loadChatHistory','loadMemoryChangelog'])
      parent[name]=()=>{};
    parent.loadMemoryStatus=pid=>parent.memoryContentFetch(pid,'/memory/p/status');
    await parent.loadMemoryData('p');
    assert.equal(calls.length,engine==='invalid'?1:2);
    if(engine!=='invalid') assert.equal(calls[1].headers['X-Memory-Version'],'k');
    else assert.equal(parent.memoryScopeError,true);
  }
});

test('a delayed correction, competing reads, a rejected confirmation and a failed restore do not claim success',async()=>{
  let release;
  const {view,calls}=harness((url,opt)=>{
    if (url.includes('correct')) return new Promise(r=>release=r);
    if (opt.method==='POST') return reply({status:'failed'});
    return reply(page());
  });
  await view.go('topics','facts');
  const operation=view.write('facts/a/correct','rev',{content:'lime'});
  await view.write('facts/a/pin','rev',{pinned:true});
  assert.equal(calls.filter(c=>c.method==='POST').length,1);
  release(reply({status:'paused_budget'}));
  await operation;
  assert.equal(view.notice.success,false);
  assert.deepEqual(JSON.parse(calls.find(c=>c.method==='POST').body).content,'lime');
  await view.write('recovery/a/restore','rev');
  assert.equal(view.notice.success,false);
});

// Use the shipping compiler and an in-memory renderer. No server or browser needed.
const vue=vm.runInNewContext(read('libs/vue.global.prod.js')+';Vue',{console});
const node=(type,text='')=>({type,text,props:{},children:[],addEventListener(){},removeEventListener(){},
  focus(){},style:{},get options(){return this.children;}});
const renderer=vue.createRenderer({
  createElement:node,createText:t=>node('text',t),createComment:()=>node('comment'),
  setText:(n,t)=>n.text=t,setElementText:(n,t)=>n.text=t,
  patchProp:(n,k,_,v)=>n.props[k]=v,
  insert(n,p,anchor){
    if(n.parent)n.parent.children=n.parent.children.filter(c=>c!==n);
    const index=p.children.indexOf(anchor);
    p.children.splice(index<0?p.children.length:index,0,n);
    n.parent=p;
  },
  remove(n){if(n.parent)n.parent.children=n.parent.children.filter(c=>c!==n);},
  parentNode:n=>n.parent,nextSibling:n=>n.parent?.children[n.parent.children.indexOf(n)+1],
});
const flat=n=>[n,...n.children.flatMap(flat)];
const compile=template=>vue.compile(template,{decodeEntities:s=>s});
test('real Vue renders five pages and hides denied quotes, withdrawn days and unverified prices in both languages',async()=>{
  const denied={allowed:false,quote:'blocked_text',reason:'source_denied'};
  const responses={
    overview:{engine:'v3',enabled:true,counts:{events:5},budget:{pricing_configured:false,spent_cost:0},
      pending:{windows:1,ranges:[{source:'single',committed:731,sealed:745}]}},
    topics:page([{id:'t',name:'Lime',aliases:['C'],summary:'Shade'}]),
    merges:page([{id:'tm_x',source_name:'Blue',target_name:'Indigo',status:'applied',revision:'rx',can_undo:true},
                 {id:'tm_old',source_name:'Fern',target_name:'Moss',status:'undone',can_undo:false}]),
    history:page(),vectors:page(),facts:page([{id:'f',state:'active',content:'Cyan',sources:[denied,{allowed:true,quote:'permitted'}]}]),
    days:page([{date:'2001-02-03',status:'withdrawn',diary:'blocked_text'},{date:'2001-02-02',status:'completed',diary:null}]),
    jobs:page([{id:'j',status:'paused_budget',can_resume:true,cost:null}]),
    advanced:{active:1,vector_count:4,backup:{warnings:['check']},restore_point:{verified:true,verified_at:123}},
  };
  const html=read('index.html');
  assert.ok(html.includes('memory-v3-center') && html.includes('memory-v3.css'));
  const section=html.slice(html.indexOf('<div v-if="isMemoryBrowser" class="memory-panel-content">'),html.indexOf('<div v-else class="memory-panel-settings">'));
  assert.equal(typeof compile(section),'function');
  for(const locale of ['zh','en']){
    let undone=false;
    const {view,win,def,calls}=harness(url=>{
      if(url.endsWith('/preview')) return reply({can_apply:true,signature:'restored',
        changes:[{...responses.merges.items[0],op:'topic_merge'}],conflicts:[]});
      if(url.endsWith('/undo')) { undone=true; return reply({status:'applied'}); }
      if(undone && url.includes('/topics/merges?')) return reply(page(responses.merges.items.map(
        row=>({...row,status:'undone',can_undo:false}))));
      return reply(responses[url.split('?')[0].split('/').pop()]);
    });
    const root=node('root');
    const app=renderer.createApp({...def,render:compile(def.template)},{scope:view.scope,locale,start:'overview'});
    for(const [name,child] of Object.entries(win.SK_COMPONENTS)){
      if(name!=='memory-v3-center') app.component(name,{...child,render:compile(child.template)});
    }
    app.config.errorHandler=e=>{throw e;};
    const component=app.mount(root);
    const tick=()=>new Promise(r=>setImmediate(r));
    await tick();
    const nav=flat(root).filter(n=>n.props['data-v3-page']);
    assert.deepEqual(nav.map(n=>n.props['data-v3-page']),['topics','facts','vectors','days','history','advanced']);
    const visible=()=>flat(root).map(n=>n.text).join(' ');
    assert.ok(!visible().includes('¥0'));
    assert.match(visible(),/731.*745/);
    for(const button of nav){
      button.props.onClick();
      await tick();
      const key=button.props['data-v3-page'];
      assert.equal(component.route.page,key);
      assert.ok(!visible().includes('blocked_text'));
      if(key==='topics'){
        assert.match(visible(),/Shade/);
        const history=flat(root).find(n=>n.props['data-v3-action']==='merge-history');
        assert.ok(history);
        history.props.onClick();
        await tick();
        assert.match(calls.at(-1).url,/topics\/merges\?/);
        assert.match(visible(),/Blue.*Indigo/);
        assert.match(visible(),locale==='en'?/Undone/:/已撤销/);
        const actions=flat(root).filter(n=>n.props['data-v3-action']==='merge-history-undo');
        assert.equal(actions.length,1);
        actions[0].props.onClick();
        await tick();
        assert.equal(calls.at(-1).url,'/memory/p/v3/changes/tm_x/undo/preview');
        assert.equal(JSON.parse(calls.at(-1).body).expected_revision,'rx');
        const review=flat(root).find(n=>n.props['data-v3-review']==='confirmation');
        assert.match(flat(review).map(n=>n.text).join(' '),/Blue.*Indigo/);
        await component.apply(component.confirmation);
        assert.equal(JSON.parse(calls.at(-2).body).signature,'restored');
        assert.match(calls.at(-1).url,/topics\/merges\?/);
        assert.ok(!flat(root).some(n=>n.props['data-v3-action']==='merge-history-undo'));
        await component.go('topics','facts');
        await tick();
        assert.match(visible(),/permitted/);
        assert.ok(!visible().includes('blocked_text'));
      }
      if(key==='days') assert.match(visible(),locale==='en'?/No entry/:/没有写入/);

      if(key==='advanced') assert.match(visible(),locale==='en'?/Verified/:/验证通过/);
    }
    await component.go('jobs');
    await tick();
    assert.match(visible(),locale==='en'?/Budget paused/:/预算暂停/);
    app.unmount();
  }
});
