const { readFileSync } = require('node:fs');
const assert = require('node:assert/strict');
const { join } = require('node:path');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');

const html = readFileSync(join(__dirname, '../static/index.html'), 'utf8');
const panel = (name, next) => html.slice(
  html.indexOf(`v-if="activeTab === '${name}'"`),
  html.indexOf(`v-if="activeTab === '${next}'"`),
);

test('proactive topic sources and screenshot controls live together in Behavior', () => {
  const models = panel('llm', 'tts');
  const behavior = panel('behavior', 'system');
  for (const field of ['topic_discovery.enabled', 'topic_discovery.sources.web_research.enabled',
    'vlm_ase_wait_seconds', 'ase_vlm_mode']) {
    assert.ok(behavior.includes(`reflectionForm.${field}`), field);
    assert.ok(!models.includes(`reflectionForm.${field}`), field);
  }
  assert.ok(models.includes('reflectionForm.vlm_model_preset'));
  assert.doesNotMatch(behavior, /reflectionForm\.vlm_for_(?:ase|chat)\b/);
  const screen = behavior.indexOf("v-if=\"behaviorSubTab === 'screen'\"");
  assert.ok(screen > 0);
  assert.doesNotMatch(behavior.slice(0, screen), /behavior-screenshot-settings|ase_vlm_mode/);
  assert.match(behavior.slice(screen), /behavior-screenshot-settings/);
  assert.match(models, /'behavior-screenshot-settings', 'screen'/);
  assert.ok(!behavior.includes('sources.random_api.http_url'));
  assert.ok(!behavior.includes("'user_life'"));
  assert.ok(!panel('tools', 'behavior').includes('manualTrendFetch'));
});

test('Models links to the persona memory extraction editor without changing persona selection', () => {
  const models = panel('llm', 'tts');
  const memory = html.slice(html.indexOf(`v-if="activeTab === 'memory' || isMemoryBrowser"`));
  assert.ok(!models.includes('v-model="selectedProfileId"'));
  assert.ok(!models.includes('v-model="memoryTabProfileForm.extraction_llm_preset"'));
  const preset = memory.match(/<select id="memory-extraction-model"[\s\S]*?<\/select>/)?.[0] || '';
  assert.ok(preset.includes('v-model="memoryTabProfileForm.extraction_llm_preset"'));
  assert.ok(preset.includes('<option :value="null">{{ t(\'optInheritGlobal\') }}</option>'));
  assert.ok(preset.includes('<option value="">{{ t(\'optActiveModel\') }}</option>'));
});

test('autosave feedback belongs to its section and persona', () => {
  const script = readFileSync(join(__dirname, '../static/js/settings.js'), 'utf8');
  const timers = [];
  const mixin = runInNewContext(script + '\nSettingsMixin', { setTimeout: callback => timers.push(callback), clearTimeout() {} });
  const state = mixin.data();
  const { setAutoSaveState, settingsSaveState } = mixin.methods;
  setAutoSaveState.call(state, 'reflection', 'saving');
  setAutoSaveState.call(state, 'profile', 'saved', 'a');
  setAutoSaveState.call(state, 'profile', 'error', 'b');
  assert.equal(settingsSaveState.call(state, 'reflection'), 'saving');
  assert.equal(settingsSaveState.call(state, 'profile', 'a'), 'saved');
  assert.equal(settingsSaveState.call(state, 'profile', 'b'), 'error');
  setAutoSaveState.call(state, 'profile', 'saving', 'a');
  timers[0]();
  assert.equal(settingsSaveState.call(state, 'profile', 'a'), 'saving');
});


