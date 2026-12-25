const test = require('node:test');
const assert = require('node:assert/strict');
const { randomUUID, webcrypto } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { inspect } = require('node:util');

// Run the shipped renderer methods with captured console and fetch, no network.
function harness() {
  const marker = 'fixture-' + randomUUID();
  const output = [], debug = [], chats = [];
  const console = {};
  for (const level of ['debug', 'warn', 'error', 'info', 'log']) {
    console[level] = (...args) => output.push([level, ...args]);
  }
  let app;
  const sandbox = vm.createContext({
    console, AbortController, TextDecoder, URLSearchParams, crypto: webcrypto,
    location: { origin: 'https://ui.invalid', protocol: 'https:' },
    document: { addEventListener() {} }, marked: { setOptions() {} },
    AgentUIMixin: {}, ComposeAssistMixin: {},
    Vue: { createApp(value) { app = value; return { mount() {} }; } },
    async fetch(url, options) {
      const route = new URL(url).pathname;
      if (route === '/debug/ui_log') {
        debug.push({ url, options });
        return { ok: true };
      }
      if (route === '/vlm' && !sandbox.failImage) {
        return { ok: true, json: async () => ({ description: marker }) };
      }
      if (route === '/chat') {
        chats.push(JSON.parse(options.body));
        return { ok: true, body: { getReader: () => ({ read: async () => ({ done: true }) }) } };
      }
      if (route === '/settings/tts/config') return { ok: false, status: 500, statusText: marker };
      throw new Error(marker);
    },
  });
  sandbox.window = sandbox;
  for (const file of ['api-paths.js', 'settings.js', 'app.js']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js', file), 'utf8'), sandbox);
  }
  const model = {
    ...app.mixins[0].methods, ...app.methods,
    currentSessionId: 'p1', messages: [], inputText: 'sample', pendingScreenshot: 'data:,AA==',
    agentPendingChatReplies: {}, agentChatIsVisible: () => true, preserveChatReply() {},
    _now: () => 0, setStatus() {}, $nextTick() {}, scrollToBottom() {},
    workspaceProfileContext: () => ({ profile: 'p1' }), workspaceProfileIsCurrent: () => true,
    newTodoText: marker,
  };
  function check() {
    // Error.message and stack are non-enumerable, so JSON alone would miss console leaks.
    const leaked = [];
    if (inspect(output, { depth: null }).includes(marker)) leaked.push('console');
    if (JSON.stringify(debug).includes(marker)) leaked.push('debug request');
    assert.deepEqual(leaked, []);
    for (const { url, options } of debug) {
      assert.equal(url, 'https://ui.invalid/debug/ui_log');
      assert.equal(options.method, 'POST');
      assert.equal(options.referrerPolicy, 'no-referrer');
      const { prefix, level, msg, data } = JSON.parse(options.body);
      assert.deepEqual(data, {});
      assert.deepEqual(JSON.parse(options.body), { prefix, level, msg, data });
      assert.ok(output.some(([kind, label, action]) =>
        kind === level && label === '[' + prefix + ']' && action === msg));
    }
  }
  return { marker, sandbox, model, output, debug, chats, check };
}

test('image descriptions stay in chat and out of both diagnostic outputs', async () => {
  const { model, chats, marker, debug, check } = harness();
  await model.sendMessage();
  assert.ok(chats[0].message.includes(marker));
  assert.equal(debug.length, 2);
  check();
});

test('image and todo failures log fixed actions and preserve fallback behavior', async () => {
  const { model, sandbox, chats, debug, check } = harness();
  sandbox.failImage = true;
  await model.sendMessage();
  await model.addTodo();
  assert.equal(chats[0].message, 'sample');
  assert.deepEqual(debug.map(r => JSON.parse(r.options.body).level), ['debug', 'debug', 'warn']);
  check();
});

test('group, portrait, evolution and TTS failures never print errors or server text', async () => {
  const { model, sandbox, debug, output, check } = harness();
  const fetch = sandbox.fetch;
  const historyRequests = [];
  sandbox.fetch = async (url, options) => {
    const route = new URL(url).pathname;
    if (route === '/profiles/p1/user_portrait') {
      return Response.json({ ok: true }, { headers: { 'X-Memory-Version': 'fixture-version' } });
    }
    if (route === '/profiles/p1/user_portrait/changelog') {
      historyRequests.push(options?.headers?.['X-Memory-Version']);
    }
    return fetch(url, options);
  };
  const notifications = [];
  Object.assign(model, {
    selectedProfileId: 'p1', userPortraitHistoryGeneration: 0, userPortraitShowChangelog: false,
    showToastKey: (...args) => notifications.push(args),
  });
  await model.loadGroups();
  await model.loadUserPortrait('p1');
  await model.toggleUserPortraitChangelog();
  assert.deepEqual(historyRequests, ['fixture-version']);
  assert.deepEqual(notifications, [['uiPortraitFailed', 'error']]);
  assert.ok(output.some(([level, message]) =>
    level === 'error' && message === '[settings] loadUserPortraitChangelog failed'));
  await model.loadPersonaEvolution('p1');
  await model.loadTTSConfig();
  assert.equal(output.length, 4);
  assert.equal(debug.length, 0);
  check();
});

test('screen, microphone, audio and upload errors emit only known actions', async () => {
  const { model, sandbox, marker, debug, check } = harness();
  const fail = async () => { throw new Error(marker); };
  sandbox.navigator = { mediaDevices: { getDisplayMedia: fail, getUserMedia: fail } };
  Object.assign(model, {
    _setCaptureErrorStatus() {}, voicePrefs: { interrupt: true }, voiceConstraints: () => ({}),
    _blobToWav: fail, sttConfig: {}, showToastKey() {},
  });
  await model.toggleScreenCapture();
  await model._startBargeInMonitor();
  await model._sendAudioToStt({});
  model._screenStream = {};
  model._grabFrameFromStream = async () => 'AA==';
  await model._sendHeartbeatScreenshot();
  assert.deepEqual(debug.map(r => JSON.parse(r.options.body).msg), [
    'screen capture failed', 'barge-in monitor failed (mic permission?)', 'wav convert failed',
    'browser screenshot captured', 'screenshot upload error',
  ]);
  check();
});

test('unknown event fields and extra objects cannot enter the diagnostic sinks', () => {
  const { sandbox, output, debug, marker, check } = harness();
  sandbox.uiLog(marker, 'description received');
  sandbox.uiWarn('todos', marker);
  sandbox.uiLog('VLM', 'description received', { payload: marker, toString: () => assert.fail('coerced extra') });
  sandbox.uiWarn('todos', 'addTodo error', new Error(marker));
  check();
  assert.equal(debug.length, 2);
  assert.equal(output.length, 2);
});
