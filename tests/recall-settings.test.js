const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const read = (file) => fs.readFileSync(file, 'utf8');
test('event recall: scoped controls and a local-only preview', () => {
  const html = read('static/index.html');
  const settings = read('static/js/settings.js');
  assert.doesNotMatch(html,/memTokenCap|\.recall_budget/);
  for (const name of ['memory_v2_enabled','recall_feedback']) {
    for (const form of ['memoryGlobalForm','memoryTabProfileForm']) {
      assert.ok(html.includes(form + '.' + name), name);
    }
  }
  assert.ok(settings.includes('this.beginMemoryRequest(pid,'));
  assert.ok(html.includes('recallResult.trace'));
  assert.ok(html.includes('memoryStatus?.v2'));
  assert.equal(read('static/js/i18n.js').match(/memRecallLocal:/g).length, 2);
});