test('settings tabs restore their own scroll without overriding direct section navigation', () => {
  const script = readFileSync(join(__dirname, '../static/js/settings.js'), 'utf8');
  const mixin = runInNewContext(script + '\nSettingsMixin');
  const memory = { scrollTop: 225 };
  const body = { scrollTop: 370, querySelector: () => memory };
  const queue = [];
  const state = Object.assign(mixin.data(), {
    settingsOpen: true,
    activeTab: 'llm',
    $refs: { settingsBodyScroll: body },
    $nextTick: callback => queue.push(callback),
    settingsScrollContainer: mixin.methods.settingsScrollContainer,
  });
  const switchTab = mixin.methods.switchSettingsScroll.bind(state);
  switchTab('llm', 'onboarding');
  queue.shift()();
  assert.equal(body.scrollTop, 0);
  state.activeTab = 'onboarding';
  switchTab('onboarding', 'memory');
  queue.shift()();
  assert.equal(body.scrollTop, 370);
  assert.equal(state.settingsTabScroll.memory, 225);
  state.settingsScrollTargetTab = 'llm';
  state.activeTab = 'llm';
  switchTab('llm', 'onboarding');
  assert.equal(queue.length, 0);
  assert.equal(state.settingsScrollTargetTab, '');
});


test('memory browser and settings use distinct views and maintenance has a collapsed cleanup section', () => {
  const browser = html.indexOf('class="memory-panel-content"');
  const settings = html.indexOf('class="memory-panel-settings"');
  assert.ok(browser > 0 && settings > browser);
  assert.match(html.slice(browser - 65, browser), /v-if="isMemoryBrowser"/);
  assert.match(html.slice(settings - 65, settings), /v-else/);
  const maintenance = html.slice(html.indexOf("memoryActiveSubTab === 'maintenance'"), html.indexOf("memoryActiveSubTab === 'vectors'"));
  assert.match(maintenance, /<details class="[^"]*memory-cleanup/);
  assert.match(maintenance, /<button[^>]+class="s-btn s-btn-secondary"[^>]+@click="loadForgettingPreview/);
});

test('manual memory curation exposes its preview and apply separately from local maintenance', () => {
  const memory = html.slice(html.indexOf('class="memory-panel-content"'), html.indexOf('class="memory-panel-settings"'));
  const window = {};
  runInNewContext(readFileSync(join(__dirname, '../static/js/api-paths.js'), 'utf8'), { window });
  const { API_PATHS } = window;
  assert.equal(API_PATHS.memoryCurationPreview('a/b'), '/memory/a%2Fb/curation/preview');
  assert.equal(API_PATHS.memoryCurationApply('a/b'), '/memory/a%2Fb/curation/apply');
  assert.equal(API_PATHS.memoryFactRestore('a/b', 'f/1'), '/memory/a%2Fb/facts/f%2F1/restore');
  for (const binding of [
    'factFilterStatus', 'fact.archive_note', 'fact.review_note', 'memoryArchiveRecallLabel(fact)',
    'restoreMemoryFact(fact)', 'loadForgettingPreview(memoryProfileId)', 'loadMemoryCurationPreview(memoryProfileId)',
    'hintMemoryCurationModel', 'applyMemoryCuration()', 'item.content', 'item.reason', 'item.target_content',
    'item.archive_reason', 'memoryCurationCounts', 'memoryCurationResult',
    'v-model="memoryCurationSelection"', ':value="item.fact_id"', 'btnMemoryCurationMarkReviewed',
  ]) assert.ok(memory.includes(binding), binding);
});

