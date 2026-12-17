const { test } = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const read = file => fs.readFileSync(path.join(__dirname, '../static', file), 'utf8');
const Vue = vm.runInNewContext(read('libs/vue.global.prod.js') + '\nVue');

async function fixture(t) {
  const events = [], timers = new Set();
  let root, command;
  const pet = {
    emit: event => events.push(structuredClone(event)),
    getSettings: async () => ({ enabled: true, profiles: { p1: { enabled: true } } }),
    onCommand(fn) { command = fn; return () => { command = null; }; },
  };
  const sandbox = vm.createContext({
    Vue: { ...Vue, createApp(options) { root = options; return { component() {}, mount() {} }; } },
    document: { addEventListener() {} }, SettingsMixin: {}, ComposeAssistMixin: {}, marked: { setOptions() {} },
    localStorage: { getItem() { return null; } }, performance, crypto: require('node:crypto').webcrypto,
    location: { origin: 'https://fixture.invalid' }, electronAPI: { pet },
    AbortController, DOMException, TextDecoder, WebSocket: { OPEN: 1 },
    EventSource: class { constructor() { Vue.markRaw(this); } close() {} },
    setInterval(fn) { timers.add(fn); return fn; }, clearInterval(fn) { timers.delete(fn); },
    setTimeout() {}, fetch: async () => { throw Error('offline'); },
  });
  sandbox.window = sandbox;
  for (const file of ['api-paths', 'agent-ui', 'voice', 'pet-bridge', 'app']) {
    vm.runInContext(read('js/' + file + '.js'), sandbox);
  }
  // Run actual Vue watchers, without mounting the UI or starting background services.
  const renderer = Vue.createRenderer({ createComment: () => ({}), insert() {}, remove() {}, nextSibling() {} });
  const instance = renderer.createApp({
    data: root.data, methods: root.methods, computed: root.computed, render: () => null,
    mixins: root.mixins.map(m => m === vm.runInContext('PetBridgeMixin', sandbox) ? m :
      { data: m.data, methods: m.methods, computed: m.computed }),
  });
  const app = instance.mount({});
  t.after(() => { instance.unmount(); assert.equal(command, null); assert.equal(timers.size, 0); });
  app.t = key => key;
  app.scrollToBottom = app.connectTTS = () => {};
  app.currentSessionId = 'p1';
  await Vue.nextTick();
  await new Promise(resolve => setImmediate(resolve));
  const all = type => events.filter(event => event.type === type);
  return { app, sandbox, command, events, timers, all, last: type => all(type).at(-1) };
}

test('standalone bridge is inert without Electron or settings support', () => {
  for (const sandbox of [{}, { window: { electronAPI: { pet: { onCommand() {}, emit() {} } } } }]) {
    const bridge = vm.runInNewContext(read('js/pet-bridge.js') + '\nPetBridgeMixin', sandbox);
    const app = {};
    bridge.mounted.call(app);
    assert.equal(app.petFeed, undefined);
    bridge.beforeUnmount.call(app);
  }
});

test('status is view-bound, plain data on sync, never replayed across switches', async t => {
  const { app, sandbox, command, last, all } = await fixture(t);
  const response = energy => ({ ok: true, json: async () => ({ emotion_state: {
    primary_emotion: 'e1', primary_weight: 0.7, energy_level: energy } }) });
  let release;
  sandbox.fetch = () => new Promise(resolve => { release = resolve; });
  const old = app.fetchStatus();
  app.currentSessionId = 'p2';
  app.currentSessionId = 'p1';
  release(response(12));
  await old;
  assert.equal(all('state').length, 0);
  sandbox.fetch = async () => response(0);
  await app.fetchStatus();
  await command({ type: 'sync' });
  assert.equal(all('state').length, 2);
  assert.deepEqual(last('state'), { type: 'state', profileId: 'p1', energy: 0,
    emotionLayers: [{ emotion: 'e1', intensity: 0.7 }] });
  app.currentGroupId = 'g1';
  await command({ type: 'sync' });
  assert.equal(last('reset').profileId, 'p1');
  assert.equal(last('active').profileId, '');
  assert.equal(all('state').length, 2);
});

