'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const read = file => fs.readFileSync(path.join(__dirname, '../static', file), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

test('both entry points load the shared dialog and UI code has no native calls', () => {
  for (const [html, entry] of [['index.html','app.js'], ['setup_wizard.html','setup_wizard.js']]) {
    const source = read(html);
    assert.match(source, /href="css\/app-dialog.css"/);
    assert.ok(source.indexOf('src="js/app-dialog.js"') >= 0 &&
      source.indexOf('src="js/app-dialog.js"') < source.indexOf('src="js/' + entry));
    assert.doesNotMatch(source, /\b(?:alert|confirm)\s*\(/);
  }
  for (const file of fs.readdirSync(path.join(__dirname, '../static/js')).filter(f => f.endsWith('.js')))
    assert.doesNotMatch(read('js/' + file), /\b(?:alert|confirm)\s*\(/, file);
});

function fixture() {
  let dialog;
  const origin = {isConnected:true, focus() { document.activeElement = this; }};
  const document = {
    activeElement:origin,
    body:{append(el) { dialog = el; el.isConnected = true; }},
    createElement() {
      return {
        children:[], setAttribute() {}, append(...items) { this.children.push(...items); },
        get firstChild() { return this.children[0]; },
        get lastChild() { return this.children.at(-1); },
        showModal() { this.lastChild.firstChild.focus(); },
        focus() { document.activeElement = this; },
        close() {}, remove() { this.isConnected = false; dialog = null; },
      };
    },
  };
  const window = new EventTarget();
  const context = vm.createContext({window, document, console,
    MutationObserver:class { observe() {} disconnect() {} }});
  for (const name of ['app-dialog','settings','preferences','reflection-prompt','memory-v3-settings','memory-history','memory-entries','memory-v3'])
    vm.runInContext(read('js/'+name+'.js'), context);
  const vue = vm.runInNewContext(read('libs/vue.global.prod.js')+';Vue',{console});
  const settings = vm.runInContext('SettingsMixin', context);
  const host = vue.reactive({...settings.data(), ...settings.methods,
    ...vm.runInContext('PreferencesMixin.methods', context), $watch:vue.watch,
    $refs:{}, settingsOpen:true, selectedProfileId:'a', memoryProfileId:'a',
    activeTab:'profiles', profileSubTab:'prompts', locale:'en', $nextTick:fn=>fn()});
  const editor = name => ({...window.SK_COMPONENTS[name].methods, dirty:true, pid:'a',
    locale:'en', status:'', l:{discard:'Discard?'}, $root:host, $watch:vue.watch});
  return {window, host, editor, origin, document, dialog:()=>dialog,
    accept:()=>dialog.lastChild.lastChild.onclick(), cancel:()=>dialog.lastChild.firstChild.onclick()};
}

test('message deletion is modal, defaults to cancel and expires even on a same-tick round trip', async () => {
  const {window, host, document, dialog, origin, accept} = fixture();
  const calls = [];
  const center = {scope:{signal:{aborted:false}}, result:{compact:true,revision:'shown'},
    begin:()=>({}), current:()=>true, load() {}, request:async(p,s,b)=>calls.push(b)};
  const view = {...window.MemoryHistory.methods, $root:host, $watch:host.$watch, mode:'history', locale:'zh', center};
  const start = () => view.change('delete',7);
  const canceled = start();
  assert.match(dialog().children[0].textContent,/删除这条消息/);
  assert.equal(document.activeElement.textContent,'取消');
  const press = key => dialog().onkeydown({key,stopPropagation(){},preventDefault(){}});
  press('Tab');
  assert.equal(document.activeElement.textContent,'删除');
  press('Escape');
  await canceled;
  assert.equal(document.activeElement,origin);
  const stale = start();
  const old = dialog().lastChild.lastChild;
  host.memoryProfileId='b';
  host.memoryProfileId='a';
  assert.equal(dialog(),null);
  await stale;
  const valid = start();
  await start();
  old.onclick();
  assert.equal(calls.length,0);
  accept();
  await valid;
  assert.equal(calls.length,1);
  assert.deepEqual({...calls[0]},{action:'delete',message_id:7,expected_revision:'shown'});
});

test('cancel stops profile and tab changes, rule collapse, reload and closing settings', async () => {
  const {host, editor, cancel, accept} = fixture();
  host.$refs.reflectionEditor = editor('reflection-system-editor');
  host.$refs.memoryRules = editor('memory-task-prompts');
  host.memoryRulesOpen = true;
  for (const action of [()=>host.pickPrefProfile('b'), ()=>host.prefNavigate({id:'llm',app:true}),
    ()=>host.toggleMemoryRules(false), ()=>host.$refs.reflectionEditor.reload(),
    ()=>host.$refs.reflectionEditor.select('zh'), ()=>host.closeSettings()]) {
    const pending = action();
    await tick();
    cancel();
    await pending;
    assert.equal(host.selectedProfileId,'a');
    assert.equal(host.activeTab,'profiles');
    assert.equal(host.memoryRulesOpen,true);
    assert.equal(host.settingsOpen,true);
    assert.equal(host.$refs.reflectionEditor.lang,undefined);
  }
  const pending = host.closeSettings();
  accept();
  await tick();
  cancel();
  await pending;
  assert.equal(host.settingsOpen,true);
});

test('dirty settings resume once after approval and never after editor replacement', async () => {
  const {host, editor, accept, cancel, dialog} = fixture();
  host.memorySettingsScope = 'persona';
  host.$refs.v3Settings = editor('memory-v3-settings');
  host.setMemorySettingsScope('global');
  cancel();
  await tick();
  assert.notEqual(host.memorySettingsScope,'global');
  host.setMemorySettingsScope('global');
  host.$refs.v3Settings = editor('memory-v3-settings');
  accept();
  await tick();
  assert.notEqual(host.memorySettingsScope,'global');
  host.setMemorySettingsScope('global');
  accept();
  await tick();
  assert.equal(host.memorySettingsScope,'global');
  assert.equal(dialog(),null);
});

test('memory edits remain mounted on cancel and stale selection cannot switch profiles', async () => {
  const {host,cancel,dialog} = fixture();
  host.isMemoryBrowser = true;
  host.memoryContentProfileId='a';
  host.$refs.memoryCenter={edit:{content:'draft'}};
  const close = host.closeSettings();
  await tick();
  assert.equal(host.settingsOpen,true);
  cancel();
  await close;
  assert.equal(host.settingsOpen,true);
  const next = host.onMemoryContentProfileChange('b');
  host.memoryViewGeneration++;
  assert.equal(dialog(),null);
  await next;
  assert.equal(host.memoryProfileId,'a');
  assert.equal(host.$refs.memoryCenter.edit.content,'draft');
});

test('correction stays in place until a search or navigation has been approved', async () => {
  const {window, host, editor, cancel, accept} = fixture();
  const loads = [];
  const center = {...editor('memory-v3-center'), edit:{content:'draft'}, scope:{signal:{aborted:false}},
    route:{kind:'facts'}, backstack:[{kind:'topics'}], result:{snapshot:'page'}, load:r=>loads.push(r)};
  const entries = {...window.MemoryEntries.methods, center, filters:{}, q:'demo', kind:'facts'};
  for (const run of [()=>entries.search(), ()=>center.back(), ()=>center.go('topics'),
    ()=>center.preview('delete','facts/1','r'), ()=>center.paginate(20)]) {
    const pending = run();
    cancel();
    await pending;
    assert.equal(center.edit.content,'draft');
    assert.equal(center.backstack.length,1);
    assert.equal(loads.length,0);
  }
  const pending = entries.search();
  host.currentSessionId='other';
  await pending;
  assert.equal(loads.length,0);
  const approved = entries.search();
  accept();
  await approved;
  assert.equal(loads[0].q,'demo');
});

test('wizard notices render message text and interrupt an outstanding approval', async () => {
  const {window, dialog, accept} = fixture();
  const wizard = {wizardUiLocale:'en'};
  const pending = window.AppDialog.ask(wizard, 'Uninstall?');
  const error = window.AppDialog.error(wizard, '<details>');
  assert.equal(await pending,false);
  assert.equal(dialog().children[1].textContent,'<details>');
  assert.deepEqual(dialog().lastChild.children.map(button=>button.textContent),['Close']);
  accept();
  await error;
  assert.equal(dialog(),null);
});
