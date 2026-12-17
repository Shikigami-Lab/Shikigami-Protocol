'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { randomUUID } = require('node:crypto');
const { pathToFileURL } = require('node:url');
const { app, BrowserWindow, dialog, ipcMain, screen } = require('electron');
const { createStore } = require('./assets');

const page = path.join(__dirname, 'index.html');
const pageUrl = pathToFileURL(page).href;
const clamp = (n, min, max) => Math.min(max, Math.max(min, n));

function windowBounds(scale, point) {
  const area = (point ? screen.getDisplayNearestPoint(point) : screen.getPrimaryDisplay()).workArea;
  const width = Math.min(area.width, Math.round(360 * scale));
  const height = Math.min(area.height, Math.round(480 * scale));
  const right = area.x + area.width - width;
  const bottom = area.y + area.height - height;
  return {
    width, height,
    x: clamp(point?.x ?? right - 16, area.x, right),
    y: clamp(point?.y ?? bottom - 16, area.y, bottom),
  };
}

function validEvent(event) {
  switch (event.type) {
    case 'reset': return true;
    case 'recent': return Array.isArray(event.items) && event.items.length <= 20 &&
      event.items.every(m => ['assistant','user'].includes(m.role) && typeof m.text === 'string');
    case 'dictation': return typeof event.text === 'string';
    case 'feedback': return ['failed','unavailable','recording','processing','empty','idle'].includes(event.value);
    case 'activity': return ['idle', 'listening', 'thinking', 'working', 'speaking'].includes(event.value);
    case 'voice': return Number.isFinite(event.level) && event.level >= 0 && event.level <= 1;
    case 'sent': return typeof event.text === 'string' && typeof event.ok === 'boolean';
    case 'bubble': return typeof event.text === 'string';
    case 'state': return Number.isFinite(event.energy) && Array.isArray(event.emotionLayers)
      && event.emotionLayers.every(layer => typeof layer?.emotion === 'string' && Number.isFinite(layer.intensity));
    default: return false;
  }
}

