'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

function fixture() {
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
  model.persistLocale=()=>{};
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
