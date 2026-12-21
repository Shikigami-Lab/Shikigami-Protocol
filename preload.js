'use strict';

/**
 * preload.js — Shikigami Protocol Electron preload script
 *
 * Runs in the renderer's context with access to Node APIs, but exposes
 * only a narrow, explicit surface to the web page via contextBridge.
 * Security baseline: nodeIntegration: false + contextIsolation: true + preload
 */

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('electronAPI', {
  pet: {
    getSettings: () => ipcRenderer.invoke('pet:get-settings'),
    saveSettings: (settings) => ipcRenderer.invoke('pet:save-settings', settings),
    windows: typeof process !== 'undefined' && process.platform === 'win32',
    preview: request => ipcRenderer.invoke('pet:preview', request),
    modelLabels: id => ipcRenderer.invoke('pet:model-labels', id),
    updateModel: id => ipcRenderer.invoke('pet:update-model', id),
    removeModel: id => ipcRenderer.invoke('pet:remove-model', id),
    importModel: () => ipcRenderer.invoke('pet:import-model'),
    importScene: () => ipcRenderer.invoke('pet:import-scene'),
    emit: (event) => ipcRenderer.send('pet:emit', event),
    onCommand: (handler) => {
      const listener = (_event, command) => handler(command);
      ipcRenderer.on('pet:command', listener);
      return () => ipcRenderer.removeListener('pet:command', listener);
    },
  },

  /**
   * Capture the primary screen.
   * Returns a base64 PNG data URL string, or null on failure.
   * @returns {Promise<string|null>}
   */
  captureScreen: () => ipcRenderer.invoke('take-screenshot'),
  observeWindow: handle => ipcRenderer.invoke('observe-window', handle),

  /**
   * Gracefully quit the application (kills Python server, destroys tray).
   * @returns {Promise<void>}
   */
  quitApp: () => ipcRenderer.invoke('quit-app'),

  /**
   * Open a URL in the system default browser.
   * @param {string} url
   */
  openExternal: (url) => ipcRenderer.invoke('open-external-url', url),

  /** Show an operating-system reminder notification even while hidden to tray. */
  showReminderNotification: (payload) => ipcRenderer.invoke('show-reminder-notification', payload),

  /**
   * True when running inside Electron (absent in browser).
   */
  isElectron: true,

  /** Trigger an update check (no-op outside packaged app). */
  checkForUpdates: () => ipcRenderer.invoke('check-for-updates'),

  /** Start downloading the available update. */
  downloadUpdate: () => ipcRenderer.invoke('download-update'),

  /** Quit and install the downloaded update. */
  installUpdate: () => ipcRenderer.invoke('install-update'),

  /**
   * Listen for update status events from main process.
   * cb receives { status, version?, percent?, message? }
   * Returns an unsubscribe function.
   */
  onUpdateStatus: (cb) => {
    const handler = (_e, data) => cb(data);
    ipcRenderer.on('update-status', handler);
    return () => ipcRenderer.removeListener('update-status', handler);
  },

  /** 启动前安装器（仅 Electron） */
  /** 同步：在页面最早脚本中读取，优先级见 main getWizardInitialLocale */
  getSetupWizardLocaleBootstrap: () => {
    try {
      const v = ipcRenderer.sendSync('setup-wizard:get-locale-bootstrap');
      return v === 'zh' || v === 'en' ? v : '';
    } catch (_) {
      return '';
    }
  },
  /** 与 config/ui_prefs.json 及主窗口默认一致；须在首帧 CSS 前同步读取。 */
  getSetupWizardThemeBootstrap: () => {
    try {
      const v = ipcRenderer.sendSync('setup-wizard:get-theme-bootstrap');
      return typeof v === 'string' ? v : 'light';
    } catch (_) {
      return 'light';
    }
  },
  setupWizardGetStatus: () => ipcRenderer.invoke('setup-wizard:get-status'),
  setupWizardSaveGptsovitsDir: (dir) => ipcRenderer.invoke('setup-wizard:save-gptsovits-dir', dir),
  setupWizardProceed: skip => ipcRenderer.invoke('setup-wizard:proceed', skip === true),
  setupWizardPickSttModel: () => ipcRenderer.invoke('setup-wizard:pick-stt-model'),
  setupWizardStartOp: (payload) => ipcRenderer.send('setup-wizard:start-op', payload),
  onSetupWizardEvent: (cb) => {
    const handler = (_e, data) => cb(data);
    ipcRenderer.on('setup-wizard:event', handler);
    return () => ipcRenderer.removeListener('setup-wizard:event', handler);
  },
});
