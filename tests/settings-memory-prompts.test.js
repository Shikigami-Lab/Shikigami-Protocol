'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {editor,component,strings} = require('../static/js/memory-v3-settings.js');
const tasks=['management','review','daily_summary','mandates','organize','evolution'];
const views=Object.fromEntries(tasks.map(k=>[k,{source:'default', effective:k, inherited:k}]));
function instance(pid) {
  const ctx=Object.assign(editor.data(),editor.methods,{pid,locale:'zh',$emit(){}});
  for(const [k,get] of Object.entries(editor.computed))Object.defineProperty(ctx,k,{get});
  return ctx;
}
function response(pid,raw={},patch=null) {
  return {ok:true,headers:{get:()=>pid?'token':null},json:async()=>({
    revision:'rev',version:pid?{profile_id:pid,engine:'v3'}:null,effective:{enabled:true},
    values:{enabled:true,v3_prompts:raw},prompts_by_locale:{zh:views,en:views},
    status:'applied',request_id:patch?.request_id
  })};
}
test('one prompt editor in Prompt settings and none in memory preferences',()=>{
  const html=fs.readFileSync(__dirname+'/../static/index.html','utf8');
  assert.equal(html.match(/<memory-task-prompts /g).length,1);
  assert.match(html,/profileSubTab === 'prompts'" id="memory-system-prompts"/);
  assert.doesNotMatch(html,/memory-prompts-jump|global-memory-prompts|memoryPromptDraft/);
  assert.doesNotMatch(component.template,/v3_prompts|l\.prompts/);
  for(const k of tasks)for(const lang of ['en','zh']) assert.ok(strings[lang][k]);
});
for (const pid of ['','fixture']) test((pid||'global')+' sparse rule save and reset',async t=>{
  let raw={review:'older',organize:'original'};
  const sent=[];
  const ctx=instance(pid);
  t.mock.method(globalThis,'fetch',async(url,opts)=>{
    assert.ok(url.startsWith(pid?'/profiles/fixture/memory_config/v3':'/settings/memory/v3'));
    if(!opts.body)return response(pid,raw);
    if(pid)assert.equal(opts.headers['X-Memory-Version'],'token');
    const body=JSON.parse(opts.body);
    sent.push(body.changes);
    return response(pid,{},body);
  });
  await ctx.load();
  assert.equal(ctx.dirty,false);
  ctx.prompts.review.zh=' ';
  ctx.prompts.daily_summary.en=' Personal diary ';
  ctx.prompts.organize.zh='New';
  ctx.prompts.evolution.en='Growth';
  assert.equal(ctx.dirty,true);
  await ctx.save();
  assert.equal(ctx.status,'saved');
  assert.deepEqual(sent,[{v3_prompts:{review:{zh:null},daily_summary:{en:'Personal diary'},organize:{zh:'New'},evolution:{en:'Growth'}}}]);
  assert.equal(ctx.dirty,false);
});
test('switching characters discards a late response, a conflict keeps the draft',async t=>{
  const ctx=instance('A');
  let release;
  t.mock.method(globalThis,'fetch',async(url,opts)=>{
    if(opts.body)return {ok:false,status:409};
    if(url.includes('/A/'))return new Promise(resolve=>{release=resolve;});
    return response('B',{review:'Rule B'});
  });
  const pending=ctx.load();
  ctx.pid='B';await ctx.load();
  release(response('A',{review:'Rule A'}));await pending;
  assert.equal(ctx.prompts.review.zh,'Rule B');
  ctx.prompts.review.zh='unsaved';await ctx.save();
  assert.equal(ctx.status,'conflict');
  assert.equal(ctx.prompts.review.zh,'unsaved');
});
