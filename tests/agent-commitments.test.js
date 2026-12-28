const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const read = file => fs.readFileSync(path.join(__dirname, '../static', file), 'utf8');
const vue = vm.runInNewContext(read('libs/vue.global.prod.js') + ';Vue', { console });
const header = 'X-Memory-Version';
const task = { id: 'item1', title: 'Dyes', instruction: 'Log each batch', topic: 'Samples',
  fields: ['shade', 'count'], status: 'proposed', version: 3, has_file: false };
const active = { ...task, status: 'active', version: 4, has_file: true };
const row = { entry_id: 'row1', version: 2, values: { shade: '<blue>', count: 0 }, source_id: 'event1' };
const reply = (body, status = 200, key = 'generation-A') =>
  Response.json(body, { status, headers: key ? { [header]: key } : {} });
const version = (profile_id = 'a', engine = 'v3', key) =>
  reply({ version: { profile_id, profile_instance: 'instance', engine, epoch: 1, generation: 'g' } }, 200, key);

const settle = () => new Promise(resolve => setImmediate(resolve));
async function openPlans(model) {
  await model.openAgentWorkspace('commitments');
  await settle();
}

function harness(...responses) {
  const calls = [], downloads = [], confirmations = [];
  const context = { getBaseUrl: () => '', Blob, AbortController, setTimeout: fn => fn(),
    URL: { createObjectURL: blob => blob, revokeObjectURL() {} },
    document: { body: { appendChild() {} }, createElement: () => ({
      click() { downloads.push(this.href); }, remove() {},
    }) },
    AppDialog: { ask: (_, text) => context.ask(text) },
    ask(text) { confirmations.push(text); return true; },
    async fetch(url, options = {}) {
      calls.push({ url, ...options });
      return responses.shift();
    },
  };
  context.window = context;
  vm.runInNewContext(read('js/api-paths.js') + '\n' + read('js/i18n.js') + '\n' + read('js/agent-ui.js'), context);
  const mixin = context.AgentUIMixin;
  const model = vue.reactive({ ...mixin.data(), ...mixin.methods, currentSessionId: 'a',
    currentGroupId: '', agentToolsEnabled: false, refreshTodos() {}, refreshAgentRuns() {},
    $nextTick: fn => fn(), t: key => context.LOCALES.en[key] });
  for (const [key, get] of Object.entries(mixin.computed)) {
    Object.defineProperty(model, key, { get: () => get.call(model) });
  }
  const watch = mixin.watch.commitmentsVisible;
  vue.watch(() => model.commitmentsVisible, watch.handler.bind(model), watch);
  return { model, context, calls, downloads, confirmations };
}

test('commitments alone probe the selected profile, without chat tools or any automatic approval', async () => {
  for (const response of [version('a', 'classic'), version('a', 'v2'), version('b'), version('a', 'v3', null)]) {
    const { model, calls } = harness(response);
    await openPlans(model);
    assert.deepEqual(calls.map(c => c.url), ['/memory/a/version']);
    assert.equal(model.commitments?.key || null, null);
  }
  const { model, calls } = harness(reply({ files: [] }), version(), reply({ tasks: [task] }));
  await model.openAgentWorkspace('tasks');
  assert.deepEqual(calls.map(c => c.url), ['/api/agent/workspace/files?profile_id=a']);
  await model.selectAgentWorkspaceTab('commitments');
  await settle();
  assert.deepEqual(calls.slice(1).map(c => c.url), ['/memory/a/version', '/memory/a/v3/commitments']);
  assert.equal(calls[2].headers[header], 'generation-A');
  assert.equal(model.commitments.tasks[0].status, 'proposed');
});

test('reselecting the open tab preserves the draft, leaving discards it even in the same tick', async () => {
  const { model, calls } = harness(version(), reply({ tasks: [] }), version('a', 'v2'));
  await openPlans(model);
  const view = model.commitments;
  view.draft = { title: 'Batch' };
  await model.selectAgentWorkspaceTab('commitments');
  assert.equal(model.commitments, view);
  model.selectAgentWorkspaceTab('tasks');
  model.selectAgentWorkspaceTab('commitments');
  await settle();
  assert.equal(model.commitments.draft, null);
  assert.ok(!model.commitments.key);
  assert.equal(calls.length, 3);
});

