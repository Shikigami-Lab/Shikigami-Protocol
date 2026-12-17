'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { pathToFileURL } = require('node:url');
const { EventEmitter } = require('node:events');

const root = path.resolve(__dirname, '..');
const dir = path.join(root, 'desktop-pet');
const source = file => fs.readFileSync(path.join(root, file), 'utf8');

function preload(file, ipcRenderer) {
  const exposed = {};
  const contextBridge = { exposeInMainWorld(key, api) { exposed[key] = api; } };
  vm.runInNewContext(source(file), { require: () => ({ contextBridge, ipcRenderer }) });
  return exposed;
}

function fixture(enabled = true, disk = new Map(), flags = {}, fullscreenWatcher) {
  const ipcMain = new EventEmitter();
  const handles = new Map();
  ipcMain.handle = (name, handler) => handles.set(name, handler);
  ipcMain.removeHandler = name => handles.delete(name);
  const windows = [];
  const screen = new EventEmitter();
  screen.cursor = { x: 1, y: 1 };
  screen.getCursorScreenPoint = () => screen.cursor;
  screen.getPrimaryDisplay = screen.getDisplayNearestPoint = () => ({
    workArea: { x: 0, y: 0, width: 1000, height: 800 },
  });

  class Window extends EventEmitter {
    constructor(options) {
      super();
      const renderer = new EventEmitter();
      const sender = this.webContents = new EventEmitter();
      sender.mainFrame = { url: 'http://localhost/' };
      sender.isDestroyed = () => this.isDestroyed();
      sender.setWindowOpenHandler = fn => { this.popup = fn; };
      sender.send = (channel, data) => renderer.emit(channel, {}, structuredClone(data));
      const event = () => ({ sender, senderFrame: this.frame ?? sender.mainFrame });
      renderer.send = (channel, data) => ipcMain.emit(channel, event(), data);
      renderer.invoke = async (channel, data) => handles.get(channel)(event(), data);
      this.renderer = renderer;
      this.events = [];
      if (options) {
        windows.push(this);
        this.options = options;
        this.setBounds(options);
        const exposed = preload('desktop-pet/preload.js', renderer);
        assert.deepEqual(Object.keys(exposed), ['petHost']);
        this.api = exposed.petHost;
        this.stop = this.api.onEvent((...args) => {
          assert.equal(args.length, 1);
          this.events.push(args[0]);
        });
      }
    }
    async loadFile(file) {
      this.webContents.mainFrame.url = pathToFileURL(file).href;
    }
    setMenu() {}
    setBounds({ x, y, width, height }) { this.bounds = { x, y, width, height }; }
    getBounds() { return this.bounds; }
    setIgnoreMouseEvents(value, options) { this.ignore = [value, options?.forward]; }
    setAlwaysOnTop(value) { this.top = value; }
    setFocusable(value) { this.focusable = value; }
    focus() { this.focused = true; }
    isMinimized() { return true; }
    restore() { this.restored = true; }
    show() { this.visible = true; }
    hide() { this.visible = false; }
    showInactive() { this.visible = true; }
    isDestroyed() { return !!this.destroyed; }
    destroy() { this.destroyed = true; this.emit('closed'); }
  }

  const chat = new Window();
  const { pet } = preload('preload.js', chat.renderer).electronAPI;
  const stop = pet.onCommand(data => chat.events.push(data));
  const profile = { enabled: true, scale: 1, modelId: 'm1', sceneId: 's1' };
  let settings = { enabled, ...flags, alwaysOnTop: true, locked: false, passthrough: true,
    profiles: { p1: profile, p2: { ...profile, modelId: 'm2' },
      p3: { ...profile, enabled: false }, p4: { ...profile, modelId: 'missing' } } };
  const imports = [];
  const store = {
    getSettings: () => settings,
    saveSettings: next => (settings = structuredClone(next)),
    loadModel(id) {
      if (id === 'missing') throw Error();
      return { id, kind: 'png', files: {} };
    },
    loadScene: () => 'data:image/png;base64,AA==',
    importModel(file) { imports.push(file); return { id: 'm3' }; },
    importScene(file) { imports.push(file); return { id: 's2' }; },
  };
  const dialog = { async showOpenDialog(parent, options) {
    assert.equal(parent, chat);
    assert.equal(options.properties.join(), 'openFile');
    return { canceled: !this.file, filePaths: [this.file] };
  } };
  const module = {};
  const mocks = {
    electron: { app: { getPath: () => root }, dialog, BrowserWindow: Window, screen, ipcMain },
    './assets': { createStore(base) { assert.equal(base, dir); return store; } },
    'node:fs': {
      mkdirSync() {}, readFileSync: key => disk.get(key),
      writeFileSync: (key, data) => disk.set(key, data), rmSync: key => disk.delete(key),
      renameSync(from, to) { disk.set(to, disk.get(from)); disk.delete(from); },
    },
  };
  vm.runInNewContext(source('desktop-pet/host.js'), {
    __dirname: dir, module, URL, console, require: name => mocks[name] ?? require(name),
  });
  const host = module.exports.createPetHost({ chat, fullscreenWatcher, serverUrl: 'http://localhost', getLocale: () => 'zh', refreshTray() {} });
  const active = profileId => pet.emit({ type: 'active', profileId });
  const click = pattern => host.trayItems().find(item => pattern.test(item.label)).click();
  return { active, chat, pet, click, stop, windows, screen, handles, ipcMain, dialog, imports, host, disk };
}

