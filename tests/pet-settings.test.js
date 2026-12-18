const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const read = file => fs.readFileSync(path.join(__dirname, '../static', file), 'utf8');
const script = read('js/pet-settings.js');
const context = vm.createContext({ console });
vm.runInContext(read('libs/vue.global.prod.js'), context);
const tick = () => new Promise(resolve => setImmediate(resolve));

async function harness() {
  const model = { id: 'm1', name: 'M1', kind: 'rig', expressions: ['e1'], motions: ['a1'], outfits: ['o1'] };
  let cfg = {
    enabled: false, alwaysOnTop: true, locked: false, passthrough: true,
    profiles: { p2: { enabled: false, scale: 0.7 } }, models: [model], scenes: [],
  };
  let handler;
  const saves = [];
  const api = {
    getSettings: async () => Object.freeze(structuredClone(cfg)),
    saveSettings: async next => {
      cfg = structuredClone(next);
      saves.push(cfg);
      return structuredClone(cfg);
    },
    onCommand(fn) { handler = fn; return () => { handler = null; }; },
    importScene: async () => { cfg.scenes.push({ id: 's1', name: 'S1' }); return 's1'; },
    importModel: async () => { cfg.models.push({ ...model, id: 'm2', name: 'M2' }); return cfg.models.at(-1); },
  };
  const window = { electronAPI: { pet: api }, SK_COMPONENTS: { existing: {} } };
  vm.runInNewContext(script, { window, setTimeout, clearTimeout });
  assert.ok(window.SK_COMPONENTS.existing);
  const def = window.SK_COMPONENTS['pet-settings'];
  const render = context.Vue.compile(def.template);
  const state = { ...def.data(), profileId: 'p1', locale: 'en', emotionKeys: ['calm', 'key1'] };
  for (const [key, fn] of Object.entries(def.methods)) state[key] = fn.bind(state);
  for (const [key, get] of Object.entries(def.computed)) Object.defineProperty(state, key, { get });
  def.mounted.call(state);
  await tick();
  function nodes(type) {
    const found = [];
    function visit(node) {
      if (node.type === type) found.push(node);
      if (Array.isArray(node.children)) node.children.forEach(visit);
    }
    visit(render(state, []));
    return found;
  }
  return { state, api, nodes, saves, current: () => cfg, notify: event => handler?.(event),
    close: () => def.beforeUnmount.call(state), subscribed: () => !!handler };
}

