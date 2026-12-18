'use strict';

// Do not let Electron interpret an imported path as an ASAR archive.
const fs = typeof process !== 'undefined' && process.versions?.electron
  ? require('original-fs') : require('node:fs');
const path = require('node:path');
const { Buffer } = require('node:buffer');
const { randomUUID, createHash } = require('node:crypto');
const { TextDecoder } = require('node:util');

const MB = 1024 * 1024;
const MAX_IMAGE_PIXELS = 32 * 1024 * 1024;
const MAX_TOTAL_PIXELS = 64 * 1024 * 1024;
const MAX_FILE = 32 * MB;
const MAX_PACKAGE = 96 * MB;
const MAX_JSON = 4 * MB;
const MAX_FILES = 512;
const object = v => v !== null && typeof v === 'object' && !Array.isArray(v);
const safeKey = k => !['__proto__', 'constructor', 'prototype'].includes(k);
const validId = id => typeof id === 'string' && /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(id);

function check(ok, message = 'Invalid desktop pet asset') {
  if (!ok) throw new Error(message);
}

function segment(s) {
  // Reject Windows aliases, device names and alternate streams on all platforms.
  return s && !/[\x00-\x1f<>:"|?*\\/]|[. ]$/.test(s)
    && !/^(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]) *(?:\.|$)/i.test(s);
}

function localPath(file) {
  check(typeof file === 'string' && path.isAbsolute(file) && !/^[\\/]{2}/.test(file));
  const root = path.parse(file).root;
  check(path.sep !== '\\' || /^[a-z]:[\\/]$/i.test(root));
  check(file.slice(root.length).split(/[\\/]/).every(segment));
  return path.normalize(file);
}

// Walk before creating anything. Never follow a symlink or junction, even
// in an ancestor of a file explicitly selected in the native dialog.
function directory(dir, create = false) {
  let current = path.parse(dir).root;
  for (const name of dir.slice(current.length).split(path.sep).filter(Boolean)) {
    current = path.join(current, name);
    let info = fs.lstatSync(current, { throwIfNoEntry: false });
    if (!info && create) {
      fs.mkdirSync(current, { mode: 0o700 });
      info = fs.lstatSync(current);
    }
    check(info?.isDirectory() && !info.isSymbolicLink(), 'Unsafe asset directory');
  }
}

function read(file, limit) {
  directory(path.dirname(file));
  const before = fs.lstatSync(file, { bigint: true });
  check(before.isFile() && before.nlink === 1n && before.size > 0n && before.size <= limit,
    'Invalid asset file or size');
  const fd = fs.openSync(file, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0));
  try {
    const after = fs.fstatSync(fd, { bigint: true });
    check(after.isFile() && before.dev === after.dev && before.ino === after.ino
      && before.size === after.size && after.nlink === 1n);
    const bytes = Buffer.alloc(Number(after.size));
    for (let n = 0; n < bytes.length;) {
      const count = fs.readSync(fd, bytes, n, bytes.length - n, null);
      check(count > 0);
      n += count;
    }
    return bytes;
  } finally {
    fs.closeSync(fd);
  }
}

function label(s) {
  return typeof s === 'string' && s.length > 0 && s.length <= 256 && safeKey(s)
    && !/[\x00-\x1f<>]|^\s*(?:javascript|vbscript|data|file|https?):/i.test(s);
}

function parse(bytes) {
  const data = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes));
  check(object(data));
  let nodes = 0;
  function visit(value, depth) {
    check(depth <= 40 && ++nodes <= 500000);
    if (value && typeof value === 'object') {
      for (const key of Object.keys(value)) {
        check(key === '' || label(key));
        visit(value[key], depth + 1);
      }
    } else if (typeof value === 'string') {
      check(value.length <= 8192 && !/[<>\0]|^\s*(?:javascript|vbscript|data|file|https?):/i.test(value));
    } else if (typeof value === 'number') check(Number.isFinite(value));
  }
  visit(data, 0);
  return data;
}

function pixels(width, height) {
  check(width > 0 && height > 0 && width <= 16384 && height <= 16384 && width * height <= MAX_IMAGE_PIXELS);
  return width * height;
}

