const test = require('node:test')
const assert = require('node:assert/strict')
const vm = require('node:vm')
const fs = require('node:fs')
const source = fs.readFileSync(require.resolve('../desktop-pet/cubism.js'), 'utf8')

const data = value => 'data:application/json;base64,' + Buffer.from(JSON.stringify(value)).toString('base64')
function fixture() {
  return {
    manifest: { Groups: [{ Name: 'LipSync', Target: 'Parameter', Ids: ['ParamOpen'] }], FileReferences: {
      Moc: 'mesh.moc3', Textures: ['atlas.png'],
      Expressions: [{ Name: 'layer', File: 'layer.exp3.json' }],
      Motions: { idle: [{ File: 'a.motion3.json' }] }
    } },
    files: {
      'mesh.moc3': 'data:application/octet-stream;base64,TU9DMw==',
      'atlas.png': 'data:image/png;base64,AA==',
      'layer.exp3.json': data({ Parameters: [{ Id: 'ParamAngleX', Value: 4 }] }),
      'a.motion3.json': data({ Meta: { Duration: 2, Loop: true }, Curves: [
        { Target: 'Parameter', Id: 'ParamAngleX', Segments: [0, 0, 0, 2, 10] },
        { Target: 'Parameter', Id: 'ParamAngleY', Segments: [0, 0, 1, 0, 0, 2, 10, 2, 10] }
      ] })
    }
  }
}

function setup() {
  const draws = [], releases = [], uniforms = {}
  let target, blend
  const triangle = new Float32Array([0, 0, 1, 0, 0, 1])
  const indices = new Uint16Array([0, 1, 2])
  const gl = new Proxy({
    getShaderParameter: () => true, getProgramParameter: () => true,
    getUniformLocation: (_, name) => name,
    getExtension: () => null,
    checkFramebufferStatus: () => 'FRAMEBUFFER_COMPLETE',
    bufferData: (type, data) => {
      if (type === 'ELEMENT_ARRAY_BUFFER') assert.equal(data, indices)
      else assert.equal(data, triangle)
    },
    bindFramebuffer: (_, f) => { target = f },
    blendFunc: () => { blend = 'normal' },
    blendFuncSeparate: factor => { blend = factor },
    uniform1f: (name, value) => { uniforms[name] = value },
    drawElements: () => draws.push([!!target, uniforms.clipMode, uniforms.opacity, blend])
  }, { get(obj, key) {
    if (key in obj) return obj[key]
    if (/^[A-Z_0-9]+$/.test(key)) return key
    return () => ({})
  } })
  const values = new Float32Array(3)
  const model = {
    canvasinfo: { CanvasWidth: 2000, CanvasHeight: 4000, PixelsPerUnit: 1000 },
    parameters: { ids: ['ParamAngleX', 'ParamAngleY', 'ParamOpen'], values,
      defaultValues: [0, 0, 0], minimumValues: [-30, -30, 0], maximumValues: [30, 30, 1] },
    drawables: { count: 3, textureIndices: [0, 0, 0], constantFlags: [4, 9, 2],
      dynamicFlags: [0, 1, 1], opacities: [0, 0.5, 1], renderOrders: [0, 2, 1],
      masks: [[], [0], [0]], vertexUvs: Array(3).fill(triangle),
      vertexPositions: Array(3).fill(triangle), indices: Array(3).fill(indices) },
    update() {}, release: () => releases.push('model')
  }
  const core = {
    Moc: { fromArrayBuffer: () => ({ _release: () => releases.push('moc') }) },
    Model: { fromMoc: () => model }
  }
  const window = { Live2DCubismCore: core }
  const document = { createElement: () => ({ getContext: () => gl }) }
  vm.runInNewContext(source, { window, document, TextDecoder, atob, Image: class {
    set src(value) { assert.match(value, /^data:image\/png;base64,/); this.onload() }
  } })
  return { create: window.PetCubism.create, draws, values, releases }
}

test('optional Core fails locally and malformed paths cannot become requests', async () => {
  vm.runInNewContext(source, {})
  const window = {}
  vm.runInNewContext(source, { window })
  await assert.rejects(window.PetCubism.create(), /live2dcubismcore\.min\.js/)
  let attempted
  const local = {
    location: new URL('file:///desktop-pet/index.html'),
    document: { createElement: () => ({}), head: {
      appendChild(script) { attempted = script.src; script.onerror() }
    } }
  }
  vm.runInNewContext(source, { window: local, URL })
  await assert.rejects(local.PetCubism.create(), /live2dcubismcore\.min\.js/)
  assert.equal(attempted, 'file:///desktop-pet/live2dcubismcore.min.js')
  const { create } = setup()
  const pack = fixture()
  pack.manifest.FileReferences.Moc = '../mesh.moc3'
  await assert.rejects(create(pack), /Invalid Cubism path/)
  const invalid = fixture()
  invalid.files['atlas.png'] = 'file:///atlas.png'
  await assert.rejects(create(invalid), /invalid Cubism asset/)
})

test('motion, gaze and weighted expression drive sorted draws sharing one mask', async () => {
  const { create, values, draws, releases } = setup()
  const pet = await create(fixture())
  assert.deepEqual([pet.canvas.width, pet.canvas.height], [650, 1300])
  pet.draw({ motion: 'idle', time: 4 })
  assert.deepEqual(draws, [
    [true, 0, 1, 'normal'], [false, 1, 1, 'DST_COLOR'], [false, -1, 0.5, 'ONE']
  ])
  const frame = { time: 7, motion: 'idle', x: 0.5, y: 0.5, mouth: 0.75,
    expressions: [{ name: 'layer', weight: 0.5 }] }
  pet.draw(frame)
  pet.draw(frame)
  assert.equal(values[0], 22)
  assert.ok(Math.abs(values[1] + 10) < 0.01)
  assert.equal(values[2], 0.75)
  pet.destroy()
  pet.destroy()
  pet.draw()
  assert.equal(draws.length, 9)
  assert.deepEqual(releases, ['model', 'moc'])
})

test('failed animation decoding releases both Core handles', async () => {
  const { create, releases } = setup()
  const pack = fixture()
  delete pack.files['layer.exp3.json']
  await assert.rejects(create(pack), /invalid Cubism asset/)
  assert.deepEqual(releases, ['model', 'moc'])
})