test('manual batch preview names the shared settings and exposes the selection count', () => {
  const window = {};
  runInNewContext(readFileSync(join(__dirname, '../static/js/i18n.js'), 'utf8'), { window });
  assert.match(window.LOCALES.en.hintMemoryCurationModel, /batch.*batch size.*prompt.*protections.*Daily Forgetting/i);
  assert.match(window.LOCALES.zh.hintMemoryCurationModel, /批量.*每日遗忘.*每轮条数.*提示词.*保护/);
  assert.match(window.LOCALES.en.hintCurationBatchSize, /scheduled review.*manual batch preview/);
  assert.match(window.LOCALES.zh.hintCurationBatchSize, /计划审阅.*手动批量预览/);
  assert.match(html, /<button[^>]*aria-describedby="memory-curation-hint"[^>]*@click="loadMemoryCurationPreview/);
  assert.match(html, /<p id="memory-curation-hint"[^>]*>\{\{ t\('hintMemoryCurationModel'\) \}\}/);
  assert.match(html, /id="memory-curation-preview"[^>]*role="region"[^>]*aria-labelledby="memory-curation-preview-title"/);
  assert.match(html, /id="memory-curation-preview-title"[^>]*>[\s\S]*?memoryCurationPromoted \? 'memCurationPreviewTitle' : 'memCurationBatchPreviewTitle'/);
  assert.match(html, /role="status"[^>]*>\s*\{\{ t\('memCurationPreviewCount'\)[\s\S]*?\.replace\('\{selected\}', memoryCurationSelection.length\)[\s\S]*?\.replace\('\{total\}', memoryCurationPreview.items.length\)/);
});

test('the preview offers Confirm review for an all-Keep batch', () => {
  const window = {};
  runInNewContext(readFileSync(join(__dirname, '../static/js/i18n.js'), 'utf8'), { window });
  assert.equal(window.LOCALES.en.btnMemoryCurationMarkReviewed, 'Confirm review');
  assert.equal(window.LOCALES.zh.btnMemoryCurationMarkReviewed, '确认审核');
  assert.match(html, /v-if="memoryCurationSelection.length \|\| memoryCurationCanConfirmReview"[^>]*>\s*<button id="memory-curation-apply"/);
});

test('old-store preview separates free browsing from explicit per-row review in Maintenance', () => {
  const window = {};
  for (const filename of ['api-paths.js', 'i18n.js']) {
    runInNewContext(readFileSync(join(__dirname, '../static/js', filename), 'utf8'), { window });
  }
  assert.equal(window.API_PATHS.memoryCurationBulkPreview('a/b'), '/memory/a%2Fb/curation/bulk-preview');
  const bulk = html.match(/<details id="memory-bulk-curation"[\s\S]*?<\/details>/)?.[0] || '';
  assert.match(bulk, /id="memory-bulk-curation-hint"/);
  assert.match(bulk, /aria-describedby="memory-bulk-curation-hint"/);
  assert.match(bulk, /@click="loadMemoryBulkCurationPage\(memoryProfileId\)"/);
  assert.match(bulk, /v-if="item.action === 'pending'"[\s\S]*?<button[^>]*@click="loadMemoryBulkCurationPage\(memoryProfileId, memoryBulkCurationPage.page_cursor, item.fact_id\)"[^>]*>[\s\S]*?btnMemoryBulkCurationReview/);
  assert.match(bulk, /memoryBulkCurationPage.next_cursor !== null/);
  assert.match(bulk, /memoryBulkCurationPage.items/);
  assert.match(bulk, /id="memory-bulk-curation-coverage"/);
  assert.doesNotMatch(bulk, /applyMemoryCuration|type="checkbox"|@toggle/);
  assert.match(window.LOCALES.en.memBulkCurationTitle, /browse old memories/i);
  assert.match(window.LOCALES.en.hintMemoryBulkCuration, /browsing.*free.*review.*one model request.*cache/i);
  assert.match(window.LOCALES.en.hintMemoryBulkCuration, /same prompt and protections as Daily Forgetting/i);
  assert.equal(window.LOCALES.en.memCurationAction_pending, 'Unreviewed');
  assert.match(window.LOCALES.zh.memBulkCurationTitle, /浏览旧记忆/);
  assert.match(window.LOCALES.zh.hintMemoryBulkCuration, /浏览.*免费.*审阅.*一次模型请求.*缓存/);
  assert.match(window.LOCALES.zh.hintMemoryBulkCuration, /与每日遗忘相同的提示词和保护规则/);
});

test('manual and bulk update previews compare the original and proposed text and show optional trim counts', () => {
  const compare = /v-if="item.action === 'update' && item.new_content" class="mem-fact-version-comparison"[\s\S]*?memFactVersionBefore[\s\S]*?\{\{ item.content \}\}[\s\S]*?memFactVersionAfter[\s\S]*?\{\{ item.new_content \}\}/g;
  assert.equal([...html.matchAll(compare)].length, 2);
  assert.match(html, /v-if="memoryCurationResult.trimmed != null"[^>]*>[\s\S]*?\{\{ memoryCurationResult.trimmed \}\}/);
  assert.match(html, /v-if="memoryStatus.curation.latest.counts.trimmed != null"/);
});

test('review scheduling has separate bounded controls and leaves summaries on the daily clock', () => {
  const fields = [['interval', 'curation_interval_days', 30], ['hour', 'curation_run_at_hour', 24],
    ['minute', 'curation_run_at_minute', 60]];
  for (const [scope, model] of [['global', 'memoryGlobalForm'], ['profile', 'memoryTabProfileForm']]) {
    for (const [part, field, options] of fields) {
      const id = 'memory-curation-' + scope + '-' + part;
      const control = html.match(new RegExp('<select id="' + id + '"[\\s\\S]*?</select>'))?.[0] || '';
      assert.ok(html.includes('for="' + id + '"'), id + ' label');
      assert.ok(control.includes('v-model="' + model + '.' + field + '"'), id + ' model');
      assert.match(control, new RegExp('v-for="\\w+ in ' + options + '"'));
      assert.equal(control.includes(':value="null"'), scope === 'profile' || part !== 'interval', id + ' inherit');
    }
  }
  assert.match(html, /v-model\.number="memoryGlobalForm.daily_run_at_hour"/);
  assert.match(html, /v-model\.number="memoryGlobalForm.daily_run_at_minute"/);
  assert.match(html, /v-model="memoryGlobalForm.day_summary_enabled"/);
  assert.match(html, /v-model="memoryTabProfileForm.day_summary_enabled"/);
  assert.equal([...html.matchAll(/t\('hintDaySummarySchedule'\)/g)].length, 2);
  const window = {};
  runInNewContext(readFileSync(join(__dirname, '../static/js/i18n.js'), 'utf8'), { window });
  assert.match(window.LOCALES.en.hintDailyCuration, /at most one model request.*schedule/i);
  assert.match(window.LOCALES.zh.hintDailyCuration, /计划日.*最多一次模型请求/);
  assert.match(window.LOCALES.en.hintDaySummarySchedule, /shared daily clock/i);
});

test('active fact limits have bounded inputs and localized review guidance', () => {
  for (const [scope, form] of [['global', 'memoryGlobalForm'], ['profile', 'memoryTabProfileForm']]) {
    const id = 'memory-curation-' + scope + '-active-limit';
    const control = html.match(new RegExp('<input id="' + id + '"[^>]*>'))?.[0] || '';
    assert.ok(html.includes('for="' + id + '"'));
    assert.ok(control.includes('aria-describedby="' + id + '-hint"'));
    assert.match(control, /type="number" min="1" max="1000000" step="1"/);
    assert.ok(control.includes(':value="' + form + '.curation_active_limit'));
    assert.ok(control.includes(`@change="setMemoryCurationNumber(${form}, 'curation_active_limit', $event.target)"`));
    assert.equal(control.includes(' required'), scope === 'global');
    assert.equal(control.includes("t('optInheritGlobal')"), scope === 'profile');
  }
  const window = {};
  runInNewContext(readFileSync(join(__dirname, '../static/js/i18n.js'), 'utf8'), { window });
  assert.match(window.LOCALES.en.hintCurationActiveLimit, /oldest eligible.*protected.*saved archive/i);
  assert.match(window.LOCALES.zh.hintCurationActiveLimit, /最旧.*受保护.*档案/);
});

test('Daily Forgetting groups the toggle, schedule and limits under the memory switch in both scopes', () => {
  for (const [scope, form, disabled] of [
    ['global', 'memoryGlobalForm', '!memoryGlobalFormLoaded || !memoryGlobalForm.enabled'],
    ['profile', 'memoryTabProfileForm', '!memoryProfileEffectiveEnabled'],
  ]) {
    const group = html.match(new RegExp('<fieldset id="memory-forgetting-' + scope + '"[\\s\\S]*?</fieldset>'))?.[0] || '';
    assert.ok(group.includes(scope === 'profile' ? 'labels.scheduleReview' : 't(\'memSectDailyForgetting\')'), scope);
    assert.ok(group.includes(':disabled="' + disabled + '"'), scope);
    for (const key of ['daily_curation_enabled', 'curation_interval_days', 'curation_run_at_hour',
      'curation_run_at_minute', 'curation_active_limit', 'curation_batch_size']) {
      assert.ok(group.includes(form + '.' + key), scope + ' ' + key);
    }
    const id = 'memory-curation-' + scope + '-batch-size';
    const batch = group.match(new RegExp('<input id="' + id + '"[^>]*>'))?.[0] || '';
    assert.ok(group.includes('for="' + id + '"'));
    assert.ok(batch.includes('aria-describedby="' + id + '-hint"'));
    assert.match(batch, /type="number" min="1" max="100" step="1"/);
    assert.equal(batch.includes(' required'), scope === 'global');
    assert.equal(batch.includes(':placeholder="memoryGlobalForm.curation_batch_size"'), scope === 'profile');
    assert.doesNotMatch(group, /memoryGlobalForm\.daily_run_at_|\.max_history_turns/);
  }
  const window = {};
  runInNewContext(readFileSync(join(__dirname, '../static/js/i18n.js'), 'utf8'), { window });
  assert.equal(window.LOCALES.en.memSectDailyForgetting, 'Daily Forgetting');
  assert.equal(window.LOCALES.zh.memSectDailyForgetting, '每日遗忘');
  assert.match(window.LOCALES.en.hintCurationBatchSize, /1–100/);
  assert.match(window.LOCALES.zh.hintCurationBatchSize, /1–100/);
});

test('memory comes first, with separate summary and vector switches and independent history limits', () => {
  const global = html.slice(html.indexOf('<div v-show="memorySettingsScope === \'global\'">'),
    html.indexOf('<!-- Global auto-save indicator -->'));
  const profile = html.slice(html.indexOf('id="memory-extraction-settings"'), html.indexOf('<!-- Profile auto-save indicator -->'));
  for (const [section, form, parent] of [
    [global, 'memoryGlobalForm', 'memoryGlobalForm.enabled'],
    [profile, 'memoryTabProfileForm', 'memoryProfileEffectiveEnabled'],
  ]) {
    const master = section.indexOf('v-model="' + form + '.enabled"');
    assert.ok(master >= 0);
    for (const field of ['vector_enabled', 'day_summary_enabled', 'daily_curation_enabled']) {
      assert.ok(section.indexOf('v-model="' + form + '.' + field + '"') > master);
    }
    const control = field => section.match(new RegExp('<[^<>]+v-model(?:\\.number)?="' + form + '\\.' + field + '"[^>]*>'))?.[0] || '';
    for (const field of ['vector_enabled', 'day_summary_enabled']) {
      assert.ok(control(field).includes(':disabled="!' + parent + '"'), field);
    }
    assert.ok(control('max_history_turns'));
    assert.ok(!control('max_history_turns').includes(':disabled='));
  }
  assert.ok(profile.indexOf('v-model="memoryTabProfileForm.enabled"') < profile.indexOf('id="memory-extraction-model"'));
  assert.match(global, /v-model\.number="memoryGlobalForm\.semantic_distance"[^>]*:disabled="!memoryGlobalForm\.enabled \|\| !memoryGlobalForm\.vector_enabled"/);
  assert.match(profile, /v-model="memoryTabProfileForm\.semantic_distance"[^>]*:disabled="!memoryProfileEffectiveVectorEnabled"/);
  assert.doesNotMatch(global, /day_summary_keep_days/);
  assert.match(global, /hintDaySummaryKeepDays/);
  for (const key of ['max_messages', 'max_conv_chars']) {
    assert.match(global, new RegExp('v-model\\.number="memoryGlobalForm\\.day_summary_' + key + '"[^>]*:disabled="!memoryGlobalEffectiveDaySummaryEnabled"'));
  }
});

test('daily curation controls are independently addressable and Maintenance renders durable and session results', () => {
  assert.doesNotMatch(html, /v-model="memory(?:GlobalForm|TabProfileForm)\.daily_forgetting_enabled"/);
  assert.match(html, /t\('memIndexMaintenanceTitle'\)/);
  const toggle = html.match(/<input id="memory-daily-curation-global"[^>]*>/)?.[0] || '';
  assert.match(toggle, /v-model="memoryGlobalForm.daily_curation_enabled"/);
  const select = html.match(/<select id="memory-daily-curation-profile"[\s\S]*?<\/select>/)?.[0];
  assert.match(select || '', /v-model="memoryTabProfileForm.daily_curation_enabled"/);
  for (const value of ['null', 'true', 'false']) assert.ok(select.includes(':value="' + value + '"'));
  const maintenance = html.slice(html.indexOf("memoryActiveSubTab === 'maintenance'"), html.indexOf("memoryActiveSubTab === 'vectors'"));
  assert.match(maintenance, /id="memory-curation-latest"/);
  assert.match(maintenance, /id="memory-curation-daily-status"/);
  assert.match(maintenance, /id="memory-curation-index-pending"\s+v-if="memoryStatus.vector_ok && memoryStatus.curation.index_pending"/);
  assert.match(maintenance, /v-if="memoryCurationResult"/);
  for (const key of ['memoryStatus.curation.latest.origin', 'memoryStatus.curation.latest.at',
    'memoryStatus.curation.latest.counts.merged', 'memoryStatus.curation.latest.counts.archived',
    'memoryStatus.curation.latest.counts.reviewed', 'memoryStatus.curation.daily.day', 'memoryStatus.curation.daily.status']) {
    assert.ok(maintenance.includes(key), key);
  }
  const window = {};
  runInNewContext(readFileSync(join(__dirname, '../static/js/i18n.js'), 'utf8'), { window });
  for (const locale of ['en', 'zh']) {
    const keys = ['hintDailyCuration', 'memCurationOrigin_manual', 'memCurationOrigin_daily', 'memCurationIndexPending',
      ...['running', 'completed', 'failed', 'cancelled', 'stale'].map(status => 'memDailyCurationStatus_' + status)];
    for (const key of keys) assert.ok(window.LOCALES[locale][key], locale + ' ' + key);
  }
});

test('the Facts view exposes experiences, original evidence and text changes using localized controls', () => {
  const memory = html.slice(html.indexOf('class="memory-panel-content"'), html.indexOf('class="memory-panel-settings"'));
  const window = {};
  for (const filename of ['api-paths.js', 'i18n.js']) {
    runInNewContext(readFileSync(join(__dirname, '../static/js', filename), 'utf8'), { window });
  }
  assert.equal(window.API_PATHS.memoryFactEvidence('a/b', 'f/1'), '/memory/a%2Fb/facts/f%2F1/evidence');
  assert.match(memory, /<option value="experiences">/);
  assert.match(memory, /:data-fact-id="fact.id"/);
  assert.match(memory, /@toggle="\$event.target.open && loadMemoryFactEvidence\(fact\)"/);
  for (const binding of [
    'fact.kind', 'fact.occurred_from', 'fact.occurred_to', 'fact.retention_reason',
    'item.available', 'item.content', 'item.source', 'item.role', 'item.timestamp', 'item.id',
    'item.start_char', 'item.end_char', 'item.truncated', 'memoryFactHistory.get(fact.id)',
  ]) assert.ok(memory.includes(binding), binding);
  assert.doesNotMatch(memory, /v-html="item.content"/);
  for (const locale of ['en', 'zh']) {
    for (const key of ['memFactFilterExperiences', 'memFactKind_experience', 'memFactOccurredFrom',
      'memFactOccurredTo', 'memFactRetentionReason', 'memFactEvidence', 'memFactEvidenceUnavailable', 'memFactEvidenceTruncated',
      'memFactVersionBefore', 'memFactVersionAfter']) {
      assert.ok(window.LOCALES[locale][key], locale + ' ' + key);
    }
  }
});

test('Memory completion exposes scoped controls and actual daily metrics in both languages', () => {
  const window = {};
  for (const filename of ['api-paths.js', 'i18n.js']) {
    runInNewContext(readFileSync(join(__dirname, '../static/js', filename), 'utf8'), { window });
  }
  assert.equal(window.API_PATHS.memoryFactReview('a/b', 'f/1'), '/memory/a%2Fb/facts/f%2F1/review');
  assert.equal(window.API_PATHS.memoryFactVersionRestore('a/b', 'f/1'), '/memory/a%2Fb/facts/f%2F1/versions/restore');
  assert.equal(window.API_PATHS.memoryCurationBulkPromote('a/b'), '/memory/a%2Fb/curation/bulk-preview/promote');
  for (const binding of ['memoryStatus.counts?.facts', 'memoryStatus.counts.experiences', 'memoryStatus.counts.archived',
    'memoryStatus.counts.expired', 'reviewMemoryFact(fact, \'keep\')', 'startMemoryFactArchive(fact)',
    'v-model="memoryFactActionDraft.reason"', 'restoreMemoryFactVersion(fact, version.version_index)',
    'promoteMemoryBulkCurationItem(memoryBulkCurationPage, item)', 'jumpToMemoryExperience(sum, experience.id)']) {
    assert.ok(html.includes(binding), binding);
  }
  assert.match(html, /v-if="memoryStatus.curation.daily\?\.requests != null"/);
  for (const locale of ['en', 'zh']) {
    const strings = window.LOCALES[locale];
    assert.match(strings.lblEnableDailyCuration, locale === 'en'
      ? /scheduled old-memory review.*supplemental extraction/i : /定期旧记忆审阅与补提取/);
    assert.match(strings.hintDailyCuration, locale === 'en' ? /model.*charges/i : /模型.*费用/);
    for (const field of ['requests', 'dialogue_messages', 'dialogue_slices', 'added', 'updated', 'confirmed', 'merged', 'archived', 'reviewed']) {
      assert.ok(html.includes("'" + field + "'"), field);
      assert.ok(strings['memDailyCurationMetric_' + field], locale + ' ' + field);
    }
    for (const key of ['memFactReviewKeep', 'memFactReviewArchive', 'memFactVersionRestore', 'memBulkCurationPromote', 'memDiaryExperiences']) {
      assert.ok(strings[key], locale + ' ' + key);
    }
  }
});

test('Memory exposes a visible edit conflict and restart from a completed bulk page', () => {
  assert.match(html, /v-if="memoryEditingFact.conflict"[^>]*role="alert"/);
  assert.match(html, /memoryBulkCurationPage && \(memoryBulkCurationError \|\| memoryBulkCurationPage.next_cursor === null\)/);
  assert.match(html, /:data-version-index="version.version_index"/);
  assert.match(html, /memoryCurationCounts.keep && !memoryCurationPromoted/);
});