function createPetHost({ chat, serverUrl, refreshTray, getLocale = () => 'en', fullscreenWatcher }) {
  const base = path.join(app.getPath('userData'), 'desktop-pet');
  const store = createStore(base);
  const positionFile = path.join(base, 'position.json');
  const origin = new URL(serverUrl).origin;
  let settings = store.getSettings();
  let locale = getLocale(), tokens = {};
  const tr = (zh, en) => locale === 'en' ? en : zh;
  let profileId = '';
  let pet = null;
  let load = null;
  let position = null;
  let drag = null;
  let ready = false;
  let disposed = false;
  let importing = false;
  let sessionVisible = settings.showOnStartup !== false;
  let fullscreen = false, stopWatching;
  function visibility() {
    if (!ready || !pet) return;
    if (fullscreen || !sessionVisible) {
      forward({ type:'collapse', profileId });
      command({ type:'panel', action:'close', profileId });
      pet.hide();
    }
    else if (!pet.isVisible?.()) pet.showInactive();
  }
  function monitor() {
    if (!settings.hideFullscreen || !pet || !sessionVisible) {
      stopWatching?.();
      stopWatching = null;
      fullscreen = false;
    } else if (!stopWatching && (fullscreenWatcher || process.platform === 'win32')) {
      const watch = fullscreenWatcher || require('./fullscreen').watchFullscreen;
      stopWatching = watch((value, failed) => {
        fullscreen = value;
        if (failed) console.warn('[desktop-pet] fullscreen detection unavailable');
        visibility();
      });
    }
    visibility();
  }
  function toggleVisible() {
    if (!settings.enabled) return control({ enabled: true });
    sessionVisible = !sessionVisible;
    if (!sessionVisible) closePet();
    else if (!pet) syncWindow();
    monitor();
    refreshTray();
  }
  const pending = new Map();
  const cleanup = [];

  try {
    const { x, y } = JSON.parse(fs.readFileSync(positionFile, 'utf8'));
    if ([x, y].every(n => Number.isInteger(n) && Math.abs(n) < 1e7)) position = { x, y };
  } catch (_) { /* First launch or invalid position. */ }

  function profile() {
    return profileId && Object.hasOwn(settings.profiles, profileId) ? settings.profiles[profileId] : null;
  }

  function rememberPosition() {
    const { x, y } = pet.getBounds();
    position = { x, y };
    try {
      fs.mkdirSync(base, { recursive: true });
      // Replace the entry atomically without following an existing file link.
      const temp = path.join(base, randomUUID() + '.tmp');
      fs.writeFileSync(temp, JSON.stringify(position), { flag: 'wx', mode: 0o600 });
      try {
        fs.renameSync(temp, positionFile);
      } catch (error) {
        fs.rmSync(temp, { force: true });
        throw error;
      }
    } catch (_) {
      console.warn('[desktop-pet] cannot save window position');
    }
  }

  function fitWindow() {
    if (!pet) return;
    const { x, y } = pet.getBounds();
    pet.setBounds(windowBounds(profile().scale, { x, y }));
    rememberPosition();
  }

  function trusted(win, event) {
    if (disposed || !win || win.isDestroyed()) return false;
    const wc = win.webContents;
    if (wc.isDestroyed() || (event && (event.sender !== wc || !event.senderFrame
      || event.senderFrame !== wc.mainFrame))) return false;
    try {
      const url = new URL(wc.mainFrame.url);
      if (win === chat) return url.origin === origin && ['/', '/index.html'].includes(url.pathname);
      return win === pet && url.href === pageUrl;
    } catch (_) {
      return false;
    }
  }

  function command(payload) {
    if (trusted(chat)) chat.webContents.send('pet:command', payload);
  }

  function forward(payload) {
    if (ready && trusted(pet)) pet.webContents.send('pet:event', payload);
  }

  function closePet() {
    const old = pet;
    if (old) command({ type:'panel', action:'close', profileId });
    if (old) forward({ type: 'reset', profileId });
    pet = null;
    monitor();
    load = null;
    drag = null;
    ready = false;
    pending.clear();
    if (old && !old.isDestroyed()) old.destroy();
  }

  function config() {
    const { locked, passthrough } = settings;
    return { locked, passthrough, locale, tokens };
  }

  function loadAssets() {
    const current = profile();
    // Imported assets are immutable by ID. Reuse their bytes for settings edits.
    let scene = load && load.settings.sceneId === current.sceneId ? load.scene : '';
    if (current.sceneId && !scene) {
      try { scene = store.loadScene(current.sceneId) || ''; } catch (_) { /* Optional. */ }
    }
    try {
      const model = load?.model.id === current.modelId ? load.model : store.loadModel(current.modelId);
      if (!model || model.id !== current.modelId) return null;
      return { type: 'load', profileId, settings: current, config: config(), model, scene };
    } catch (_) {
      return null;
    }
  }

  function openPet() {
    const win = new BrowserWindow({
      ...windowBounds(profile().scale, position),
      show: false, frame: false, transparent: true, hasShadow: false,
      resizable: false, maximizable: false, fullscreenable: false,
      focusable: false, skipTaskbar: true, alwaysOnTop: settings.alwaysOnTop,
      webPreferences: {
        preload: path.join(__dirname, 'preload.js'),
        sandbox: true, contextIsolation: true, nodeIntegration: false,
        backgroundThrottling: false,
      },
    });
    pet = win;
    win.setMenu(null);
    const wc = win.webContents;
    wc.setWindowOpenHandler(() => ({ action: 'deny' }));
    wc.on('will-navigate', event => event.preventDefault());
    wc.on('will-frame-navigate', event => event.preventDefault());
    wc.on('will-attach-webview', event => event.preventDefault());
    wc.on('render-process-gone', () => { if (pet === win) closePet(); });
    wc.on('did-start-navigation', (_event, _url, inPlace, mainFrame) => {
      if (pet === win && mainFrame && !inPlace) ready = false;
    });
    win.on('closed', () => { if (pet === win) closePet(); });
    win.loadFile(page).catch(() => { if (pet === win) closePet(); });
  }

  function syncWindow(zoomOnly = false) {
    const current = profile();
    if (!sessionVisible || !settings.enabled || !current?.enabled || !current.modelId || !trusted(chat)) {
      closePet();
      return;
    }
    load = loadAssets();
    if (!load) return closePet();
    if (!pet) return openPet();
    monitor();
    drag = null;
    pet.setAlwaysOnTop(settings.alwaysOnTop);
    if (!settings.passthrough) pet.setIgnoreMouseEvents(false);
    fitWindow();
    forward(zoomOnly ? { type: 'config', settings: current, config: load.config } : load);
  }

  function save(next, zoomOnly = false) {
    const enabled = settings.enabled;
    settings = store.saveSettings(next);
    if (!enabled && settings.enabled) sessionVisible = true;
    syncWindow(zoomOnly);
    refreshTray();
    command({ type: 'settings', settings });
    return settings;
  }

  function control(patch) {
    try { save({ ...settings, ...patch }); }
    catch (_) { refreshTray(); console.warn('[desktop-pet] settings update failed'); }
  }

  function activate(id) {
    if (profileId !== id) {
      closePet();
      profileId = id;
    }
    if (!pet) syncWindow();
  }

  function receive(event) {
    if (typeof event?.profileId !== 'string') return;
    if (event.type === 'appearance') {
      if (!['zh','en'].includes(event.locale) || !event.tokens || typeof event.tokens !== 'object') return;
      const changed = event.locale !== locale;
      locale = event.locale;
      tokens = Object.fromEntries(Object.entries(event.tokens).filter(([name,value]) =>
        /^[a-z-]{1,32}$/.test(name) && typeof value === 'string' && value.length <= 220 &&
        !/[;{}]|url\s*\(/i.test(value)));
      if (load) {
        load.config = config();
        forward({ type:'config', config:load.config, settings:load.settings });
      }
      if (changed) refreshTray();
      return;
    }
    if (event.type === 'active') return activate(event.profileId);
    if (!pet || event.profileId !== profileId || !validEvent(event)) return;
    if (ready) return forward(event);
    // Loading a local page is asynchronous. Keep only the latest value of each
    // type, in order, and never let a reset resurrect queued speech or tools.
    if (event.type === 'reset') {
      for (const type of ['activity', 'voice', 'bubble', 'sent']) pending.delete(type);
    }
    pending.delete(event.type);
    pending.set(event.type, event);
  }

  async function pick(event, model, replaceId) {
    if (importing) return null;
    importing = true;
    const frame = event.senderFrame;
    try {
      const result = await dialog.showOpenDialog(chat, {
        properties: ['openFile'],
        filters: [model
          ? { name: tr('桌宠模型','Desktop pet models') + ' (*.pet.json, *.model3.json, *.png, *.zip)', extensions: ['json', 'png', 'zip'] }
          : { name: tr('场景图片','Scene images'), extensions: ['png', 'jpg', 'jpeg'] }],
      });
      if (result.canceled || !trusted(chat, event) || frame !== chat.webContents.mainFrame) return null;
      const file = result.filePaths[0];
      const suffix = model ? /\.(?:(?:pet|model3)\.json|png|zip)$/i : /\.(?:png|jpe?g)$/i;
      if (!file || !suffix.test(file)) return null;
      const item = model ? store.importModel(file, replaceId) : store.importScene(file);
      settings = store.getSettings();
      if (replaceId) syncWindow();
      command({ type: 'settings', settings });
      return model ? item : (typeof item === 'string' ? item : item?.id ?? null);
    } finally {
      importing = false;
    }
  }

  function listen(target, name, callback) {
    target.on(name, callback);
    cleanup.push(() => target.removeListener(name, callback));
  }

  function handle(name, callback) {
    ipcMain.handle(name, (event, value) => {
      if (!trusted(chat, event)) throw new Error('Invalid desktop pet sender');
      return callback(event, value);
    });
    cleanup.push(() => ipcMain.removeHandler(name));
  }

  function fromPet(name, callback) {
    listen(ipcMain, name, (event, value) => {
      if (trusted(pet, event) && (ready || name === 'pet:ready')) callback(value);
    });
  }

  handle('pet:get-settings', () => settings);
  handle('pet:save-settings', (_event, value) => save(value));
  handle('pet:import-model', event => pick(event, true));
  handle('pet:model-labels', (_event,id) => store.modelLabels(id));
  handle('pet:update-model', (event, id) => {
    if (!id || !settings.models?.some(m => m.id === id)) throw Error('Unknown model');
    return pick(event, true, id);
  });
  handle('pet:remove-model', (_event, id) => {
    if (importing) throw Error('Busy');
    settings = store.removeModel(id);
    command({ type: 'settings', settings });
    return settings;
  });
  handle('pet:import-scene', event => pick(event, false));
  listen(ipcMain, 'pet:emit', (event, payload) => {
    if (trusted(chat, event)) receive(payload);
  });

  fromPet('pet:ready', () => {
    if (ready) return;
    ready = true;
    forward(load);
    for (const event of pending.values()) forward(event);
    pending.clear();
    monitor();
    command({ type: 'sync' });
  });
  fromPet('pet:ignore', value => {
    if (typeof value !== 'boolean') return;
    if (value && settings.passthrough && !drag) pet.setIgnoreMouseEvents(true, { forward: true });
    else pet.setIgnoreMouseEvents(false);
  });
  fromPet('pet:interactive', value => {
    if (typeof value !== 'boolean') return;
    pet.setFocusable(value);
    if (value) {
      pet.setIgnoreMouseEvents(false);
      pet.focus();
    }
  });
  fromPet('pet:drag', phase => {
    if (settings.locked) return;
    if (phase === 'start') {
      const cursor = screen.getCursorScreenPoint();
      const bounds = pet.getBounds();
      drag = { x: cursor.x - bounds.x, y: cursor.y - bounds.y };
      pet.setIgnoreMouseEvents(false);
    } else if (drag && (phase === 'move' || phase === 'end')) {
      const cursor = screen.getCursorScreenPoint();
      pet.setBounds(windowBounds(profile().scale, { x: cursor.x - drag.x, y: cursor.y - drag.y }));
      if (phase === 'end') {
        drag = null;
        rememberPosition();
      }
    }
  });
  fromPet('pet:zoom', delta => {
    if (settings.locked || !Number.isSafeInteger(delta) || !delta) return;
    const current = profile();
    const scale = clamp(Math.round(current.scale * 10 + delta) / 10, 0.5, 2);
    if (scale === current.scale) return;
    const profiles = { ...settings.profiles, [profileId]: { ...current, scale } };
    try { save({ ...settings, profiles }, true); }
    catch (_) { console.warn('[desktop-pet] zoom failed'); }
  });
  let previewUntil = 0;
  handle('pet:preview', (_event, request) => {
    if (!ready || !pet || fullscreen || !sessionVisible || request?.profileId !== profileId ||
        request.modelId !== load?.model.id) return false;
    const { expression, motion } = request;
    if ((expression && !load.model.expressions.includes(expression)) ||
        (motion && !load.model.motions.includes(motion))) return false;
    previewUntil = Date.now() + 5500;
    forward({ type:'preview', profileId, expression, motion });
    return true;
  });
  fromPet('pet:frame', frame => {
    if (Date.now() < previewUntil && !fullscreen && frame?.profileId === profileId &&
        frame.modelId === load?.model.id && typeof frame.data === 'string' &&
        frame.data.startsWith('data:image/webp;base64,') && frame.data.length < 350000) {
      command({ type:'frame', profileId, modelId:frame.modelId, data:frame.data });
    }
  });
  fromPet('pet:control', payload => {
    if (!fullscreen && payload?.profileId === profileId && ['open','close','stop','mic'].includes(payload.action)) {
      command({ type:'panel', action:payload.action, profileId });
    }
  });
  ipcMain.handle('pet:send', (event, payload) => {
    if (!ready || !trusted(pet, event) || !trusted(chat) || payload?.profileId !== profileId) return false;
    const { text, image } = payload;
    if (image && (typeof image !== 'string' || image.length > 12 * 1024 * 1024 ||
      !/^data:image\/(png|jpeg|webp);base64,[a-zA-Z0-9+/]+=*$/.test(image))) return false;
    if (fullscreen || typeof text !== 'string' || text.length > 2000 || (!text.trim() && !image) || text.trimStart().startsWith('/')) return false;
    command({ type: 'send', profileId, text, ...(image && { image }) });
    return true;
  });
  cleanup.push(() => ipcMain.removeHandler('pet:send'));
  fromPet('pet:open-chat', () => {
    if (!trusted(chat)) return;
    if (chat.isMinimized()) chat.restore();
    chat.show();
    chat.focus();
  });
  fromPet('pet:hide', toggleVisible);

  listen(screen, 'display-removed', fitWindow);
  listen(screen, 'display-metrics-changed', fitWindow);
  listen(chat.webContents, 'did-start-navigation', (_event, _url, inPlace, mainFrame) => {
    if (mainFrame && !inPlace) activate('');
  });
  listen(chat.webContents, 'render-process-gone', () => activate(''));
  listen(chat.webContents, 'did-finish-load', () => command({ type: 'sync' }));
  listen(chat, 'closed', dispose);

  function dispose() {
    if (disposed) return;
    closePet();
    disposed = true;
    for (const remove of cleanup) remove();
  }

  function trayItems() {
    return [
      { type: 'separator' },
      { label: settings.enabled && sessionVisible ? tr('隐藏桌宠','Hide desktop pet') : tr('显示桌宠','Show desktop pet'), click: toggleVisible },
      { label: tr('重置桌宠位置','Reset pet position'), click: () => {
        position = null;
        if (pet) {
          pet.setBounds(windowBounds(profile().scale, null));
          rememberPosition();
        } else {
          try { fs.rmSync(positionFile, { force: true }); } catch (_) { /* Best effort. */ }
        }
      } },
      { label: tr('锁定桌宠位置','Lock pet position'), type: 'checkbox', checked: settings.locked,
        click: () => control({ locked: !settings.locked }) },
      { label: tr('桌宠透明区域穿透','Click through transparent areas'), type: 'checkbox', checked: settings.passthrough,
        click: () => control({ passthrough: !settings.passthrough }) },
    ];
  }

  return { trayItems, dispose, getLocale: () => locale };
}

module.exports = { createPetHost };
