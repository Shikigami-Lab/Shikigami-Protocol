'use strict';

// Read a single model from a bounded, single-volume ZIP. Never extract paths
// to disk or fall back to the filesystem for missing textures.
const { inflateRawSync } = require('node:zlib');
const { TextDecoder } = require('node:util');

const crcTable = Uint32Array.from({ length: 256 }, (_, n) => {
  for (let i = 0; i < 8; i++) n = (n >>> 1) ^ ((n & 1) ? 0xedb88320 : 0);
  return n;
});
function crc32(buffer) {
  let n = -1;
  for (const byte of buffer) n = crcTable[(n ^ byte) & 255] ^ (n >>> 8);
  return (n ^ -1) >>> 0;
}

function archive(bytes, segment, maxFiles, maxBytes) {
  const check = value => { if (!value) throw Error('Invalid or unsupported model ZIP'); };
  const u16 = i => bytes.readUInt16LE(i);
  const u32 = i => bytes.readUInt32LE(i);
  let end = bytes.length - 22;
  while (end >= Math.max(0, bytes.length - 65557) && u32(end) !== 0x06054b50) end--;
  check(end >= 0 && u32(end) === 0x06054b50 && end + 22 + u16(end + 20) === bytes.length);
  const count = u16(end + 10), start = u32(end + 16);
  check(!u32(end + 4) && count === u16(end + 8) && count <= maxFiles && start + u32(end + 12) === end);
  const entries = new Map(), seen = new Set(), decoder = new TextDecoder('utf8', { fatal: true });
  let index = start, remaining = maxBytes;
  for (let i = 0; i < count; i++) {
    check(u32(index) === 0x02014b50 && !u16(index + 34));
    const flags = u16(index + 8), method = u16(index + 10);
    const crc = u32(index + 16), size = u32(index + 20), raw = u32(index + 24);
    const len = u16(index + 28), offset = u32(index + 42);
    const nameBytes = bytes.subarray(index + 46, index + 46 + len);
    const name = decoder.decode(nameBytes);
    const key = name.normalize('NFC').toLowerCase();
    const mode = u16(index + 40) & 0xf000;
    check(!(flags & ~0x80e) && [0,8].includes(method) && [0,0x4000,0x8000].includes(mode));
    check(!seen.has(key) && len <= 1024 && name.replace(/\/$/, '').split('/').every(segment));
    seen.add(key);
    check(u32(offset) === 0x04034b50 && flags === u16(offset + 6) && method === u16(offset + 8));
    check(len === u16(offset + 26) && nameBytes.equals(bytes.subarray(offset + 30, offset + 30 + len)));
    const pos = offset + 30 + len + u16(offset + 28);
    check(pos + size <= start && raw <= remaining);
    remaining -= raw;
    if (!name.endsWith('/') && !/^__MACOSX\/|(^|\/)\._/.test(name)) {
      entries.set(name, { pos, size, raw, method, crc });
    }
    index += 46 + len + u16(index + 30) + u16(index + 32);
  }
  check(index === end);
  const names = [...entries.keys()];
  let models = names.filter(n => /\.(pet|model3)\.json$/i.test(n));
  if (!models.length) models = names.filter(n => /\.png$/i.test(n));
  check(models.length === 1);
  const file = models[0], prefix = file.slice(0, file.lastIndexOf('/') + 1);
  return { file, read(name, limit) {
    const e = entries.get(prefix + name);
    check(e && e.raw > 0 && e.raw <= limit);
    const input = bytes.subarray(e.pos, e.pos + e.size);
    const result = e.method === 8 ? inflateRawSync(input, { maxOutputLength: e.raw }) : input;
    check(result.length === e.raw && crc32(result) === e.crc);
    return result;
  } };
}

module.exports = { archive, crc32 };
