const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const test = require('node:test');

const root = join(__dirname, '..');
const html = readFileSync(join(root, 'static', 'index.html'), 'utf8');
const css = readFileSync(join(root, 'static', 'css', 'settings.css'), 'utf8');
const picker = html.split('<div class="theme-picker">')[1].split('<!--')[0];

test('every selectable theme previews the same palette tokens as settings', () => {
  const cards = [...picker.matchAll(/data-theme-palette="([^"]+)"/g)].map(match => match[1]);
  const themes = [...picker.matchAll(/applyTheme\('([^']*)'\)/g)].map(match => match[1] || 'purple');
  assert.equal(themes.length, 12);
  assert.ok(themes.includes('graphite'));
  assert.deepEqual(cards, themes);
  assert.equal(new Set(cards).size, 12);
  assert.doesNotMatch(picker, /class="theme-swatch-(?:bar|body)"\s+style=/);
  for (const theme of cards) {
    const selector = css.indexOf(`[data-theme-palette="${theme}"]`);
    assert.ok(selector >= 0, `Missing palette for ${theme}`);
    const brace = css.indexOf('{', selector);
    const block = css.slice(brace, css.indexOf('}', brace));
    for (const role of ['page', 'card', 'nav', 'border', 'primary', 'secondary', 'accent']) {
      assert.match(block, new RegExp(`--settings-palette-${role}: #[a-f0-9]{6}`, 'i'), `${theme} needs ${role}`);
    }
  }
  assert.match(css, /\.theme-swatch-bar\s*\{[^}]*var\(--settings-palette-accent\)/);
  assert.match(css, /\.theme-swatch-body\s*\{[^}]*var\(--settings-palette-card\)/);
});

test('the settings drawer consumes palette roles through its scoped theme variables', () => {
  const block = css.match(/(?:^|\n)\.settings-drawer\s*\{([^}]+)\}/)[1];
  for (const [token, role] of Object.entries({
    'bg-panel': 'page', 'bg-app': 'card', 'bg-sidebar': 'nav',
    border: 'border', 'text-primary': 'primary', 'text-secondary': 'secondary', accent: 'accent',
  })) {
    assert.match(block, new RegExp(`--${token}: var\\(--settings-palette-${role}\\)`));
  }
});

test('settings headings and field labels use the primary color, with drawer-local tertiary text', () => {
  assert.match(css, /\.settings-drawer :is\(\.s-card-title, \.form-label\)\s*\{\s*color: var\(--text-primary\)/);
  const block = css.match(/(?:^|\n)\.settings-drawer\s*\{([^}]+)\}/)[1];
  assert.match(block, /--text-tertiary: color-mix\(in srgb, var\(--text-secondary\) \d+%, var\(--bg-app\)\)/);
});

test('chat and settings share readable theme colours', () => {
  const styles = readFileSync(join(root, 'static', 'css', 'styles.css'), 'utf8');
  function luminance(hex) {
    const channels = hex.match(/../g).map(c => parseInt(c,16) / 255)
      .map(c => c <= .04045 ? c/12.92 : ((c+.055)/1.055)**2.4);
    return .2126*channels[0] + .7152*channels[1] + .0722*channels[2];
  }
  for (const [,theme] of picker.matchAll(/data-theme-palette="([^"]+)"/g)) {
    const tokens = styles.split('[data-theme="'+theme+'"] {')[1].split('}')[0];
    const palette = css.split('[data-theme-palette="'+theme+'"] {')[1].split('}')[0];
    const values = Object.fromEntries([...tokens.matchAll(/--([a-z-]+): #([a-f0-9]{6});/gi)].map(([,k,v])=>[k,v]));
    for (const [role,key] of Object.entries({page:'bg-app',card:'bg-panel',nav:'bg-sidebar',
      border:'border',primary:'text-primary',secondary:'text-secondary',accent:'accent'})) {
      assert.ok(palette.includes('--settings-palette-'+role+': #'+values[key]+';'),theme+' '+role);
    }
    for (const bg of ['bg-app','bg-panel','bg-sidebar','bg-bubble-user']) {
      for (const fg of ['text-primary','text-secondary','accent']) {
        const a=luminance(values[bg]), b=luminance(values[fg]);
        assert.ok((Math.max(a,b)+.05)/(Math.min(a,b)+.05)>=4.5,theme+' '+bg+' '+fg);
      }
    }
  }
});
