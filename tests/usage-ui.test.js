const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const js={window:{SK_COMPONENTS:{}}};
vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../static/js/usage.js'),'utf8'), js);
const panel=js.window.SK_COMPONENTS['usage-panel'];
test('usage totals preserve unknown calls and filter by feature, model and profile',()=>{
  const state=Object.assign(panel.data(),panel.methods);
  state.rows=[{profile:'n',model:'m',feature:'reflection',requests:2,total:33,unknown:1},
    {profile:'s',model:'q',feature:'chat',requests:1,total:null,unknown:1}];
  function totals(){state.filtered=panel.computed.filtered.call(state);return panel.computed.totals.call(state)}
  assert.equal(totals().requests,3);
  assert.equal(totals().unknown,2);
  assert.equal(totals().background,2);
  state.profile='s';
  assert.equal(totals().total,0);
  state.model='m';
  assert.equal(totals().requests,0);
  state.profile='';state.feature='reflection';
  assert.equal(totals().total,33);
  assert.equal(panel.methods.number(null),'—');
});
test('cost covers cache and unlisted thinking, and never hides what has no price',()=>{
  const state=Object.assign(panel.data(),panel.methods);
  state.prices={a:{input:2,output:8,cached:0.5},b:{input:1,output:1,cached:null}};
  assert.equal(state.cost({model:'a',input:1e6,cached:4e5,output:1e5,total:1.3e6}),1.2+0.2+2.4);
  assert.equal(state.cost({model:'b',input:1e6,cached:4e5,output:1e6,total:null}),2);
  assert.equal(state.cost({model:'c',input:5,output:5,total:10}),null);
  assert.equal(state.cost({model:'a',input:null,total:null}),null);
  const row={profile:'n',feature:'memory_v3',requests:1,unknown:0,input:1e6,output:0,total:1e6};
  const totals=rows=>{state.filtered=rows;return panel.computed.totals.call(state)};
  assert.deepEqual([totals([{...row,model:'a'}]).cost,state.totals?.partial,totals([{...row,model:'a'}]).partial],[2,undefined,false]);
  assert.equal(totals([{...row,model:'a'},{...row,model:'c'}]).partial,true);
  assert.equal(totals([{...row,model:'c'}]).cost,null);
  assert.equal(totals([{...row,model:'a'}]).background,1);
  assert.deepEqual([state.money(null),state.money(0),state.money(0.0004),state.money(0.0214),state.money(1.234,true)],['—','$0.00','<$0.001','$0.021','≥ $1.23']);
  for (const id of ['memory_v3','review','diary','organize','anchor','vector_index','vector_query'])
    assert.notEqual(state.label.call({l:zh=>zh},id),id);
});
