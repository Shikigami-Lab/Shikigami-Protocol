'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const read = name => fs.readFileSync(require.resolve('../static/' + name), 'utf8');
const vue = vm.runInNewContext(read('libs/vue.global.prod.js') + ';Vue', {console});

function fixture(confirm, locale='en') {
  const calls=[], messages=[];
  const window={AppDialog:{ask:async(owner,message)=>{messages.push(message); return confirm;}}};
  const forms=[{form:'Pip'}, {form:'Pip',direction:'character_to_user',context:'races'}];
  const fetch=async(url,options)=>{
    calls.push({url,options});
    const data = url.endsWith('/version') ? {version:{profile_id:'unit',engine:'v3'}} :
      options.method==='POST' ? {status:'applied',ok:true} :
      {revision:'revision',editable:true,entries:[],current:{address_forms:{forms}}};
    return {ok:true,headers:{get:()=> 'engine'},json:async()=>data};
  };
  const env={window,fetch,getBaseUrl:()=>'',clearTimeout,setTimeout};
  for (const name of ['memory-cognition','self-evolution']) vm.runInNewContext(read('js/'+name+'.js'),env);
  const component=window.SK_COMPONENTS['memory-cognition'];
  const view={...component.data(),...component.methods,locale,pid:'unit',portrait:true,fields:['content'],kind:'portrait'};
  return {view,env,calls,messages,forms};
}

test('templates compile and shortening has a visible bilingual reason',()=>{
  const {env}=fixture(false);
  for(const c of Object.values(env.window.SK_COMPONENTS))
    assert.equal(typeof vue.compile(c.template,{decodeEntities:v=>v}),'function');
  const c=env.window.SK_COMPONENTS['self-evolution'];
  assert.match(c.template,/h\.let_go/);
  assert.match(c.template,/own\.runs\[0\]\?\.reason/);
  for(const locale of ['en','zh']) {
    const view={locale,...c.methods};
    assert.equal(view.sizeChange({self_before:'abcd🌸',self_after:'ab'}),locale==='en'?'5 → 2 characters':'5 → 2 字');
    assert.equal(view.sizeChange({self_before:'',self_after:'ab'}),'');
    assert.match(view.problem('unexplained_shortening'),locale==='en'?/current persona was kept/:/已保留现稿/);
  }
});

test('run prose only comes from a visible self-written revision',()=>{
  const {env}=fixture(true);
  const c=env.window.SK_COMPONENTS['self-evolution'];
  const entry={version:3,status:'applied',triggered_by:'self',reason:'Reordered the exhibits.'};
  const view={...c.methods,own:{entries:[entry]}};
  const run={version:3,status:'changed',about:'unverified topic',reason:'unverified reason'};
  assert.equal(view.runDetail(run),entry.reason);
  entry.status='withdrawn';
  assert.equal(view.runDetail(run),'');
  assert.equal(view.runDetail({...run,status:'unchanged'}),'');
  env.window.MemoryV3={reviewReason:r=>r};
  assert.doesNotMatch(view.runDetail({...run,status:'failed'}),/unverified/);
  assert.doesNotMatch(c.template,/run\.about/);
});

test('V3 stop is directional, versioned and cancellable without legacy fallback',async()=>{
  for(const approved of [false,true]) {
    const {view,calls,messages}=fixture(approved,approved?'en':'zh');
    await view.reload();
    assert.equal(view.addresses.length,2);
    await view.commit(null,view.addresses[1]);
    assert.match(messages[0],approved?/Character → you/:/角色 → 你/);
    const writes=calls.filter(c=>c.options.method==='POST');
    assert.equal(writes.length,approved?1:0);
    if(approved) {
      assert.equal(writes[0].url,'/memory/unit/v3/cognition/portrait');
      assert.equal(writes[0].options.headers['X-Memory-Version'],'engine');
      assert.deepEqual(JSON.parse(writes[0].options.body),{expected_revision:'revision',
        changes:{remove_address:{direction:'character_to_user',form:'Pip'}}});
    }
    view.dirty=true;
    await view.commit(null,view.addresses[0]);
    assert.equal(messages.length,1);
  }
});