test('ASE commits one bubble, filters stale broadcasts, discards partial output and isolates tools', async t => {
  const { app, all, last, command } = await fixture(t);
  app.subscribeEvents('p1');
  const source = app._sseSource;
  const push = data => source.onmessage({ data: JSON.stringify(data) });
  const reply = { type: 'new_message', role: 'assistant', client_id: '', content: '001', message_id: 1 };
  push({ token: '001' });
  await Vue.nextTick();
  assert.equal(last('activity').value, 'thinking');
  push(reply);
  push({ token: '', done: true, message_id: 1 });
  push(reply);
  push({ ...reply, message_id: 2, partial: true });
  push({ ...reply, message_id: 3, profile_id: 'p2' });
  push({ token: '002' });
  push({ type: 'proactive_stream_discard' });
  await command({ type: 'sync' });
  assert.deepEqual(all('bubble').map(e => e.text), ['001']);
  assert.equal(last('reset').profileId, 'p1');
  const event = { type: 'tool_call', profile_id: 'p1', session_id: 'p1', run_id: 'r1', sequence: 1 };
  push({ agent_event: event });
  await Vue.nextTick();
  assert.equal(last('activity').value, 'working');
  push({ agent_event: { ...event, type: 'completed', sequence: 2 } });
  await Vue.nextTick();
  assert.equal(last('activity').value, 'idle');
  app.currentSessionId = 'p2';
  app.subscribeEvents('p2');
  push({ ...reply, message_id: 4 });
  assert.equal(all('bubble').length, 1);
});

test('quick input uses ordinary chat once and never consumes drafts, attachments or commands', async t => {
  const { app, command, sandbox, all } = await fixture(t);
  const calls = [];
  sandbox.fetch = async (_, options) => {
    calls.push(JSON.parse(options.body));
    const lines = [{ token: '002' }, { done: true, message_id: 2 }];
    const value = new TextEncoder().encode(lines.map(data => 'data: ' + JSON.stringify(data) + '\n').join(''));
    let done = false;
    return { ok: true, body: { getReader: () => ({ async read() {
      if (done) return { done };
      done = true;
      return { value };
    } }) } };
  };
  const send = (text = '001', profileId = 'p1') => command({ type: 'send', profileId, text });
  await send('  /x');
  await send('001', 'p2');
  assert.deepEqual(all('sent').at(-1), { type: 'sent', profileId: 'p2', text: '001', ok: false });
  app.outOfSyncWithServer = true;
  await send();
  assert.equal(all('sent').at(-1).reason, 'session');
  app.outOfSyncWithServer = false;
  app.voiceRecording = true;
  await send();
  assert.equal(all('sent').at(-1).reason, 'recording');
  app.voiceRecording = false;
  app.currentGroupId = 'g1';
  await send();
  app.currentGroupId = null;
  assert.equal(calls.length, 0);
  app.settingsOpen = true;
  app.inputText = '000';
  app.pendingScreenshot = 'data:image/png;base64,AA==';
  app.pendingImageType = 'clipboard';
  app.agentContinueRunId = 'r1';
  const accepted = send(' 001 ');
  assert.deepEqual(all('sent').at(-1), { type: 'sent', profileId: 'p1', text: ' 001 ', ok: true });
  const repeated = send();
  assert.equal(all('sent').at(-1).reason, 'busy');
  await Promise.all([accepted, repeated]);
  await send();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].message, '001');
  assert.equal(calls[0].session_id, 'p1');
  assert.equal(calls[0].continue_run_id, undefined);
  assert.equal(app.agentContinueRunId, 'r1');
  assert.equal(app.inputText, '000');
  assert.equal(app.pendingScreenshot, 'data:image/png;base64,AA==');
  assert.equal(app.pendingImageType, 'clipboard');
  assert.equal(app.settingsOpen, true);
  assert.equal(all('sent').at(-1).reason, 'duplicate');
  assert.deepEqual(all('bubble').map(e => e.text), ['002']);
  await command({ type: 'settings', settings: { enabled: false } });
  await send('003');
  assert.equal(calls.length, 1);
  assert.deepEqual(all('sent').map(e => e.ok), [false, false, false, false, false, true, false, false, false]);
});

