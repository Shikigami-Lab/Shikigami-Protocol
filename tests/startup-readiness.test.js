'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { EventEmitter } = require('node:events');

const main = fs.readFileSync(path.join(__dirname, '../main.js'), 'utf8');
const section = (from, to) => {
  const begin = main.indexOf(from);
  const end = main.indexOf(to, begin);
  assert.ok(begin >= 0 && end > begin);
  return main.slice(begin, end);
};

test('startup leaves an existing listener alone and releases its own probe', async () => {
  const host = '127.0.0.1';
  const listener = require('node:net').createServer();
  await new Promise(resolve => listener.listen(0, host, resolve));
  const { port } = listener.address();
  const probe = vm.runInNewContext(section('function checkServerPort(', '// ─────────────────── Python server')
    + 'checkServerPort', { require });
  try {
    await assert.rejects(probe(host, port), { code: 'EADDRINUSE' });
    assert.equal(listener.listening, true);
  } finally {
    await new Promise(resolve => listener.close(resolve));
  }
  await probe(host, port);
  await probe(host, port);
});

// Exercise the actual readiness probe and its caller with a virtual clock.
async function launch({ readyAt = Infinity, exitAt, stall = false, status = 200 }) {
  let now = 0;
  const timers = new Map();
  const windows = [], failures = [];
  const context = {
    process: { uptime: () => now / 1000 }, serverStartedAt: 0, isQuitting: false,
    serverProcess: {}, serverExited: false, serverExitDetail: '', SERVER_URL: 'http://localhost',
    console: { log() {}, error() {} }, setSplashProgress() {}, closeSplashWindow() {},
    reportServerUnreachable: (first, exited) => failures.push({first, exited}),
    createWindow: () => windows.push(now), createTray() {},
    setTimeout(fn, ms) { const handle = {}; timers.set(handle, {at:now + ms, fn}); return handle; },
    clearTimeout(handle) { timers.delete(handle); },
    http: { get(url, onResponse) {
      assert.equal(url, 'http://localhost/sessions');
      const req = new EventEmitter();
      req.destroy = () => context.setTimeout(() => req.emit('error', Error('late reset')), 1);
      if (!stall) context.setTimeout(() => {
        if (now < readyAt) req.emit('error', Error('refused'));
        else onResponse({ statusCode: status, resume() {} });
      }, 1);
      return req;
    } },
  };
  if (exitAt != null) context.setTimeout(() => { context.serverExited = true; }, exitAt);
  const boot = vm.runInNewContext(
    section('const POLL_INTERVAL', 'let mainWindow') +
    section('function serverReady()', 'function killServer()') +
    '(async () => { try { ' + section('await serverReady();', '  createTray();') + ' })()', context);
  let done = false;
  boot.then(() => { done = true; }, () => { done = true; });
  for (let i = 0; i < 3000 && !done; i++) {
    const next = [...timers.entries()].sort((a,b) => a[1].at - b[1].at)[0];
    if (next) {
      timers.delete(next[0]);
      now = next[1].at;
      next[1].fn();
    }
    await new Promise(resolve => setImmediate(resolve));
    if (!next && !timers.size) break;
  }
  assert.ok(done, 'startup did not terminate');
  await boot;
  return { windows, failures, now };
}

test('a slow service gets no main window until sessions returns 200', async () => {
  const { windows, failures } = await launch({ readyAt: 65000 });
  assert.equal(windows.length, 1);
  assert.ok(windows[0] >= 65000 && windows[0] < 66000, String(windows));
  assert.deepEqual(failures, []);
});

test('fast startup does not incur an extra polling interval', async () => {
  assert.deepEqual((await launch({readyAt:0})).windows, [1]);
});

test('startup reports a dead backend without navigating to an error page', async () => {
  const result = await launch({exitAt:1000});
  assert.deepEqual(result.windows, []);
  assert.deepEqual(result.failures, [{first:true, exited:true}]);
  assert.ok(result.now < 2000);
});

test('a stalled socket and a service returning 503 both have a bounded wait', async () => {
  for (const options of [{stall:true}, {readyAt:0, status:503}]) {
    const result = await launch(options);
    assert.deepEqual(result.windows, []);
    assert.deepEqual(result.failures, [{first:true, exited:false}]);
    assert.equal(result.now, 300000);
  }
});

test('launcher preference is opt-in, keeps unrelated settings and reports a failed save', async t => {
  const os = require('node:os');
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'wizard-pref-'));
  t.after(() => fs.rmSync(root, { recursive:true, force:true }));
  fs.mkdirSync(path.join(root, 'config'));
  const file = path.join(root, 'config', 'ui_prefs.json');
  const prefs = {locale:'en',theme:'warm',show_startup_launcher:true};
  fs.writeFileSync(file, JSON.stringify(prefs));
  let proceed, closed = false;
  const sender = {mainFrame:{}};
  const context = {
    ipcMain:{handle:(_event, callback)=>{proceed = callback;}},
    fs, path, process:{pid:42}, getAppRoot:()=>root, wizardUserLaunched:false, wizardFlowResolve:null,
    setupWizardWindow:{webContents:sender, isDestroyed:()=>false, close:()=>{closed = true;}},
  };
  vm.runInNewContext(section("ipcMain.handle('setup-wizard:proceed'", "ipcMain.handle('setup-wizard:pick-stt-model'"), context);
  const event = {sender,senderFrame:sender.mainFrame};
  assert.equal((await proceed({...event,senderFrame:{}},true)).ok,false);
  assert.equal((await proceed(event,false)).ok,true);
  assert.deepEqual(JSON.parse(fs.readFileSync(file)),prefs);
  assert.equal((await proceed(event,true)).ok,true);
  assert.deepEqual(JSON.parse(fs.readFileSync(file)),{...prefs,show_startup_launcher:false});
  closed = false;
  fs.writeFileSync(file,'invalid');
  assert.equal((await proceed(event,true)).ok,false);
  assert.equal(closed,false);
  assert.equal(fs.readFileSync(file,'utf8'),'invalid');
});