test('startup, disabled profiles, missing assets and group views stay closed', async () => {
  const { active, windows, pet, click } = fixture(false);
  active('p1');
  assert.equal(windows.length, 0);
  active('');
  click(/显示/);
  for (const id of ['', 'p3', 'p4', 'P1', 'constructor']) active(id);
  assert.equal(windows.length, 0);
  active('p1');
  const [win] = windows;
  assert.equal(win.options.show, false);
  assert.equal(win.options.transparent, true);
  assert.equal(win.options.frame, false);
  assert.equal(win.options.webPreferences.sandbox, true);
  assert.equal(win.options.webPreferences.nodeIntegration, false);
  assert.equal(win.options.webPreferences.contextIsolation, true);
  assert.equal(win.popup().action, 'deny');
  win.api.ready();
  assert.ok(win.visible && !win.focused);
  assert.equal(win.events[0].model.id, 'm1');
  assert.equal(win.events[0].config.locale, 'zh');
  assert.ok(win.events[0].scene.startsWith('data:'));
  active('');
  assert.ok(win.destroyed);
  assert.equal((await pet.getSettings()).enabled, true);
});

test('both preloads enforce frame, sender, document and native selection boundaries', async () => {
  const { active, chat, pet, dialog, imports, windows } = fixture();
  chat.frame = { ...chat.webContents.mainFrame };
  active('p1');
  for (const method of ['getSettings', 'saveSettings', 'importModel', 'importScene']) {
    await assert.rejects(pet[method](), /sender/);
  }
  assert.equal(windows.length, 0);
  chat.frame = null;
  chat.webContents.mainFrame.url = 'http://localhost/docs-viewer.html';
  await assert.rejects(pet.getSettings(), /sender/);
  chat.webContents.mainFrame.url = 'http://localhost/';
  active('p1');
  const [win] = windows;
  await assert.rejects(win.renderer.invoke('pet:get-settings'), /sender/);
  win.frame = {};
  win.api.ready();
  assert.equal(win.visible, undefined);
  win.frame = null;
  win.api.ready();
  chat.renderer.send('pet:hide');
  win.webContents.mainFrame.url = 'about:blank';
  win.api.hide();
  assert.ok(!win.destroyed);
  assert.equal(await pet.importModel(), null);
  dialog.file = 'invalid.json';
  assert.equal(await pet.importModel(), null);
  for (const file of ['01.pet.json', '02.model3.json', '03.png']) {
    dialog.file = file;
    assert.equal((await pet.importModel()).id, 'm3');
  }
  dialog.file = '04.jpg';
  assert.equal(await pet.importScene(), 's2');
  const stale = pet.importScene();
  chat.webContents.mainFrame = { ...chat.webContents.mainFrame };
  assert.equal(await stale, null);
  assert.deepEqual(imports, ['01.pet.json', '02.model3.json', '03.png', '04.jpg']);
});

