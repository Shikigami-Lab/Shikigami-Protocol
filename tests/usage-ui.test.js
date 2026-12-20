const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const js={window:{SK_COMPONENTS:{}}};
vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../static/js/usage.js'),'utf8'), js);
const panel=js.window.SK_COMPONENTS['usage-panel'];
test('usage totals preserve unknown calls and filter by feature, model and profile',()=>{
  const state=panel.data();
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