test('settings script tolerates partial globals and registers before app mount on desktop', () => {
  vm.runInNewContext(script, {});
  vm.runInNewContext(script, { window: {} });
  const html = read('index.html');
  const nav = read('js/preferences.js');
  assert.match(nav, /\['tts',[^\n]+\s+\['pet',/);
  assert.match(nav, /id !== 'pet' \|\| this.isElectron/);
  assert.match(html, /@click="prefNavigate\(item,/);
  assert.match(html, /<pet-settings v-if="isElectron && settingsOpen && profileSubTab === 'pet'"\s+:key="selectedProfileId" :profile-id="selectedProfileId"\s+:locale="locale" :emotion-keys="emotionKeyList"/);
  assert.match(html, /css\/pet-settings.css\?v=\w+/);
  assert.match(html, /js\/components.js\?[\s\S]*js\/pet-bridge.js\?v=\w+[\s\S]*js\/pet-settings.js\?v=\w+[\s\S]*js\/app.js\?/);
});

test('rendered global and profile edits merge with host changes without touching other profiles', async () => {
  const { state, nodes, current, saves } = await harness();
  assert.equal(saves.length, 0);
  assert.equal(state.profile.enabled, true);
  const checks = nodes('input').filter(el => el.props.type === 'checkbox');
  assert.equal(checks.length, 10);
  current().profiles.p1 = { scale: 1.45 };
  checks[0].props.onChange({ target: { checked: true } });
  checks[5].props.onChange({ target: { checked: false } });
  await tick();
  assert.equal(current().enabled, true);
  assert.equal(current().profiles.p1.enabled, false);
  assert.equal(current().profiles.p1.scale, 1.45);
  assert.deepEqual(current().profiles.p2, { enabled: false, scale: 0.7 });
  const ranges = nodes('input').filter(el => el.props.type === 'range');
  assert.deepEqual(ranges.map(el => [el.props.min, el.props.max]), [[0.5, 2], [0, 1.5]]);
  ranges[1].props.onInput({ target: { valueAsNumber: 0 } });
  assert.equal(saves.length, 2);
  ranges[1].props.onChange({ target: { valueAsNumber: 0 } });
  await tick();
  assert.equal(current().profiles.p1.motion, 0);
});

test('import binds model object and scene ID, supports bilingual mappings and custom keys', async () => {
  const { state, nodes, current } = await harness();
  await nodes('button')[0].props.onClick();
  await nodes('button')[1].props.onClick();
  assert.equal(state.profile.modelId, 'm2');
  assert.equal(state.profile.sceneId, 's1');
  assert.equal(state.cfg.scenes[0].name, 'S1');
  assert.equal(state.cfg.enabled, false);
  assert.equal(state.groups[0].rows.map(row => row[0]).join(','), 'idle,listening,thinking,working,speaking,tapHead,tapBody,tapEarLeft,tapEarRight,tapTail');
  assert.equal(state.groups[1].rows[1][0], 'key1');
  assert.match(nodes('summary')[0].children[0].children, /Actions/);
  state.locale = 'zh';
  assert.match(nodes('summary')[0].children[0].children, /动作/);
  const selects = nodes('select');
  selects[4].props.onChange({ target: { value: 'a1' } });
  selects.at(-2).props.onChange({ target: { value: 'e1' } });
  state.custom = ' key2 ';
  selects.at(-1).props.onChange({ target: { value: 'e1' } });
  await tick();
  assert.deepEqual(current().profiles.p1.actions, { idle: 'a1' });
  assert.deepEqual(current().profiles.p1.expressions, { key1: 'e1', key2: 'e1' });
  await state.change('expressions', '', false, 'key2');
  assert.deepEqual(current().profiles.p1.expressions, { key1: 'e1' });
  await state.change('modelId', '');
  assert.deepEqual(current().profiles.p1.actions, {});
  assert.equal(state.profile.sceneId, 's1');
});

test('localized options preserve the original keys for selection and preview', async () => {
  const { state, nodes, current } = await harness();
  await nodes('button')[0].props.onClick();
  state.model.motions = ['弹跳'];
  state.labels = { motions: { idle:'弹跳' }, en: { '弹跳':'Bounce' } };
  assert.equal(state.modelLabel('motions','弹跳'),'Bounce');
  await state.change('actions','弹跳',false,'idle');
  assert.equal(current().profiles.p1.actions.idle,'弹跳');
  state.locale = 'zh';
  assert.equal(state.modelLabel('motions','弹跳'),'弹跳');
});

test('cancellation, host updates, and late imports stay scoped to the mounted profile', async () => {
  const { state, api, notify, close, subscribed, saves, current } = await harness();
  api.importModel = async () => null;
  await state.importAsset('model');
  notify({ type: 'settings', settings: { ...current(), locked: true } });
  assert.equal(state.cfg.locked, true);
  let done;
  api.importScene = () => new Promise(resolve => { done = resolve; });
  const result = state.importAsset('scene');
  close();
  assert.equal(subscribed(), false);
  done('s2');
  await result;
  assert.equal(saves.length, 0);
});

test('failed save reports an error and a subsequent edit still works', async () => {
  const { state, api } = await harness();
  const original = api.saveSettings;
  api.saveSettings = async () => { throw new Error(); };
  await state.change('view', 'face');
  assert.equal(state.status, 'saveError');
  assert.equal(state.profile.view, 'full');
  api.saveSettings = original;
  await state.change('view', 'bust');
  assert.equal(state.profile.view, 'bust');
});

test('custom expression rejected by the host does not report success', async () => {
  const { state, api, current } = await harness();
  api.saveSettings = async () => structuredClone(current());
  state.custom = 'key3';
  await state.mapCustom('e1');
  assert.equal(state.status, 'saveError');
  assert.equal(state.profile.expressions.key3, undefined);
});