function pngPixels(bytes) {
  check(bytes.length >= 45 && bytes.subarray(0, 8).equals(Buffer.from('89504e470d0a1a0a', 'hex'))
    && bytes.readUInt32BE(8) === 13 && bytes.toString('latin1', 12, 16) === 'IHDR'
    && bytes.toString('latin1', bytes.length - 8, bytes.length - 4) === 'IEND');
  return pixels(bytes.readUInt32BE(16), bytes.readUInt32BE(20));
}

function rig(data, add, files) {
  check(data.schemaVersion === 1 && [data.width, data.height].every(n => n > 0 && n <= 16384 && Number.isFinite(n)));
  check(Array.isArray(data.parts) && data.parts.length > 0 && data.parts.length <= 150);
  let capacity = Infinity;
  for (const p of data.parts) {
    check(object(p) && label(p.id) && /^\w+$/.test(p.id) && [p.x, p.y, p.w, p.h].every(Number.isFinite));
    check(p.w > 0 && p.h > 0 && [p.x,p.y,p.w,p.h].every(n => Math.abs(n) <= 65536));
    if (p.spine) check(Array.isArray(p.spine) && p.spine.length >= 3 && p.spine.length <= 32 &&
      p.spine.every(point => Array.isArray(point) && point.length === 2 && point.every(v => Number.isFinite(v) && Math.abs(v) <= 32768)));
    p.file = add(p.file, '.png');
    if (p.atlas !== undefined) {
      check(object(p.atlas) && !p.spine && p.bone !== 'ear');
      const { columns, rows } = p.atlas;
      check([columns, rows].every(n => Number.isInteger(n) && n > 0 && n <= 128));
      const png = files.get(p.file).bytes;
      check(png.readUInt32BE(16) % columns === 0 && png.readUInt32BE(20) % rows === 0);
      capacity = Math.min(capacity, columns * rows);
    }
  }
  function names(map) {
    if (map === undefined) return [];
    check(object(map) && Object.keys(map).every(label));
    return Object.keys(map);
  }
  const expressions = names(data.expressions);
  if (Number.isFinite(capacity)) {
    check(expressions.length > 0);
    const frames = new Set();
    for (const e of Object.values(data.expressions)) {
      check(object(e) && Number.isInteger(e.frame) && e.frame >= 0 && e.frame < capacity && !frames.has(e.frame));
      frames.add(e.frame);
      if (e.closed !== undefined) check(Array.isArray(e.closed) && e.closed.length <= 2 &&
        e.closed.every(side => side === 'left' || side === 'right'));
    }
  }
  if (data.expressionRules !== undefined) {
    check(Array.isArray(data.expressionRules) && data.expressionRules.length <= 256);
    for (const rule of data.expressionRules) {
      check(object(rule) && expressions.includes(rule.expression) && Array.isArray(rule.when) &&
        rule.when.length > 0 && rule.when.length <= 3);
      const seen = new Set();
      for (const condition of rule.when) {
        check(object(condition) && label(condition.emotion) && !seen.has(condition.emotion));
        const { min = 0, max = 1 } = condition;
        check(Number.isFinite(min) && Number.isFinite(max) && min >= 0 && min <= max && max <= 1);
        seen.add(condition.emotion);
      }
    }
  }
  return { expressions, motions: names(data.motions), outfits: names(data.outfits) };
}

function cubism(data, add) {
  const refs = data.FileReferences;
  check(object(refs) && Array.isArray(refs.Textures) && refs.Textures.length > 0);
  const optional = { Physics: '.physics3.json', Pose: '.pose3.json', DisplayInfo: '.cdi3.json', UserData: '.userdata3.json' };
  for (const key of Object.keys(refs)) {
    if (Object.hasOwn(optional, key)) add(refs[key], optional[key]);
    else check(['Moc', 'Textures', 'Expressions', 'Motions'].includes(key));
  }
  add(refs.Moc, '.moc3');
  for (const texture of refs.Textures) add(texture, '.png');
  const { Expressions = [], Motions = {} } = refs;
  check(Array.isArray(Expressions) && object(Motions));
  const expressions = Expressions.map(entry => {
    check(object(entry) && label(entry.Name));
    add(entry.File, '.exp3.json');
    return entry.Name;
  });
  const motions = new Set();
  for (const [key, group] of Object.entries(Motions)) {
    if (key) motions.add(key);
    check(Array.isArray(group));
    for (const entry of group) {
      check(object(entry));
      add(entry.File, '.motion3.json');
      // Unnamed motion groups use the renderer's clip name or filename.
      if (!key || group.length > 1) {
        const name = entry.Name || path.posix.basename(entry.File).replace(/\.motion3\.json$/i, '');
        check(label(name));
        motions.add(name);
      }
      if (entry.Sound) add(entry.Sound, '.wav');
    }
  }
  return { expressions, motions: [...motions], outfits: [] };
}

