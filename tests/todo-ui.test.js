const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const jsDir = path.join(__dirname, '../static/js');
const vueContext = vm.createContext({ console });
vm.runInContext(fs.readFileSync(path.join(jsDir, '../libs/vue.global.prod.js'), 'utf8'), vueContext);
const Vue = vueContext.Vue;
const flush = () => new Promise(resolve => setImmediate(resolve));
const response = todos => ({ ok: true, json: async () => ({ todos }) });
const deferred = () => {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
};

function harness(fetchImpl = async () => response([])) {
  let app;
  const sandbox = {
    console, crypto: require('node:crypto').webcrypto, fetch: fetchImpl,
    localStorage: { getItem: () => null, setItem() {} },
    location: { origin: 'http://fixture.test', protocol: 'http:', hostname: 'fixture.test' },
    setInterval: () => 0, clearInterval() {}, setTimeout: () => 0, clearTimeout() {},
    marked: { setOptions() {} }, document: { addEventListener() {} },
    Vue: { createApp(value) { app = value; return { component() {}, mount() {} }; } },
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  for (const file of ['api-paths.js', 'i18n.js', 'agent-ui.js', 'settings.js', 'compose-assist.js', 'app.js']) {
    vm.runInContext(fs.readFileSync(path.join(jsDir, file), 'utf8'), sandbox);
  }
  const model = Vue.reactive(Object.assign({}, ...app.mixins.map(m => m.data()), app.data(), {
    currentSessionId: 'a', currentGroupId: null, locale: 'en',
  }));
  for (const source of [...app.mixins, app]) {
    for (const [name, method] of Object.entries(source.methods || {})) model[name] = method.bind(model);
    for (const [name, getter] of Object.entries(source.computed || {})) {
      Object.defineProperty(model, name, { configurable: true, get: () => getter.call(model) });
    }
  }
  // Register the actual App watchers using Vue, including their flush semantics.
  const stops = Object.entries(app.watch).map(([name, config]) => {
    const handler = typeof config === 'function' ? config : config.handler;
    return Vue.watch(() => model[name], handler.bind(model), typeof config === 'function' ? {} : config);
  });
  model.$nextTick = async callback => { if (callback) callback(); };
  model.refreshTimers = async () => {};
  model.refreshAgentRuns = async () => {};
  model.showToast = () => {};
  return { model, sandbox, dispose: () => stops.forEach(stop => stop()) };
}

test('delayed microphone results stay with the recording view and preserve edits', async () => {
  for (const step of ['switch', 'group', 'return', 'type', 'silence', 'same']) {
    const pending = deferred();
    const { model, sandbox, dispose } = harness(() => pending.promise);
    try {
      Object.assign(sandbox, { FormData, Blob, URLSearchParams });
      model._blobToWav = async () => new Blob(['audio']);
      model.voiceInputResultMode = 'send';
      model.setStatus = () => {};
      const sent = [];
      model.sendMessage = async () => sent.push(model.inputText);
      const result = model._sendAudioToStt({});
      await flush();
      if (step === 'switch' || step === 'return') model.currentSessionId = 'b';
      if (step === 'group') model.currentGroupId = 'team';
      if (step === 'return') model.currentSessionId = 'a';
      if (step !== 'same' && step !== 'return') model.inputText = 'notes';
      pending.resolve({ ok: true, json: async () => ({ text: step === 'silence' ? '' : 'blue' }) });
      await result;
      assert.deepEqual(sent, step === 'same' ? ['blue'] : [], step);
      if (step !== 'same') assert.equal(model.inputText,
        step === 'return' ? '' : step === 'type' ? 'notes blue' : 'notes', step);
    } finally { dispose(); }
  }
});

test('group history and subscription follow the latest visit, even on a return', async () => {
  const reads = [], subscriptions = [];
  const { model, sandbox, dispose } = harness(() => {
    const pending = deferred();
    reads.push(value => pending.resolve({ ok: true, json: async () => ({
      messages: [{ role: 'assistant', content: value }],
    }) }));
    return pending.promise;
  });
  sandbox.requestAnimationFrame = () => {};
  model.setStatus = model.fetchStatus = model.fetchUserActivity = () => {};
  model.subscribeEvents = key => subscriptions.push(key);
  try {
    const visits = ['west', 'east', 'west'].map(group_id => model.switchToGroup({ group_id }));
    for (const i of [2, 0, 1]) { reads[i](String(i)); await visits[i]; }
    assert.equal(model.messages[0].content, '2');
    assert.deepEqual(subscriptions, ['group:west']);
    const pending = model.switchToGroup({ group_id: 'east' });
    model.currentGroupId = null;
    model.currentSessionId = 'a';
    reads[3]('late');
    await pending;
    assert.deepEqual(subscriptions, ['group:west']);
  } finally { dispose(); }
});

test('reconnecting reconciles additions, edits and deletions without sending a draft', async () => {
  const reads = [];
  const { model, sandbox, dispose } = harness(url => {
    const pending = deferred();
    reads.push({ url, finish: messages => pending.resolve({ ok: true, json: async () => ({ messages }) }) });
    return pending.promise;
  });
  sandbox.EventSource = class {
    get [Symbol.toStringTag]() { return 'EventSource'; }
    close() {}
  };
  const handshake = () => model._sseSource.onmessage({ data: JSON.stringify({ type: 'connected' }) });
  const row = (id, content) => ({ role: 'user', id, content, request_id: 'turn-' + id, session_id: 'a' });
  try {
    model.messages = [row(1, 'removed'), row(2, 'old')];
    model.inputText = 'draft';
    model.subscribeEvents('a');
    handshake();
    model._sseSource.onerror();
    handshake();
    assert.equal(reads.length, 1);
    const latest = [row(2, 'edited'), row(3, 'new')];
    model.reconcileChatMessage(row(3, 'new'), true);
    reads[0].finish(latest);
    await flush();
    assert.deepEqual(Array.from(model.messages, m => m.content), ['edited', 'new']);
    assert.equal(model.inputText, 'draft');
    model.currentSessionId = null;
    model.currentGroupId = 'room';
    model.subscribeEvents('group:room');
    handshake();
    model.isStreaming = true;
    handshake();
    assert.equal(reads.length, 1);
    model.isStreaming = false;
    await flush();
    assert.match(reads[1].url, /room/);
    reads[1].finish([row(4, 'group')]);
    await flush();
    assert.equal(model.messages[0].content, 'group');
    assert.equal(model.inputText, 'draft');
  } finally { dispose(); }
});

test('reminder refresh preserves rendered messages until their text or visible history changes', async () => {
  const { model, dispose } = harness();
  try {
    model.messages = [{ role: 'user', content: 'Older' }, { role: 'assistant', content: 'Recent' }];
    model.msgDisplayCount = 1;
    let parses = 0;
    model.renderMarkdown = text => { parses++; return text.toUpperCase(); };
    const rendered = Vue.computed(() => model.displayMessageHtml);
    const first = rendered.value;
    assert.equal(first[0], 'RECENT');
    model.agentWorkspaceOpen = true;
    model.agentFetch = async () => ({ report: null, tasks: [] });
    await model.selectAgentWorkspaceTab('reminders');
    assert.equal(model.dailyReport.loaded, true);
    assert.equal(rendered.value, first);
    assert.equal(parses, 1);
    model.messages[1].content = 'Revised';
    assert.equal(rendered.value[0], 'REVISED');
    model.msgDisplayCount = 2;
    assert.deepEqual(Array.from(rendered.value), ['OLDER', 'REVISED']);
    model.messages = [];
    assert.equal(rendered.value.length, 0);
  } finally { dispose(); }
});

test('chat progress refreshes only the subscribed character without a chat message', async () => {
  const { model, sandbox, dispose } = harness(async () => response([{ id: 'x', done: true }]));
  const sources = [];
  sandbox.EventSource = class {
    constructor() { sources.push(this); Vue.markRaw(this); }
    close() {}
  };
  model.subscribeEvents('a');
  const event = { data: JSON.stringify({ type: 'todos_changed' }) };
  sources[0].onmessage(event);
  await flush();
  assert.equal(model.todos[0].done, true);
  model.todos = [];
  model.subscribeEvents('b');
  sources[0].onmessage(event);
  sources[1].onmessage(event);
  await flush();
  assert.equal(model.todos.length, 0);
  dispose();
});

test('tabs split explicit AI tasks from user and legacy tasks', async () => {
  const { model } = harness(async () => response([
    { id: 'legacy', content: 'Legacy' }, { id: 'u', owner: 'user', content: 'Yours' },
    { id: 'ai', owner: 'ai', content: 'Plan', done: false },
  ]));
  await model.refreshTodos();
  assert.equal(model.todoOwner, 'user');
  assert.deepEqual(Array.from(model.visibleTodos, item => item.id), ['legacy', 'u']);
  model.selectTodoOwner('ai');
  assert.deepEqual(Array.from(model.visibleTodos, item => item.id), ['ai']);
  model.selectTodoOwner('external');
  assert.equal(model.todoOwner, 'ai');
});

test('plans drawer retains REST, owner, draft and stale-profile guards', async () => {
  const calls = [];
  const { model } = harness(async (url, options) => { calls.push({ url, options }); return response([{ id: 'ai', owner: 'ai', source_path: 'notes/plan.md', evidence_path: '../escape' }]); });
  model.refreshAgentWorkspace = async () => {};
  await model.openAgentWorkspace('plans'); await flush();
  assert.equal(model.agentWorkspaceTab, 'plans');
  assert.equal(calls[0].url, 'http://fixture.test/sessions/a/todos');
  model.selectTodoOwner('ai'); model.newTodoText = 'Shared draft';
  model.selectAgentWorkspaceTab('tasks');
  await model.selectAgentWorkspaceTab('plans');
  assert.equal(model.newTodoText, 'Shared draft');
  assert.equal(model.visibleTodos[0].id, 'ai');
  assert.equal(model.todoArtifactPath(model.todos[0], 'evidence_path'), '');
  const oldTodo = model.todos[0];
  model.currentSessionId = 'b'; model.currentSessionId = 'a';
  assert.equal(model.todoArtifactPath(oldTodo, 'source_path'), '');
  model.currentGroupId = 'g';
  const count = calls.length;
  await model.openAgentWorkspace('plans'); await model.refreshTodos(); await model.addTodo();
  assert.equal(calls.length, count);
});

test('successful todo tools refresh Plans only while selected', async () => {
  const { model } = harness(); let refreshes = 0;
  model.agentWorkspaceOpen = true; model.agentWorkspaceTab = 'plans';
  model.refreshTodos = async () => { refreshes++; };
  model.receiveAgentEvent({ run_id: 'r', profile_id: 'a', session_id: 'a', sequence: 1, type: 'tool_result', tool_name: 'todo_add', is_error: false });
  await flush(); assert.equal(refreshes, 1);
  model.selectAgentWorkspaceTab('tasks');
  model.receiveAgentEvent({ run_id: 'r', profile_id: 'a', session_id: 'a', sequence: 2, type: 'tool_result', tool_name: 'todo_add', is_error: false });
  await flush(); assert.equal(refreshes, 1);
});

test('metadata saves share synchronous role invalidation across A-B-A in one tick', async () => {
  const { model } = harness(); const pending = deferred(); let writes = 0;
  model.agentWorkspaceOpen = true; model.agentRunsKnown.a = true;
  model.agentWorkspaceSelected = { path: 'notes/plan.md' };
  model.agentWorkspaceMetadata = { description: 'Before switch', category: 'note', pinned: false };
  model.agentFetch = async (url, options) => { if (options) writes++; return pending.promise; };
  const saving = model.saveAgentWorkspaceMetadata();
  model.currentSessionId = 'b'; model.currentSessionId = 'a';
  pending.resolve({ runs: [] }); await saving;
  assert.equal(writes, 0);
});

test('add snapshots owner at submit and preserves a subsequently edited draft', async () => {
  const calls = [], pending = deferred();
  const { model } = harness(async (url, options) => {
    calls.push({ url, options });
    return options?.method === 'POST' ? pending.promise : response([]);
  });
  model.selectTodoOwner('ai'); model.newTodoText = 'Plan';
  const adding = model.addTodo();
  assert.deepEqual(JSON.parse(calls[0].options.body), { content: 'Plan', owner: 'ai' });
  model.selectTodoOwner('user'); model.newTodoText = 'My next task';
  pending.resolve(response([])); await adding;
  assert.equal(model.newTodoText, 'My next task');
  assert.equal(calls[0].url, 'http://fixture.test/sessions/a/todos');
  await model.addTodo();
  assert.equal(JSON.parse(calls[2].options.body).owner, 'user');
});

test('A-B-A invalidates old loads even before Vue nextTick, including delayed JSON', async () => {
  const oldJson = deferred(); let count = 0;
  const { model } = harness(async () => ++count === 1 ? { ok: true, json: () => oldJson.promise } : response([{ id: 'fresh' }]));
  const oldLoad = model.refreshTodos(); await flush();
  model.currentSessionId = 'b'; model.currentSessionId = 'a';
  await model.refreshTodos();
  oldJson.resolve({ todos: [{ id: 'stale' }] }); await oldLoad;
  assert.deepEqual(Array.from(model.todos, item => item.id), ['fresh']);
});

test('newer load wins when same-view requests complete out of order', async () => {
  const pending = deferred(); let count = 0;
  const { model } = harness(async () => ++count === 1 ? pending.promise : response([{ id: 'new' }]));
  const older = model.refreshTodos(); await model.refreshTodos();
  pending.resolve(response([{ id: 'old' }])); await older;
  assert.equal(model.todos[0].id, 'new');
});

for (const action of ['add', 'toggle', 'delete', 'clear']) {
  test(`stale ${action} completion cannot refresh or clear the new role draft`, async () => {
    const pending = deferred(), calls = [];
    const { model } = harness(async (url, options) => {
      calls.push({ url, options });
      return options ? pending.promise : response([{ id: 'x', owner: 'ai', done: true }]);
    });
    await model.refreshTodos(); model.selectTodoOwner('ai'); model.newTodoText = 'Old';
    const mutation = action === 'add' ? model.addTodo() : action === 'toggle' ? model.toggleTodo('x') :
      action === 'delete' ? model.deleteTodo('x') : model.clearDoneTodos();
    model.currentSessionId = 'b'; model.currentSessionId = 'a';
    model.newTodoText = 'New draft';
    pending.resolve(response([])); await mutation;
    assert.equal(model.newTodoText, 'New draft');
    assert.equal(model.todos.length, 0);
    assert.equal(calls.length, 2, 'stale mutation must not trigger GET in a later view');
    assert.match(calls[1].url, /\/sessions\/a\/todos/);
  });
}

test('clear completed is scoped to the current tab; failed mutations do not refresh', async () => {
  const calls = [];
  const { model } = harness(async (url, options) => {
    calls.push({ url, options });
    return options ? { ok: false, status: 500 } : response([{ id: 'x', owner: 'ai', done: true }]);
  });
  await model.refreshTodos(); model.selectTodoOwner('ai');
  await model.clearDoneTodos(); await model.toggleTodo('x'); await model.deleteTodo('x');
  assert.equal(calls[1].url, 'http://fixture.test/sessions/a/todos?owner=ai');
  assert.equal(calls[1].options.method, 'DELETE');
  assert.equal(calls.length, 4);
  assert.equal(model.todos.length, 1);
});

test('group entry clears task state and every task action is inert in groups', async () => {
  const calls = [];
  const { model } = harness(async (...args) => { calls.push(args); return response([{ id: 'x' }]); });
  await model.openAgentWorkspace('plans'); model.newTodoText = 'Draft'; model.todoOwner = 'ai';
  model.currentGroupId = 'g';
  assert.equal(model.visibleTodos.length, 0);
  assert.equal(model.todos.length, 0);
  assert.equal(model.newTodoText, '');
  assert.equal(model.todoOwner, 'user');
  await model.openAgentWorkspace('plans'); model.newTodoText = 'Blocked';
  await model.refreshTodos(); await model.addTodo(); await model.toggleTodo('x');
  await model.deleteTodo('x'); await model.clearDoneTodos();
  assert.equal(calls.length, 1);
});

test('plan files use the owning profile scoped artifact opener and reject stale or external metadata', async () => {
  const { model } = harness(async () => response([
    { id: 'p', owner: 'ai', source_path: 'notes/plan.md', evidence_path: 'evidence/run.txt', last_run_id: 'r' },
  ]));
  await model.refreshTodos();
  const todo = model.todos[0], opened = [];
  model.openAgentArtifact = artifact => opened.push({ artifact, profile: model.currentSessionId });
  await model.openTodoArtifact(todo, 'source_path'); await model.openTodoArtifact(todo, 'evidence_path');
  assert.deepEqual(opened.map(item => item.artifact.path), ['notes/plan.md', 'evidence/run.txt']);
  assert.ok(opened.every(item => item.profile === 'a' && item.artifact.profile_id === 'a'));
  for (const bad of ['file:///C:/secret', 'https://example.org/x', '/etc/passwd', '../secret', 'C:\\secret']) {
    todo.source_path = bad; await model.openTodoArtifact(todo, 'source_path');
  }
  await model.openTodoArtifact(todo, 'last_run_id');
  todo.source_path = 'notes/plan.md';
  model.currentSessionId = 'b'; await model.openTodoArtifact(todo, 'source_path');
  model.currentSessionId = 'a'; await model.openTodoArtifact(todo, 'source_path');
  assert.equal(opened.length, 2);
});

test('successful own todo tool results refresh an open Plans tab through existing event/poll ingestion', async () => {
  const { model } = harness(); let refreshes = 0;
  model.refreshTodos = async () => { refreshes++; };
  model.agentWorkspaceOpen = true; model.agentWorkspaceTab = 'plans';
  const event = (sequence, extra = {}) => ({ run_id: 'r', profile_id: 'a', session_id: 'a',
    sequence, type: 'tool_result', tool_name: 'mcp__shikigami__todo_add', is_error: false, ...extra });
  model.receiveAgentEvent(event(1)); await flush();
  assert.equal(refreshes, 1);
  model.receiveAgentEvent(event(1)); await flush();
  model.receiveAgentEvent(event(2, { is_error: true }));
  model.receiveAgentEvent(event(3, { is_error: undefined }));
  model.receiveAgentEvent(event(4, { tool_name: 'timer_list' }));
  model.receiveAgentEvent(event(5, { profile_id: 'b', session_id: 'b' })); await flush();
  assert.equal(refreshes, 1);
  model.receiveAgentEvent(event(6, { tool_name: 'todo_complete' })); await flush();
  assert.equal(refreshes, 2);
  model.closeAgentWorkspace();
  model.receiveAgentEvent(event(7)); await flush();
  assert.equal(refreshes, 2);
  model.currentGroupId = 'g'; model.receiveAgentEvent(event(8)); await flush();
  assert.equal(refreshes, 2);
});

test('todo capability defaults off through older load/save responses and respects profile restrictions', async () => {
  const { model } = harness();
  assert.ok(model.agentCapabilities.includes('todo_enabled'));
  assert.equal(model.agentSettingsForm.todo_enabled, false);
  model.agentFetch = async () => ({});
  await model.loadAgentSettings(); assert.equal(model.agentSettingsForm.todo_enabled, false);
  await model.saveAgentSettings({ enabled: true }); assert.equal(model.agentSettingsForm.todo_enabled, false);
  model.profiles = [{ profile_id: 'a', tool_configs: { agent: { todo_enabled: false }, todo: { enabled: false } } }];
  model.selectedProfileId = 'a';
  assert.equal(model.getProfileAgentPermission('todo_enabled'), false);
  assert.equal(model.profiles[0].tool_configs.todo.enabled, false);
  assert.equal(model.t('agentCapability_todo_enabled'), 'Tasks and plans');
});

test('default-user add and existing PATCH/delete contracts refresh after success', async () => {
  const calls = [];
  const { model } = harness(async (url, options) => {
    calls.push({ url, options });
    return response([{ id: 'user', content: 'Mine', done: false }]);
  });
  model.newTodoText = ' Mine ';
  await model.addTodo();
  assert.deepEqual(JSON.parse(calls[0].options.body), { content: 'Mine', owner: 'user' });
  assert.equal(model.newTodoText, '');
  await model.toggleTodo('user');
  assert.equal(calls[2].options.method, 'PATCH');
  assert.deepEqual(JSON.parse(calls[2].options.body), { done: true });
  assert.equal(calls[2].url, 'http://fixture.test/sessions/a/todos/user');
  await model.deleteTodo('user');
  assert.equal(calls[4].options.method, 'DELETE');
  assert.equal(calls.length, 6);
  model.selectTodoOwner('ai');
  await model.toggleTodo('user'); await model.deleteTodo('user');
  assert.equal(calls.length, 6, 'hidden-owner IDs cannot be mutated from this tab');
});

test('clear snapshots each owner, refreshes after success and leaves pending rows untouched locally', async () => {
  const calls = [];
  const { model } = harness(async (url, options) => {
    calls.push({ url, options });
    return response([{ id: 'u', done: true }, { id: 'a', owner: 'ai', done: true }]);
  });
  await model.refreshTodos(); await model.clearDoneTodos();
  model.selectTodoOwner('ai'); await model.clearDoneTodos();
  assert.equal(calls[1].url, 'http://fixture.test/sessions/a/todos?owner=user');
  assert.equal(calls[3].url, 'http://fixture.test/sessions/a/todos?owner=ai');
  assert.equal(calls.length, 5);
});

test('existing poll replays successful own todo results once without refreshing foreign runs', async () => {
  const { model, sandbox } = harness(); let refreshes = 0;
  model.agentWorkspaceOpen = true; model.agentWorkspaceTab = 'plans';
  model.refreshTodos = async () => { refreshes++; };
  const event = { run_id: 'r', profile_id: 'a', session_id: 'a', sequence: 1,
    type: 'tool_result', tool_name: 'todo_update', is_error: false };
  model.agentFetch = async () => ({ runs: [{ ...event, id: 'r', state: 'running', events: [event] }] });
  const poll = sandbox.AgentUIMixin.methods.refreshAgentRuns.bind(model);
  await poll(); await flush(); assert.equal(refreshes, 1);
  await poll(); await flush(); assert.equal(refreshes, 1);
});

test('real artifact opener captures profile before listing and rejects late A-B-A listing', async () => {
  const { model } = harness(async () => response([{ id: 'a', owner: 'ai', source_path: 'notes/plan.md' }]));
  await model.refreshTodos();
  const calls = [], pending = deferred();
  model.agentFetch = url => { calls.push(url); return pending.promise; };
  let previews = 0;
  model.selectAgentWorkspaceFile = async () => { previews++; };
  const opening = model.openTodoArtifact(model.todos[0], 'source_path');
  assert.equal(calls[0], '/api/agent/workspace/files?profile_id=a');
  model.currentSessionId = 'b'; model.agentViewChanged();
  model.currentSessionId = 'a'; model.agentViewChanged();
  pending.resolve({ files: [{ path: 'notes/plan.md' }] }); await opening;
  assert.equal(previews, 0);
  assert.equal(model.agentWorkspaceSelected, null);
});

test('the Plans tab is the single home of the existing todo controls in both locales', () => {
  const { model } = harness();
  const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');
  const sandbox = { window: {} };
  vm.runInNewContext(fs.readFileSync(path.join(jsDir, 'components.js'), 'utf8'), sandbox);
  const component = sandbox.window.SK_COMPONENTS['todo-list'];
  assert.equal((html.match(/<todo-list /g) || []).length, 1);
  assert.match(html, /id="agent-plans-panel"[^>]*>\s*<todo-list [^>]*:todos="visibleTodos"[^>]*@clear="clearDoneTodos"[^>]*@artifact="openTodoArtifact"/);
  assert.equal(model.t('agentWorkspacePlansTab'), 'To-dos & plans');
  model.locale = 'zh';
  assert.equal(model.t('agentWorkspacePlansTab'), '待办与计划');
  assert.match(component.template, /v-for="todo in todos"/);
  assert.match(component.template, /artifactPath\(todo, 'source_path'\)/);
  assert.match(component.template, /artifactPath\(todo, 'evidence_path'\)/);
  for (const locale of ['en', 'zh']) {
    model.locale = locale;
    for (const key of ['todosOwnerUser', 'todosOwnerAi', 'todosSource', 'todosEvidence', 'todosClearDone', 'agentCapability_todo_enabled',
      'agentWorkspacePlansTab', 'agentWorkspaceDescription', 'agentWorkspaceCategory', 'agentWorkspacePinned', 'agentWorkspaceMetadataSave',
      'agentWorkspaceMetadataInvalid', 'agentTool_workspace_describe', 'todosAdd', 'todosDelete',
      ...['note', 'work', 'material', 'other'].map(category => 'agentWorkspaceCategory_' + category)]) {
      assert.notEqual(model.t(key), key);
    }
  }
});

test('shared todo template emits controller actions and guarded source/evidence with the owning row', () => {
  const sandbox = { window: {} };
  vm.runInNewContext(fs.readFileSync(path.join(jsDir, 'components.js'), 'utf8'), sandbox);
  const component = sandbox.window.SK_COMPONENTS['todo-list'];
  const render = Vue.compile(component.template), emitted = [];
  const todo = { id: 'plan', owner: 'ai', content: 'Plan', done: true };
  const tree = render({ t: key => key, owner: 'ai', todos: [todo], draft: '',
    artifactPath: (row, field) => field === 'source_path' ? 'notes/plan.md' : '',
    $emit: (...args) => emitted.push(args) }, []);
  const nodes = [];
  const visit = node => { if (!node || typeof node !== 'object') return; nodes.push(node); if (Array.isArray(node.children)) node.children.forEach(visit); };
  visit(tree);
  const button = label => nodes.find(node => node.type === 'button' && (node.children === label || node.props?.['aria-label'] === label));
  button('todosOwnerUser').props.onClick();
  nodes.find(node => node.type === 'input').props.onInput({ target: { value: 'New draft' } });
  button('todosAdd').props.onClick();
  button('Plan').props.onClick();
  button('todosSource').props.onClick();
  assert.equal(button('todosEvidence'), undefined, 'unsafe/missing evidence stays absent');
  button('todosDelete').props.onClick();
  button('todosClearDone').props.onClick();
  assert.deepEqual(emitted.map(args => Array.from(args)), [
    ['update:owner', 'user'], ['update:draft', 'New draft'], ['add'], ['toggle', 'plan'],
    ['artifact', todo, 'source_path'], ['delete', 'plan'], ['clear'],
  ]);
});

test('todo tool cards localize native and MCP names in both languages', () => {
  const { model } = harness();
  const labels = {
    en: { list: 'List tasks and plans', add: 'Add task or plan', update: 'Update task or plan', delete: 'Delete task or plan' },
    zh: { list: '查看待办与计划', add: '新增待办或计划', update: '更新待办或计划', delete: '删除待办或计划' },
  };
  for (const [locale, actions] of Object.entries(labels)) {
    model.locale = locale;
    for (const [action, label] of Object.entries(actions)) {
      assert.equal(model.agentToolLabel('todo_' + action), label);
      assert.equal(model.agentToolLabel('mcp__shikigami__todo_' + action), label);
    }
  }
});

test('closing Plans before queued tool refresh does not start a request', async () => {
  const calls = [];
  const { model } = harness(async (...args) => { calls.push(args); return response([]); });
  model.agentWorkspaceOpen = true; model.agentWorkspaceTab = 'plans';
  model.receiveAgentEvent({ run_id: 'r', profile_id: 'a', session_id: 'a', sequence: 1,
    type: 'tool_result', tool_name: 'todo_add', is_error: false });
  model.closeAgentWorkspace();
  await flush();
  assert.equal(calls.length, 0);
  assert.equal(model.agentWorkspaceOpen, false);
});

test('closed Plans load cannot overwrite a newer reopened drawer or reopen it', async () => {
  const pending = deferred(); let calls = 0;
  const { model } = harness(async () => ++calls === 1 ? pending.promise : response([{ id: 'current' }]));
  const oldLoad = model.openAgentWorkspace('plans');
  model.closeAgentWorkspace();
  await model.openAgentWorkspace('plans');
  pending.resolve(response([{ id: 'old' }])); await oldLoad;
  assert.equal(model.todos[0].id, 'current');
  model.closeAgentWorkspace(); await flush();
  assert.equal(model.agentWorkspaceOpen, false);
});

test('native call_id-only todo results refresh the visible list after their matching call', async () => {
  for (const toolName of ['todo_add', 'mcp__shikigami__todo_add']) {
    const calls = [];
    const { model } = harness(async url => {
      calls.push(url);
      return response([{ id: 'created', owner: 'ai', content: 'Native plan' }]);
    });
    model.agentWorkspaceOpen = true; model.agentWorkspaceTab = 'plans'; model.selectTodoOwner('ai');
    const binding = { run_id: 'native', profile_id: 'a', session_id: 'a', turn: 'turn-1', step: 1 };
    model.receiveAgentEvent({ ...binding, sequence: 1, type: 'tool_call',
      call_id: 'todo-call', tool_name: toolName, arguments: '{"content":"Native plan"}' });
    await flush(); assert.equal(calls.length, 0);
    // controls.mjs emits call_id/is_error/content, without tool_name.
    const result = { ...binding, sequence: 2, type: 'tool_result', call_id: 'todo-call',
      is_error: false, content: [{ type: 'text', text: '{"ok":true}' }] };
    model.receiveAgentEvent(result); await flush();
    assert.deepEqual(calls, ['http://fixture.test/sessions/a/todos']);
    assert.equal(model.visibleTodos[0].id, 'created');
    model.receiveAgentEvent(result); await flush();
    assert.equal(calls.length, 1, 'duplicate results do not refresh twice');
  }
});

test('persisted native results without tool_name refresh through actual run polling once', async () => {
  const calls = [];
  const { model, sandbox } = harness(async url => {
    calls.push(url); return response([{ id: 'saved', owner: 'ai', content: 'Saved plan' }]);
  });
  model.agentWorkspaceOpen = true; model.agentWorkspaceTab = 'plans'; model.selectTodoOwner('ai');
  const binding = { run_id: 'persisted', profile_id: 'a', session_id: 'a', request_id: 'persisted' };
  const events = [
    { ...binding, sequence: 1, seq: 1, type: 'tool_call', call_id: 'saved-call', tool_name: 'todo_update', arguments: '{}' },
    { ...binding, sequence: 2, seq: 2, type: 'tool_result', call_id: 'saved-call', is_error: false,
      content: [{ type: 'text', text: 'Updated plan' }] },
    { ...binding, sequence: 3, seq: 3, type: 'completed' },
  ];
  const runRequests = [];
  const snapshots = [{ ...binding, id: 'persisted', state: 'completed', events: [...events].reverse() }];
  model.agentFetch = async url => {
    runRequests.push(url);
    return { runs: snapshots };
  };
  const poll = sandbox.AgentUIMixin.methods.refreshAgentRuns.bind(model);
  await poll(); await flush();
  assert.deepEqual(runRequests, ['/api/agent/runs?profile_id=a']);
  assert.equal(calls.length, 1);
  assert.equal(model.visibleTodos[0].id, 'saved');
  await poll(); await flush(); assert.equal(calls.length, 1);
  model.closeAgentWorkspace();
  const closedBinding = { ...binding, run_id: 'closed', request_id: 'closed' };
  snapshots.push({ ...closedBinding, id: 'closed', state: 'completed',
    events: events.map(event => ({ ...event, ...closedBinding })) });
  await poll(); await flush(); assert.equal(calls.length, 1);
});

test('todo result correlation is by prior call_id within its own run, with explicit name only as fallback', async () => {
  const { model } = harness(); let refreshes = 0;
  model.agentWorkspaceOpen = true; model.agentWorkspaceTab = 'plans'; model.refreshTodos = async () => { refreshes++; };
  const binding = { profile_id: 'a', session_id: 'a' };
  const send = (run, sequence, type, extra) => model.receiveAgentEvent({ ...binding, run_id: run, sequence, type, ...extra });
  send('one', 1, 'tool_call', { call_id: 'shared', tool_name: 'todo_add' });
  send('two', 1, 'tool_call', { call_id: 'shared', tool_name: 'timer_list' });
  send('two', 2, 'tool_result', { call_id: 'shared', is_error: false, tool_name: 'todo_add' });
  send('orphan', 1, 'tool_result', { call_id: 'shared', is_error: false });
  send('future', 1, 'tool_result', { call_id: 'future-call', is_error: false });
  send('future', 2, 'tool_call', { call_id: 'future-call', tool_name: 'todo_add' });
  send('one', 2, 'tool_call', { call_id: 'other', tool_name: 'timer_list' });
  await flush(); assert.equal(refreshes, 0);
  send('one', 3, 'tool_result', { call_id: 'shared', is_error: false });
  await flush(); assert.equal(refreshes, 1, 'interleaved timer call does not replace the matching todo call');
  send('one', 4, 'tool_result', { call_id: 'shared', is_error: true });
  await flush(); assert.equal(refreshes, 1);
  send('fallback', 1, 'tool_result', { call_id: 'missing', tool_name: 'todo_delete', is_error: false });
  await flush(); assert.equal(refreshes, 2);
});

test('legacy toolbar preferences cannot restore the removed todo and timer controls', () => {
  const { model, sandbox } = harness();
  sandbox.localStorage.getItem = () => JSON.stringify({ todos: { enabled: true }, timer: { enabled: true }, commands: { enabled: false } });
  model._loadToolbarConfig();
  assert.equal(model.toolbarConfig.commands.enabled, false);
  assert.ok(!('todos' in model.toolbarConfig));
  assert.ok(!('timer' in model.toolbarConfig));
  const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');
  assert.doesNotMatch(html, /toolbarConfig\.(todos|timer)|showTodosPanel|showTimerPanel/);
});
