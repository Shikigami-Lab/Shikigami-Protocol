const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { createStore } = require('../desktop-pet/assets');

const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=', 'base64');
const image = 'data:image/png;base64,' + png.toString('base64');
const part = { id: 'layer_1', file: 'layers/01.png', x: -1, y: 0, w: 10, h: 10 };
const rig = { schemaVersion: 1, width: 100, height: 100, parts: [part] };

function fixture(t) {
  const root = fs.mkdtempSync(path.join(__dirname, '.pet-assets-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const base = path.join(root, 'data');
  function write(name, value) {
    const file = path.join(root, name);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, Buffer.isBuffer(value) || typeof value === 'string' ? value : JSON.stringify(value));
    return file;
  }
  return { root, base, write, store: createStore(base) };
}

test('layered expressions validate rule references and tile boundaries on import and reload', t => {
  const { write, store } = fixture(t);
  write(part.file, png);
  const atlas = { columns: 1, rows: 1 };
  const rule = { expression: 'rest', when: [{ emotion: 'calm', min: 0.3 }] };
  const model = { ...rig, parts: [{ ...part, atlas }], expressions: { rest: { frame: 0, closed: ['left'] } },
    expressionRules: [rule] };
  const load = changes => store.importModel(write('test.pet.json', { ...model, ...changes }));
  const good = load({});
  assert.deepEqual(store.loadModel(good.id).manifest, model);
  for (const invalid of [
    { parts: [{ ...part, atlas: { columns: 2, rows: 1 } }] },
    { parts: [{ ...part, atlas: { columns: 0, rows: 1 } }] },
    { expressions: { rest: { frame: 1 } } },
    { expressions: { rest: { frame: 0 }, other: { frame: 0 } } },
    { expressions: { rest: { frame: 0, closed: ['other'] } } },
    { expressionRules: [{ ...rule, expression: 'unknown' }] },
    { expressionRules: [{ ...rule, when: [] }] },
    { expressionRules: [{ ...rule, when: [...rule.when, ...rule.when] }] },
    { expressionRules: [{ ...rule, when: [{ emotion: 'calm', min: 0.5, max: 0.1 }] }] },
  ]) assert.throws(() => load(invalid));
  assert.deepEqual(store.getSettings().models, [good]);
});

test('settings keep exact profile ids, normalize values and protect the import catalog', t => {
  const { base, store, write } = fixture(t);
  const initial = store.getSettings();
  assert.deepEqual(initial, { enabled: false, showOnStartup: true, hideFullscreen: false, alwaysOnTop: true, passthrough: true, locked: false,
    profiles: {}, models: [], scenes: [] });
  const source = write('01.png', png);
  const model = store.importModel(source);
  const scene = store.importScene(source);
  fs.unlinkSync(source);
  const saved = store.saveSettings({ ...initial, enabled: true, locked: true, passthrough: false,
    profiles: { 'p.1': { modelId: model.id, sceneId: scene, scale: 7, motion: -1, view: 'face',
      follow: false, expressions: { e: '01' }, actions: { tapBody: '02' } }, P: { view: 'invalid' } } });
  assert.deepEqual(saved.profiles['p.1'], { enabled: true, modelId: model.id, sceneId: scene,
    gaze: 1, lips: 1, blush: 1, physics: 1, ears: 1, tail: 1,
    scale: 2, motion: 0, view: 'face', follow: false, idle: true, touches: true, bubble: true,
    outfit: '', expressions: { e: '01' }, actions: { tapBody: '02' } });
  assert.equal(saved.profiles.P.view, 'full');
  const reopened = createStore(base);
  assert.deepEqual(reopened.getSettings(), saved);
  assert.deepEqual(saved.models, [model]);
  assert.equal(saved.scenes[0].id, scene);
  assert.equal(reopened.loadModel(model.id).files['image.png'], image);
  assert.equal(reopened.loadScene(scene), image);
  assert.equal(reopened.loadModel('../data'), null);
  assert.equal(reopened.loadScene(model.id), '');
  assert.ok(!JSON.stringify(saved).includes(base));
});

function zip(entries) {
  const { crc32 } = require('../desktop-pet/archive');
  const records = [], directory = [];
  let offset = 0;
  for (const [filename, data] of entries) {
    const name = Buffer.from(filename), body = Buffer.from(data);
    const packed = require('node:zlib').deflateRawSync(body);
    const record = Buffer.alloc(30), header = Buffer.alloc(46);
    record.writeUInt32LE(0x04034b50);
    record.writeUInt16LE(8, 8);
    record.writeUInt32LE(crc32(body), 14);
    record.writeUInt32LE(packed.length, 18);
    record.writeUInt32LE(body.length, 22);
    record.writeUInt16LE(name.length, 26);
    header.writeUInt32LE(0x02014b50);
    record.copy(header, 6, 4);
    header.writeUInt32LE(offset, 42);
    records.push(record, name, packed);
    directory.push(header, name);
    offset += record.length + name.length + packed.length;
  }
  const end = Buffer.alloc(22), index = Buffer.concat(directory);
  end.writeUInt32LE(0x06054b50);
  end.writeUInt16LE(entries.length, 8);
  end.writeUInt16LE(entries.length, 10);
  end.writeUInt32LE(index.length, 12);
  end.writeUInt32LE(offset, 16);
  return Buffer.concat([...records,index,end]);
}

test('ZIP resolves only a single model in memory, rejects ambiguous or corrupt packages', t => {
  const { store, write, base } = fixture(t);
  const entry = ['a/b.pet.json', JSON.stringify(rig)], layer = ['a/' + part.file, png];
  const load = bytes => store.importModel(write('m.zip', bytes));
  const good = zip([entry, layer]);
  const model = load(good);
  assert.equal(store.loadModel(model.id).files[part.file], image);
  write('a/' + part.file, png);
  for (const extra of [[entry], [entry, layer, ['../bad', png]], [entry, layer, layer],
    [entry, layer, ['c.pet.json', entry[1]]]]) assert.throws(() => load(zip(extra)));
  const corrupt = Buffer.from(good);
  corrupt[45] ^= 15;
  assert.throws(() => load(corrupt));
  assert.throws(() => load(good.subarray(0, -1)));
  assert.equal(store.getSettings().models.length, 1);
  store.removeModel(model.id);
  assert.equal(fs.existsSync(path.join(base, model.id)), false);
});

test('updates migrate references only after validation and removal protects linked models', t => {
  const { store, write } = fixture(t);
  const file = write('a.png', png);
  const old = store.importModel(file);
  const b = store.importModel(file);
  const cfg = store.saveSettings({ profiles: { first: { modelId: old.id }, second: { modelId: old.id }, third: { modelId: b.id } } });
  assert.throws(() => store.removeModel(old.id));
  assert.throws(() => store.importModel(write('bad.png', 'bad'), old.id));
  assert.deepEqual(store.getSettings(), cfg);
  const next = store.importModel(file, old.id);
  const updated = store.getSettings();
  assert.deepEqual(Object.values(updated.profiles).map(p => p.modelId), [next.id, next.id, b.id]);
  assert.equal(store.loadModel(old.id), null);
  store.saveSettings({ profiles: {} });
  assert.equal(store.removeModel(b.id).models.length, 1);
  assert.ok(fs.existsSync(file));
});

test('failed settings replacement preserves previous file and cleans up temp files', t => {
  const { store, base, write } = fixture(t);
  const before = store.saveSettings({ enabled: true });
  const files = fs.readdirSync(base);
  const rename = t.mock.method(fs, 'renameSync', () => { throw Error('write failed'); });
  assert.throws(() => store.saveSettings({ enabled: false }), /write failed/);
  assert.throws(() => store.importModel(write('01.png', png)), /write failed/);
  rename.mock.restore();
  assert.deepEqual(createStore(base).getSettings(), before);
  assert.deepEqual(fs.readdirSync(base), files);
});

test('rig preserves data extensions and copies only referenced PNGs', t => {
  const { store, write, root } = fixture(t);
  write('layers/01.png', png);
  write('layers/02.js', '');
  const manifest = { ...rig, name: '01', expressions: { a: {} }, motions: { b: [] },
    outfits: { c: {} }, extra: { offset: [0, 1] } };
  const d = store.importModel(write('01.pet.json', manifest));
  assert.deepEqual(d, { id: d.id, kind: 'rig', name: '01', expressions: ['a'], motions: ['b'], outfits: ['c'] });
  fs.unlinkSync(path.join(root, part.file));
  assert.deepEqual(store.loadModel(d.id), { ...d, manifest, files: { [part.file]: image } });
});

test('Cubism resolves only typed local references, including grouped actions', t => {
  const { store, write } = fixture(t);
  const refs = { Moc: '01.moc3', Textures: ['tex/01.png'], Physics: '01.physics3.json',
    Expressions: [{ Name: 'e', File: '01.exp3.json' }], Motions: { idle: [{ File: '01.motion3.json' }] } };
  write(refs.Moc, Buffer.from('MOC3\x01'));
  write(refs.Textures[0], png);
  for (const filename of [refs.Physics, '01.exp3.json', '01.motion3.json']) write(filename, {});
  const load = overrides => store.importModel(write('01.model3.json', { Version: 3, FileReferences: { ...refs, ...overrides } }));
  const model = load({});
  assert.equal(model.kind, 'cubism');
  assert.deepEqual(model.expressions, ['e']);
  assert.deepEqual(model.motions, ['idle']);
  const { files } = store.loadModel(model.id);
  assert.equal(Object.keys(files).length, 5);
  assert.equal(files['tex/01.png'], image);
  assert.match(files[refs.Moc], /^data:application\/octet-stream;base64,/);
  const grouped = load({ Textures: ['./tex/01.png'], Motions: { '': [{ File: './01.motion3.json' }] } });
  assert.deepEqual(grouped.motions, ['01']);
  assert.equal(store.loadModel(grouped.id).files['tex/01.png'], image);
  write('01.html', {});
  for (const bad of [{ Physics: '01.html' }, { Script: '01.html' }, { Textures: ['../01.png'] },
    { Motions: { idle: [{ File: '01.motion3.json', Sound: '01.html' }] } }]) assert.throws(() => load(bad));
  write(refs.Physics, '{"__proto__":{}}');
  assert.throws(() => load({}));
  assert.deepEqual(store.getSettings().models, [model, grouped]);
});

test('invalid paths, unsafe metadata, malformed or oversized inputs never enter catalog', t => {
  const { store, write } = fixture(t);
  write(part.file, png);
  write('01.png', png);
  const attempt = patch => store.importModel(write('layers/01.pet.json', { ...rig, parts: [{ ...part, file: '01.png' }], ...patch }));
  for (const file of ['../01.png', '..\\01.png', '/01.png', 'C:/01.png', '//host/01.png',
    'data:image/png;base64,01.png', '01.png:01.png', '01.html', '01.js', '%2e%2e/01.png']) {
    assert.throws(() => attempt({ parts: [{ ...part, file }] }));
  }
  for (const patch of [{ width: 16385 }, { height: 0 }, { schemaVersion: 2 }, { motions: [] },
    { parts: Array(151).fill(part) }, { parts: [{ ...part, id: 'a.b', file: '01.png' }] },
    { parts: [{ ...part, x: null, file: '01.png' }] }, { extra: JSON.parse('{"__proto__":1}') },
    { extra: 'javascript:0' }]) assert.throws(() => attempt(patch));
  for (const name of ['01.png', '01.js', '01.html', '01.json']) {
    const file = write(name, '<html>');
    assert.throws(() => store.importModel(file));
    assert.throws(() => store.importScene(file));
  }
  const large = write('large.png', png);
  fs.truncateSync(large, 100 * 1024 * 1024);
  assert.throws(() => store.importModel(large));
  assert.deepEqual(store.getSettings().models, []);
  assert.deepEqual(store.getSettings().scenes, []);
});

test('junctions are rejected for nested resources, selected sources and storage', t => {
  const { root, write, store } = fixture(t);
  write('outside/01.png', png);
  const file = write('pack/01.pet.json', rig);
  const link = path.join(root, 'pack/layers');
  fs.symlinkSync(path.join(root, 'outside'), link, 'junction');
  assert.throws(() => store.importModel(file));
  assert.throws(() => store.importScene(path.join(link, '01.png')));
  assert.throws(() => createStore(link).saveSettings({ enabled: true }));
  assert.deepEqual(fs.readdirSync(path.join(root, 'outside')), ['01.png']);
});

test('revalidates cached bytes and rejects filesystem aliases', t => {
  const { root, base, write, store } = fixture(t);
  const file = write('01.png', png);
  const model = store.importModel(file);
  const dir = path.join(base, model.id);
  fs.writeFileSync(path.join(dir, 'entry'), '<html>');
  assert.throws(() => store.loadModel(model.id));
  fs.linkSync(file, path.join(root, '02.png'));
  assert.throws(() => store.importModel(file));
  fs.renameSync(dir, path.join(root, 'moved'));
  write('outside/entry', png);
  fs.symlinkSync(path.join(root, 'outside'), dir, 'junction');
  assert.throws(() => store.loadModel(model.id));
});

test('JPEG scenes require matching type and bounded frame dimensions', t => {
  const { write, store } = fixture(t);
  // Synthetic frame header, no decoder or app required.
  const frame = Buffer.from('ffd8ffe000040000ffc0000b080001000101011100ffd9', 'hex');
  const id = store.importScene(write('01.jpeg', frame));
  assert.equal(store.loadScene(id), 'data:image/jpeg;base64,' + frame.toString('base64'));
  assert.throws(() => store.importScene(write('01.png', frame)));
  frame.writeUInt16BE(65535, 13);
  assert.throws(() => store.importScene(write('02.jpg', frame)));
});

test('limits aggregate pixel count, JSON depth and reference count', t => {
  const { write, store } = fixture(t);
  const large = Buffer.from(png);
  large.writeUInt32BE(8192, 16);
  large.writeUInt32BE(4096, 20);
  const parts = [1, 2, 3].map(i => {
    const file = i + '.png';
    write(file, large);
    return { ...part, id: 'l' + i, file };
  });
  assert.throws(() => store.importModel(write('01.pet.json', { ...rig, parts })));
  const nested = Array.from({ length: 45 }).reduce(v => [v], 1);
  assert.throws(() => store.importModel(write('02.pet.json', { ...rig, parts: [], nested })));
  write('01.moc3', 'MOC3');
  assert.throws(() => store.importModel(write('01.model3.json', {
    FileReferences: { Moc: '01.moc3', Textures: Array(513).fill('1.png') },
  })));
  assert.deepEqual(store.getSettings().models, []);
});
