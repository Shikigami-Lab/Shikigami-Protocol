const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const helper = path.join(__dirname, '../static/js/agent-ui.js');
const api = fs.existsSync(helper) ? require(helper) : {};
// Use the shipped Vue runtime for proxy regressions; no DOM or server is needed.
const vueSandbox = vm.createContext({ console });
vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/libs/vue.global.prod.js'), 'utf8'), vueSandbox);
const realVue = vueSandbox.Vue;
const event = (sequence, type = 'status', extra = {}) => ({
  run_id: 'r1', profile_id: 'p1', session_id: 'p1', sequence, type, status: 'running', ...extra,
});

test('task lifecycle helper is available', () => assert.equal(typeof api.reduceEvent, 'function'));

const flushViewSync = () => new Promise(resolve => setImmediate(resolve));

test('agent view mount syncs a restored group silently and polling skips acknowledged values', async () => {
  const calls = [];
  const { model, sandbox } = harness(async (url, options) => {
    calls.push({ url, method: options.method, body: JSON.parse(options.body) });
    return { ok: true, json: async () => ({ ok: true }) };
  });
  let poll;
  sandbox.setInterval = callback => { poll = callback; return 1; };
  model.currentSessionId = null; model.currentGroupId = 'stored-group';
  model.statusText = 'Group ready';
  model.receiveAgentEvent(event(1, 'started', { origin: 'reflection' }));
  const runs = model.agentRuns;
  sandbox.AgentUIMixin.mounted.call(model);
  await flushViewSync();
  assert.deepEqual(calls, [{ url: 'http://fixture.test/api/agent/view', method: 'POST', body: { group_chat: true } }]);
  poll(); poll();
  await flushViewSync();
  assert.equal(calls.length, 1);
  assert.equal(model.agentRuns, runs, 'view synchronization must not cancel existing tasks');
  assert.equal(model.statusText, 'Group ready');
  assert.equal(model.messages.length, 0);
  assert.equal(model.spoken.length, 0);
  sandbox.AgentUIMixin.unmounted.call(model);
});

test('agent view sends single-chat mount and session changes through the same contract', async () => {
  const calls = [];
  const { model, sandbox } = harness(async (_url, options) => {
    calls.push(JSON.parse(options.body).group_chat);
    return { ok: true, json: async () => ({ ok: true }) };
  });
  sandbox.AgentUIMixin.mounted.call(model);
  await flushViewSync();
  model.currentSessionId = 'p2';
  sandbox.AgentUIMixin.watch.currentSessionId.call(model);
  await flushViewSync();
  assert.deepEqual(calls, [false, false]);
  sandbox.AgentUIMixin.unmounted.call(model);
});

test('agent view honors persisted group selection before asynchronous restoration and clears an invalid saved group on polling', async () => {
  const calls = [];
  let savedGroup = 'saved-group', poll;
  const { model, sandbox } = harness(async (_url, options) => {
    calls.push(JSON.parse(options.body).group_chat);
    return { ok: true, json: async () => ({ ok: true }) };
  });
  sandbox.localStorage.getItem = key => key === 'currentGroupId' ? savedGroup : null;
  sandbox.setInterval = callback => { poll = callback; return 1; };
  model.currentSessionId = null;
  sandbox.AgentUIMixin.mounted.call(model);
  await flushViewSync();
  assert.deepEqual(calls, [true], 'mount must sync saved group before app.js restores it');
  model.currentSessionId = 'p1';
  sandbox.AgentUIMixin.watch.currentSessionId.call(model);
  await flushViewSync();
  assert.deepEqual(calls, [true, true], 'loading the backend profile must not unblock admissions during group restoration');
  savedGroup = null; // app.js removed a saved group which no longer exists
  poll();
  await flushViewSync();
  assert.deepEqual(calls, [true, true, false]);
  sandbox.AgentUIMixin.unmounted.call(model);
});

test('agent view serializes group-to-single changes behind the old request', async () => {
  const calls = [], pending = [];
  let serverGroup = false;
  const { model, sandbox } = harness(async (_url, options) => {
    const value = JSON.parse(options.body).group_chat;
    calls.push(value);
    await new Promise(resolve => pending.push(resolve));
    serverGroup = value;
    return { ok: true, json: async () => ({ ok: true }) };
  }, { reactive: true });
  model.currentGroupId = 'g1';
  sandbox.AgentUIMixin.watch.currentGroupId.call(model);
  model.currentGroupId = null; model.currentSessionId = 'p2';
  sandbox.AgentUIMixin.watch.currentGroupId.call(model);
  sandbox.AgentUIMixin.watch.currentSessionId.call(model);
  assert.deepEqual(calls, [true]);
  pending.shift()();
  await flushViewSync();
  assert.deepEqual(calls, [true, false]);
  assert.equal(serverGroup, true);
  pending.shift()();
  await flushViewSync();
  assert.equal(serverGroup, false);
});

test('agent view skips superseded pending groups and ignores a stale successful value', async () => {
  const calls = [], pending = [];
  const { model, sandbox } = harness(async (_url, options) => {
    calls.push(JSON.parse(options.body).group_chat);
    await new Promise(resolve => pending.push(resolve));
    return { ok: true, json: async () => ({ ok: true }) };
  });
  sandbox.AgentUIMixin.mounted.call(model); // single-chat request remains in flight
  model.currentGroupId = 'g1';
  sandbox.AgentUIMixin.watch.currentGroupId.call(model);
  model.currentGroupId = null;
  sandbox.AgentUIMixin.watch.currentGroupId.call(model);
  pending.shift()();
  await flushViewSync();
  assert.deepEqual(calls, [false], 'the obsolete pending group value must never be sent');
  model.currentGroupId = 'g2';
  sandbox.AgentUIMixin.watch.currentGroupId.call(model);
  assert.deepEqual(calls, [false, true]);
  pending.shift()();
  await flushViewSync();
  sandbox.AgentUIMixin.unmounted.call(model);
});

test('agent view failures stay silent and retry only on polling or a view change', async () => {
  for (const failure of ['network', 'http']) {
    const calls = [];
    let fail = true, poll;
    const { model, sandbox } = harness(async (_url, options) => {
      calls.push(JSON.parse(options.body).group_chat);
      if (fail && failure === 'network') throw new Error('offline');
      return { ok: !fail, status: 503, json: async () => fail ? { detail: 'unavailable' } : { ok: true } };
    });
    model.currentGroupId = 'g1'; model.statusText = 'Group ready';
    sandbox.setInterval = callback => { poll = callback; return 1; };
    sandbox.AgentUIMixin.mounted.call(model);
    await flushViewSync(); await flushViewSync();
    assert.deepEqual(calls, [true], 'failure must not spin retries');
    poll();
    await flushViewSync();
    assert.deepEqual(calls, [true, true]);
    fail = false;
    model.currentGroupId = null;
    sandbox.AgentUIMixin.watch.currentGroupId.call(model);
    await flushViewSync();
    assert.deepEqual(calls, [true, true, false]);
    poll();
    await flushViewSync();
    assert.equal(calls.length, 3);
    assert.equal(model.statusText, 'Group ready');
    assert.equal(model.agentRunErrors.p1, undefined);
    sandbox.AgentUIMixin.unmounted.call(model);
  }
});

test('agent view retries the latest value after an uncertain failed stale request', async () => {
  const calls = [];
  let rejectGroup;
  const { model, sandbox } = harness(async (_url, options) => {
    const value = JSON.parse(options.body).group_chat;
    calls.push(value);
    if (value) await new Promise((_resolve, reject) => { rejectGroup = reject; });
    return { ok: true, json: async () => ({ ok: true }) };
  });
  sandbox.AgentUIMixin.mounted.call(model);
  await flushViewSync(); // confirmed single chat
  model.currentGroupId = 'g1';
  sandbox.AgentUIMixin.watch.currentGroupId.call(model);
  model.currentGroupId = null;
  sandbox.AgentUIMixin.watch.currentGroupId.call(model);
  rejectGroup(new Error('response lost after server applied group view'));
  await flushViewSync();
  assert.deepEqual(calls, [false, true, false], 'old single-chat acknowledgement cannot survive an uncertain group request');
  sandbox.AgentUIMixin.unmounted.call(model);
});

test('agent view unmount prevents late responses from sending queued updates', async () => {
  const calls = [];
  let finish;
  const { model, sandbox } = harness(async (_url, options) => {
    calls.push(JSON.parse(options.body).group_chat);
    await new Promise(resolve => { finish = resolve; });
    return { ok: true, json: async () => ({ ok: true }) };
  });
  sandbox.AgentUIMixin.mounted.call(model);
  model.currentGroupId = 'g1';
  sandbox.AgentUIMixin.watch.currentGroupId.call(model);
  sandbox.AgentUIMixin.unmounted.call(model);
  finish();
  await flushViewSync();
  assert.deepEqual(calls, [false]);
});

test('reflection snapshots stay in the drawer without message ownership or continuation', async () => {
  const { model, sandbox } = harness();
  model.messages = [{ id: 10, role: 'user', session_id: 'p1' },
    { id: 11, role: 'assistant', session_id: 'p1', agent_run_id: 'r1' }];
  model.agentFetch = async () => ({ runs: [{ id: 'r1', profile_id: 'p1', session_id: 'p1',
    origin: 'reflection', state: 'completed', user_message_id: 10, assistant_message_id: 11,
    events: [event(1, 'started'), event(2, 'completed')] }] });
  await sandbox.AgentUIMixin.methods.refreshAgentRuns.call(model);
  const run = model.currentAgentRuns[0];
  assert.ok(run, 'even a reflection task with no tool calls is visible');
  assert.equal(run.origin, 'reflection');
  assert.match(model.agentRunLabel(run), /Reflection/);
  assert.equal(model.agentMessageOwner(run), null);
  assert.equal(model.messageAgentRuns(model.messages[1]).length, 0);
  assert.equal(model.agentCanContinueRun(run), false);
  model.selectAgentContinuation(run);
  model.continueAgentMessage({ ...model.messages[1], generation_status: 'completed' });
  assert.equal(model.agentContinueRunId, '');
  assert.equal(model.messages.length, 2);
  assert.equal(model.spoken.length, 0);
});

test('reflection event origin survives later events and never binds to a user stream', () => {
  const { model } = harness();
  const context = { sessionId: 'p1', viewVersion: 0, requestId: 'client' };
  model.agentChatContext = context; model.isStreaming = true; model.statusText = 'User reply';
  model.receiveAgentEvent(event(1, 'started', { origin: 'reflection', request_id: 'client' }), context);
  model.receiveAgentEvent(event(2, 'completed'));
  const run = Object.values(model.agentRuns)[0];
  assert.equal(run.origin, 'reflection');
  assert.equal(context.runKey, undefined);
  assert.equal(model.agentRunIsAttached(run), false);
  assert.equal(model.statusText, 'User reply');
});

test('proactive topic research has a task label in both locales', () => {
  const { model } = harness();
  const run = { origin: 'proactive', state: 'completed' };
  for (const [locale, label] of [['zh', '主动找话题'], ['en', 'Proactive topic research']]) {
    model.locale = locale;
    assert.equal(model.agentRunLabel(run), label + ' · ' + model.agentStateLabel(run));
  }
});

test('continuation waits for a confirmed user origin before passing a task to chat', () => {
  const { model } = harness();
  const run = { id: 'r1', profile_id: 'p1', session_id: 'p1', state: 'completed' };
  const message = { agent_run_id: 'r1', session_id: 'p1', generation_status: 'completed' };
  model.agentRuns = { [api.keyOf(run)]: run };
  model.selectAgentContinuation(run); model.continueAgentMessage(message);
  assert.equal(model.agentCanContinueRun(run), false);
  assert.equal(model.agentContinueRunId, '');
  model.agentRuns[api.keyOf(run)] = { ...run, origin: 'user' };
  model.continueAgentMessage(message);
  assert.equal(model.agentContinueRunId, 'r1');
});

test('late reflection polling remains scoped after profile and group switches', async () => {
  let resolve;
  const { model, sandbox } = harness();
  model.agentFetch = () => new Promise(r => { resolve = r; });
  const polling = sandbox.AgentUIMixin.methods.refreshAgentRuns.call(model);
  model.currentSessionId = 'p2'; model.currentGroupId = 'g1'; model.agentViewChanged();
  model.messages = [{ role: 'user', content: 'Group chat', session_id: 'group:g1' }];
  model.statusText = 'Group ready';
  resolve({ runs: [{ id: 'r1', profile_id: 'p1', session_id: 'p1', origin: 'reflection',
    state: 'approval_requested', events: [event(1, 'approval_requested', { approval_id: 'a1' })] }] });
  await polling;
  assert.equal(model.currentAgentRuns.length, 0);
  assert.equal(model.agentActiveTaskCount, 0);
  assert.equal(model.agentOwnTaskActive, false);
  assert.equal(model.messages.length, 1);
  assert.equal(model.statusText, 'Group ready');
  assert.equal(model.spoken.length, 0);
  model.currentGroupId = null;
  assert.equal(model.currentAgentRuns.length, 0);
  model.currentSessionId = 'p1';
  assert.equal(model.currentAgentRuns[0].origin, 'reflection');
  assert.equal(model.currentAgentRuns[0].approval.approval_id, 'a1');
});

