// Optional local Cubism Core adapter. The host provides data, never executable URLs.
;(function (root) {
  'use strict'
  if (!root) return

  const missingCore = 'Cubism Core unavailable. Place the official Web live2dcubismcore.min.js in desktop-pet/ and reopen the pet.'
  let loading
  async function loadCore() {
    if (!root.Live2DCubismCore && !loading) {
      if (root.location?.protocol !== 'file:' || root.location.host || !root.document?.head) throw new Error(missingCore)
      loading = new Promise((resolve, reject) => {
        const script = root.document.createElement('script')
        script.src = new URL('./live2dcubismcore.min.js', root.location.href).href
        script.onload = resolve
        script.onerror = () => reject(new Error(missingCore))
        root.document.head.appendChild(script)
      }).finally(() => { loading = null })
    }
    if (loading) await loading
    const core = root.Live2DCubismCore
    if (!core?.Moc?.fromArrayBuffer || !core.Model?.fromMoc) throw new Error(missingCore)
    return core
  }

  function asset(files, path, image = false) {
    if (typeof path !== 'string' || /[:\\?#\x00-\x1f]/.test(path)) throw new Error('Invalid Cubism path')
    const key = path.replace(/^(\.\/)+/, '')
    if (key.split('/').some(p => !p || p === '..' || p === '.')) throw new Error('Invalid Cubism path')
    const url = Object.prototype.hasOwnProperty.call(files, key) && files[key]
    const format = image ? /^data:image\/png;base64,/i : /^data:application\/(?:octet-stream|json)(?:;charset=utf-8)?;base64,/i
    if (typeof url !== 'string' || !format.test(url)) throw new Error('Missing or invalid Cubism asset')
    if (image) return url
    const raw = atob(url.slice(url.indexOf(',') + 1))
    const bytes = new Uint8Array(raw.length)
    for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i)
    return bytes
  }

  function loadTexture(url) {
    return new Promise((resolve, reject) => {
      const image = new Image()
      image.onload = () => resolve(image)
      image.onerror = () => reject(new Error('Cannot decode Cubism PNG texture'))
      image.src = url
    })
  }

  const clamp = (n, min = 0, max = 1) => Math.max(min, Math.min(max, n))
  const mix = (a, b, t) => a + (b - a) * t
  function cubic(a, b, c, d, t) {
    const u = 1 - t
    return u*u*u*a + 3*u*u*t*b + 3*u*t*t*c + t*t*t*d
  }

  // motion3 segments begin with a time/value pair. Bezier handles carry time too.
  function curveSampler(s) {
    if (!Array.isArray(s) || s.length < 2 || !s.every(Number.isFinite)) throw new Error('Invalid Cubism curve')
    const ends = []
    for (let i = 2; i < s.length;) {
      const type = s[i]
      if (![0, 1, 2, 3].includes(type)) throw new Error('Invalid Cubism segment')
      i += type === 1 ? 7 : 3
      if (i > s.length) throw new Error('Incomplete Cubism segment')
      ends.push(i - 2)
    }
    return time => {
      if (time <= s[0]) return s[1]
      let lo = 0, hi = ends.length
      while (lo < hi) {
        const k = (lo + hi) >>> 1
        if (s[ends[k]] <= time) lo = k + 1
        else hi = k
      }
      if (lo === ends.length) return s[s.length - 1]
      const a = lo ? ends[lo - 1] : 0
      const b = ends[lo]
      switch (s[a + 2]) {
        case 0: return mix(s[a + 1], s[b + 1], (time - s[a]) / (s[b] - s[a]))
        case 2: return s[a + 1]
        case 3: return s[b + 1]
        case 1: {
          let left = 0, right = 1
          for (let i = 0; i < 14; i++) {
            const t = (left + right) / 2
            if (cubic(s[a], s[a + 3], s[a + 5], s[b], t) < time) left = t
            else right = t
          }
          return cubic(s[a + 1], s[a + 4], s[a + 6], s[b + 1], (left + right) / 2)
        }
      }
    }
  }

  function animator(model, { FileReferences: refs, Groups = [] }, files) {
    const p = model.parameters
    const indices = new Map(p.ids.map((id, i) => [id, i]))
    const parts = model.parts
    const partIds = new Map(parts?.ids.map((id, i) => [id, i]))
    const initialParts = parts?.opacities.slice()
    const group = (name, fallback) => Groups.find(g => g.Name === name && g.Target === 'Parameter')?.Ids || fallback
    const eyes = group('EyeBlink', ['ParamEyeLOpen', 'ParamEyeROpen'])
    const mouth = group('LipSync', ['ParamMouthOpenY'])
    const expressions = new Map()
    const motions = new Map()
    const read = path => JSON.parse(new TextDecoder().decode(asset(files, path)))
    for (const entry of refs.Expressions || []) {
      expressions.set(entry.Name, read(entry.File).Parameters || [])
    }
    for (const [groupName, entries] of Object.entries(refs.Motions || {})) {
      if (!entries.length) continue
      const data = read(entries[0].File)
      motions.set(groupName, {
        duration: data.Meta.Duration,
        loop: data.Meta.Loop,
        curves: data.Curves.map(c => ({ Id: c.Id, Target: c.Target, sample: curveSampler(c.Segments) }))
      })
    }

    function apply(id, value, blend, weight = 1) {
      const i = indices.get(id)
      if (i === undefined || !Number.isFinite(value) || !Number.isFinite(weight)) return
      const old = p.values[i]
      const target = blend === 'Add' ? old + value : blend === 'Multiply' ? old * value : value
      p.values[i] = clamp(mix(old, target, clamp(weight)), p.minimumValues[i], p.maximumValues[i])
    }

    let lastMotion, start
    return input => {
      const { time = 0, motion, x = 0, y = 0, tilt = 0, eye = 1, mouth: level = 0, breath = 0 } = input
      p.values.set(p.defaultValues)
      if (parts) parts.opacities.set(initialParts)
      if (lastMotion !== motion || start === undefined || time < start) {
        lastMotion = motion
        start = time
      }
      let opacity = 1, blink = 1, lip = 0
      const clip = motions.get(motion)
      if (clip && clip.duration > 0 && (clip.loop || time - start <= clip.duration)) {
        const t = clip.loop ? (time - start) % clip.duration : time - start
        for (const c of clip.curves) {
          const v = c.sample(t)
          if (c.Target === 'Parameter') apply(c.Id, v)
          if (c.Target === 'PartOpacity' && partIds.has(c.Id)) parts.opacities[partIds.get(c.Id)] = clamp(v)
          if (c.Target === 'Model') {
            if (c.Id === 'Opacity') opacity = clamp(v)
            if (c.Id === 'EyeBlink') blink = clamp(v)
            if (c.Id === 'LipSync') lip = clamp(v)
          }
        }
      }
      apply('ParamAngleX', 30 * x, 'Add')
      apply('ParamAngleY', -30 * y, 'Add')
      apply('ParamAngleZ', tilt, 'Add')
      apply('ParamEyeBallX', x, 'Add')
      apply('ParamEyeBallY', -y, 'Add')
      apply('ParamBreath', breath, 'Add')
      for (const id of eyes) apply(id, blink * eye, 'Multiply')
      for (const id of mouth) apply(id, lip + level, 'Add')
      for (const layer of input.expressions || []) {
        for (const param of expressions.get(layer.name) || []) {
          apply(param.Id, param.Value, param.Blend || 'Add', layer.weight)
        }
      }
      model.update()
      return opacity
    }
  }

  const vertexSource = `
    attribute vec2 position;
    attribute vec2 uv;
    uniform vec4 transform;
    varying mediump vec2 texCoord;
    varying mediump vec2 screenCoord;
    void main() {
      vec2 point = position * transform.xy + transform.zw;
      gl_Position = vec4(point, 0., 1.);
      screenCoord = point * .5 + .5;
      texCoord = vec2(uv.x, 1. - uv.y);
    }`

  const fragmentSource = `
    precision mediump float;
    varying mediump vec2 texCoord;
    varying mediump vec2 screenCoord;
    uniform sampler2D atlas;
    uniform sampler2D maskMap;
    uniform float clipMode;
    uniform float opacity;
    uniform vec3 multiplyColor;
    uniform vec3 screenColor;
    void main() {
      vec4 color = texture2D(atlas, texCoord);
      color.rgb *= multiplyColor;
      color.rgb += (color.a - color.rgb) * screenColor;
      float coverage = 1.;
      if (clipMode != 0.) {
        float alpha = texture2D(maskMap, screenCoord).a;
        coverage = clipMode > 0. ? alpha : 1. - alpha;
      }
      gl_FragColor = color * (opacity * coverage);
    }`

  function renderer(canvas, model, images, cleanup) {
    const gl = canvas.getContext('webgl', { alpha: true, premultipliedAlpha: true, preserveDrawingBuffer: true })
    if (!gl) throw new Error('Cubism requires WebGL')
    cleanup.push(() => gl.getExtension('WEBGL_lose_context')?.loseContext())
    function allocate(type, ...args) {
      const resource = gl['create' + type](...args)
      if (!resource) throw new Error('Cannot allocate Cubism WebGL resources')
      cleanup.push(() => gl['delete' + type](resource))
      return resource
    }

    const program = allocate('Program')
    for (const [type, source] of [[gl.VERTEX_SHADER, vertexSource], [gl.FRAGMENT_SHADER, fragmentSource]]) {
      const shader = allocate('Shader', type)
      gl.shaderSource(shader, source)
      gl.compileShader(shader)
      if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(shader))
      gl.attachShader(program, shader)
    }
    gl.linkProgram(program)
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(program))
    gl.useProgram(program)
    const uniform = name => gl.getUniformLocation(program, name)
    const mode = uniform('clipMode'), opacity = uniform('opacity')
    const multiply = uniform('multiplyColor'), screen = uniform('screenColor')
    const pos = gl.getAttribLocation(program, 'position'), uv = gl.getAttribLocation(program, 'uv')
    gl.enableVertexAttribArray(pos)
    gl.enableVertexAttribArray(uv)
    gl.uniform1i(uniform('atlas'), 0)
    gl.uniform1i(uniform('maskMap'), 1)
    const { CanvasWidth: w, CanvasHeight: h, CanvasOriginX = w/2, CanvasOriginY = h/2, PixelsPerUnit: ppu } = model.canvasinfo
    gl.uniform4f(uniform('transform'), 2*ppu/w, 2*ppu/h, 2*CanvasOriginX/w - 1, 1 - 2*CanvasOriginY/h)
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, true)

    function texture() {
      const tex = allocate('Texture')
      gl.bindTexture(gl.TEXTURE_2D, tex)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR)
      return tex
    }
    const maxSize = gl.getParameter(gl.MAX_TEXTURE_SIZE)
    const textures = images.map(image => {
      if (Math.max(image.width, image.height) > maxSize) throw new Error('Cubism texture exceeds GPU limit')
      const tex = texture()
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, image)
      return tex
    })
    // Reuse one transparent alpha mask for consecutive meshes sharing a clipping group.
    const mask = texture()
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, canvas.width, canvas.height, 0, gl.RGBA, gl.UNSIGNED_BYTE, null)
    const target = allocate('Framebuffer')
    gl.bindFramebuffer(gl.FRAMEBUFFER, target)
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, mask, 0)
    if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) throw new Error('Cannot create Cubism mask')
    gl.bindFramebuffer(gl.FRAMEBUFFER, null)

    const d = model.drawables
    const order = Array.from({ length: d.count }, (_, i) => i)
    function buffer(target, data) {
      const handle = allocate('Buffer')
      gl.bindBuffer(target, handle)
      gl.bufferData(target, data, gl.STATIC_DRAW)
      return handle
    }
    // Core constant flag bits: additive 1, multiplicative 2, double-sided 4, inverted mask 8.
    const meshes = order.map(i => {
      const atlas = textures[d.textureIndices[i]]
      if (!atlas && d.indices[i].length) throw new Error('Missing Cubism atlas')
      const masks = Array.from(d.masks?.[i] || []).slice(0, d.maskCounts?.[i])
      return { atlas, masks, key: masks.join(','), uv: buffer(gl.ARRAY_BUFFER, d.vertexUvs[i]),
        indices: buffer(gl.ELEMENT_ARRAY_BUFFER, d.indices[i]) }
    })
    const positions = allocate('Buffer')
    gl.viewport(0, 0, canvas.width, canvas.height)
    gl.clearColor(0, 0, 0, 0)
    gl.enable(gl.BLEND)

    function drawMesh(i, maskPass, alpha) {
      const mesh = meshes[i]
      if (!mesh || !d.indices[i].length) return
      const flags = d.constantFlags[i]
      if (flags & 4) gl.disable(gl.CULL_FACE)
      else gl.enable(gl.CULL_FACE)
      if (!maskPass && (flags & 1)) gl.blendFuncSeparate(gl.ONE, gl.ONE, gl.ZERO, gl.ONE)
      else if (!maskPass && (flags & 2)) gl.blendFuncSeparate(gl.DST_COLOR, gl.ONE_MINUS_SRC_ALPHA, gl.ZERO, gl.ONE)
      else gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA)

      gl.uniform1f(mode, maskPass || !mesh.key ? 0 : (flags & 8) ? -1 : 1)
      gl.uniform1f(opacity, alpha)
      const m = d.multiplyColors, s = d.screenColors, k = i * 4
      gl.uniform3f(multiply, m?.[k] ?? 1, m?.[k+1] ?? 1, m?.[k+2] ?? 1)
      gl.uniform3f(screen, s?.[k] ?? 0, s?.[k+1] ?? 0, s?.[k+2] ?? 0)
      gl.bindTexture(gl.TEXTURE_2D, mesh.atlas)
      gl.bindBuffer(gl.ARRAY_BUFFER, positions)
      gl.bufferData(gl.ARRAY_BUFFER, d.vertexPositions[i], gl.STREAM_DRAW)
      gl.vertexAttribPointer(pos, 2, gl.FLOAT, false, 0, 0)
      gl.bindBuffer(gl.ARRAY_BUFFER, mesh.uv)
      gl.vertexAttribPointer(uv, 2, gl.FLOAT, false, 0, 0)
      gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, mesh.indices)
      gl.drawElements(gl.TRIANGLES, d.indices[i].length, gl.UNSIGNED_SHORT, 0)
    }

    function bindMask(tex) {
      gl.activeTexture(gl.TEXTURE1)
      gl.bindTexture(gl.TEXTURE_2D, tex)
      gl.activeTexture(gl.TEXTURE0)
    }
    bindMask(textures[0])
    return alpha => {
      const ranks = model.getRenderOrders?.() || d.renderOrders
      order.sort((a, b) => ranks[a] - ranks[b])
      gl.clear(gl.COLOR_BUFFER_BIT)
      let current = ''
      for (const i of order) {
        if (!(d.dynamicFlags[i] & 1) || d.opacities[i] <= 0) continue
        const { key, masks } = meshes[i]
        if (key && key !== current) {
          // Never sample the active framebuffer. Mask sources contribute their
          // texture coverage even when hidden from the main color pass.
          bindMask(textures[0])
          gl.bindFramebuffer(gl.FRAMEBUFFER, target)
          gl.clear(gl.COLOR_BUFFER_BIT)
          for (const source of masks) drawMesh(source, true, 1)
          gl.bindFramebuffer(gl.FRAMEBUFFER, null)
          bindMask(mask)
          current = key
        }
        drawMesh(i, false, alpha * d.opacities[i])
      }
      d.resetDynamicFlags?.()
    }
  }

  async function create({ manifest, files } = {}) {
    const core = await loadCore()
    const refs = manifest?.FileReferences
    if (!files || !refs?.Textures?.length) throw new Error('Incomplete Cubism model3.json')
    const bytes = asset(files, refs.Moc).buffer
    const images = await Promise.all(refs.Textures.map(path => loadTexture(asset(files, path, true))))
    const cleanup = []
    let destroyed = false
    function destroy() {
      if (destroyed) return
      destroyed = true
      while (cleanup.length) cleanup.pop()()
    }
    try {
      if (core.Moc.prototype?.hasMocConsistency && !core.Moc.prototype.hasMocConsistency(bytes)) {
        throw new Error('Invalid or incompatible Cubism moc3')
      }
      const moc = core.Moc.fromArrayBuffer(bytes)
      if (!moc) throw new Error('Cannot decode moc3. Check the Cubism Core version.')
      cleanup.push(() => moc._release())
      const model = core.Model.fromMoc(moc)
      if (!model) throw new Error('Cannot initialize Cubism model')
      cleanup.push(() => model.release())
      if (model.offscreens?.count) throw new Error('Cubism offscreen groups are unsupported')
      const { CanvasWidth: w, CanvasHeight: h, PixelsPerUnit: ppu } = model.canvasinfo
      if (!(w > 0 && h > 0 && ppu > 0 && Number.isFinite(w+h+ppu))) throw new Error('Invalid Cubism canvas')
      const canvas = document.createElement('canvas')
      const scale = Math.min(1, 1300 / Math.max(w, h))
      canvas.width = Math.max(1, Math.round(w * scale))
      canvas.height = Math.max(1, Math.round(h * scale))
      const animate = animator(model, manifest, files)
      const render = renderer(canvas, model, images, cleanup)
      return {
        canvas, destroy,
        draw(input = {}) {
          if (!destroyed) render(animate(input))
        }
      }
    } catch (error) {
      destroy()
      throw error
    }
  }

  root.PetCubism = { create }
})(typeof window === 'undefined' ? null : window)