test('panel history is profile scoped; dictation never sends or overwrites the main draft', async t => {
  const { app, command, all, last } = await fixture(t);
  const panel = action => command({ type:'panel', profileId:'p1', action });
  app.messages = [
    { role:'user', session_id:'p2', content:'old' }, { role:'assistant', session_id:'p1', partial:true, content:'partial' },
    { role:'user', session_id:'p1', content:'new' },
  ];
  app.sttConfig = { enabled:true };
  app.toolbarConfig = { voiceInput:{ enabled:true } };
  app.inputText = 'draft';
  let ticket;
  app._startVoiceRecording = next => { ticket = next; app.voiceRecording = true; };
  app._stopVoiceRecording = () => { app.voiceRecording = false; };
  app._sendAudioToStt = async (_, only) => { assert.equal(only,true); return 'transcript'; };
  await panel('open');
  assert.deepEqual(last('recent').items,[{ role:'user',text:'new' }]);
  await panel('mic');
  await panel('mic');
  await ticket.finish({size:10});
  assert.equal(last('dictation').text,'transcript');
  assert.equal(app.inputText,'draft');
  await panel('mic');
  await panel('close');
  assert.equal(app.voiceRecording,false);
  await ticket.finish({size:10});
  assert.equal(all('dictation').length,1);
  assert.equal(all('sent').length,0);
  app.currentSessionId = 'p2';
  await panel('open');
  assert.equal(last('recent').profileId,'p1');
});

test('panel image failures never send a text-only request or touch the main attachment', async t => {
  const { app, command, sandbox, last } = await fixture(t);
  app.pendingScreenshot = 'retained';
  sandbox.uiLog = () => {};
  let calls = 0;
  sandbox.fetch = async (url, options) => {
    calls++;
    assert.ok(url.endsWith('/vlm'));
    assert.equal(JSON.parse(options.body).image_b64,'AQ==');
    return {ok:false};
  };
  await command({type:'send', profileId:'p1', text:'', image:'data:image/png;base64,AQ=='});
  assert.equal(calls,1);
  assert.equal(last('feedback').value,'failed');
  assert.equal(app.pendingScreenshot,'retained');
  assert.equal(app.messages.length,0);
  assert.equal(app.isStreaming,false);
});