test('autonomy settings default off with contract defaults, including older responses', async () => {
  const { model } = harness();
  for (const form of [model.agentSettingsForm]) {
    assert.equal(form.autonomy_enabled, false);
    assert.equal(form.autonomy_interval_seconds, 900);
    assert.equal(form.autonomy_max_requests_per_hour, 12);
  }
  model.agentFetch = async () => ({ enabled: true });
  await model.loadAgentSettings();
  assert.equal(model.agentSettingsForm.autonomy_enabled, false);
  assert.equal(model.agentSettingsForm.autonomy_interval_seconds, 900);
  assert.equal(model.agentSettingsForm.autonomy_max_requests_per_hour, 12);
});

test('model settings load and persist the tool preset through agent settings', async () => {
  const { model } = harness();
  const calls = [];
  model.agentFetch = async (url, options) => {
    calls.push({ url, options });
    if (options?.method === 'PATCH') return JSON.parse(options.body);
    if (url === '/api/agent/status') return { model: 'small-model' };
    return { model_preset: 'existing' };
  };
  await model.loadAgentSettings(false, false);
  assert.deepEqual(calls.map(call => call.url), ['/api/agent/settings']);
  assert.equal(model.agentSettingsForm.model_preset, 'existing');
  await model.saveAgentSettings({ model_preset: 'small' });
  assert.deepEqual(JSON.parse(calls[1].options.body), { model_preset: 'small' });
  assert.equal(model.agentSettingsForm.model_preset, 'small');
  await model.saveAgentSettings({ model_preset: '' });
  assert.equal(model.agentSettingsForm.model_preset, '');
});

test('autonomy validates integer ranges without making requests and saves valid limits', async () => {
  const { model } = harness();
  model.activeTab = 'tools';
  model.agentSettingsLoaded = true;
  const calls = [];
  model.agentFetch = async (url, options) => {
    calls.push({ url, options });
    return options ? JSON.parse(options.body) : {};
  };
  for (const patch of [{ autonomy_interval_seconds: 59 }, { autonomy_interval_seconds: 86401 },
    { autonomy_interval_seconds: 60.5 }, { autonomy_interval_seconds: '900' },
    { autonomy_max_requests_per_hour: 0 }, { autonomy_max_requests_per_hour: 129 },
    { autonomy_max_requests_per_hour: NaN }, { autonomy_enabled: 'true' }]) {
    await model.saveAgentSettings(patch);
    assert.equal(calls.length, 0);
    assert.ok(model.agentSettingsError);
  }
  for (const [interval, cap] of [[60, 1], [86400, 128]]) {
    const patch = { autonomy_enabled: true, autonomy_interval_seconds: interval, autonomy_max_requests_per_hour: cap };
    await model.saveAgentSettings(patch);
    assert.deepEqual(JSON.parse(calls.at(-2).options.body), patch);
    assert.equal(model.agentSettingsForm.autonomy_max_requests_per_hour, cap);
  }
});

test('character autonomy inherits when unset and PATCH stays profile scoped', async () => {
  const calls = [];
  const { model } = harness(async (url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return { ok: true, json: async () => ({ ok: true }) };
  });
  model.profiles = [{ profile_id: 'p1', tool_configs: { agent: { autonomy_enabled: true } } },
    { profile_id: 'p2', tool_configs: { agent: {} } }];
  model.selectedProfileId = 'p1';
  assert.equal(model.getProfileAgentPermission('autonomy_enabled'), true);
  model.selectedProfileId = 'p2';
  assert.equal(model.getProfileAgentPermission('autonomy_enabled'), null);
  model.loadProfiles = model.loadToolsConfig = async () => {};
  await model.saveToolConfig('agent', { autonomy_enabled: true }, 'p2');
  assert.match(calls[0].url, /\/p2\/tool_configs$/);
  assert.deepEqual(calls[0].body, { tool_id: 'agent', config: { autonomy_enabled: true } });
});

