'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

function fixture(send) {
  let app;
  const timers = [];
  const sandbox = {
    console, crypto: require('node:crypto').webcrypto, location: { origin:'https://test.invalid' },
    fetch: async () => ({ ok:true, json:async () => ({ ok:true }) }),
    document: { documentElement:{}, addEventListener() {} },
    localStorage: { getItem() { return null; }, setItem() {} },
    setTimeout(fn, ms) { timers.push({fn,ms}); return timers.length; }, clearTimeout() {},
    marked: { setOptions() {} }, ComposeAssistMixin: {},
    Vue: { createApp(root) { app=root; return { component() {}, mount() {} }; } },
  };
  sandbox.window=sandbox;
  vm.createContext(sandbox);
  for (const name of ['api-paths','i18n','settings','agent-ui','app']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname,'../static/js',name+'.js'),'utf8'),sandbox);
  }
  const model={ locale:'zh', currentSessionId:'p1', currentStatus:{}, toasts:[], editEnergy:50, editAffinityDelta:0 };
  for (const mixin of [...app.mixins,app]) Object.assign(model,mixin.methods);
  if (send) {
    sandbox.fetch = send;
    Object.assign(model,{localeRevision:0, savedLocale:'zh', settingsWrites:new Map(),
      settingsWriteTimers:new Map(), settingsReadRevisions:{}});
  } else model.persistLocale=()=>{};
  model.fetchStatus=async()=>{};
  return { model, timers, toolbar:()=>app.computed.toolbarStatus.call(model) };
}

test('status saved before a locale switch keeps its checkmark in either language', async () => {
  const { model, toolbar }=fixture();
  await model.saveStatusAdjust();
  assert.equal(toolbar().text,'状态已更新');
  model.setLocale('en');
  assert.equal(toolbar().text,'Status updated');
  assert.equal(toolbar().icon,'check');
  model.setLocale('zh');
  assert.equal(toolbar().text,'状态已更新');
});

test('switching language keeps literal names, counts and error details intact', () => {
  const { model }=fixture();
  const name='A $& {name}';
  model.setStatus('statusSwitchedTo',{name});
  model.setLocale('en');
  assert.equal(model.statusText,'Switched to '+name);
  model.setStatus('statusSearchResults',{n:42});
  model.setLocale('zh');
  assert.equal(model.statusText,'找到 42 条');
  model.showToastKey('uiSaveFailed','error',': E_IO');
  model.setLocale('en');
  assert.equal(model.statusText,'Could not save changes: E_IO');
  assert.equal(model.toasts[0].msg,model.statusText);
  model.showToast('Status updated','info');
  model.setLocale('zh');
  assert.equal(model.statusText,'Status updated');
  assert.equal(model.toasts[0].msg,'保存失败: E_IO');
});

test('an older toast cannot clear a later task or temporary warning after switching language', () => {
  const { model,timers }=fixture();
  model.showToastKey('uiFactSaved','success');
  model.setAgentStatus({state:'running'});
  model.setLocale('en');
  timers.find(t=>t.ms===3000).fn();
  assert.equal(model.statusText,model.t('agentState_running'));
  model._setCaptureErrorStatus('uiCaptureScreen');
  model.setLocale('zh');
  assert.equal(model.statusText,model.t('uiCaptureScreen'));
  timers.find(t=>t.ms===10000).fn();
  assert.equal(model.statusText,model.t('statusReady'));
});

test('preview and built-in segment text change without reloading a custom draft', async () => {
  const {model}=fixture();
  model.reflectionProfileForm={rules_by_locale:{zh:'内置',en:'Default'},system_prompts:{zh:'自写'}};
  model.setLocale('en');
  assert.equal(model.reflectionRulesPreview(),'Default');
  assert.equal(model.segmentText({label:'内置',label_en:'Built in'},'label'),'Built in');
  assert.equal(model.segmentText({label:'自写'},'label'),'自写');
  model.setLocale('zh');
  assert.equal(model.reflectionRulesPreview(),'内置');
  assert.equal(model.reflectionProfileForm.system_prompts.zh,'自写');
});

test('language writes are ordered and only the latest failure rolls back', async () => {
  const sent=[];
  const {model}=fixture(async (_,opts)=>{
    const {locale}=JSON.parse(opts.body);
    sent.push(locale);
    return {ok:sent.length!==2,json:async()=>({locale})};
  });
  const errors=[];
  model.showToastKey=k=>errors.push(k);
  const first=model.setLocale('en'), second=model.setLocale('zh');
  assert.equal(await first,true);
  assert.equal(await second,false);
  assert.deepEqual(sent,['en','zh']);
  assert.equal(model.locale,'en');
  assert.deepEqual(errors,['localeSaveFailed']);
  await model.setLocale('zh');
  assert.equal(model.savedLocale,'zh');
});

test('language writes require server confirmation and stale errors cannot roll back a newer choice', async () => {
  const {model}=fixture(async ()=>({ok:true,json:async()=>({locale:'zh'})}));
  const errors=[];
  model.showToastKey=k=>errors.push(k);
  await Promise.all([model.setLocale('en'),model.setLocale('zh')]);
  assert.equal(model.locale,'zh');
  assert.deepEqual(errors,[]);
  assert.equal(await model.setLocale('en'),false);
  assert.equal(model.locale,'zh');
  assert.deepEqual(errors,['localeSaveFailed']);
});
