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