test('reset drops queued transients, profile switch revokes old senders and clears events', async () => {
  const { active, chat, windows, pet, stop } = fixture();
  active('p1');
  const [first] = windows;
  const state = { type: 'state', profileId: 'p1', emotionLayers: [], energy: 35 };
  pet.emit(state);
  pet.emit({ type: 'bubble', profileId: 'p1', text: '01' });
  pet.emit({ type: 'reset', profileId: 'p1' });
  first.api.ready();
  assert.deepEqual(first.events.map(e => e.type), ['load', 'state', 'reset']);
  assert.deepEqual(first.events[1], state);
  pet.emit({ type: 'load', profileId: 'p1' });
  pet.emit({ type: 'voice', profileId: 'p2', level: 0.5 });
  pet.emit({ type: 'voice', profileId: 'p1', level: 2 });
  assert.equal(first.events.length, 3);
  for (const payload of [{ type: 'voice', level: 0.5 }, { type: 'activity', value: 'working' },
    { type: 'bubble', text: '02' }]) {
    const event = { ...payload, profileId: 'p1' };
    pet.emit(event);
    assert.deepEqual(first.events.at(-1), event);
  }
  active('p2');
  assert.ok(first.destroyed);
  assert.deepEqual(first.events.at(-1), { type: 'reset', profileId: 'p1' });
  const second = windows[1];
  second.api.ready();
  assert.deepEqual(second.events.map(e => e.profileId), ['p2']);
  assert.equal(await first.api.send('03', 'p2'), false);
  assert.equal(await second.api.send('03', 'p1'), false);
  assert.equal(await second.api.send('03', 'P2'), false);
  assert.equal(await second.api.send('03'), false);
  assert.equal(await second.api.send(' ', 'p2'), false);
  assert.equal(await second.api.send(' /01', 'p2'), false);
  assert.equal(chat.events.at(-1).type, 'sync');
  assert.equal(await second.api.send('04', 'p2'), true);
  assert.deepEqual(chat.events.at(-1), { type: 'send', profileId: 'p2', text: '04' });
  stop();
  second.stop();
  await second.api.send('05', 'p2');
  pet.emit({ ...state, profileId: 'p2' });
  assert.equal(chat.events.at(-1).text, '04');
  assert.equal(second.events.length, 1);
});

test('quick chat forwards positive and negative acknowledgements only to the matching view', async () => {
  const { active, windows, pet } = fixture();
  active('p1');
  const [first] = windows;
  first.api.ready();
  for (const ok of [false, true]) {
    const ack = { type: 'sent', profileId: 'p1', text: ok ? '01' : '02', ok };
    assert.equal(await first.api.send(ack.text, ack.profileId), true);
    pet.emit(ack);
    assert.deepEqual(first.events.at(-1), ack);
  }
  pet.emit({ type: 'sent', profileId: 'p1', text: '03', ok: 1 });
  pet.emit({ type: 'sent', profileId: 'p1', ok: true });
  assert.equal(first.events.length, 3);
  active('p2');
  const stale = { type: 'sent', profileId: 'p1', text: '01', ok: true };
  pet.emit(stale);
  windows[1].api.ready();
  pet.emit(stale);
  assert.deepEqual(windows[1].events.map(e => e.type), ['load']);
});

