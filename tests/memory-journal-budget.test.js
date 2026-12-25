'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

test('a paused entry stops the batch and identifies the next independent date', async () => {
  const window = {AppDialog:{ask:()=>true}};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../static/js/memory-journal.js'), 'utf8'), {window});
  const def = window.SK_COMPONENTS['memory-diary'];
  const plan = ['2030-01-01','2030-01-02','2030-01-03'].map(date=>({date,can_generate:true}));
  const sent = [];
  const ctx = {...def.methods, ...def.mixins[0].methods, plan, locale:'en', center:{}};
  ctx.submit = work=>work(async (route,body)=>{
    if(route==='diary/preview'){
      assert.equal(body.start,plan[1].date);
      return {items:[{...plan[1],can_generate:false,reason:'request_limit',calls:2,limit:2},plan[2]]};
    }
    sent.push(body.date);
    return {status:sent.length===1?'completed':'paused_budget'};
  });
  await ctx.generate();
  assert.deepEqual(sent,['2030-01-01','2030-01-02']);
  assert.match(ctx.center.notice.diaryMessage,/2030-01-02.*2\/2.*Continue from 2030-01-03/);
  assert.equal(ctx.plan,null);
});
