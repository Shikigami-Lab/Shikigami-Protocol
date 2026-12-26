'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {component,strings} = require('../static/js/memory-v3-settings.js');
function view(effective, draft={}, anchored=true) {
  const ctx = {snapshot:{effective:{enabled:true,extraction_llm_preset:'',v3_auto_enabled:true,v3_evolution_interval:200,
    v3_evolution_enabled:true,v3_self_evolution_enabled:false,...effective}}, draft, anchored, evolutionOnly:true, l:strings.en, saved:0,
    scheduleSave() { this.saved++; }};
  for (const [k,get] of Object.entries(component.computed)) Object.defineProperty(ctx,k,{get,configurable:true,...(k==='l'?{get:()=>strings.en}:{})});
  ctx.setEvolution = component.methods.setEvolution;
  return ctx;
}
test('two switches read as one exclusive choice, each with its own option', () => {
  const ctx = view({});
  assert.equal(ctx.evolutionMode,'turns');
  assert.deepEqual(ctx.groups.personaReview,['v3_evolution_interval']);
  ctx.setEvolution('self');
  assert.deepEqual(ctx.draft,{v3_evolution_enabled:true,v3_self_evolution_enabled:true});
  assert.equal(ctx.evolutionMode,'self');
  assert.deepEqual(ctx.groups.personaReview,['v3_self_evolution_daily','v3_evolution_interval']);
  ctx.setEvolution('off');
  assert.equal(ctx.evolutionMode,'off');
  assert.deepEqual(ctx.groups.personaReview,[]);
  assert.equal(ctx.saved,2);
});
test('missing requirements are named for the chosen mode only', () => {
  const missing = ctx => ctx.evolutionNeeds.filter(n=>!n.ok).map(n=>n.text);
  assert.deepEqual(missing(view({v3_self_evolution_enabled:true,v3_auto_enabled:false},{},false)),[strings.en.needAnchor]);
  assert.deepEqual(missing(view({v3_auto_enabled:false,v3_evolution_interval:0})),[strings.en.needAuto,strings.en.needInterval]);
  assert.deepEqual(missing(view({enabled:false,extraction_llm_preset:'__none__'})),[strings.en.needMemory,strings.en.needModel]);
});
test('only settings with a level above them can inherit', () => {
  const top = (pid,k) => component.methods.topLevel.call({pid},k);
  assert.equal(top('','v3_evolution_enabled'),true);
  assert.equal(top('demo','v3_evolution_enabled'),false);
  assert.equal(top('demo','group_chat_merge_into_history'),true);
});