async function editor() {
  const {env}=fixture(false);
  const methods=vm.runInNewContext(read('js/settings.js')+';SettingsMixin.methods',env);
  const root={settingsWriteTimers:new Map(),settingsWrites:new Map(),settingsReadRevisions:{},memoryLeaveTicket:0,
    queueSettingsWrite:methods.queueSettingsWrite,flushSettingsWrite:methods.flushSettingsWrite,
    beginSettingsRead:methods.beginSettingsRead};
  const c=env.window.SK_COMPONENTS['memory-cognition'];
  const ui={...c.data(), ...c.methods, $root:root, $:{},pid:'unit',locale:'en',kind:'portrait'};
  for (const [k,get] of Object.entries(c.computed)) Object.defineProperty(ui,k,{get});
  await ui.reload();
  return {ui,env};
}

test('edits during save use the acknowledged revision and never clear the editor',async()=>{
  const {ui,env}=await editor(), posted=[];
  let finish;
  const slow=new Promise(resolve=>{finish=resolve;});
  env.fetch=async(url,opts)=>{
    if (!opts.method) return {ok:false};
    posted.push(JSON.parse(opts.body));
    const id=posted.length;
    if(id===1) await slow;
    return {ok:true,headers:{get:()=> 'engine'},json:async()=>({status:'applied',revision:'r'+id})};
  };
  ui.editingPortrait=true;
  const form=ui.form;
  form.content='First'; ui.edited();
  const a=ui.flushEdits();
  await Promise.resolve();
  form.content='Second'; ui.edited();
  const b=ui.flushEdits();
  finish();await Promise.all([a,b]);
  assert.deepEqual(posted,[{expected_revision:'revision',changes:{content:'First'}},
                           {expected_revision:'r1',changes:{content:'Second'}}]);
  assert.equal(ui.form,form);
  assert.equal(ui.original.content,'Second');
  assert.equal(ui.editingPortrait,true);
  assert.equal(ui.dirty,false);
});

test('the editor requests only the current text, then reads history on demand', async()=>{
  const {ui,env}=await editor();
  const calls=[];
  const latest={version:2,updated_at:100,triggered_by:'manual'};
  env.fetch=async(url,opts)=>{
    calls.push([url,opts.method || 'GET']);
    const data=url.endsWith('/version') ? {version:{profile_id:'unit',engine:'v3'}} :
      opts.method==='POST' ? {status:'applied',revision:'v2',latest} :
      url.includes('current_only=true') ? {current:{content:'Before'},revision:'v1',entries:[],editable:true} :
      {revision:'v2',entries:[{...latest,content_before:'Before',content_after:'After'}]};
    return {ok:true,headers:{get:()=> 'engine'},json:async()=>data};
  };
  await ui.reload();
  const path='/memory/unit/v3/cognition/portrait';
  assert.equal(calls[1][0],path+'?current_only=true');
  ui.form.content='After';ui.edited();await ui.flushEdits();
  assert.deepEqual(calls.slice(2),[[path,'POST']]);
  assert.equal(ui.last.version,2);
  assert.equal(ui.history.length,0);
  await ui.loadHistory();
  assert.equal(ui.history[0].content_before,'Before');
  assert.equal(calls.length,4);
});

test('history arriving after an edit cannot replace that edit or its version',async()=>{
  const {ui,env}=await editor();
  let release;
  env.fetch=async(_url,opts)=>{
    if (!opts.method) await new Promise(ok=>{release=ok});
    return {ok:true,headers:{get:()=> 'engine'},json:async()=>opts.method ?
      {status:'applied',revision:'v2',latest:{version:2}} : {revision:'revision',entries:[{version:1}]}};
  };
  const pending=ui.loadHistory();
  ui.form.content='Replacement';ui.edited();await ui.flushEdits();
  release();await pending;
  assert.equal(ui.history.length,0);
  assert.equal(ui.form.content,'Replacement');
  assert.equal(ui.last.version,2);
  assert.notEqual(ui.historyStatus,'loading');
});