test('a stalled list can be refreshed without clearing the last verified rows or accepting a late result', async () => {
  const revoked = { ...active, status: 'revoked', version: active.version + 1 };
  const pending = Promise.withResolvers();
  const { model, calls } = harness(version(), reply({ tasks: [active] }),
    version(), pending.promise, version(), reply({ tasks: [revoked] }));
  await openPlans(model);
  const first = model.refreshCommitments();
  await settle();
  assert.equal(model.commitments.tasks[0].id, active.id);
  assert.equal(model.commitments.busy, true);
  await model.refreshCommitments();
  assert.equal(calls[3].signal.aborted, true);
  pending.resolve(reply({ tasks: [active] }));
  await first;
  assert.equal(model.commitments.tasks[0].status, 'revoked');
  assert.equal(model.commitments.busy, false);
});

test('leaving while waiting for the version cancels the read and does not load old records', async () => {
  const pending = Promise.withResolvers();
  const { model, calls } = harness(pending.promise);
  await openPlans(model);
  model.selectAgentWorkspaceTab('tasks');
  assert.equal(calls[0].signal.aborted, true);
  pending.resolve(version());
  await settle();
  assert.equal(calls.length, 1);
  assert.equal(model.commitments, null);
});

test('a changed version or failed refresh drops the previous records', async () => {
  const pending = Promise.withResolvers();
  const { model } = harness(version(), reply({ tasks: [active] }),
    version('a','v3','generation-B'), pending.promise);
  await openPlans(model);
  const loading = model.refreshCommitments();
  await settle();
  assert.equal(model.commitments.tasks.length, 0);
  pending.resolve(reply({}, 409));
  await loading;
  assert.equal(model.commitments.blocked, true);
  assert.equal(model.commitments.tasks.length, 0);
});

test('a memory rebind invalidates a pending preview even if the session id stays the same', async () => {
  const late = Promise.withResolvers();
  const { model, calls } = harness(version(), reply({ tasks: [active] }), late.promise,
    version('a', 'v3', 'generation-B'), reply({ tasks: [] }, 200, 'generation-B'));
  await openPlans(model);
  const view = model.commitments;
  const preview = model.commitmentAction(view, 'preview', view.tasks[0]);
  await model.invalidateCommitmentView({ detail: { profileId: 'b' } });
  assert.equal(calls.length, 3);
  await model.invalidateCommitmentView({ detail: { profileId: 'a' } });
  late.resolve(reply({ task: active, rows: [row] }));
  await preview;
  assert.equal(model.commitments.key, 'generation-B');
  assert.equal(model.commitments.preview, null);
  assert.equal(model.commitments.tasks.length, 0);
});

test('new protected log requires explicit approval of its scope, and sends only those fields', async () => {
  const { model, context, calls, confirmations } = harness(version(), reply({ tasks: [] }), reply(active));
  await openPlans(model);
  const view = model.commitments;
  view.draft = { ...task, fields: 'shade， count', path: 'ignored' };
  const confirm = context.ask;
  context.ask = () => false;
  await model.commitmentAction(view, 'create');
  assert.equal(calls.length, 2);
  context.ask = confirm;
  await model.commitmentAction(view, 'create');
  assert.match(confirmations[0], /JSON/);
  assert.match(confirmations[0], /shade.*count/);
  assert.equal(calls[2].url, '/memory/a/v3/commitments');
  assert.equal(calls[2].method, 'POST');
  assert.equal(calls[2].headers[header], 'generation-A');
  const { title, topic, instruction, fields } = task;
  assert.deepEqual(JSON.parse(calls[2].body), { title, topic, instruction, fields });
  assert.equal(view.tasks[0].status, 'active');
  assert.equal(view.draft, null);
});

test('proposal, pause, resume and final revocation bind each displayed revision', async () => {
  const { model, calls, confirmations } = harness(version(), reply({ tasks: [task] }), reply(active),
    reply({ ...task, status: 'paused', version: 5 }), reply({ ...active, version: 6 }),
    reply({ ...task, status: 'revoked', version: 7 }));
  await openPlans(model);
  const view = model.commitments;
  const original = view.tasks[0];
  await model.commitmentAction(view, 'preview', original);
  for (const [i, action] of ['approve', 'pause', 'resume', 'revoke'].entries()) {
    await model.commitmentAction(view, action, view.tasks[0]);
    const call = calls.at(-1);
    assert.equal(call.url, '/memory/a/v3/commitments/item1/' + action);
    assert.equal(call.headers[header], 'generation-A');
    assert.deepEqual(JSON.parse(call.body), { version: 3 + i });
  }
  assert.match(confirmations[0], /JSON/);
  assert.equal(view.tasks[0].status, 'revoked');
  await model.commitmentAction(view, 'approve', original);
  await model.commitmentAction(view, 'resume', view.tasks[0]);
  assert.equal(calls.length, 6);
});

