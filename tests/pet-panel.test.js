'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function fixture() {
  class Element {
    constructor() {
      this.hidden = false;
      this.children = [];
      this.classList = { toggle() {} };
      this.dataset = {};
      this.value = this.textContent = '';
      this.scrollTop = this.scrollHeight = this.clientHeight = 0;
    }
    get lastElementChild() { return this.children.at(-1); }
    replaceChildren(...children) { this.children = children; }
    addEventListener() {}
    setAttribute(key, value) { this[key] = value; }
    focus() {}
    removeAttribute() {}
  }
  const nodes = {};
  const get = id => nodes[id] ||= new Element();
  get('recent').hidden = get('last').hidden = true;
  const document = { documentElement: { lang:'en' }, createElement: () => new Element() };
  const source = fs.readFileSync(path.join(__dirname, '../desktop-pet/panel.js'), 'utf8');
  const make = vm.runInNewContext(source + '\nquickPanel', { document, window:new Element() });
  const input = new Element();
  const panel = make({ control() {} }, get, input, (_, en) => en, () => 'p1');
  panel.open();
  return { panel, get, input };
}

test('quick chat does not open history on initial load, new replies or draft changes', () => {
  const { panel, get, input } = fixture();
  const items = [{ role:'assistant',text:'Previous' }];
  panel.event({ type:'recent',items });
  assert.ok(get('recent').hidden && get('last').hidden);
  get('answer').scrollTop = 90;
  panel.event({ type:'bubble',text:'New' });
  assert.equal(get('answer').textContent,'New');
  assert.equal(get('answer').scrollTop,0);
  assert.ok(!get('last').hidden && get('recent').hidden);
  input.value = 'Draft';
  get('history').onclick();
  assert.ok(get('last').hidden && !get('recent').hidden);
  assert.equal(get('history')['aria-expanded'],'true');
  get('history').onclick();
  get('clear').onclick();
  assert.ok(get('recent').hidden && get('last').hidden);
  assert.equal(input.value,'Draft');
  assert.equal(get('recent').children.length,1);
  panel.close();
  assert.equal(get('recent').children.length,0);
});

test('an open panel still shows the reply when floating bubbles are disabled', () => {
  const { panel, get } = fixture();
  const items = [{ role:'user',text:'Question' }];
  panel.event({ type:'recent',items });
  panel.event({ type:'recent',items:[...items,{ role:'assistant',text:'Answer' }] });
  assert.equal(get('answer').textContent,'Answer');
  assert.equal(get('last').hidden,false);
  panel.sent();
  assert.ok(get('last').hidden && get('recent').hidden);
});