const dataURL = (type, bytes) => 'data:' + type + ';base64,' + bytes.toString('base64');

// The same validation is applied to the selected files and to cached copies.
// Only generated names are used for writes, never manifest-controlled paths.
function inspect(kind, entry, resolve) {
  const manifest = kind === 'png' ? {} : parse(entry);
  if (manifest.name !== undefined) check(label(manifest.name));
  const files = new Map();
  let remaining = MAX_PACKAGE - entry.length;
  let totalPixels = 0;
  let references = 0;
  function add(name, suffix) {
    check(label(name) && name.toLowerCase().endsWith(suffix) && !/[\\%#]/.test(name));
    name = name.replace(/^(\.\/)+/, '');
    const parts = name.split('/');
    check(parts.length <= 10 && parts.every(segment) && ++references <= MAX_FILES);
    if (files.has(name)) return name;
    const limit = suffix.endsWith('.json') ? MAX_JSON : MAX_FILE;
    const bytes = resolve(name, Math.min(limit, remaining));
    remaining -= bytes.length;
    let mime = 'application/octet-stream';
    if (suffix === '.png') {
      totalPixels += pngPixels(bytes);
      check(totalPixels <= MAX_TOTAL_PIXELS);
      mime = 'image/png';
    } else if (suffix === '.moc3') {
      check(bytes.toString('latin1', 0, 4) === 'MOC3');
    } else if (suffix === '.wav') {
      check(bytes.toString('latin1', 0, 4) === 'RIFF' && bytes.toString('latin1', 8, 12) === 'WAVE');
      mime = 'audio/wav';
    } else {
      parse(bytes);
      mime = 'application/json';
    }
    files.set(name, { bytes, mime });
    return name;
  }
  let names;
  if (kind === 'png') {
    pngPixels(entry);
    files.set('image.png', { bytes: entry, mime: 'image/png' });
    names = { expressions: [], motions: [], outfits: [] };
  } else {
    names = kind === 'rig' ? rig(manifest, add, files) : cubism(manifest, add);
  }
  return { manifest, files, names };
}

function normalize(input, models, scenes) {
  check(object(input));
  const flag = (v, fallback = true) => typeof v === 'boolean' ? v : fallback;
  const bound = (v, min, max) => Number.isFinite(v) ? Math.max(min, Math.min(max, v)) : 1;
  const mapping = m => Object.fromEntries(Object.entries(object(m) ? m : {})
    .filter(([k, v]) => label(k) && label(v)));
  const modelIds = new Set(models.map(m => m.id));
  const sceneIds = new Set(scenes.map(s => s.id));
  const profiles = {};
  for (const [id, p] of Object.entries(object(input.profiles) ? input.profiles : {})) {
    if (!label(id) || !object(p)) continue;
    profiles[id] = {
      enabled: flag(p.enabled),
      modelId: modelIds.has(p.modelId) ? p.modelId : '',
      view: ['full', 'bust', 'face'].includes(p.view) ? p.view : 'full',
      scale: bound(p.scale, 0.5, 2), follow: flag(p.follow), idle: flag(p.idle),
      gaze: bound(p.gaze, 0, 1.5), lips: bound(p.lips, 0, 2), blush: bound(p.blush, 0, 2),
      physics: bound(p.physics, 0, 1.5), ears: bound(p.ears, 0, 1.5), tail: bound(p.tail, 0, 1.5),
      motion: bound(p.motion, 0, 1.5), touches: flag(p.touches), bubble: flag(p.bubble),
      sceneId: sceneIds.has(p.sceneId) ? p.sceneId : '',
      outfit: label(p.outfit) ? p.outfit : '',
      expressions: mapping(p.expressions), actions: mapping(p.actions),
    };
  }
  return { enabled: flag(input.enabled, false), showOnStartup: flag(input.showOnStartup),
    hideFullscreen: flag(input.hideFullscreen, false), alwaysOnTop: flag(input.alwaysOnTop),
    passthrough: flag(input.passthrough), locked: flag(input.locked, false), profiles, models, scenes };
}

function sceneType(bytes) {
  if (bytes[0] === 0x89) {
    pngPixels(bytes);
    return 'image/png';
  }
  // Bound JPEG dimensions before handing a scene to the image decoder.
  check(bytes.length > 12 && bytes.readUInt16BE(0) === 0xffd8
    && bytes.readUInt16BE(bytes.length - 2) === 0xffd9);
  for (let i = 2; i + 4 < bytes.length;) {
    check(bytes[i++] === 0xff);
    while (bytes[i] === 0xff) i++;
    const marker = bytes[i++];
    const size = bytes.readUInt16BE(i);
    check(size >= 2 && i + size <= bytes.length && marker !== 0xda);
    if ([0xc0, 0xc1, 0xc2].includes(marker)) {
      check(size >= 8);
      pixels(bytes.readUInt16BE(i + 5), bytes.readUInt16BE(i + 3));
      return 'image/jpeg';
    }
    i += size;
  }
  throw new Error('Missing JPEG frame');
}

const cachedName = name => createHash('sha256').update(name).digest('hex');
const writeNew = (file, bytes) => fs.writeFileSync(file, bytes, { flag: 'wx', mode: 0o600, flush: true });

function createStore(baseDir) {
  const base = localPath(baseDir);
  const settings = path.join(base, 'settings.json');

  function getSettings() {
    directory(base, true);
    if (!fs.lstatSync(settings, { throwIfNoEntry: false })) return normalize({}, [], []);
    const cfg = parse(read(settings, MAX_JSON));
    check(Array.isArray(cfg.models) && Array.isArray(cfg.scenes));
    const models = cfg.models.map(m => {
      check(object(m) && validId(m.id) && label(m.name) && ['rig', 'png', 'cubism'].includes(m.kind));
      check([m.expressions, m.motions, m.outfits].every(list => Array.isArray(list) && list.every(label)));
      return { id: m.id, name: m.name, kind: m.kind, expressions: m.expressions, motions: m.motions, outfits: m.outfits };
    });
    const scenes = cfg.scenes.map(s => {
      check(object(s) && validId(s.id) && label(s.name));
      return { id: s.id, name: s.name };
    });
    return normalize(cfg, models, scenes);
  }

  function persist(cfg) {
    const bytes = Buffer.from(JSON.stringify(cfg));
    check(bytes.length <= MAX_JSON, 'Desktop pet settings too large');
    parse(bytes);
    const temp = path.join(base, randomUUID() + '.tmp');
    try {
      writeNew(temp, bytes);
      fs.renameSync(temp, settings);
    } catch (error) {
      if (error.code !== 'EEXIST') fs.rmSync(temp, { force: true });
      throw error;
    }
    return cfg;
  }

  function saveSettings(input) {
    const { models, scenes } = getSettings();
    return persist(normalize(input, models, scenes));
  }

  // A single settings rename publishes the new catalog entry only after all
  // its bytes are present. Failed imports never replace a previous asset.
  function publish(item, collection, entry, files, replaceId) {
    const cfg = getSettings();
    const dir = path.join(base, item.id);
    fs.mkdirSync(dir, { mode: 0o700 });
    try {
      writeNew(path.join(dir, 'entry'), entry);
      if (files) {
        for (const [name, { bytes }] of files) writeNew(path.join(dir, cachedName(name)), bytes);
      }
      if (replaceId) {
        const index = cfg.models.findIndex(m => m.id === replaceId);
        check(index >= 0);
        cfg.models[index] = item;
        for (const profile of Object.values(cfg.profiles)) {
          if (profile.modelId !== replaceId) continue;
          profile.modelId = item.id;
          if (!item.outfits.includes(profile.outfit)) profile.outfit = '';
          for (const [key, list] of [['actions', item.motions], ['expressions', item.expressions]]) {
            profile[key] = Object.fromEntries(Object.entries(profile[key]).filter(([, v]) => list.includes(v)));
          }
        }
      } else cfg[collection].push(item);
      persist(cfg);
    } catch (error) {
      fs.rmSync(dir, { recursive: true, force: true });
      throw error;
    }
  }

  // Keep the previous immutable package outside the active catalog for recovery.
  function retire(id) {
    check(validId(id));
    try {
      const dir = path.join(base, id);
      directory(dir);
      fs.renameSync(dir, path.join(base, 'retired-' + id));
    } catch (_) { /* An unavailable cache cannot invalidate a published catalog. */ }
  }

  function removeModel(id) {
    const cfg = getSettings();
    check(cfg.models.some(m => m.id === id) && !Object.values(cfg.profiles).some(p => p.modelId === id));
    cfg.models = cfg.models.filter(m => m.id !== id);
    persist(cfg);
    // Only unlink generated cache names. The selected source is never stored.
    const dir = path.join(base, id);
    try {
      directory(dir);
      for (const name of fs.readdirSync(dir)) {
        if (/^(entry|[a-f0-9]{64})$/.test(name)) fs.unlinkSync(path.join(dir, name));
      }
      fs.rmdirSync(dir);
    } catch (_) { /* Missing or locked files do not restore a deleted binding. */ }
    return cfg;
  }

  function importModel(source, replaceId) {
    const selected = localPath(source);
    const zip = /\.zip$/i.test(selected)
      ? require('./archive').archive(read(selected, MAX_PACKAGE), segment, MAX_FILES, MAX_PACKAGE) : null;
    const file = zip ? zip.file : selected;
    const suffix = /\.(png|pet\.json|model3\.json)$/i.exec(file);
    check(suffix, 'Unsupported desktop pet model');
    const kind = { png: 'png', 'pet.json': 'rig', 'model3.json': 'cubism' }[suffix[1].toLowerCase()];
    const max = kind === 'png' ? MAX_FILE : MAX_JSON;
    const entry = zip ? zip.read(path.posix.basename(file), max) : read(file, max);
    const { manifest, files, names } = inspect(kind, entry, zip ? zip.read :
      (name, limit) => read(path.join(path.dirname(file), name), limit));
    if (replaceId) {
      const previous = getSettings().models.find(m => m.id === replaceId);
      check(previous && previous.kind === kind, 'Select a model of the same type for a shared update');
    }
    const name = manifest.name ?? path.basename(file, suffix[0]);
    check(label(name));
    const item = { id: randomUUID(), name, kind, ...names };
    publish(item, 'models', entry, kind === 'png' ? null : files, replaceId);
    if (replaceId) retire(replaceId);
    return item;
  }

  function importScene(source) {
    const file = localPath(source);
    const ext = path.extname(file);
    const name = path.basename(file, ext);
    const type = { '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg' }[ext.toLowerCase()];
    check(type && label(name), 'Unsupported desktop pet scene');
    const bytes = read(file, MAX_FILE);
    check(type === sceneType(bytes));
    const id = randomUUID();
    publish({ id, name }, 'scenes', bytes);
    return id;
  }

  // Read labels from the original cached entry, including pre-localization imports.
  // Do not rewrite identifiers or copy translated values into profile settings.
  function modelLabels(id) {
    const item = getSettings().models.find(m => m.id === id);
    if (!item || item.kind !== 'rig') return {};
    const m = parse(read(path.join(base, item.id, 'entry'), MAX_JSON));
    const strings = value => Object.fromEntries(Object.entries(object(value) ? value : {})
      .filter(([k,v]) => label(k) && label(v)));
    return { expressions:strings(m.emotionMap), motions:strings(m.actionMap),
      en:strings(m.labels?.en), zh:strings(m.labels?.zh) };
  }

  function loadModel(id) {
    const model = getSettings().models.find(m => m.id === id);
    if (!model) return null;
    const dir = path.join(base, model.id);
    const entry = read(path.join(dir, 'entry'), model.kind === 'png' ? MAX_FILE : MAX_JSON);
    const { manifest, files, names } = inspect(model.kind, entry, (name, limit) =>
      read(path.join(dir, cachedName(name)), limit));
    const urls = {};
    for (const [name, { bytes, mime }] of files) urls[name] = dataURL(mime, bytes);
    return { ...model, ...names, manifest, files: urls };
  }

  function loadScene(id) {
    const scene = getSettings().scenes.find(s => s.id === id);
    if (!scene) return '';
    const bytes = read(path.join(base, scene.id, 'entry'), MAX_FILE);
    return dataURL(sceneType(bytes), bytes);
  }

  return { getSettings, saveSettings, removeModel, importModel, importScene, modelLabels, loadModel, loadScene };
}

module.exports = { createStore };
