'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('petHost', {
  onEvent(handler) {
    const listener = (_event, payload) => handler(payload);
    ipcRenderer.on('pet:event', listener);
    return () => ipcRenderer.removeListener('pet:event', listener);
  },
  ready: () => ipcRenderer.send('pet:ready'),
  ignore: (value) => ipcRenderer.send('pet:ignore', value),
  drag: (phase) => ipcRenderer.send('pet:drag', phase),
  zoom: (delta) => ipcRenderer.send('pet:zoom', delta),
  // Acknowledges forwarding only. Chat still owns admission and generation.
  send: (text, profileId) => ipcRenderer.invoke('pet:send', { text, profileId }).catch(() => false),
  openChat: () => ipcRenderer.send('pet:open-chat'),
  hide: () => ipcRenderer.send('pet:hide'),
  interactive: (value) => ipcRenderer.send('pet:interactive', value),
});