test('scheduled PCM drives lips only during playback, with one output and immediate silence', async t => {
  const { app, timers, all, last, command } = await fixture(t);
  const sources = [], outputs = [];
  const ctx = app._audioCtx = Vue.markRaw({
    currentTime: 0, state: 'running', destination: {},
    createBuffer(channels, length, sampleRate) {
      const pcm = new Float32Array(length);
      return { sampleRate, duration: length / sampleRate, getChannelData: () => pcm };
    },
    createBufferSource() {
      const source = { connect(dest) { outputs.push(dest); }, start() {}, stop() {} };
      sources.push(source);
      return source;
    },
  });
  app._ttsWs = Vue.markRaw({ readyState: 1, send() {} });
  const frame = { rate: 16000, data: new Int16Array(3200).fill(4096, 0, 1600).buffer };
  async function queue(profile, preview) {
    const state = app.startVoiceTurn(profile, preview);
    app.queueVoice(state, frame);
    await state.ready;
    return state;
  }
  const tick = time => { ctx.currentTime = time; for (const fn of timers) fn(); };
  const state = await queue();
  assert.deepEqual(outputs, [ctx.destination]);
  tick(0);
  assert.equal(last('voice').level, 0);
  tick(0.05);
  assert.equal(last('voice').level, 0.5);
  assert.equal(last('activity').value, 'speaking');
  const samples = all('voice').length;
  tick(0.07);
  assert.equal(all('voice').length, samples + 1);
  await command({ type: 'sync' });
  assert.equal(last('voice').level, 0.5);
  ctx.state = 'suspended';
  tick(0.08);
  assert.equal(last('activity').value, 'idle');
  assert.equal(last('voice').level, 0);
  ctx.state = 'running';
  tick(0.15);
  assert.equal(last('voice').level, 0);
  state.done = true;
  sources[0].onended();
  assert.equal(last('activity').value, 'idle');
  assert.equal(timers.size, 0);
  await queue('p1', true);
  assert.equal(last('activity').value, 'idle');
  await queue('p2');
  assert.equal(timers.size, 0);
  await queue('p1');
  tick(0.20);
  assert.equal(last('voice').level, 0.5);
  await command({ type: 'settings', settings: { enabled: false } });
  assert.equal(timers.size, 0);
  assert.equal(last('voice').level, 0);
  await command({ type: 'settings', settings: { enabled: true, profiles: { p1: { enabled: true } } } });
  tick(0.21);
  assert.equal(last('voice').level, 0.5);
  app.stopTTSPlayback();
  assert.equal(last('voice').level, 0);
  assert.equal(last('reset').profileId, 'p1');
  assert.equal(timers.size, 0);
  app.ttsEnabled = true;
  app.messages.push({ role: 'assistant', content: '001' });
  app._ttsCache[app.voiceCacheKey('001')] = [frame];
  app.replayTTS(0);
  await app._speechTurn.ready;
  tick(0.25);
  assert.equal(last('voice').level, 0.5);
  sources.at(-1).onended();
  assert.equal(last('voice').level, 0);
  const stale = await queue('p1');
  app.currentSessionId = 'p2';
  app.currentSessionId = 'p1';
  app.queueVoice(stale, frame);
  await stale.ready;
  assert.equal(timers.size, 0);
  assert.ok(all('voice').every(e => e.profileId !== 'p2' || !e.level));
});

test('listening excludes mic probes, and disabled profile settings suppress activity and quick input', async t => {
  const { app, last, command, events } = await fixture(t);
  app.voiceProbe = app.voiceRecording = true;
  await Vue.nextTick();
  assert.equal(last('activity').value, 'idle');
  app.voiceProbe = false;
  await Vue.nextTick();
  assert.equal(last('activity').value, 'listening');
  await command({ type: 'settings', settings: { enabled: true, profiles: { p1: { enabled: false } } } });
  events.length = 0;
  app.voiceRecording = false;
  await Vue.nextTick();
  await command({ type: 'send', profileId: 'p1', text: '100' });
  assert.deepEqual(events, [{ type: 'sent', profileId: 'p1', text: '100', ok: false }]);
});

test('an aborted request cannot emit a late bubble or a second acknowledgement', async t => {
  const { app, command, sandbox, all, last } = await fixture(t);
  let release;
  const response = new Promise(resolve => { release = resolve; });
  sandbox.fetch = () => response;
  const send = command({ type: 'send', profileId: 'p1', text: '100' });
  await Vue.nextTick();
  assert.equal(last('activity').value, 'thinking');
  await app.abortChat();
  const value = new TextEncoder().encode('data: {"token":"200","done":true}\n');
  let done = false;
  release({ ok: true, body: { getReader: () => ({ async read() {
    if (done) return { done };
    done = true;
    return { value };
  } }) } });
  await send;
  assert.equal(all('bubble').length, 0);
  assert.equal(last('reset').profileId, 'p1');
  assert.equal(last('activity').value, 'idle');
  assert.deepEqual(all('sent').map(e => e.ok), [true]);
});