test('background use remains dormant until the new autonomy choice is explicit', () => {
  const {model} = harness();
  model.selectedProfileId = 'p1';
  model.agentSavedSettings = {enabled:false, autonomy_enabled:true};
  model.profiles = [{profile_id:'p1',tool_configs:{agent:{}}}];
  assert.equal(model.profileAgentPermissionSummary('autonomy_enabled'), model.t('agentAutonomyNeedsTools'));
  model.agentSavedSettings.autonomy_independent = true;
  assert.match(model.profileAgentPermissionSummary('autonomy_enabled'), new RegExp(model.t('optOn')));
  model.profiles[0].tool_configs.agent.autonomy_enabled = false;
  assert.match(model.profileAgentPermissionSummary('autonomy_enabled'), new RegExp(model.t('optOff')));
  const html = fs.readFileSync(path.join(__dirname,'../static/index.html'),'utf8');
  assert.match(html,/saveAgentSettings\(\{autonomy_enabled: \$event, autonomy_independent: \$event\}/);
});

test('profile permission truth table preserves overrides independently of global defaults', () => {
  const { model } = harness();
  model.selectedProfileId = 'p1';
  assert.ok(!model.agentCapabilities.includes('screen_enabled'));
  Object.assign(model.reflectionForm, { vlm_enabled: true, vlm_for_reflection: true });
  const keys = ['enabled', 'autonomy_enabled', ...model.agentCapabilities];
  assert.equal(keys.length, 11);
  assert.ok(!keys.includes("screen_enabled"));
  assert.ok(keys.includes("memory_write_enabled"));
  assert.ok(keys.includes('skills_enabled') && keys.includes('projects_enabled'));
  assert.ok(keys.includes('memory_enabled'));
  for (const globalDefault of [false, true]) {
    Object.assign(model.agentSettingsForm, Object.fromEntries(keys.map(key => [key, globalDefault])));
    for (const key of keys) {
      for (const value of [undefined, null, true, false]) {
        model.profiles = [{ profile_id: 'p1', tool_configs: { agent: value === undefined ? {} : { [key]: value } } }];
        assert.equal(model.getProfileAgentPermission(key), value ?? null,
          `${key}: default=${globalDefault}, override=${value}`);
      }
    }
  }
});

test('profile permission getter inherits for absent profile/config and never coerces invalid values', () => {
  const { model } = harness();
  model.selectedProfileId = 'p1';
  for (const profiles of [[], [{ profile_id: 'p2' }], [{ profile_id: 'p1' }],
    [{ profile_id: 'p1', tool_configs: {} }], [{ profile_id: 'p1', tool_configs: { agent: null } }]]) {
    model.profiles = profiles;
    for (const key of ['enabled', 'autonomy_enabled', ...model.agentCapabilities]) {
      assert.equal(model.getProfileAgentPermission(key), null);
    }
  }
  for (const value of ['true', 'false', 0, 1]) {
    model.profiles = [{ profile_id: 'p1', tool_configs: { agent: { enabled: value } } }];
    assert.equal(model.getProfileAgentPermission('enabled'), null);
  }
});

test('saving inherit PATCHes null for each permission and reloads it without changing sibling permissions', async () => {
  const calls = [];
  const profile = { profile_id: 'p1', tool_configs: { agent: {} } };
  const { model } = harness(async (url, options) => {
    calls.push({ url, options });
    if (options?.method === 'PATCH') {
      const body = JSON.parse(options.body);
      assert.equal(body.tool_id, 'agent');
      Object.assign(profile.tool_configs.agent, body.config);
      return { ok: true, json: async () => ({ ok: true }) };
    }
    return { ok: true, json: async () => ({ profiles: [JSON.parse(JSON.stringify(profile))] }) };
  });
  model.selectedProfileId = 'p1';
  const keys = ['enabled', 'autonomy_enabled', ...model.agentCapabilities];
  model.loadToolsConfig = async pid => assert.equal(pid, 'p1');
  for (const key of keys) {
    profile.tool_configs.agent = Object.fromEntries(keys.map(k => [k, true]));
    model.profiles = [JSON.parse(JSON.stringify(profile))];
    await model.saveToolConfig('agent', { [key]: null }, model.selectedProfileId);
    const patch = calls.at(-2);
    assert.equal(patch.url, 'http://fixture.test/api/profiles/p1/tool_configs');
    assert.deepEqual(JSON.parse(patch.options.body), { tool_id: 'agent', config: { [key]: null } });
    assert.equal(model.getProfileAgentPermission(key), null);
    for (const other of keys.filter(k => k !== key)) assert.equal(model.getProfileAgentPermission(other), true);
    assert.equal(model.toolsSaving.agent, false);
  }
});

test('persona template reuses labeled tri-toggles and only locks for saving or no profile', () => {
  const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');
  const card = html.slice(html.indexOf('<div v-if="profileSubTab === \'tools\'"'))
    .split('<div v-if="toolsLoading"')[0];
  const rows = [...card.matchAll(/<fieldset\b[^>]*class="param-row"[^>]*>([\s\S]*?)<\/fieldset>/g)];
  assert.equal(rows.length, 4, 'two masters, one capability loop and the timer row');
  for (const row of rows.slice(0, 3)) {
    assert.match(row[0], /:disabled="toolsSaving.agent \|\| !selectedProfileId"/);
    assert.match(row[1], /class="param-label"/);
    assert.match(row[1], /<tri-toggle\s+:model-value="getProfileAgentPermission\(/);
    assert.match(row[1], /@update:model-value="saveToolConfig\('agent',/);
    assert.match(row[1], /selectedProfileId\)"/);
    assert.doesNotMatch(row[0], /agentSettingsForm|agentSettingsBusy|agentSettingsLoaded|:disabled="[^"]*getProfileAgentPermission/);
  }
  assert.match(rows[0][1], /t\('agentProfileToolsEnable'\)/);
  assert.match(rows[1][1], /t\('agentAutonomyProfileEnable'\)/);
  assert.match(rows[2][0], /v-for="capability in agentCapabilities"/);
  assert.match(rows[2][1], /t\('agentCapability_' \+ capability\)/);
  // timer row shares the same labeled tri-toggle pattern
  assert.match(rows[3][0], /v-for="tool in agentCapableTimerTools"/);
  assert.match(rows[3][0], /:disabled="toolsSaving.timer \|\| !selectedProfileId"/);
  assert.match(rows[3][1], /t\('agentTimerPermission'\)/);
  assert.match(rows[3][1], /<tri-toggle\s+:model-value="getProfileToolEnabledOverride\(/);
  assert.match(rows[3][1], /saveToolConfig\(tool.tool_id, \{enabled: \$event\}, selectedProfileId\)/);
  assert.doesNotMatch(card, /<toggle-row[^>]*getProfileAgentPermission/);
  assert.doesNotMatch(card, /<toggle-row[^>]*timer/);
});

test('both locales describe global defaults, explicit overrides and shared caps', () => {
  const { model } = harness();
  for (const locale of ['en', 'zh']) {
    model.locale = locale;
    const defaults = locale === 'en' ? /default/i : /默认/;
    for (const key of ['agentEnable', 'agentAutonomyEnable', 'agentDefaultLabel', 'agentEnableHint',
      'agentAutonomyHint', 'agentCapabilityHint', 'agentProfileHint', 'agentProfileNativeHint']) {
      assert.match(model.t(key), defaults, key);
    }
    for (const key of ['agentEnableHint', 'agentAutonomyHint', 'agentCapabilityHint', 'agentProfileHint', 'agentProfileNativeHint']) {
      assert.match(model.t(key), locale === 'en' ? /overrid/i : /覆盖/, key);
      assert.match(model.t(key), locale === 'en' ? /even.*off/i : /即使.*关闭/, key);
    }
    assert.match(model.t('agentAutonomyProfileHint'), locale === 'en' ? /effective tool/i : /工具.*实际生效/);
    for (const key of ['agentLimitsHint', 'agentAutonomyBudgetHint']) {
      assert.match(model.t(key), locale === 'en' ? /shared/i : /共用/);
    }
    assert.doesNotMatch(model.t('agentCapabilityHint') + model.t('agentProfileHint') + model.t('agentProfileNativeHint'),
      /only restrict|must also be enabled globally|只能限制|全局 AI 工具及对应能力也需开启/);
  }
  const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');
  assert.match(html, /:label="t\('agentDefaultLabel'\) \+ t\('agentCapability_' \+ capability\)"/);
});

test('rendered persona controls show raw states and emit on/off/inherit even with defaults and tools off', () => {
  const { model } = harness();
  const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');
  const card = html.slice(html.indexOf('<div v-if="profileSubTab === \'tools\'"'))
    .split('<div v-if="toolsLoading"')[0];
  const rows = [...card.matchAll(/<fieldset\b[^>]*class="param-row"[^>]*>[\s\S]*?<\/fieldset>/g)].map(row => row[0]).join('');
  assert.ok(rows, 'permission rows must use native disabled fieldsets');
  const components = { window: {} };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../static/js/components.js'), 'utf8'), components);
  const node = (type, text = '') => ({ type, text, props: {}, children: [] });
  const renderer = realVue.createRenderer({
    createElement: type => node(type), createText: text => node('#text', text), createComment: text => node('#comment', text),
    setText: (el, text) => { el.text = text; }, setElementText: (el, text) => { el.text = text; },
    patchProp: (el, key, _old, value) => { el.props[key] = value; },
    insert: (el, parent) => { parent.children.push(el); }, remove() {}, parentNode() {}, nextSibling() {},
  });
  model.selectedProfileId = 'p1';
  const keys = ['enabled', 'autonomy_enabled', ...model.agentCapabilities];
  const saves = [];
  model.saveToolConfig = (...args) => saves.push(args);
  for (const globalDefault of [false, true]) {
    Object.assign(model.agentSettingsForm, Object.fromEntries(keys.map(key => [key, globalDefault])));
    for (const value of [undefined, null, true, false]) {
      model.profiles = [{ profile_id: 'p1', tool_configs: { agent: value === undefined ? {} : Object.fromEntries(keys.map(key => [key, value])) } }];
      for (const lock of ['none', 'saving', 'no-profile']) {
        model.toolsSaving.agent = lock === 'saving';
        model.selectedProfileId = lock === 'no-profile' ? '' : 'p1';
        const root = node('root');
        const app = renderer.createApp({ render: realVue.compile(`<div>${rows}</div>`), setup: () => model });
        app.component('tri-toggle', components.window.SK_COMPONENTS['tri-toggle']);
        app.provide('gt', key => model.t(key));
        app.mount(root);
        const descendants = el => [el, ...el.children.flatMap(descendants)];
        const fieldsets = descendants(root).filter(el => el.type === 'fieldset');
        assert.equal(fieldsets.length, keys.length);
        fieldsets.forEach((fieldset, index) => {
          assert.equal(Boolean(fieldset.props.disabled), lock !== 'none');
          const buttons = descendants(fieldset).filter(el => el.type === 'button');
          assert.equal(buttons.length, 3, 'reuse the existing three-button layout');
          const raw = lock === 'no-profile' ? null : value ?? null;
          assert.deepEqual(buttons.map(button => button.props.class.includes('active')), [raw === null, raw === true, raw === false]);
          if (lock === 'none') buttons.forEach((button, i) => {
            button.props.onClick();
            const patch = { [keys[index]]: [null, true, false][i] };
            if (keys[index] === 'autonomy_enabled') patch.autonomy_independent = [null,true,false][i];
            assert.deepEqual(JSON.parse(JSON.stringify(saves.at(-1))), ['agent', patch, 'p1']);
          });
        });
        app.unmount();
      }
    }
  }
});

test('older profile list cannot overwrite newly loaded character permissions', async () => {
  const pending = [];
  const { model } = harness(() => new Promise(resolve => pending.push(resolve)));
  model.selectedProfileId = 'p1';
  const first = model.loadProfiles();
  model.selectedProfileId = 'p2';
  const second = model.loadProfiles();
  pending[1]({ ok: true, json: async () => ({ profiles: [{ profile_id: 'p2', tool_configs: { agent: { autonomy_enabled: false } } }] }) });
  await second;
  pending[0]({ ok: true, json: async () => ({ profiles: [{ profile_id: 'p2', tool_configs: { agent: { autonomy_enabled: true } } }] }) });
  await first;
  assert.equal(model.getProfileAgentPermission('autonomy_enabled'), false);
});

test('profile list started before a switch is ignored even without another list request', async () => {
  let resolve;
  const { model } = harness(() => new Promise(r => { resolve = r; }));
  model.selectedProfileId = 'p1';
  const loading = model.loadProfiles();
  model.selectedProfileId = 'p2';
  model.profiles = [{ profile_id: 'p2', tool_configs: { agent: { autonomy_enabled: false } } }];
  resolve({ ok: true, json: async () => ({ profiles: [] }) });
  await loading;
  assert.equal(model.profiles.length, 1);
});

test('settings selection invalidates pending profile and tool loads across A-B-A', async () => {
  const pending = [];
  const { model } = harness(() => new Promise(resolve => pending.push(resolve)));
  model.selectedProfileId = 'p1'; model.activeTab = 'profiles'; model.profiles = [];
  model.loadTrendStatus = model.loadWeatherStatus = async () => {};
  const profiles = model.loadProfiles(), tools = model.loadToolsConfig('p1');
  model.selectProfile('p2'); model.selectProfile('p1');
  model.profiles = [{ profile_id: 'p1', tool_configs: { agent: { autonomy_enabled: false } } }];
  model.toolsList = [{ tool_id: 'current' }];
  pending[0]({ ok: true, json: async () => ({ profiles: [] }) });
  pending[1]({ ok: true, json: async () => ({ tools: [{ tool_id: 'stale' }] }) });
  await Promise.all([profiles, tools]);
  assert.equal(model.profiles.length, 1);
  assert.equal(model.toolsList[0].tool_id, 'current');
});

test('group send remains on the group endpoint without autonomous task continuation or tools', async () => {
  const calls = [];
  const { model } = harness(async (url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return streamResponse([{ agent_event: event(1, 'started', { origin: 'reflection' }) }, { done: true }]);
  });
  model.currentGroupId = 'g1'; model.agentContinueRunId = 'autonomous-task';
  model.agentSettingsForm.autonomy_enabled = true;
  await model.sendMessage();
  assert.equal(calls.length, 1);
  assert.match(calls[0].url, /\/groups\/g1\/chat$/);
  const body = calls[0].body;
  assert.deepEqual(Object.keys(body).sort(), ['client_id', 'message', 'request_id']);
  assert.match(body.request_id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i);
  assert.equal(model.messages[0].request_id, body.request_id);
  for (const key of ['continue_run_id', 'tools', 'tool_choice', 'include_tool_capability', 'include_workspace_catalog']) {
    assert.equal(key in body, false);
  }
  assert.equal(Object.keys(model.agentRuns).length, 0);
  assert.equal(model.currentAgentRuns.length, 0);
});

test('group discard_partial drops only the revoked reply and clears its sender', async () => {
  const { model } = harness(async () => streamResponse([
    { sender: 'p1', token: 'saved' },
    { sender: 'p1', done: true, message_id: 8 },
    { sender: 'p2', token: 'unfinished' },
    { done: true, cancelled: true, discard_partial: true },
  ]), { reactive: true });
  model.currentGroupId = 'g1';
  await model.sendMessage();
  assert.deepEqual(Array.from(model.messages, m => m.content), ['hello', 'saved']);
  assert.equal(model.messages[1].id, 8);
  assert.equal(model.streamingText, '');
  assert.equal(model.groupChatStreamingSender, '');
  assert.equal(model.isStreaming, false);
  assert.equal(model._groupChatAbortController, null);
});

test('leaving a streaming group releases the composer before a late read settles', async () => {
  for (const reopen of [false, true]) {
    const pending = [];
    const { model } = harness(async (url, options) => {
      const index = pending.length;
      const request = { signal: options.signal };
      pending.push(request);
      const prefix = streamResponse([{ sender: 'p1', token: index ? 'new' : 'old' }]).body.getReader();
      let first = true;
      return { ok: true, body: { getReader: () => ({ read() {
        if (first) { first = false; return prefix.read(); }
        // Simulate a read that was queued before abort and resolves afterwards.
        if (request.finish) return Promise.resolve({ done: true });
        return new Promise(resolve => {
          request.finish = () => resolve(streamResponse([
            { done: true, sender: 'p1', message_id: 9 }, { done: true },
          ]).body.getReader().read());
        });
      } }) } };
    }, { reactive: true });
    model.currentGroupId = 'g1';
    model.currentSessionId = null;
    model.loadSessions = async () => { model.currentSessionId = 'p1'; };
    model.loadHistory = model.loadGroupHistory = async () => {};
    model.subscribeEvents = model.fetchStatus = () => {};
    const old = model.sendMessage();
    await flushViewSync();
    assert.equal(model.streamingText, 'old');
    await model.leaveGroupChat();
    assert.equal(pending[0].signal.aborted, true);
    assert.equal(model.isStreaming, false);
    assert.equal(model.groupChatStreamingSender, '');
    assert.equal(model._groupChatAbortController, null);
    if (reopen) await model.switchToGroup({ group_id: 'g1' });
    model.inputText = 'next';
    const next = model.sendMessage();
    await flushViewSync();
    assert.equal(model.streamingText, 'new');
    pending[0].finish();
    await old;
    assert.equal(pending.length, 2, 'no receipt lookup for the abandoned stream');
    assert.equal(model.isStreaming, true);
    assert.equal(model.streamingText, 'new');
    assert.equal(pending[1].signal.aborted, false);
    assert.equal((reopen ? model._groupChatAbortController : model._chatAbortController).signal, pending[1].signal);
    pending[1].finish();
    await next;
    assert.equal(model.isStreaming, false);
    assert.deepEqual(Array.from(model.messages, m => m.content), ['next', 'new']);
  }
});

test('leaving a streaming group cancels image preparation before the group POST', async () => {
  let finish, signal;
  const calls = [];
  const { model } = harness((url, options) => {
    calls.push(url);
    if (!url.endsWith('/vlm')) return streamResponse([{ done: true }]);
    signal = options.signal;
    return new Promise(resolve => { finish = () => resolve({ ok: true, json: async () => ({ description: 'image' }) }); });
  });
  model.currentGroupId = 'g1';
  model.currentSessionId = null;
  model.pendingScreenshot = 'data:image/png;base64,AA==';
  model.loadSessions = model.loadGroupHistory = async () => {};
  model.subscribeEvents = () => {};
  const old = model.sendMessage();
  await flushViewSync();
  await model.leaveGroupChat();
  assert.equal(signal?.aborted, true);
  assert.equal(model.isStreaming, false);
  await model.switchToGroup({ group_id: 'g1' });
  finish();
  await old;
  assert.equal(calls.length, 1);
});

test('late group receipt history cannot replace the reopened group', async () => {
  let releaseHistory, historySignal;
  const { model } = harness(async (url, options) => {
    if (url.includes('/history?')) {
      if (releaseHistory) return { ok: true, json: async () => ({ messages: [{ role: 'assistant', content: 'current' }] }) };
      historySignal = options?.signal;
      return { ok: true, json: () => new Promise(resolve => {
        releaseHistory = () => resolve({ messages: [{ role: 'assistant', content: 'stale' }] });
      }) };
    }
    const body = JSON.parse(options.body);
    if (!body.replay_only) return streamResponse([{ token: 'prefix' }]);
    const receipt = { request_id: body.request_id, turn_id: 'turn', turn_status: 'completed',
      message_id: 7, replay: true, done: true };
    return { ok: true, text: async () => 'data: ' + JSON.stringify(receipt) + '\n\n' };
  });
  model.currentGroupId = 'g1';
  model.currentSessionId = null;
  model.loadSessions = async () => {};
  model.subscribeEvents = () => {};
  const old = model.sendMessage();
  await flushViewSync();
  await model.leaveGroupChat();
  await model.switchToGroup({ group_id: 'g1' });
  releaseHistory();
  await old;
  assert.deepEqual(Array.from(model.messages, m => m.content), ['current']);
  assert.equal(historySignal.aborted, true);
  assert.equal(model.statusSource.key, 'statusGroupEntered');
});

test('interrupted chat checks the original receipt once without issuing another generation', async () => {
  for (const group of [null, 'g1']) {
    const calls = [];
    const { model } = harness(async (url, options) => {
      const body = JSON.parse(options.body);
      calls.push({ url, body });
      if (calls.length === 1) return streamResponse([{ token: 'prefix' }]); // EOF without done
      const receipt = { request_id: body.request_id, turn_id: 'turn', turn_status: 'completed',
        message_id: 7, replay: true, done: true };
      return { ok: true, text: async () => 'data: ' + JSON.stringify(receipt) + '\n\n' };
    });
    model.currentGroupId = group;
    let refreshed;
    model.loadHistory = model.loadGroupHistory = async id => { refreshed = id; };
    await model.sendMessage();
    assert.equal(calls.length, 2);
    assert.equal(calls[1].url, calls[0].url);
    assert.ok(calls[0].body.request_id);
    assert.deepEqual(calls[1].body, { ...calls[0].body, replay_only: true });
    assert.equal(refreshed, group || 'p1');
    assert.equal(model.messages.length, 1);
    assert.equal(model.isStreaming, false);
  }
});

test('late tool-load and save errors are silent after a character switch', async () => {
  for (const action of ['load', 'save']) {
    let reject;
    const { model } = harness(() => new Promise((_, r) => { reject = r; }));
    model.selectedProfileId = 'p1'; model.activeTab = 'profiles';
    model.toolsList = [{ tool_id: 'new-profile-tool' }];
    const toasts = []; model.showToast = (...args) => toasts.push(args);
    const loading = action === 'load' ? model.loadToolsConfig('p1') : model.saveToolConfig('agent', { autonomy_enabled: true });
    model.selectedProfileId = 'p2';
    reject(new Error('old profile error'));
    await loading;
    assert.equal(model.toolsList[0]?.tool_id, 'new-profile-tool');
    assert.equal(toasts.length, 0);
  }
});

test('weather status responses cannot overwrite another character after switching away and back', async () => {
  let resolve;
  const { model } = harness(() => new Promise(r => { resolve = r; }));
  model.selectedProfileId = 'p1'; model.profiles = [];
  const loading = model.loadWeatherStatus('p1');
  model.selectProfile('p2'); model.selectProfile('p1');
  model.weatherStatus = { current: true };
  resolve({ ok: true, json: async () => ({ stale: true }) });
  await loading;
  assert.equal(model.weatherStatus.current, true);
});

test('autonomy controls reuse settings and continuation controls use the origin guard', () => {
  const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');
  assert.match(html, /saveAgentSettings\(\{autonomy_enabled: \$event, autonomy_independent: \$event\}\)/);
  assert.match(html, /getProfileAgentPermission\('autonomy_enabled'\)/);
  assert.match(html, /id="agent-autonomy-interval"[^>]*min="60"[^>]*max="86400"/);
  assert.match(html, /id="agent-autonomy-hourly-cap"[^>]*min="1"[^>]*max="128"/);
  assert.equal((html.match(/:can-continue="agentCanContinueRun\(run\)"/g) || []).length, 2);
});
test('duplicate and out-of-order events cannot regress a run', () => {
  let runs = api.reduceEvent({}, event(1, 'started'));
  runs = api.reduceEvent(runs, event(3, 'tool_call', { call_id: 'c1', tool_name: 'timer', arguments: '{}' }));
  assert.equal(api.reduceEvent(runs, event(3, 'tool_call')), runs);
  assert.equal(api.reduceEvent(runs, event(2)), runs);
  assert.equal(Object.values(runs)[0].events.length, 2);
});
test('same run ID in other profiles stays isolated and session filtering is exact', () => {
  let runs = api.reduceEvent({}, event(1, 'started'));
  runs = api.reduceEvent(runs, event(1, 'started', { profile_id: 'p2', session_id: 's2' }));
  assert.equal(api.visibleRuns(runs, 'p1', 'p1').length, 1);
  assert.equal(api.visibleRuns(runs, 'p2', 'p1').length, 0);
  assert.equal(api.visibleRuns(runs, 'p2', 's2')[0].profile_id, 'p2');
  assert.equal(api.reduceEvent(runs, { type: 'started', run_id: 'r2' }), runs);
});
test('terminal cancellation survives late status, tool results, and completion', () => {
  let runs = api.reduceEvent({}, event(1, 'started'));
  runs = api.reduceEvent(runs, event(2, 'cancelled'));
  for (const type of ['status', 'completed', 'tool_result']) {
    assert.equal(api.reduceEvent(runs, event(3, type)), runs);
  }
  assert.equal(Object.values(runs)[0].state, 'cancelled');
});
test('ordinary tool results do not become task completion or approval requests', () => {
  let runs = api.reduceEvent({}, event(1, 'tool_result', { call_id: 'c1', is_error: true, content: [{ type: 'text', text: 'bad timer' }] }));
  const run = Object.values(runs)[0];
  assert.equal(run.state, 'running');
  assert.equal(run.approval, null);
  assert.equal(run.events[0].is_error, true);
});
test('approval appears only for an explicit request and clears at terminal state', () => {
  let runs = api.reduceEvent({}, event(1, 'approval_requested', { approval_id: 'a1', action: 'timer' }));
  assert.equal(Object.values(runs)[0].approval.approval_id, 'a1');
  runs = api.reduceEvent(runs, event(2, 'failed'));
  assert.equal(Object.values(runs)[0].approval, null);
});

function harness(fetchImpl = async () => ({ ok: true, json: async () => ({}) }), { reactive = false, desktop = null } = {}) {
  let app;
  const sandbox = { console, AbortController, DOMException, TextDecoder, Uint8Array, electronAPI: desktop,
    crypto: require('node:crypto').webcrypto, fetch: fetchImpl,
    setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
    requestAnimationFrame: fn => fn(),
    localStorage: { getItem: () => null, setItem() {} },
    location: { origin: 'http://fixture.test', protocol: 'http:', hostname: 'fixture.test' },
    document: { addEventListener() {} }, marked: { setOptions() {} },
    Vue: { createApp(value) { app = value; return { component() {}, mount() {} }; } },
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  for (const file of ['api-paths.js', 'i18n.js', 'agent-ui.js', 'settings.js', 'compose-assist.js', 'app.js']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js', file), 'utf8'), sandbox);
  }
  const rawModel = Object.assign({}, ...app.mixins.map(m => m.data()), {
    currentSessionId: 'p1', currentGroupId: null, sessions: [{ id: 'p1', display_name: 'One' }],
    inputText: 'hello', messages: [], streamingText: '', isStreaming: false, locale: 'en',
    ttsEnabled: true, spoken: [], pendingScreenshot: null,
  });
  const model = reactive ? realVue.reactive(rawModel) : rawModel;
  for (const methods of [...app.mixins.map(m => m.methods), app.methods]) {
    for (const [name, method] of Object.entries(methods)) model[name] = method.bind(model);
  }
  for (const [name, getter] of Object.entries(sandbox.AgentUIMixin.computed)) {
    Object.defineProperty(model, name, { get: () => getter.call(model) });
  }
  model.$nextTick = async fn => { if (fn) fn(); };
  model.scrollToBottom = () => {};
  model.sendToTTS = value => model.spoken.push(value);
  model.refreshAgentRuns = async () => {};
  model.refreshTimers = async () => {};
  model.showToast = () => {};
  return { model, sandbox, app };
}
test('an edit replaces the selected tail only after the server acknowledges it', async () => {
  const { model } = harness(async () => ({ok:true,json:async()=>({ok:true})}), {reactive:true});
  Object.assign(model, {$refs:{}, msgDisplayCount:20,
    messages:[{id:2,content:'before'}, {id:3,content:'draft'}, {id:4,content:'after'}]});
  model.editMessage(1);
  assert.equal(model.messages.length, 3);
  assert.equal(await model.commitEdit(), true);
  assert.equal(model.messages.length, 1);
  assert.equal(model.pendingEdit, null);
});
test('editing is reversible and failed deletion never sends a replacement', async () => {
  for (const group of [null, 'room']) {
    const calls = [];
    const { model } = harness(async (url, options) => {
      calls.push([url, options.method]);
      return { ok:false, status:409 };
    }, {reactive:true});
    Object.assign(model, {currentGroupId:group, $refs:{}, msgDisplayCount:20,
      messages:[{role:'user', content:'original', id:4}, {role:'assistant', content:'reply'}]});
    model.editMessage(0);
    assert.equal(calls.length, 0);
    model.cancelEdit();
    assert.equal(model.inputText, 'hello');
    assert.equal(model.messages.length, 2);
    await model.rewriteMessage(1);
    assert.equal(model.messages.length, 2);
    assert.equal(model.inputText, 'original');
    assert.equal(calls.length, 1);
    assert.equal(calls[0][1], 'DELETE');
    assert.match(calls[0][0], /expected_id=4/);
  }
});

test('a dated reminder notifies its owner even while another character or group is open', () => {
  for (const group of [null, 'group-fixture']) {
    const { model, sandbox } = harness();
    sandbox.EventSource = class { close() {} };
    model.currentGroupId = group;
    const notices = [];
    let refreshes = 0;
    model.notifyDatedReminder = (...args) => notices.push(args);
    model.refreshTimers = () => { refreshes++; };
    model.subscribeEvents(group ? 'group:fixture' : 'p1');
    model._sseSource.onmessage({ data: JSON.stringify({
      type: 'timer_expired', kind: 'reminder', session_id: 'p2', label: 'Bring materials', timer_id: 'rem-1',
    }) });
    assert.deepEqual(notices, [['rem-1', 'Bring materials']]);
    assert.equal(refreshes, 0);
    assert.equal(model.messages.length, 0);
  }
});

test('a dated reminder requests a native system notification as well as a toast', async () => {
  const { model, sandbox } = harness();
  const toasts = [], notices = [];
  model.showToast = (...args) => toasts.push(args);
  sandbox.electronAPI = {
    showReminderNotification: payload => { notices.push(payload); return Promise.resolve(true); },
  };
  model.notifyDatedReminder('rem-native', 'online interview');
  model.notifyDatedReminder('rem-native', 'online interview');
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(toasts, [['Reminder due: online interview', 'timer']]);
  assert.equal(notices.length, 1);
  assert.equal(notices[0].id, 'rem-native');
  assert.equal(notices[0].label, 'online interview');
  assert.equal(notices[0].message, 'Reminder due: online interview');
});

test('a dated reminder uses browser notifications when Electron is unavailable', () => {
  const { model, sandbox } = harness();
  const notices = [];
  model.showToast = () => {};
  sandbox.Notification = class {
    static permission = 'granted';
    constructor(title, options) { notices.push({ title, options }); }
    close() {}
  };
  model.notifyDatedReminder('rem-browser', 'materials');
  assert.equal(notices.length, 1);
  assert.equal(notices[0].title, 'Shikigami Protocol');
  assert.equal(notices[0].options.body, 'Reminder due: materials');
  assert.equal(notices[0].options.tag, 'shikigami-reminder-rem-browser');
});

test('countdowns and daily reports also request system notifications', () => {
  const { model, sandbox } = harness();
  sandbox.EventSource = class { close() {} };
  const notices = [];
  model.notifyDatedReminder = (...args) => notices.push(args);
  model.subscribeEvents('p1');
  const event = payload => model._sseSource.onmessage({ data: JSON.stringify(payload) });
  event({ type: 'timer_expired', kind: 'timer', session_id: 'p2', timer_id: 'countdown-1', label: 'tea' });
  event({ type: 'proactive_message', source: 'daily_report', session_id: 'p2', message_id: 8, timestamp: 20 });
  event({ type: 'proactive_message', source: 'ase', session_id: 'p2', message_id: 9, timestamp: 21 });
  assert.deepEqual(notices, [['countdown-1', 'tea'], ['daily-report-p2:20:8', 'Daily report']]);
});

test('report notifications deduplicate per role and profile lifetime', () => {
  const { model, sandbox } = harness();
  const notices = [];
  sandbox.electronAPI = { showReminderNotification: notice => notices.push(notice.id) };
  model.showToastKey = () => {};
  const send = connectMessages(model, sandbox);
  for (const [session_id, profile_instance] of [['a','one'], ['b','two'], ['a','one'], ['a','three']]) {
    send({ type: 'proactive_message', source: 'daily_report', session_id, profile_instance,
      message_id: 9, timestamp: 30 });
  }
  assert.deepEqual(notices, ['daily-report-a:one:9', 'daily-report-b:two:9', 'daily-report-a:three:9']);
});

test('a daily report stays separate from an overlapping proactive stream', () => {
  const { model, sandbox } = harness();
  sandbox.EventSource = class { close() {} };
  model.subscribeEvents('p1');
  const send = (payload) => model._sseSource.onmessage({ data: JSON.stringify(payload) });
  send({ token: 'Proactive ', done: false });
  send({ type: 'new_message', role: 'assistant', source: 'daily_report', client_id: '',
    message_id: 21, content: 'Daily report' });
  send({ token: 'message', done: false });
  send({ type: 'new_message', role: 'assistant', client_id: '', message_id: 22, content: 'Proactive message' });
  send({ token: '', done: true });
  assert.equal(model.messages.length, 2);
  assert.equal(model.messages.find(item => item.id === 21)?.content, 'Daily report');
  assert.equal(model.messages.find(item => item.id === 22)?.content, 'Proactive message');
  assert.equal(model.messages.some(item => item._streaming), false);
});

test('a proactive notice marks its own role and opening it only clears that notice', async () => {
  const { model, sandbox } = harness();
  const saved = new Map();
  sandbox.localStorage.getItem = key => saved.get(key) || null;
  sandbox.localStorage.setItem = (key, value) => saved.set(key, value);
  model.sessions.push({ id: 'p2', display_name: 'Two' });
  sandbox.EventSource = class { close() {} };
  model.subscribeEvents('group:test');
  const event = (payload) => model._sseSource.onmessage({ data: JSON.stringify(payload) });
  event({ type: 'new_message', role: 'assistant', session_id: 'p1', message_id: 3 });
  assert.equal(model.hasUnreadProactive('p1'), false);
  event({ type: 'proactive_message', session_id: 'p2', message_id: 4, timestamp: 20 });
  assert.equal(model.hasUnreadProactive('p2'), true);
  assert.equal(model.hasUnreadProactive('p1'), false);
  model.acknowledgeProactiveChat('p2');
  assert.equal(model.hasUnreadProactive('p2'), true);
  model.messages.push({ id: 4 });
  model.acknowledgeProactiveChat('p2');
  event({ type: 'connected', proactive_notices: { p2: { message_id: 4, timestamp: 20 } } });
  assert.equal(model.hasUnreadProactive('p2'), false);
  event({ type: 'proactive_message', session_id: 'p2', message_id: 5, timestamp: 21 });
  event({ type: 'proactive_message', session_id: 'p2', message_id: 4, timestamp: 20, removed: true });
  assert.equal(model.hasUnreadProactive('p2'), true);
  event({ type: 'proactive_message', session_id: 'p2', message_id: 5, timestamp: 21, removed: true });
  assert.equal(model.hasUnreadProactive('p2'), false);
});

const streamResponse = frames => {
  let sent = false;
  return { ok: true, body: { getReader: () => ({ read: async () => {
    if (sent) return { done: true };
    sent = true;
    return { done: false, value: new TextEncoder().encode(frames.map(f => 'data: ' + JSON.stringify(f) + '\n\n').join('')) };
  } }) } };
};

test('stop POSTs native cancellation before abort; accepted is still pending', async () => {
  const { model } = harness();
  model.receiveAgentEvent(event(1, 'started'));
  const key = api.keyOf(event(1));
  const actions = [];
  let resolvePost;
  model.agentFetch = (url, options) => {
    actions.push('post');
    assert.match(url, /\/r1\/cancel$/);
    assert.equal(JSON.parse(options.body).profile_id, 'p1');
    return new Promise(resolve => { resolvePost = resolve; });
  };
  model.agentChatContext = { sessionId: 'p1', viewVersion: 0, runKey: key, requestId: 'stop-request-1' };
  model.isStreaming = true;
  model.statusText = 'Thinking';
  model._chatAbortController = { abort: () => actions.push('abort') };
  const pending = model.abortChat();
  assert.deepEqual(actions, ['post']);
  assert.equal(model.agentRuns[key].cancelling, true);
  assert.equal(model.statusText, 'Cancelling…');
  resolvePost({ accepted: true, state: 'cancelling' });
  await pending;
  assert.deepEqual(actions, ['post', 'abort']);
  assert.equal(api.terminal(model.agentRuns[key].state), false);
  model.receiveAgentEvent(event(2, 'cancelled'));
  assert.equal(model.agentRuns[key].state, 'cancelled');
  assert.equal(model.statusText, 'Task stopped');
});
test('failed cancellation keeps the stream and allows retry', async () => {
  const { model } = harness();
  model.receiveAgentEvent(event(1, 'started'));
  const key = api.keyOf(event(1));
  let aborted = false;
  model.agentFetch = async () => { throw new Error('offline'); };
  await model.cancelAgentRun(model.agentRuns[key], { abort: () => { aborted = true; } });
  assert.equal(aborted, false);
  assert.equal(model.agentRuns[key].cancelling, false);
  assert.equal(model.agentRuns[key].error, 'offline');
});
test('late cancel acknowledgment cannot overwrite completed run', async () => {
  const { model } = harness();
  model.receiveAgentEvent(event(1, 'started'));
  const key = api.keyOf(event(1));
  model.agentFetch = async () => {
    model.receiveAgentEvent(event(2, 'completed'));
    return { accepted: true, state: 'cancelled' };
  };
  await model.cancelAgentRun(model.agentRuns[key]);
  assert.equal(model.agentRuns[key].state, 'completed');
});
test('ordinary reply, message IDs and TTS exclude tool event contents', async () => {
  const { model } = harness(async () => streamResponse([
    { message_role: 'user', message_id: 12 }, { agent_event: event(1, 'started') },
    { agent_event: event(2, 'tool_result', { content: [{ type: 'text', text: 'PRIVATE TOOL DETAIL' }] }) },
    { token: 'Hello' }, { agent_event: event(3, 'completed') }, { done: true, message_id: 13 },
  ]));
  await model.sendMessage();
  assert.equal(model.messages.length, 2);
  assert.equal(model.messages[0].id, 12);
  assert.equal(model.messages[1].id, 13);
  assert.equal(model.messages[1].content, 'Hello');
  assert.deepEqual(model.spoken, ['Hello']);
  assert.equal(model.isStreaming, false);
});
test('late stream after profile change cannot modify the new chat or speak', async () => {
  let model;
  ({ model } = harness(async () => {
    model.currentSessionId = 'p2';
    model.agentViewChanged();
    model.messages = [{ role: 'user', content: 'New chat' }];
    model.statusText = 'New chat ready';
    return streamResponse([{ agent_event: event(1, 'started') }, { token: 'Old reply' }, { done: true }]);
  }));
  await model.sendMessage();
  assert.equal(model.messages.length, 1);
  assert.equal(model.messages[0].content, 'New chat');
  assert.equal(model.statusText, 'New chat ready');
  assert.equal(model.spoken.length, 0);
  assert.equal(api.visibleRuns(model.agentRuns, 'p1', 'p1').length, 1);
  assert.equal(api.visibleRuns(model.agentRuns, 'p2', 'p2').length, 0);
});
test('image context still reaches ordinary chat and pending image is cleared', async () => {
  const requests = [];
  const { model } = harness(async (url, options) => {
    requests.push({ url, body: JSON.parse(options.body) });
    if (url.endsWith('/vlm')) return { ok: true, json: async () => ({ description: 'a cat' }) };
    return streamResponse([{ token: 'Nice cat' }, { done: true }]);
  });
  model.pendingScreenshot = 'data:image/png;base64,ZmFrZQ==';
  model.pendingImageType = 'paste';
  await model.sendMessage();
  const vlm = requests.find(r => r.url.endsWith('/vlm'));
  assert.equal(vlm.body.session_id, 'p1');
  assert.equal(vlm.body.image_type, 'paste');
  assert.match(requests.find(r => r.url.endsWith('/chat')).body.message, /a cat/);
  assert.equal(model.pendingScreenshot, null);
  assert.equal(model.messages[1].content, 'Nice cat');
});
test('view change during image processing does not send chat to another profile', async () => {
  let model, chatSent = false;
  ({ model } = harness(async url => {
    if (url.endsWith('/vlm')) {
      model.currentSessionId = 'p2'; model.agentViewChanged();
      return { ok: true, json: async () => ({ description: 'old image' }) };
    }
    if (url.endsWith('/chat')) chatSent = true;
    return streamResponse([]);
  }));
  model.pendingScreenshot = 'data:image/png;base64,ZmFrZQ==';
  await model.sendMessage();
  assert.equal(chatSent, false);
});
test('stale tools response cannot overwrite the newly selected profile', async () => {
  const pending = [];
  const { model } = harness(() => new Promise(resolve => pending.push(resolve)));
  model.selectedProfileId = 'p1'; model.activeTab = 'profiles';
  model.loadTrendStatus = model.loadWeatherStatus = async () => {};
  const first = model.loadToolsConfig('p1');
  model.selectedProfileId = 'p2';
  const second = model.loadToolsConfig('p2');
  pending[1]({ ok: true, json: async () => ({ tools: [{ tool_id: 'timer', config: { enabled: false } }] }) });
  await second;
  pending[0]({ ok: true, json: async () => ({ tools: [{ tool_id: 'timer', config: { enabled: true } }] }) });
  await first;
  assert.equal(model.toolsList[0].config.enabled, false);
});
test('poll snapshot in flight cannot overwrite a newer terminal event', async () => {
  const { model, sandbox } = harness();
  model.refreshAgentRuns = sandbox.AgentUIMixin.methods.refreshAgentRuns.bind(model);
  model.receiveAgentEvent(event(1, 'started'));
  model.agentFetch = async () => {
    model.receiveAgentEvent(event(3, 'cancelled'));
    return { runs: [{ ...event(1), id: 'r1', state: 'running', events: [event(1, 'started'), event(2)] }] };
  };
  await model.refreshAgentRuns();
  assert.equal(model.agentRuns[api.keyOf(event(1))].state, 'cancelled');
});

test('ordinary chat works with tools disabled and without task events', async () => {
  const { model } = harness(async () => streamResponse([{ token: 'Ordinary reply' }, { done: true, message_id: 4 }]));
  model.agentSettingsForm.enabled = false;
  await model.sendMessage();
  assert.equal(model.messages[1].content, 'Ordinary reply');
  assert.equal(Object.keys(model.agentRuns).length, 0);
  assert.deepEqual(model.spoken, ['Ordinary reply']);
});
test('chat deletion remains scoped and does not delete task activity', () => {
  const { model } = harness();
  model.messages = [{ id: 1, role: 'user', content: 'one' }, { id: 2, role: 'assistant', content: 'two' }];
  model.receiveAgentEvent(event(1, 'started'));
  model._applyMessageDeleted(2, 'p2');
  assert.equal(model.messages.length, 2);
  model._applyMessageDeleted(2, 'p1');
  assert.equal(model.messages.length, 1);
  assert.equal(Object.values(model.agentRuns).length, 1);
});
test('returning to the same profile does not revive a detached stream', () => {
  const { model } = harness();
  const context = { sessionId: 'p1', viewVersion: 0, runKey: null, requestId: 'view-request-1' };
  model.agentChatContext = context;
  model.currentSessionId = 'p2'; model.agentViewChanged();
  model.currentSessionId = 'p1'; model.agentViewChanged();
  assert.equal(model.agentChatIsVisible(context), false);
});
test('timer permission uses existing per-profile PATCH shape', async () => {
  let sent;
  const { model } = harness(async (url, options) => {
    sent = { url, method: options.method, body: JSON.parse(options.body) };
    return { ok: true, json: async () => ({ ok: true }) };
  });
  model.selectedProfileId = 'p2';
  model.loadProfiles = model.loadToolsConfig = async () => {};
  await model.saveToolConfig('timer', { enabled: false }, 'p2');
  assert.equal(sent.url, 'http://fixture.test/api/profiles/p2/tool_configs');
  assert.equal(sent.method, 'PATCH');
  assert.deepEqual(sent.body, { tool_id: 'timer', config: { enabled: false } });
});
test('explicit approval sends the origin profile and is never a blanket permission', async () => {
  const { model } = harness();
  model.receiveAgentEvent(event(1, 'approval_requested', { approval_id: 'a1', action: 'timer' }));
  const key = api.keyOf(event(1));
  model.currentSessionId = 'p2'; model.agentViewChanged();
  let sent;
  model.agentFetch = async (url, options) => {
    sent = { url, body: JSON.parse(options.body) }; return { accepted: true };
  };
  await model.answerAgentApproval(model.agentRuns[key], 'allowed-once');
  assert.match(sent.url, /\/r1\/approval$/);
  assert.deepEqual(sent.body, { profile_id: 'p1', approval_id: 'a1', outcome: 'allowed-once' });
  assert.equal(model.agentRuns[key].approval, null);
});

test('an obsolete SSE connection cannot append replies after returning to a profile', () => {
  const { model, sandbox } = harness();
  sandbox.EventSource = class { constructor() { this.readyState = 1; } close() { this.readyState = 2; } };
  model.subscribeEvents('p1');
  const oldSource = model._sseSource;
  model.currentSessionId = 'p2'; model.subscribeEvents('p2');
  model.currentSessionId = 'p1'; model.subscribeEvents('p1');
  oldSource.onmessage({ data: JSON.stringify({ type: 'new_message', role: 'assistant', content: 'Old connection reply' }) });
  assert.equal(model.messages.length, 0);
});

test('activity hides no-tool successes but retains runs for stop ownership and status', async () => {
  const { model } = harness(async () => streamResponse([
    { agent_event: event(1, 'started') }, { token: 'Hello' }, { agent_event: event(2, 'completed') }, { done: true },
  ]));
  await model.sendMessage();
  assert.equal(model.currentAgentRuns.length, 0);
  assert.equal(model.agentActiveTaskCount, 0);
  assert.equal(model.agentRuns[model.agentChatContext.runKey].state, 'completed');
  model.receiveAgentEvent(event(1, 'started', { run_id: 'r2' }), model.agentChatContext);
  let stopped = false;
  model._chatAbortController = { abort() { stopped = true; } };
  model.agentFetch = async () => ({ accepted: true, state: 'cancelling' });
  await model.abortChat();
  assert.equal(stopped, true);
  assert.equal(model.currentAgentRuns.length, 1); // No attached stream remains; pending cancellation needs controls.
  assert.equal(model.statusText, 'Cancelling…');
  model.receiveAgentEvent(event(2, 'cancelled', { run_id: 'r2' }), model.agentChatContext);
  assert.equal(model.statusText, 'Task stopped');
  assert.equal(model.currentAgentRuns.length, 0);
});

test('activity shows tool calls, explicit approvals, and failures even without tools', () => {
  const { model } = harness();
  model.receiveAgentEvent(event(1, 'failed', { run_id: 'failed' }));
  model.receiveAgentEvent(event(1, 'tool_call', { run_id: 'tool', tool_name: 'timer' }));
  model.receiveAgentEvent(event(2, 'completed', { run_id: 'tool' }));
  model.receiveAgentEvent(event(1, 'approval_requested', { run_id: 'approval', approval_id: 'a1' }));
  model.receiveAgentEvent(event(1, 'started', { run_id: 'ordinary' }));
  model.receiveAgentEvent(event(2, 'completed', { run_id: 'ordinary' }));
  assert.deepEqual(Array.from(model.currentAgentRuns, run => run.run_id).sort(), ['approval', 'failed', 'tool']);
  assert.equal(model.currentAgentRuns.find(run => !model.agentTerminal(run.state)).run_id, 'approval');
  model.currentSessionId = 'p2';
  assert.equal(model.currentAgentRuns.length, 0);
});

test('each send carries one stable request UUID through image preparation and streaming', async () => {
  let model, pendingChat, imageRequestId;
  const sent = [];
  ({ model } = harness(async (url, options) => {
    if (url.endsWith('/vlm')) {
      imageRequestId = model.agentChatContext.requestId;
      return { ok: true, json: async () => ({ description: 'cat' }) };
    }
    if (!url.endsWith('/chat')) return { ok: true };
    sent.push(JSON.parse(options.body));
    if (sent.length === 1) return new Promise(resolve => { pendingChat = resolve; });
    return streamResponse([{ token: 'Second reply' }, { done: true }]);
  }));
  model.pendingScreenshot = 'data:image/png;base64,ZmFrZQ==';
  const first = model.sendMessage();
  while (!pendingChat) await new Promise(resolve => setImmediate(resolve));
  assert.match(sent[0].request_id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i);
  assert.equal(sent[0].request_id, imageRequestId);
  assert.equal(sent[0].request_id, model.agentChatContext.requestId);
  model.inputText = 'duplicate while pending';
  await model.sendMessage();
  assert.equal(sent.length, 1);
  assert.equal(model.agentChatContext.requestId, imageRequestId);
  pendingChat(streamResponse([{ token: 'First reply' }, { done: true }]));
  await first;
  model.inputText = 'next user turn';
  await model.sendMessage();
  assert.notEqual(sent[1].request_id, sent[0].request_id);
});

test('LAN HTTP without randomUUID still sends a cryptographic v4 request ID', async () => {
  let requestId;
  const { model, sandbox } = harness(async (url, options) => {
    requestId = JSON.parse(options.body).request_id;
    return streamResponse([{ token: 'LAN reply' }, { done: true }]);
  });
  sandbox.crypto = { getRandomValues: array => require('node:crypto').webcrypto.getRandomValues(array) };
  await model.sendMessage();
  assert.match(requestId, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i);
  assert.equal(requestId, model.agentChatContext.requestId);
  assert.equal(model.messages[1].content, 'LAN reply');
});

test('runtime limits reject out-of-range and fractional values before any request', async () => {
  for (const patch of [
    { max_model_requests: 0 }, { max_model_requests: 33 }, { max_model_requests: 1.5 },
    { timeout_seconds: 9 }, { timeout_seconds: 601 }, { timeout_seconds: 10.5 },
    { max_model_requests: 8, timeout_seconds: 1 },
  ]) {
    const { model } = harness();
    model.agentSettingsLoaded = true;
    let requests = 0;
    model.agentFetch = async () => { requests++; return {}; };
    await model.saveAgentSettings(patch);
    assert.equal(requests, 0, JSON.stringify(patch));
    assert.equal(model.agentSettingsError, model.t('agentLimitsInvalid'));
  }
});

test('runtime limits accept both inclusive endpoints and independent valid patches', async () => {
  for (const patch of [
    { max_model_requests: 1, timeout_seconds: 10 }, { max_model_requests: 32, timeout_seconds: 600 },
    { max_model_requests: 12 }, { timeout_seconds: 45 }, { enabled: true },
  ]) {
    const { model } = harness();
    model.agentSettingsLoaded = true;
    let saved;
    model.agentFetch = async (url, options) => {
      if (options?.method === 'PATCH') saved = JSON.parse(options.body);
      return { enabled: false, max_model_requests: 8, timeout_seconds: 90, ...patch };
    };
    await model.saveAgentSettings(patch);
    assert.deepEqual(saved, patch);
    assert.equal(model.agentSettingsError, '');
  }
});

test('HTML inputs expose the same backend limits', () => {
  const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');
  for (const [id, min, max] of [['agent-request-limit', 1, 32], ['agent-timeout', 10, 600]]) {
    const input = html.match(new RegExp('<input id="' + id + '"[^>]*>'))[0];
    assert.match(input, new RegExp('min="' + min + '"'));
    assert.match(input, new RegExp('max="' + max + '"'));
  }
});

function timerRun(name = 'timer_create', result = { is_error: false }) {
  return { state: 'completed', events: [
    event(1, 'tool_call', { tool_name: 'mcp__shikigami__' + name, call_id: 'timer-call', arguments: '{"seconds":1200}' }),
    ...(result ? [event(2, 'tool_result', { call_id: 'timer-call', ...result })] : []),
  ] };
}

test('the visible log list refreshes on creation without losing an open draft', () => {
  for (const draft of [null,{title:'Pending'}]) {
    const {model} = harness();
    model.agentWorkspaceOpen = true;
    model.agentWorkspaceTab = 'commitments';
    model.commitments = {draft};
    let refreshes = 0;
    model.refreshCommitments = () => { refreshes++; };
    for (const e of timerRun('tracking_create').events) model.receiveAgentEvent(e);
    assert.equal(refreshes, draft ? 0 : 1);
  }
});

test('timer summaries require a completed run and its matching successful result', () => {
  const { model } = harness();
  model.locale = 'zh';
  assert.equal(model.agentRunLabel(timerRun()), '已创建20分钟计时器');
  assert.equal(model.agentRunLabel(timerRun('timer_list')), '已查询计时器');
  assert.equal(model.agentRunLabel(timerRun('timer_schedule')), '\u5df2\u5b89\u6392\u5b9a\u65f6\u63d0\u9192');
  assert.equal(model.agentRunLabel(timerRun('timer_cancel')), '已取消计时器');
  for (const run of [timerRun('timer_create', null), timerRun('timer_create', { is_error: true }),
    timerRun('timer_create', { is_error: false, call_id: 'unrelated' }), timerRun('timer_create', {}),
    { ...timerRun(), state: 'running' }, { ...timerRun(), state: 'failed' }]) {
    assert.equal(model.agentRunLabel(run), model.agentStateLabel(run));
  }
  assert.equal(model.agentRunLabel({ ...timerRun(), state: 'cancelled' }), '任务已停止');
  model.locale = 'en';
  assert.equal(model.agentRunLabel(timerRun()), 'Created a 20-minute timer');
  assert.equal(model.agentRunLabel({ ...timerRun(), state: 'cancelled' }), 'Task stopped');
});

test('known tool names are friendly in both locales and unknown names remain exact', () => {
  const { model } = harness();
  for (const [locale, labels] of [['zh', ['创建计时器', '查询计时器', '取消计时器']], ['en', ['Create timer', 'List timers', 'Cancel timer']]]) {
    model.locale = locale;
    for (const [index, name] of ['timer_create', 'timer_list', 'timer_cancel'].entries()) {
      assert.equal(model.agentToolLabel('mcp__shikigami__' + name), labels[index]);
      assert.match(model.agentEventLabel(timerRun(name).events[0]), new RegExp(labels[index]));
    }
    for (const name of ['skill_view', 'weather_query', 'glob', 'grep']) {
      assert.notEqual(model.agentToolLabel(name), name);
    }
    assert.equal(model.agentEventText({ type: 'tool_result', content: [{ type: 'text',
      text: JSON.stringify({ ok: true, pending_publication: true }) }] }), model.t('agentPendingFile'));
    const [chat, auto] = model.agentRuntimeRows({ effective_enabled: false,
      effective_autonomy_enabled: true, autonomy_capabilities: { workspace_enabled: true } });
    assert.equal(chat.tools, '');
    assert.equal(auto.tools, model.t('agentCapability_workspace_enabled'));
    assert.equal(auto.state, model.t('agentRuntimeOn'));
    assert.equal(model.agentRuntimeRows({ legacy_autonomy_dormant: true })[1].state, model.t('agentAutonomyNeedsTools'));
    assert.equal(model.agentToolLabel('other_tool'), 'other_tool');
  }
});

test('task timestamps normalize Unix seconds and ISO through the existing formatter', () => {
  const { model } = harness();
  const seconds = 1793347200;
  const expected = model.formatMsgTime(seconds);
  for (const value of [seconds, String(seconds), new Date(seconds * 1000).toISOString()]) {
    assert.equal(model.agentRunTime(value), expected);
  }
  assert.equal(model.agentRunTime('invalid'), '');
  assert.equal(model.agentRunTime(null), '');
});

test('real Vue proxy accepts the same request nonce despite different object identities', () => {
  const { model } = harness(undefined, { reactive: true });
  const rawContext = { sessionId: 'p1', viewVersion: 0, runKey: null, requestId: 'proxy-request-1' };
  model.agentChatContext = rawContext;
  assert.equal(realVue.isReactive(model.agentChatContext), true);
  assert.notEqual(rawContext, model.agentChatContext);
  assert.equal(realVue.toRaw(model.agentChatContext), rawContext);
  assert.equal(model.agentChatIsVisible(rawContext), true);
  assert.equal(model.agentChatIsVisible({ ...rawContext }), true);
  assert.equal(model.agentChatIsVisible({ ...rawContext, requestId: 'proxy-request-2' }), false);
  assert.equal(model.agentChatIsVisible({ ...rawContext, requestId: undefined }), false);
  assert.equal(model.agentChatIsVisible({ ...rawContext, sessionId: 'p2' }), false);
  assert.equal(model.agentChatIsVisible({ ...rawContext, viewVersion: 1 }), false);
  model.currentGroupId = 'group-1';
  assert.equal(model.agentChatIsVisible(rawContext), false);
  model.currentGroupId = null;
  model.agentChatContext = { ...rawContext, requestId: 123 };
  assert.equal(model.agentChatIsVisible({ ...rawContext, requestId: 123 }), false);
});

test('real Vue reactive send reaches chat with explicit origin session and clears spinner', async () => {
  const sent = [];
  const { model } = harness(async (url, options) => {
    sent.push({ url, body: JSON.parse(options.body), aborted: options.signal.aborted });
    return streamResponse([
      { agent_event: event(1, 'started') }, { token: 'Reactive reply' },
      { agent_event: event(2, 'completed') }, { done: true, message_id: 42 },
    ]);
  }, { reactive: true });
  await model.sendMessage();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].url, 'http://fixture.test/chat');
  assert.equal(sent[0].body.session_id, 'p1');
  assert.equal(sent[0].body.request_id, model.agentChatContext.requestId);
  assert.equal(sent[0].aborted, false);
  assert.equal(realVue.isReactive(model.agentChatContext), true);
  assert.equal(model.messages[1].content, 'Reactive reply');
  assert.equal(model.messages[1].id, 42);
  assert.equal(model.isStreaming, false);
  assert.equal(model.streamingText, '');
  assert.equal(model._chatAbortController, null);
  assert.equal(model.agentRuns[model.agentChatContext.runKey].state, 'completed');
  assert.equal(model.currentAgentRuns.length, 0);
  assert.deepEqual(Array.from(model.spoken), ['Reactive reply']);
});

function connectMessages(model, sandbox, session = 'p1') {
  sandbox.EventSource = class {
    constructor() { this.readyState = 1; }
    get [Symbol.toStringTag]() { return 'EventSource'; }
    close() { this.readyState = 2; }
  };
  model.subscribeEvents(session);
  return data => model._sseSource.onmessage({ data: JSON.stringify({ type: 'new_message', ...data }) });
}

test('cancelled done preserves the streamed prefix as one silent partial reply', async () => {
  const { model } = harness(async () => streamResponse([
    { agent_event: event(1, 'started') }, { token: 'Already visible' },
    { agent_event: event(2, 'cancelled') }, { done: true, message_id: 50, partial: true },
  ]), { reactive: true });
  await model.sendMessage();
  const replies = model.messages.filter(m => m.role === 'assistant');
  assert.equal(replies.length, 1);
  assert.equal(replies[0].content, 'Already visible');
  assert.equal(replies[0].partial, true);
  assert.equal(replies[0].request_id, model.agentChatContext.requestId);
  assert.equal(model.spoken.length, 0);
});

test('native abort preserves a prefix and server broadcast reconciles ID/content without duplicates or TTS', async () => {
  let model, sandbox, chatBody, abortRead, waiting;
  ({ model, sandbox } = harness(async (url, options) => {
    chatBody = JSON.parse(options.body);
    let first = true;
    return { ok: true, body: { getReader: () => ({ read: async () => {
      if (first) { first = false; return { done: false, value: new TextEncoder().encode([
        { agent_event: event(1, 'started') }, { token: 'Prefix' },
      ].map(f => 'data: ' + JSON.stringify(f) + '\n\n').join('')) }; }
      waiting = true;
      return new Promise((resolve, reject) => { abortRead = () => reject(new DOMException('Stopped', 'AbortError')); options.signal.addEventListener('abort', abortRead); });
    } }) } };
  }, { reactive: true }));
  const pending = model.sendMessage();
  while (!waiting) await new Promise(resolve => setImmediate(resolve));
  model.agentFetch = async () => ({ accepted: true, state: 'cancelling' });
  await model.abortChat();
  await pending;
  assert.equal(model.messages[1].content, 'Prefix');
  assert.equal(model.messages[1].partial, true);
  const broadcast = connectMessages(model, sandbox);
  const saved = { client_id: chatBody.client_id, role: 'assistant', content: 'Prefix saved', request_id: chatBody.request_id, message_id: 51, partial: true };
  broadcast(saved); broadcast(saved);
  assert.equal(model.messages.filter(m => m.role === 'assistant').length, 1);
  assert.equal(model.messages[1].id, 51);
  assert.equal(model.messages[1].content, 'Prefix saved');
  assert.equal(model.spoken.length, 0);
});

test('own broadcast after switching away and back appends once; stale fetch cannot overwrite it', async () => {
  let model, sandbox, deliver, waiting;
  ({ model, sandbox } = harness(async (url, options) => {
    const body = JSON.parse(options.body);
    let first = true;
    return { ok: true, body: { getReader: () => ({ read: async () => {
      if (first) {
        first = false; waiting = true;
        return new Promise(resolve => { deliver = () => {
          const broadcast = connectMessages(model, sandbox);
          const saved = { client_id: body.client_id, request_id: body.request_id, message_id: 52, role: 'assistant', content: 'Saved late reply', partial: true };
          broadcast(saved); broadcast(saved);
          resolve({ done: false, value: new TextEncoder().encode('data: {"token":"stale text"}\n\ndata: {"done":true}\n\n') });
        }; });
      }
      return { done: true };
    } }) } };
  }, { reactive: true }));
  const pending = model.sendMessage();
  while (!waiting) await new Promise(resolve => setImmediate(resolve));
  model.currentSessionId = 'p2'; model.agentViewChanged(); model.messages = [];
  model.currentSessionId = 'p1'; model.agentViewChanged(); model.messages = [];
  deliver(); await pending;
  assert.equal(model.messages.length, 1);
  assert.equal(model.messages[0].content, 'Saved late reply');
  assert.equal(model.messages[0].id, 52);
  assert.equal(model.messages[0].partial, true);
  assert.equal(model.spoken.length, 0);
});

test('visible own stream caches authoritative broadcast then done renders one reply', async () => {
  let model, sandbox;
  ({ model, sandbox } = harness(async (url, options) => {
    const body = JSON.parse(options.body);
    const broadcast = connectMessages(model, sandbox);
    broadcast({ client_id: body.client_id, request_id: body.request_id, message_id: 53, role: 'assistant', content: 'Complete reply' });
    assert.equal(model.messages.filter(m => m.role === 'assistant').length, 0);
    return streamResponse([{ token: 'Complete reply' }, { done: true, message_id: 53 }]);
  }, { reactive: true }));
  await model.sendMessage();
  assert.equal(model.messages.filter(m => m.role === 'assistant').length, 1);
  assert.equal(model.messages[1].request_id, model.agentChatContext.requestId);
  assert.deepEqual(Array.from(model.spoken), ['Complete reply']);
});

test('timers show current owner plus legacy unscoped entries, never other personas', async () => {
  const { model, app } = harness(async () => ({ ok: true, json: async () => ({ timers: [
    { id: 'own', session_id: 'p1', remaining: 60 }, { id: 'other', session_id: 'p2', remaining: 60 },
    { id: 'legacy', session_id: '', remaining: 60 }, { id: 'missing', remaining: 60 },
  ] }) }));
  await app.methods.refreshTimers.call(model);
  assert.deepEqual(Array.from(model.timerList, timer => timer.id), ['own', 'legacy', 'missing']);
});

test('dated reminders use the profile-scoped timer API and show a local date', async () => {
  const calls = [];
  const end = 1800000000;
  const { model, app } = harness(async (url, options) => {
    calls.push([url, options?.method]);
    return { ok: true, json: async () => ({ timers: [
      { id: 'dated', kind: 'reminder', status: 'missed', session_id: 'p1', end_timestamp: end },
    ] }) };
  });
  model.refreshTimers = app.methods.refreshTimers.bind(model);
  await model.refreshTimers();
  assert.match(calls[0][0], /\/timers\?session_id=p1$/);
  assert.equal(model.timerList[0].status, 'missed');
  model.locale = 'en';
  const expected = new Date(end * 1000).toLocaleString('en', {
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit',
  });
  assert.equal(app.methods.fmtReminderTime.call(model, end), expected);
  await app.methods.cancelTimer.call(model, 'dated');
  assert.match(calls[1][0], /\/timers\/dated\?session_id=p1$/);
  assert.equal(calls[1][1], 'DELETE');
});

test('countdown receipts update the chat clock even when the drawer is closed', () => {
  const { model } = harness();
  let refreshes = 0;
  model.refreshTimers = () => { refreshes++; };
  for (const action of ['timer_create', 'timer_cancel']) {
    for (const event of timerRun(action).events) model.receiveAgentEvent({ ...event, run_id: action });
  }
  assert.equal(refreshes, 2);
});

test('only visible Reminders refreshes once for the schedule receipt', () => {
  const { model } = harness();
  model.agentWorkspaceOpen = true; model.agentWorkspaceTab = 'reminders';
  let refreshes = 0;
  model.refreshTimers = () => { refreshes++; };
  const run = timerRun('timer_schedule');
  model.receiveAgentEvent(run.events[0]);
  model.receiveAgentEvent(run.events[1]);
  model.receiveAgentEvent(run.events[1]);
  assert.equal(refreshes, 1);
  model.selectAgentWorkspaceTab('tasks');
  for (const event of run.events) model.receiveAgentEvent({ ...event, run_id: 'another' });
  assert.equal(refreshes, 1);
});

test('view switches clear/refetch timers and discard a late earlier fetch', async () => {
  const requests = [];
  const { model, app } = harness(() => new Promise(resolve => requests.push(resolve)));
  model.refreshTimers = app.methods.refreshTimers.bind(model);
  model.timerList = [{ id: 'old', session_id: 'p1' }];
  const old = model.refreshTimers();
  model.currentSessionId = 'p2'; model.agentViewChanged();
  assert.equal(model.timerList.length, 0);
  assert.equal(requests.length, 2);
  requests[1]({ ok: true, json: async () => ({ timers: [{ id: 'new', session_id: 'p2', remaining: 30 }] }) });
  await new Promise(resolve => setImmediate(resolve));
  requests[0]({ ok: true, json: async () => ({ timers: [{ id: 'old', session_id: 'p1', remaining: 60 }] }) });
  await old;
  assert.deepEqual(Array.from(model.timerList, timer => timer.id), ['new']);
});

test('saved partial broadcast before done preserves authoritative content and stays silent', async () => {
  let model, sandbox;
  ({ model, sandbox } = harness(async (url, options) => {
    const body = JSON.parse(options.body);
    connectMessages(model, sandbox)({ client_id: body.client_id, request_id: body.request_id,
      role: 'assistant', content: 'Longer saved prefix', partial: true, message_id: 54 });
    return streamResponse([{ token: 'Longer' }, { done: true, message_id: 54, partial: true }]);
  }, { reactive: true }));
  await model.sendMessage();
  assert.equal(model.messages.filter(m => m.role === 'assistant').length, 1);
  assert.equal(model.messages[1].content, 'Longer saved prefix');
  assert.equal(model.messages[1].partial, true);
  assert.equal(model.spoken.length, 0);
});

test('history snapshots retain in-flight replies, preserve partial metadata, and deduplicate saved IDs', async () => {
  let resolveHistory;
  const { model } = harness(() => new Promise(resolve => { resolveHistory = resolve; }), { reactive: true });
  const pending = model.loadHistory('p1');
  model.reconcileChatMessage({ role: 'assistant', content: 'Saved partial', id: 55, partial: true,
    request_id: 'history-request', session_id: 'p1' }, true);
  resolveHistory({ ok: true, json: async () => ({ messages: [], total: 0 }) });
  await pending;
  assert.equal(model.messages.length, 1);
  const next = model.loadHistory('p1');
  resolveHistory({ ok: true, json: async () => ({ messages: [{ id: 55, role: 'assistant', content: 'Saved partial', partial: true }], total: 1 }) });
  await next;
  assert.equal(model.messages.length, 1);
  assert.equal(model.messages[0].request_id, 'history-request');
  assert.equal(model.messages[0].partial, true);
  const stale = model.loadHistory('p1');
  model.currentSessionId = 'p2'; model.agentViewChanged(); model.messages = [];
  resolveHistory({ ok: true, json: async () => ({ messages: [{ id: 55, role: 'assistant', content: 'Old profile' }] }) });
  await stale;
  assert.equal(model.messages.length, 0);
});

test('group history checks group ownership rather than a single-chat session variable', async () => {
  const { model } = harness(async () => ({ ok: true, json: async () => ({ messages: [{ id: 56, role: 'assistant', content: 'Group reply' }] }) }));
  model.currentSessionId = null; model.currentGroupId = 'g1';
  await model.loadGroupHistory('g1');
  assert.equal(model.messages[0].content, 'Group reply');
  model.messages = [];
  await model.loadGroupHistory('other-group');
  assert.equal(model.messages.length, 0);
});

test('partial server-originated broadcasts are never spoken and wrong-session SSE is ignored', () => {
  const { model, sandbox } = harness(undefined, { reactive: true });
  const broadcast = connectMessages(model, sandbox);
  broadcast({ client_id: '', request_id: 'server-partial', role: 'assistant', content: 'Partial text', partial: true, message_id: 57 });
  assert.equal(model.messages.length, 1);
  assert.equal(model.spoken.length, 0);
  model.currentSessionId = 'p2'; model.agentViewChanged(); model.messages = [];
  broadcast({ client_id: '', request_id: 'old-profile', role: 'assistant', content: 'Wrong chat', message_id: 58 });
  assert.equal(model.messages.length, 0);
});

test('partial replies remain deletable but do not enter manual TTS playback', async () => {
  let deleted;
  const { model } = harness(async (url, options) => { deleted = { url, method: options.method }; return { ok: true }; });
  model.messages = [{ id: 59, role: 'assistant', content: 'Partial', partial: true }];
  model._absoluteIdx = index => index;
  model.replayTTS(0);
  assert.equal(model.spoken.length, 0);
  await model.deleteMessage(0);
  assert.equal(deleted.method, 'DELETE');
  assert.match(deleted.url, /\/sessions\/p1\/messages\/by-id\/59$/);
  assert.equal(model.messages.length, 0);
});

test('deleting a bubble invalidates an older Memory history page', async () => {
  const target = { id: 61, role: 'assistant', content: 'This source message was deleted.' };
  const keep = { id: 60, role: 'user', content: 'This source message remains.' };
  let finishOldPage, deleted = false;
  const historyReads = [];
  const search = 'source message';
  const { model } = harness(async (url, options) => {
    if (options?.method === 'DELETE') {
      assert.match(url, /\/sessions\/p1\/messages\/by-id\/61$/);
      deleted = true;
      return { ok: true };
    }
    assert.match(url, /\/sessions\/p1\/chat_history\?/);
    historyReads.push({ search: new URL(url).searchParams.get('q'), cache: options?.cache });
    if (!deleted) return new Promise(resolve => { finishOldPage = resolve; });
    return { ok: true, json: async () => ({ messages: [keep], total: 1 }) };
  });
  model.selectMemoryProfile('p1');
  model.msgDisplayCount = 60;
  model.messages = [keep, target];
  model.chatHistory = [target, keep];
  model.chatHistoryTotal = 2;
  const oldPage = model.loadChatHistory('p1', true, search);

  await model.deleteMessage(1);
  assert.equal(deleted, true);
  assert.deepEqual(Array.from(model.messages, row => row.id), [60]);
  finishOldPage({ ok: true, json: async () => ({ messages: [target, keep], total: 2 }) });
  await oldPage;
  await flushViewSync();

  assert.deepEqual(Array.from(model.messages, row => row.id), [60]);
  assert.deepEqual(Array.from(model.chatHistory, row => row.id), [60]);
  assert.equal(model.chatHistoryTotal, 1);
  assert.equal(model.chatHistoryAppliedSearch, search);
  assert.deepEqual(historyReads, [{ search, cache: 'no-store' }, { search, cache: 'no-store' }]);
});

test('run refresh prunes missing unchanged records only for the polled profile', async () => {
  const { model, sandbox } = harness(undefined, { reactive: true });
  model.receiveAgentEvent(event(1, 'completed', { run_id: 'removed' }));
  model.receiveAgentEvent(event(1, 'completed', { run_id: 'kept' }));
  model.receiveAgentEvent(event(1, 'completed', { run_id: 'other', profile_id: 'p2', session_id: 'p2' }));
  const polled = [];
  model.agentFetch = async url => {
    polled.push(url);
    return { runs: [{ ...event(1, 'completed', { run_id: 'kept' }), id: 'kept', state: 'completed', events: [] }] };
  };
  await sandbox.AgentUIMixin.methods.refreshAgentRuns.call(model);
  assert.equal(polled.length, 1);
  assert.match(polled[0], /profile_id=p1$/);
  assert.deepEqual(Object.values(model.agentRuns).map(run => run.run_id).sort(), ['kept', 'other']);
});

test('run refresh preserves missing entries changed or created during the fetch', async () => {
  const { model, sandbox } = harness(undefined, { reactive: true });
  model.receiveAgentEvent(event(1, 'started', { run_id: 'updated' }));
  model.receiveAgentEvent(event(1, 'completed', { run_id: 'removed' }));
  model.agentFetch = async () => {
    model.receiveAgentEvent(event(2, 'tool_call', { run_id: 'updated', call_id: 'c1', tool_name: 'timer_create' }));
    model.receiveAgentEvent(event(1, 'started', { run_id: 'new' }));
    return { runs: [] };
  };
  await sandbox.AgentUIMixin.methods.refreshAgentRuns.call(model);
  assert.deepEqual(Object.values(model.agentRuns).map(run => run.run_id).sort(), ['new', 'updated']);
  assert.equal(model.agentRuns[api.keyOf(event(1, 'started', { run_id: 'updated' }))].sequence, 2);
});

test('failed run refresh does not prune previously known records', async () => {
  const { model, sandbox } = harness(undefined, { reactive: true });
  model.receiveAgentEvent(event(1, 'completed'));
  model.agentFetch = async () => { throw new Error('offline'); };
  await sandbox.AgentUIMixin.methods.refreshAgentRuns.call(model);
  assert.equal(Object.values(model.agentRuns).length, 1);
  assert.equal(model.agentRunErrors.p1, 'offline');
});

test('pruning during cancel or approval leaves late acknowledgments harmless', async () => {
  for (const action of ['cancel', 'approval']) {
    const { model, sandbox } = harness(undefined, { reactive: true });
    model.receiveAgentEvent(event(1, action === 'approval' ? 'approval_requested' : 'started', { approval_id: 'a1' }));
    const key = api.keyOf(event(1));
    model.agentFetch = async url => {
      if (url.includes('?profile_id=')) return { runs: [] };
      await sandbox.AgentUIMixin.methods.refreshAgentRuns.call(model);
      return { accepted: true, state: 'cancelled' };
    };
    if (action === 'cancel') await model.cancelAgentRun(model.agentRuns[key]);
    else await model.answerAgentApproval(model.agentRuns[key], 'rejected');
    assert.equal(Object.values(model.agentRuns).length, 0);
  }
});

test('plain running task stays hidden while attached but is stoppable after A-B-A', async () => {
  const { model } = harness(undefined, { reactive: true });
  const context = { requestId: 'slow-a-request', sessionId: 'p1', viewVersion: 0, runKey: null };
  model.agentChatContext = context;
  model.isStreaming = true;
  model.receiveAgentEvent(event(1, 'started', { request_id: context.requestId }), context);
  assert.equal(model.currentAgentRuns.length, 0);
  assert.notEqual(context, model.agentChatContext);
  model.currentSessionId = 'p2'; model.agentViewChanged();
  assert.equal(model.currentAgentRuns.length, 0);
  model.currentSessionId = 'p1'; model.agentViewChanged();
  assert.equal(model.isStreaming, false);
  assert.equal(model.currentAgentRuns.length, 1);
  assert.equal(model.currentAgentRuns[0].state, 'running');
  assert.equal(model.agentWorkspaceOpen, false);
  let posted;
  model.agentFetch = async (url, options) => { posted = { url, body: JSON.parse(options.body) }; return { accepted: true, state: 'cancelling' }; };
  await model.cancelAgentRun(model.currentAgentRuns[0]);
  assert.match(posted.url, /\/r1\/cancel$/);
  assert.equal(posted.body.profile_id, 'p1');
  assert.equal(model.currentAgentRuns[0].cancelling, true);
  model.receiveAgentEvent(event(2, 'cancelled', { request_id: context.requestId }));
  assert.equal(model.currentAgentRuns.length, 0);
});

test('same visible view with a different request nonce cannot hide an older active run', () => {
  const { model } = harness(undefined, { reactive: true });
  model.receiveAgentEvent(event(1, 'started', { request_id: 'original-request' }));
  model.agentChatContext = { requestId: 'different-request', sessionId: 'p1', viewVersion: 0, runKey: api.keyOf(event(1)) };
  model.isStreaming = true;
  assert.equal(model.currentAgentRuns.length, 1);
  model.agentChatContext.requestId = 'original-request';
  assert.equal(model.currentAgentRuns.length, 0);
  model.agentChatContext.requestId = 'different-request';
  model.receiveAgentEvent(event(2, 'completed', { request_id: 'original-request' }));
  assert.equal(model.currentAgentRuns.length, 0);
  assert.equal(Object.values(model.agentRuns).length, 1);
});

test('actual switchSession detaches a known native single-chat run and switches API/history/view', async () => {
  const requests = [];
  const { model, sandbox } = harness(async (url, options) => {
    requests.push({ url, method: options?.method, body: options?.body ? JSON.parse(options.body) : undefined });
    if (url.endsWith('/api/agent/view')) return { ok: true, json: async () => ({ ok: true }) };
    if (url.endsWith('/sessions/switch')) return { ok: true, json: async () => ({ ok: true, display_name: 'Two' }) };
    if (url.includes('/sessions/p2/history')) return { ok: true, json: async () => ({ messages: [{ id: 60, role: 'assistant', content: 'Profile B history' }] }) };
    throw new Error('Unexpected request: ' + url);
  }, { reactive: true });
  model.sessions = [{ id: 'p1', display_name: 'One', is_current: true }, { id: 'p2', display_name: 'Two', avatar: 'two.png' }];
  model.isStreaming = true;
  model.streamingText = 'Profile A prefix';
  model.messages = [{ role: 'user', content: 'Profile A message' }];
  const context = { sessionId: 'p1', requestId: 'switch-native-request', viewVersion: 0, runKey: null };
  model.agentChatContext = context;
  model.receiveAgentEvent(event(1, 'started', { request_id: context.requestId }), context);
  let aborted = false, subscribed;
  model._chatAbortController = { abort() { aborted = true; } };
  model.subscribeEvents = session => { subscribed = session; };
  model.fetchStatus = model.fetchAseStatus = () => {};
  const stopWatching = realVue.watch(() => model.currentSessionId,
    () => sandbox.AgentUIMixin.watch.currentSessionId.call(model));
  try {
    await model.switchSession('p2');
    await realVue.nextTick();
    assert.equal(requests[0].url, 'http://fixture.test/sessions/switch');
    assert.equal(requests[0].method, 'POST');
    assert.deepEqual(requests[0].body, { session_id: 'p2' });
    assert.equal(requests.length, 3);
    assert.deepEqual(requests.find(request => request.url.endsWith('/api/agent/view')),
      { url: 'http://fixture.test/api/agent/view', method: 'POST', body: { group_chat: false } });
    assert.equal(model.currentSessionId, 'p2');
    assert.equal(model.currentSessionName, 'Two');
    assert.equal(model.currentSessionAvatar, 'two.png');
    assert.equal(subscribed, 'p2');
    assert.equal(model.sessions.find(s => s.id === 'p2').is_current, true);
    assert.equal(model.sessions.find(s => s.id === 'p1').is_current, false);
    assert.equal(model.messages.length, 1);
    assert.equal(model.messages[0].content, 'Profile B history');
    assert.equal(model.isStreaming, false);
    assert.equal(model.streamingText, '');
    assert.equal(model.agentChatIsVisible(context), false);
    assert.equal(model.agentRuns[context.runKey].profile_id, 'p1');
    assert.equal(model.agentRuns[context.runKey].state, 'running');
    assert.equal(model.currentAgentRuns.length, 0);
    assert.equal(aborted, false);
  } finally { stopWatching(); }
});

test('actual switchSession still blocks group, pre-run VLM, and legacy streams', async () => {
  for (const scenario of [
    { name: 'group', currentGroupId: 'g1', agentChatContext: { runKey: 'known', requestId: 'group-request' } },
    { name: 'pre-run VLM', pendingScreenshot: 'data:image/png;base64,AA==', agentChatContext: { runKey: null, requestId: 'vlm-request' } },
    { name: 'legacy', agentChatContext: null },
    { name: 'unknown native run', agentChatContext: { requestId: 'unknown-request', runKey: null } },
  ]) {
    let requested = false;
    const { model } = harness(async () => { requested = true; return { ok: true, json: async () => ({ ok: true }) }; }, { reactive: true });
    Object.assign(model, scenario, { isStreaming: true, streamingText: 'Existing reply' });
    await model.switchSession('p2');
    assert.equal(requested, false, scenario.name);
    assert.equal(model.currentSessionId, 'p1', scenario.name);
    assert.equal(model.isStreaming, true, scenario.name);
    assert.equal(model.streamingText, 'Existing reply', scenario.name);
  }
});

test('foreground request is bound to one active chat and cannot fall back to screen sharing', async () => {
  let captures = 0;
  const calls = [];
  const desktop = {isElectron: true, observeWindow: async id => { captures++; return 'synthetic'; }};
  const { model } = harness(async (url, options) => calls.push([url, JSON.parse(options.body)]), {desktop});
  const event = {capture_id:'a'.repeat(40),window_id:'42'};
  await model._observeWindow('elsewhere', event);
  await model._observeWindow('p1', {...event,capture_id:'bad'});
  await model._observeWindow('p1', event);
  assert.equal(captures, 1);
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0][1], {capture_id:event.capture_id,image_b64:'synthetic',triggered_by:'foreground'});
  model.captureMode = 'off';
  await model._observeWindow('p1', event);
  assert.equal(captures, 1);
  model.captureMode = 'smart';
  desktop.observeWindow = async () => { model.captureMode = 'off'; return 'in-flight'; };
  await model._observeWindow('p1', event);
  assert.equal(calls.length, 1);
  model.captureMode = 'smart';
  desktop.observeWindow = async () => { model.currentSessionId = 'p2'; return 'late'; };
  await model._observeWindow('p1', event);
  assert.equal(calls.length, 1);
});