test('preview and JSON download use matching verified rows, including after revocation', async () => {
  const revoked = { ...active, status: 'revoked' };
  const log = { task: revoked, rows: [row] };
  const { model, calls, downloads } = harness(version(), reply({ tasks: [revoked] }), reply(log), reply(log));
  await openPlans(model);
  const view = model.commitments;
  await model.commitmentAction(view, 'preview', view.tasks[0]);
  assert.equal(view.preview.rows[0].values.count, 0);
  await model.commitmentAction(view, 'export', view.tasks[0]);
  assert.deepEqual(calls.slice(2).map(c => c.url), ['preview', 'export'].map(a => '/memory/a/v3/commitments/item1/' + a));
  assert.ok(calls.slice(2).every(c => c.headers[header] === 'generation-A' && !c.body));
  assert.deepEqual(JSON.parse(await downloads[0].text()), log);
});

test('wrong task revision or conflict clears preview and blocks retry until explicit refresh', async () => {
  for (const response of [reply({ task, rows: [row] }), reply({ detail: 'stale' }, 409),
    reply({ task: active, rows: [row] }, 200, null), reply({ task: active, rows: [row] }, 200, 'generation-B')]) {
    const { model, downloads, calls } = harness(version(), reply({ tasks: [active] }), response);
    await openPlans(model);
    const view = model.commitments;
    view.preview = { task: active, rows: [row] };
    await model.commitmentAction(view, 'export', view.tasks[0]);
    assert.equal(view.preview, null);
    assert.equal(view.error, 'commitmentConflict');
    await model.commitmentAction(view, 'pause', view.tasks[0]);
    assert.equal(calls.length, 3);
    assert.equal(downloads.length, 0);
  }
});

test('declining a proposal never enables reads of a nonexistent file', async () => {
  const { model, calls } = harness(version(), reply({ tasks: [task] }),
    reply({ ...task, version: 4, status: 'revoked' }));
  await openPlans(model);
  const view = model.commitments;
  await model.commitmentAction(view, 'revoke', view.tasks[0]);
  await model.commitmentAction(view, 'preview', view.tasks[0]);
  assert.equal(calls.length, 3);
  assert.equal(view.tasks[0].has_file, false);
});

test('a stale approval dialog cannot apply to the next generation of the same profile', async () => {
  const { model, context, calls } = harness(version(), reply({ tasks: [task] }),
    version('a', 'v3', 'generation-B'), reply({ tasks: [task] }, 200, 'generation-B'));
  await openPlans(model);
  const view = model.commitments;
  context.ask = () => { model.refreshCommitments(); return true; };
  await model.commitmentAction(view, 'approve', view.tasks[0]);
  await settle();
  assert.equal(model.commitments.key, 'generation-B');
  assert.ok(!calls.some(c => c.method === 'POST'));
});

test('invalid fields and a mismatched write receipt cannot show a new authorization', async () => {
  const { model, calls } = harness(version(), reply({ tasks: [] }), reply(task));
  await openPlans(model);
  const view = model.commitments;
  view.draft = { ...task, fields: 'shade,shade' };
  await model.commitmentAction(view, 'create');
  assert.equal(view.error, 'commitmentInvalid');
  assert.equal(calls.length, 2);
  view.draft.fields = 'shade,count';
  await model.commitmentAction(view, 'create');
  assert.equal(view.error, 'commitmentConflict');
  assert.ok(view.blocked);
  assert.equal(view.tasks.length, 0);
});

test('late export or write failure cannot affect a reopened view or download into another session', async () => {
  for (const action of ['export', 'pause']) {
    const pending = Promise.withResolvers();
    const { model, calls, downloads } = harness(version(), reply({ tasks: [active] }), pending.promise,
      version('b', 'v3', 'generation-B'), reply({ tasks: [] }, 200, 'generation-B'));
    await openPlans(model);
    const old = model.commitments;
    const work = model.commitmentAction(old, action, old.tasks[0]);
    await model.commitmentAction(old, action, old.tasks[0]);
    model.closeAgentWorkspace({ restoreFocus: false });
    model.currentSessionId = 'b';
    await openPlans(model);
    if (action === 'export') pending.resolve(reply({ task: active, rows: [row] }));
    else pending.reject(new Error('old'));
    await work;
    await model.commitmentAction(old, 'pause', old.tasks[0]);
    assert.equal(calls.length, 5);
    assert.equal(downloads.length, 0);
    assert.equal(model.commitments.key, 'generation-B');
    assert.equal(model.commitments.error, '');
    assert.equal(model.commitments.tasks.length, 0);
  }
});

