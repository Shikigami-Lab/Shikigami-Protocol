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
  const env={window,fetch,getBaseUrl:()=>''};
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