test('window input, tray, locked drag, clamped bounds, persisted scale and position', async () => {
  const { active, chat, windows, screen, pet, click, disk } = fixture();
  active('p1');
  const [win] = windows;
  const api = win.api;
  api.ready();
  api.interactive(true);
  assert.ok(win.focusable && win.focused);
  api.interactive(false);
  assert.equal(win.focusable, false);
  api.openChat();
  assert.ok(chat.focused && chat.visible && chat.restored);
  api.ignore(true);
  assert.deepEqual(win.ignore, [true, true]);
  click(/穿透/);
  api.ignore(true);
  assert.equal(win.ignore[0], false);
  const initial = win.getBounds();
  api.drag('start');
  screen.cursor = { x: -2000, y: -1000 };
  api.drag('move');
  api.drag('end');
  assert.equal(win.bounds.x, 0);
  assert.equal(win.bounds.y, 0);
  const restart = fixture(true, disk);
  restart.active('p1');
  assert.deepEqual(restart.windows[0].bounds, win.bounds);
  click(/锁定/);
  api.drag('start');
  screen.cursor = { x: 100, y: 100 };
  api.drag('end');
  assert.equal(win.bounds.x, 0);
  click(/重置/);
  assert.deepEqual(win.bounds, initial);
  click(/锁定/);
  api.zoom(50);
  assert.equal(win.events.at(-1).type, 'config');
  assert.equal(win.events.at(-1).config.locale, 'zh');
  assert.equal(win.bounds.width, 720);
  assert.ok(win.bounds.x <= 280 && win.bounds.y === 0 && win.bounds.height === 800);
  api.zoom(-50);
  const cfg = await pet.getSettings();
  assert.equal(cfg.profiles.p1.scale, 0.5);
  assert.equal(cfg.profiles.p2.scale, 1);
  assert.equal(chat.events.at(-1).type, 'settings');
  await pet.saveSettings({ ...cfg, alwaysOnTop: false });
  assert.equal(win.top, false);
  api.hide();
  assert.ok(win.destroyed);
  assert.equal((await pet.getSettings()).enabled, true);
  click(/显示/);
  assert.equal(windows.length, 2);
  click(/隐藏/);
  assert.ok(windows[1].destroyed);
});

test('startup, manual tray hide and temporary fullscreen are independent', async () => {
  let change, stopped = 0;
  const { active, windows, click, pet } = fixture(true, new Map(),
    { showOnStartup: false, hideFullscreen: true }, fn => { change = fn; return () => stopped++; });
  active('p1');
  assert.equal(windows.length, 0);
  click(/显示/);
  const [win] = windows;
  win.api.ready();
  change(true);
  assert.equal(win.visible, false);
  change(false);
  assert.equal(win.visible, true);
  change(true);
  click(/隐藏/);
  assert.equal(stopped, 1);
  active('p2');
  assert.equal(windows.length, 1);
  assert.equal((await pet.getSettings()).showOnStartup, false);
});

test('changing appearance updates tray and current pet without reloading the model', () => {
  const { active, pet, windows, host } = fixture();
  active('p1');
  windows[0].api.ready();
  pet.emit({ type: 'appearance', profileId: 'p1', locale: 'en',
    tokens: { accent: '#123456', border: 'url(file:///unsafe)', '1': 'bad' } });
  const last = windows[0].events.at(-1);
  assert.equal(last.type, 'config');
  assert.equal(last.config.locale, 'en');
  assert.deepEqual(last.config.tokens, { accent: '#123456' });
  assert.equal(host.trayItems()[1].label, 'Hide desktop pet');
  pet.emit({ type: 'appearance', profileId: 'p1', locale: 'zh', tokens: {} });
  assert.equal(host.trayItems()[1].label, '隐藏桌宠');
  assert.equal(windows.length, 1);
});

test('navigation, renderer exit and shutdown revoke IPC and window state', () => {
  const { chat, active, windows, handles, ipcMain, host } = fixture();
  active('p1');
  chat.webContents.emit('did-start-navigation', {}, '', false, true);
  assert.ok(windows[0].destroyed);
  active('p2');
  chat.webContents.emit('render-process-gone');
  assert.ok(windows[1].destroyed);
  active('p1');
  chat.destroy();
  host.dispose();
  assert.ok(windows[2].destroyed);
  assert.equal(handles.size, 0);
  assert.deepEqual(ipcMain.eventNames(), []);
});
