'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const read=name=>fs.readFileSync(require.resolve('../static/'+name),'utf8');
function fixture(confirmed=true){
  const window={AppDialog:{ask:()=>confirmed}};
  vm.runInNewContext(read('js/memory-history.js'),{window});
  const component=window.MemoryHistory;
  const calls=[];
  const signal={aborted:false};
  const center={route:{kind:'history',offset:20,snapshot:'old'},result:{revision:'rev'},
    scope:{signal},lang:(zh,en)=>en,current:s=>s===signal,begin:()=>signal,
    request:async(path,s,body)=>{calls.push({path,body});return {};},
    load:async route=>calls.push(route)};
  const view={center,locale:'en',mode:'history'};
  Object.assign(view,component.methods,component.data.call(view));
  return {component,view,calls};
}

test('history template compiles and range filters restart pagination',async()=>{
  const {component,view,calls}=fixture();
  const vue=vm.runInNewContext(read('libs/vue.global.prod.js')+';Vue',{console});
  assert.equal(typeof vue.compile(component.template),'function');
  Object.assign(view,{query:' tile ',from:'2030-02-02T12:00',until:'2030-02-02T11:00'});
  await view.search();
  assert.equal(calls.length,0);
  view.until='2030-02-02T13:00';
  await view.search();
  assert.equal(calls[0].q,'tile');
  assert.equal(calls[0].from,view.from);
  assert.equal(calls[0].snapshot,null);
  assert.equal(calls[0].offset,0);
});

test('cancel sends nothing and confirmed changes carry the displayed revision',async()=>{
  const canceled=fixture(false);
  await canceled.view.change('delete',7);
  assert.equal(canceled.calls.length,0);
  const {view,calls}=fixture();
  await view.change('delete',7);
  assert.deepEqual({...calls[0].body},{action:'delete',message_id:7,expected_revision:'rev'});
  assert.equal(calls[1].snapshot,null);
  assert.equal(view.center.saving,false);
});

test('cleanup separates chat and projection revisions',async()=>{
  const {view,calls}=fixture();
  view.mode='cleanup';
  view.center.scope.version={profile_id:'fixture'};
  view.$root={currentSessionId:'fixture',loadHistory:id=>calls.push(id)};
  view.inventory={clear:2,chat_revision:'chat',revision:'projection'};
  await view.change('clear');
  assert.equal(calls[0].body.expected_revision,'chat');
  assert.ok(calls.includes('fixture'));
});

test('reset result remains open when the history component remounts after reload',async()=>{
  const {view,component}=fixture(false);
  view.center.result.compact=true;
  view.center.request=async()=>({compacted:true,steps:2});
  await view.change('reset');
  const reloaded={center:view.center};
  assert.equal(component.computed.resetSteps.call(reloaded),2);
  view.center.notice=null;
  assert.equal(component.computed.resetSteps.call(reloaded),null);
});

test('failed reset never retries or reports success',async()=>{
  const {view,calls}=fixture();
  view.center.request=async()=>{throw Error('unavailable');};
  view.center.fail=e=>calls.push(e.message);
  await view.change('reset');
  assert.deepEqual(calls,['unavailable']);
  assert.equal(view.center.notice,null);
  assert.equal(view.center.saving,false);
});