const source = { path: 'samples/batches.csv', title: task.title, topic: task.topic, instruction: task.instruction };
const impact = { ...source, format: 'csv', size: 70, fields: task.fields, row_count: 2,
  versions_count: 3, version: 'file-rev', sha256: 'c'.repeat(64), preview_token: 'single-use',
  impacts: ['remove_workspace_file', 'archive_versions', 'end_pinned_access', 'protect_original', 'authorize_append_and_correction'] };
const imported = { ...active, imported: true };
async function importForm(...responses) {
  const files = [source.path, 'data.JSON', 'notes.txt', 'journal.md', 'skip.bin', '../unsafe.csv', '/path.json'].map(path => ({ path }));
  const h = harness(version(), reply({ tasks: [] }), reply({ files }), ...responses);
  await openPlans(h.model);
  const view = h.model.commitments;
  assert.equal(typeof h.model.startCommitmentImport, 'function');
  await h.model.startCommitmentImport(view);
  Object.assign(view.draft, source);
  return { ...h, view };
}

test('text files require model preview and show the proposed rows before authorization', async () => {
  const path = 'journal.md';
  const rows = [{ amount: 0 }, { amount: 3 }];
  const { model, calls, view } = await importForm(reply({ ...impact, path, format: 'md', rows }));
  view.draft.path = path;
  assert.equal(calls.length, 3);
  await model.previewCommitmentImport(view);
  assert.equal(calls[3].url, '/memory/a/v3/commitments/import/interpret');
  assert.deepEqual(view.draft.impact.rows, rows);
  assert.equal(calls.length, 4);
  assert.equal(view.tasks.length, 0);
});

test('only inventory logs are offered, preview never writes, one explicit confirmation consumes its token', async () => {
  const { model, calls, view } = await importForm(reply(impact), reply(imported), reply({ files: [] }),
    version(), reply({ tasks: [imported] }));
  assert.equal(calls[2].url, '/api/agent/workspace/files?profile_id=a');
  assert.deepEqual(Array.from(view.draft.files), [source.path, 'data.JSON', 'notes.txt', 'journal.md']);
  view.draft.path = 'unknown.csv';
  await model.previewCommitmentImport(view);
  await model.commitmentAction(view, 'create');
  assert.equal(calls.length, 3);
  view.draft.path = source.path;
  await model.previewCommitmentImport(view);
  const preview = view.draft.impact;
  assert.deepEqual(JSON.parse(calls[3].body), source);
  assert.equal(calls[3].url, '/memory/a/v3/commitments/import/preview');
  assert.equal(calls.length, 4);
  assert.equal(preview.sha256, impact.sha256);
  assert.equal(preview.versions_count, 3);
  assert.equal(view.tasks.length, 0);
  model.agentWorkspaceSelected = { path: source.path };
  model.agentWorkspaceText = 'cached';
  await Promise.all([model.confirmCommitmentImport(view, preview), model.confirmCommitmentImport(view, preview)]);
  assert.equal(calls[4].url, '/memory/a/v3/commitments/import/confirm');
  assert.deepEqual(JSON.parse(calls[4].body), { preview_token: impact.preview_token, confirm: true });
  assert.ok(calls.slice(3, 5).every(c => c.method === 'POST' && c.headers[header] === 'generation-A'));
  assert.equal(calls.filter(c => c.method === 'POST').length, 2);
  assert.equal(model.agentWorkspaceSelected, null);
  assert.equal(model.agentWorkspaceText, '');
  assert.equal(model.commitments.tasks[0].imported, true);
  assert.equal(model.commitments.draft, null);
});

test('wrong path, missing version, incomplete impact or a stale engine cannot be confirmed', async () => {
  for (const response of [reply({ ...impact, path: 'data.JSON' }), reply({ ...impact, version: '' }),
    reply({ ...impact, fields: [] }), reply({ ...impact, impacts: [...impact.impacts, 'unknown'] }),
    reply(impact, 200, 'generation-B'), reply({}, 422)]) {
    const { model, view, calls } = await importForm(response);
    await model.previewCommitmentImport(view);
    assert.ok(view.error);
    assert.equal(view.draft.impact, null);
    await model.confirmCommitmentImport(view, impact);
    assert.equal(calls.length, 4);
  }
});