test('autosave never erases a whole portrait or posts a stale revision after invalidation',async()=>{
  const {ui,env}=await editor();
  let calls=0;
  env.fetch=async()=>{calls++;throw new Error()};
  ui.original.content='Retained';
  ui.form.content='  '; ui.edited();
  await ui.flushEdits();
  assert.equal(ui.saveState,'empty');
  ui.form.content='Not published'; ui.edited();
  ui.invalidate({detail:{profileId:'unit'}});
  await ui.flushEdits();
  assert.equal(ui.form.content,'Not published');
  assert.ok(ui.conflict);
  assert.equal(ui.pending,false);
  assert.equal(calls,0);
});

test('switching editors waits for the old draft and keeps it on conflict',async()=>{
  const {ui,env}=await editor();
  let resumed=false;
  env.fetch=async()=>({status:409,ok:false});
  ui.form.content='Local';ui.edited();
  assert.equal(ui.waitForEdits(()=>{resumed=true}),true);
  await ui.flushEdits();
  assert.equal(resumed,false);
  assert.ok(ui.conflict);
  assert.equal(ui.form.content,'Local');
});

test('discarding a draft after an earlier save failed cannot write the queued text',async()=>{
  const {ui,env}=await editor();
  let finish, count=0;
  env.fetch=async()=>{
    count++;
    if (count===1) await new Promise(resolve=>{finish=resolve;});
    return {ok:false,status:500};
  };
  ui.form.content='First';ui.edited();
  const pending=ui.flushEdits();
  await Promise.resolve();
  ui.form.content='Then discarded';ui.edited();
  finish();await pending;
  assert.equal(ui.saveState,'failed');
  ui.ask=async()=>true;
  let left=false;
  ui.waitForEdits(()=>{left=true;});
  await Promise.resolve();await ui.flushEdits();
  assert.equal(left,true);
  assert.equal(count,1);
  assert.equal(ui.form.content,ui.original.content);
});

test('refresh after failure discards the unsent draft as well as its delayed write',async()=>{
  const {ui,env}=await editor();
  const fetchOriginal=env.fetch;
  let finish, writes=0;
  env.fetch=async(url,opts)=>{
    if (opts.method!=='POST') return fetchOriginal(url,opts);
    writes++;
    if (writes===1) await new Promise(resolve=>{finish=resolve;});
    return {ok:false,status:500};
  };
  ui.form.content='First';ui.edited();
  const pending=ui.flushEdits();
  await Promise.resolve();
  ui.form.content='Later';ui.edited();
  finish();await pending;
  ui.ask=async()=>true;
  await ui.refresh();
  await new Promise(resolve=>setImmediate(resolve));
  await ui.flushEdits();
  assert.equal(writes,1);
  assert.equal(ui.form.content,'');
});

test('a proposal awaiting activation does not hold an unrelated saved field in pending',async()=>{
  const {ui,env}=await editor();
  ui.ownDirty=true;
  env.fetch=async(_url,opts)=>opts.method==='POST'
    ? {ok:true,headers:{get:()=> 'engine'},json:async()=>({status:'applied',revision:'next'})}
    : {ok:false};
  ui.form.content='Saved';ui.edited();
  await ui.flushEdits();
  assert.equal(ui.pending,false);
  assert.equal(ui.dirty,true);
  ui.ownDirty=false;
  assert.equal(ui.dirty,false);
});

test('legacy stop uses only the loaded profile and removes one direction',async()=>{
  const {env,forms,calls}=fixture(true);
  const methods=vm.runInNewContext(read('js/settings.js')+';SettingsMixin.methods',env);
  const view={...methods,selectedProfileId:'unit',locale:'en',userPortraitAddressForms:forms};
  await view.deleteUserPortraitAddressForm(forms[1]);
  assert.equal(calls.length,0);
  view._legacy_portrait={pid:'unit',key:'legacy'};
  await view.deleteUserPortraitAddressForm(forms[1]);
  assert.equal(calls[0].options.headers['X-Memory-Version'],'legacy');
  assert.equal(JSON.parse(calls[0].options.body).direction,'character_to_user');
  assert.deepEqual(view.userPortraitAddressForms,[forms[0]]);
});