test('adaptive Electron IPC returns only the requested window and fails closed on lock', async () => {
  const source = fs.readFileSync(path.join(__dirname, '../main.js'), 'utf8');
  const begin = source.indexOf("ipcMain.handle('observe-window'");
  const end = source.indexOf("ipcMain.handle('take-screenshot'", begin);
  const frame = {url:'http://127.0.0.1:7777/'};
  const sender = {mainFrame:frame};
  let handler, locked = false, calls = 0, empty = false;
  const widths = [];
  vm.runInNewContext(source.slice(begin,end), {
    SERVER_URL:frame.url, process:{platform:'win32'}, URL,
    mainWindow:{webContents:sender,isDestroyed:()=>false},
    ipcMain:{handle:(_,callback)=>{handler=callback;}},
    powerMonitor:{getSystemIdleState:()=>locked?'locked':'active'},
    desktopCapturer:{getSources:async ({types,thumbnailSize})=>{
      widths.push(thumbnailSize.width);
      calls++;
      if (types.join(',') !== 'window') throw new Error('unexpected screen capture');
      return ['window:5:0','window:42:0'].map(id=>({id,thumbnail:{
        isEmpty:()=>empty && (empty==='always' || thumbnailSize.width===1280), toPNG:()=>Buffer.from(id),
      }}));
    }},
  });
  const evt = {sender,senderFrame:frame};
  assert.equal(await handler(evt,'42'),Buffer.from('window:42:0').toString('base64'));
  empty = true;
  assert.equal(await handler(evt,'42'),Buffer.from('window:42:0').toString('base64'));
  assert.deepEqual(widths.slice(-2), [1280,640]);
  empty = 'always';
  assert.equal(await handler(evt,'42'),null);
  assert.equal(await handler(evt,'8'),null);
  assert.equal(await handler({...evt,senderFrame:{}},'42'),null);
  locked=true;
  assert.equal(await handler(evt,'42'),null);
  assert.equal(calls,6);
});