test('cancel, changed scope or profile switch invalidates the exact preview before any write', async () => {
  for (const action of ['cancel', 'edit', 'switch']) {
    const { model, view, calls } = await importForm(reply(impact));
    await model.previewCommitmentImport(view);
    const preview = view.draft.impact;
    if (action === 'cancel') view.draft = null;
    if (action === 'edit') view.draft.title = 'Another';
    if (action === 'switch') model.currentSessionId = 'b';
    await model.confirmCommitmentImport(view, preview);
    assert.equal(calls.length, 4);
  }
});

test('conflict or lost confirmation never retries, removes the original locally or falls back to create', async () => {
  for (const response of [reply({}, 409), reply({}, 403), reply({}, 500), reply({ ...imported, fields: ['other'] })]) {
    const { model, view, calls } = await importForm(reply(impact), response);
    model.agentWorkspaceFiles = [{ path: source.path }];
    await model.previewCommitmentImport(view);
    const preview = view.draft.impact;
    await model.confirmCommitmentImport(view, preview);
    assert.ok(view.error);
    assert.equal(view.draft.impact, null);
    assert.equal(view.tasks.length, 0);
    await model.confirmCommitmentImport(view, preview);
    assert.equal(calls.length, 5);
    assert.equal(model.agentWorkspaceFiles[0].path, source.path);
  }
});

test('late import receipts and errors cannot refresh another profile or clear its file preview', async () => {
  for (const response of [reply(imported), reply({}, 409)]) {
    const pending = Promise.withResolvers();
    const { model, view, calls } = await importForm(reply(impact), pending.promise,
      version('b', 'v3', 'generation-B'), reply({ tasks: [] }, 200, 'generation-B'));
    await model.previewCommitmentImport(view);
    const work = model.confirmCommitmentImport(view, view.draft.impact);
    model.closeAgentWorkspace({ restoreFocus: false });
    model.currentSessionId = 'b';
    await openPlans(model);
    model.agentWorkspaceSelected = { path: source.path };
    model.agentWorkspaceText = 'current';
    pending.resolve(response);
    await work;
    assert.equal(calls.length, 7);
    assert.equal(model.commitments.key, 'generation-B');
    assert.equal(model.commitments.error, '');
    assert.equal(model.agentWorkspaceText, 'current');
  }
});

test('revoked imported logs download original bytes separately from the structured export', async () => {
  const bytes = Uint8Array.from([239, 187, 191, 65, 13, 10]);
  const response = new Response(bytes, { headers: { [header]: 'generation-A',
    'Content-Disposition': 'attachment; filename="original.csv"' } });
  const { model, calls, downloads } = harness(version(), reply({ tasks: [active,
    { ...imported, id: 'item2', status: 'revoked' }] }), response);
  await openPlans(model);
  const view = model.commitments;
  await model.commitmentAction(view, 'original', view.tasks[0]);
  await model.commitmentAction(view, 'original', view.tasks[1]);
  assert.equal(calls.length, 3);
  assert.equal(calls[2].url, '/memory/a/v3/commitments/item2/original');
  assert.equal(calls[2].headers[header], 'generation-A');
  assert.deepEqual(new Uint8Array(await downloads[0].arrayBuffer()), bytes);
});

test('plans use localized controls and escaped read-only values', () => {
  const html = read('index.html').split('id="agent-commitments-panel"')[1].split('id="agent-reminders-panel"')[0];
  assert.ok(html.includes('agent-commitments'));
  for (const name of ['startCommitmentImport', 'previewCommitmentImport', 'confirmCommitmentImport',
    'row_count', 'versions_count', 'sha256', 'commitmentImportImpact', 'commitmentOriginal']) assert.ok(html.includes(name), name);
  assert.ok(html.includes('row.values') && !html.includes('v-html'));
  const { context } = harness();
  const keys = [...(html + read('js/agent-ui.js')).matchAll(/'(commitment[A-Z]\w*)'/g)].map(m => m[1]);
  for (const key of [...keys.filter(k => k !== 'commitmentStatus_'),
    ...['proposed', 'active', 'paused', 'revoked'].map(s => 'commitmentStatus_' + s)]) {
    assert.ok(context.LOCALES.en[key] && context.LOCALES.zh[key], key);
  }
});