test('direct command output opens help without an assistant message, speech or pet bubble', async () => {
  const { model } = harness(async () => streamResponse([{ done: true, command_result: '/help <option>' }]));
  model.inputText = '/help';
  let opened = 0;
  const bubbles = [];
  model.petFeed = { bubble: (...args) => bubbles.push(args), reset() {} };
  model.$refs = { commandOutputText: {}, commandOutput: { showModal: () => opened++ } };
  await model.sendMessage();
  assert.equal(opened, 1);
  assert.equal(model.$refs.commandOutputText.textContent, '/help <option>');
  assert.equal(model.messages.filter(m => m.role === 'assistant').length, 0);
  assert.equal(model.spoken.length, 0);
  assert.equal(bubbles.length, 0);
  assert.equal(model.isStreaming, false);
});

test('offline countdown remains visible without replaying an expiry notification', async () => {
  const { model, app } = harness(async () => ({ ok: true, json: async () => ({ timers: [
    { id: 'offline', kind: 'reminder', seconds: 60, status: 'missed', session_id: 'p1' },
  ] }) }));
  let notices = 0;
  model.notifyDatedReminder = () => { notices++; };
  await app.methods.refreshTimers.call(model);
  assert.equal(model.timerList[0].status, 'missed');
  assert.equal(notices, 0);
});
