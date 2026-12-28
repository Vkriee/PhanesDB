// @role: 浅色沉浸空间极光壁纸分层渲染器（WebGL 着色器主通道 + 2D 连续丝带兜底）

export type RgbTuple = readonly [number, number, number]

export interface LightAuroraPaletteInput {
  canvas: string
  primary: string
  secondary: string
  cool: string
}

export interface LightAuroraPaletteRgb {
  canvas: RgbTuple
  primary: RgbTuple
  secondary: RgbTuple
  cool: RgbTuple
  pearl: RgbTuple
}

export interface LightAuroraRibbonConfig {
  baseY: number
  tilt: number
  amp1: number
  amp2: number
  freq1: number
  freq2: number
  speed1: number
  speed2: number
  thickness: number
  twistFreq: number
  twistSpeed: number
  phase: number
  opacity: number
  edgeSoftness: number
  haloStrength: number
  ridgeStrength: number
  rimStrength: number
  colorWeights: readonly [number, number, number]
}

export interface LightAuroraAmbientConfig {
  cx: number
  cy: number
  rx: number
  ry: number
  dx: number
  dy: number
  sx: number
  sy: number
  phase: number
  alpha: number
  color: 'primary' | 'secondary' | 'cool' | 'pearl'
}

/**
 * 浅色极光核心渲染参数（集中管理便于后续微调）：
 * - 分层：4 个底层大半径柔光氛围光晕 + 3 条前景低模糊扭转丝带
 * - 模糊与边缘：前景丝带 edgeSoftness 仅占半宽 22%~26%，取代整屏大半径高斯模糊
 * - 色彩与混合：对主题令牌执行高明度高纯度粉彩提纯，交叠区采用保彩提亮珠光混色（防发灰）
 * - 防断层：IGN 噪点强度 1.6 / 255
 */
export const LIGHT_AURORA_CONFIG = {
  renderScale: 0.75,
  minWidth: 640,
  maxWidth: 1600,
  minHeight: 360,
  maxHeight: 900,
  ditherStrength: 1.6 / 255,
  overlapLuminousWeight: 0.64,
  overlapCausticPearl: 0.26,
  overlapShimmerGlow: 0.20,
  ambientGlows: [
    { cx: 0.16, cy: 0.20, rx: 0.60, ry: 0.50, dx: 0.08, dy: 0.06, sx: 0.00022, sy: 0.00018, phase: 0.2, alpha: 0.24, color: 'primary' },
    { cx: 0.84, cy: 0.24, rx: 0.58, ry: 0.48, dx: 0.08, dy: 0.07, sx: 0.00019, sy: 0.00025, phase: 1.9, alpha: 0.22, color: 'secondary' },
    { cx: 0.76, cy: 0.82, rx: 0.62, ry: 0.48, dx: 0.09, dy: 0.06, sx: 0.00017, sy: 0.00023, phase: 3.7, alpha: 0.23, color: 'cool' },
    { cx: 0.24, cy: 0.80, rx: 0.54, ry: 0.44, dx: 0.07, dy: 0.06, sx: 0.00024, sy: 0.00020, phase: 1.1, alpha: 0.15, color: 'pearl' },
  ] as readonly LightAuroraAmbientConfig[],
  ribbons: [
    // 主丝带 1：上弧樱粉 → 淡薰衣草 → 珠光
    {
      baseY: 0.34, tilt: -0.17, amp1: 0.095, amp2: 0.038,
      freq1: 4.1, freq2: 7.6, speed1: 0.00034, speed2: 0.00049,
      thickness: 0.094, twistFreq: 3.4, twistSpeed: 0.00038, phase: 0.4,
      opacity: 0.50, edgeSoftness: 0.24, haloStrength: 0.17,
      ridgeStrength: 0.58, rimStrength: 0.46,
      colorWeights: [1, 0, 0],
    },
    // 主丝带 2：下弧冰透天蓝 → 淡薰衣草 → 珠光
    {
      baseY: 0.65, tilt: 0.15, amp1: 0.105, amp2: 0.042,
      freq1: 3.7, freq2: 7.1, speed1: 0.00030, speed2: 0.00044,
      thickness: 0.098, twistFreq: 3.1, twistSpeed: 0.00034, phase: 2.5,
      opacity: 0.46, edgeSoftness: 0.26, haloStrength: 0.16,
      ridgeStrength: 0.56, rimStrength: 0.44,
      colorWeights: [0, 0, 1],
    },
    // 主丝带 3：中段轻盈交织 淡薰衣草 → 樱粉 → 冰青
    {
      baseY: 0.49, tilt: -0.07, amp1: 0.082, amp2: 0.034,
      freq1: 4.8, freq2: 8.5, speed1: 0.00042, speed2: 0.00056,
      thickness: 0.070, twistFreq: 4.0, twistSpeed: 0.00046, phase: 4.4,
      opacity: 0.42, edgeSoftness: 0.22, haloStrength: 0.14,
      ridgeStrength: 0.64, rimStrength: 0.52,
      colorWeights: [0, 1, 0],
    },
  ] as readonly LightAuroraRibbonConfig[],
} as const

export interface LightAuroraRenderer {
  readonly mode: 'webgl' | 'canvas2d'
  resize: (cssWidth: number, cssHeight: number) => void
  setPalette: (raw: LightAuroraPaletteInput) => void
  render: (timeMs: number) => void
  dispose: () => void
}

const clamp01 = (v: number) => Math.min(1, Math.max(0, Number.isFinite(v) ? v : 0))
const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, Number.isFinite(v) ? v : lo))

function rgbToHsl(rgb: RgbTuple): [number, number, number] {
  const [r, g, b] = rgb
  const max = Math.max(r, g, b)
  const min = Math.min(r, g, b)
  const l = (max + min) * 0.5
  if (max === min) return [0, 0, l]
  const d = max - min
  const s = l > 0.5 ? d / (2 - max - min) : d / (max + min)
  let h = 0
  if (max === r) h = (g - b) / d + (g < b ? 6 : 0)
  else if (max === g) h = (b - r) / d + 2
  else h = (r - g) / d + 4
  return [h / 6, s, l]
}

function hueToChannel(p: number, q: number, tInput: number): number {
  let t = tInput
  if (t < 0) t += 1
  if (t > 1) t -= 1
  if (t < 1 / 6) return p + (q - p) * 6 * t
  if (t < 1 / 2) return q
  if (t < 2 / 3) return p + (q - p) * (2 / 3 - t) * 6
  return p
}

function hslToRgb(h: number, s: number, l: number): RgbTuple {
  if (s <= 0.0001) return [l, l, l]
  const q = l < 0.5 ? l * (1 + s) : l + s - l * s
  const p = 2 * l - q
  return [
    clamp01(hueToChannel(p, q, h + 1 / 3)),
    clamp01(hueToChannel(p, q, h)),
    clamp01(hueToChannel(p, q, h - 1 / 3)),
  ]
}

/** 去灰提纯：保留主题令牌色相，提升浅色粉彩的纯净度与明亮度 */
export function purifyLightPastel(rgb: RgbTuple, minSat: number, targetMinL: number, targetMaxL: number): RgbTuple {
  const [h, s, l] = rgbToHsl(rgb)
  if (s < 0.04) return rgb
  const nextS = clamp(Math.max(s, minSat), minSat, 0.96)
  const nextL = clamp(l, targetMinL, targetMaxL)
  return hslToRgb(h, nextS, nextL)
}

function mixRgb(a: RgbTuple, b: RgbTuple, t: number): RgbTuple {
  const k = clamp01(t)
  return [
    a[0] + (b[0] - a[0]) * k,
    a[1] + (b[1] - a[1]) * k,
    a[2] + (b[2] - a[2]) * k,
  ]
}

function createCssColorProbe() {
  if (typeof document === 'undefined') return null
  const c = document.createElement('canvas')
  c.width = 1
  c.height = 1
  return c.getContext('2d', { willReadFrequently: true })
}

function resolvePaletteRgb(raw: LightAuroraPaletteInput, probe: CanvasRenderingContext2D | null): LightAuroraPaletteRgb {
  const read = (expr: string, fallback: RgbTuple): RgbTuple => {
    const trimmed = expr.trim()
    if (!trimmed || !probe) return fallback
    try {
      probe.clearRect(0, 0, 1, 1)
      probe.fillStyle = trimmed
      probe.fillRect(0, 0, 1, 1)
      const data = probe.getImageData(0, 0, 1, 1).data
      if (data[3] === 0) return fallback
      return [data[0] / 255, data[1] / 255, data[2] / 255]
    } catch {
      return fallback
    }
  }
  const unit: RgbTuple = [1, 1, 1]
  const canvas = read(raw.canvas, unit)
  const primaryRaw = read(raw.primary, canvas)
  const secondaryRaw = read(raw.secondary, primaryRaw)
  const coolRaw = read(raw.cool, secondaryRaw)

  const primary = purifyLightPastel(primaryRaw, 0.88, 0.72, 0.78)
  const secondary = purifyLightPastel(secondaryRaw, 0.86, 0.74, 0.81)
  const cool = purifyLightPastel(coolRaw, 0.90, 0.71, 0.79)
  const pearl = mixRgb(canvas, mixRgb(primary, cool, 0.45), 0.08)
  return { canvas, primary, secondary, cool, pearl }
}

function computeCanvasSize(cssWidth: number, cssHeight: number): [number, number] {
  const cfg = LIGHT_AURORA_CONFIG
  const w = Math.round(clamp(cssWidth * cfg.renderScale, cfg.minWidth, cfg.maxWidth))
  const h = Math.round(clamp(cssHeight * cfg.renderScale, cfg.minHeight, cfg.maxHeight))
  return [w, h]
}

const VERTEX_SHADER_SRC = `
attribute vec2 a_pos;
void main() {
  gl_Position = vec4(a_pos, 0.0, 1.0);
}
`

interface LightAuroraRawPalette {
  canvas: string
  primary: string
  secondary: string
  cool: string
}

const fmt = (n: number, digits = 5) => n.toFixed(digits)

function buildFragmentShaderSource(): string {
  const cfg = LIGHT_AURORA_CONFIG
  const colorNameMap = { primary: 'u_primary', secondary: 'u_secondary', cool: 'u_cool', pearl: 'u_pearl' } as const
  const ambientLines = cfg.ambientGlows.map((g, idx) => {
    const pos = `vec2(${fmt(g.cx, 3)} + sin(t * ${fmt(g.sx, 5)} + ${fmt(g.phase, 2)}) * ${fmt(g.dx, 3)}, ${fmt(g.cy, 3)} + cos(t * ${fmt(g.sy, 5)} + ${fmt(g.phase + 0.3, 2)}) * ${fmt(g.dy, 3)})`
    const colExpr = g.color === 'pearl'
      ? 'mix(u_primary, u_cool, 0.45)'
      : `mix(${colorNameMap[g.color]}, u_pearl, 0.28)`
    return `  col = mix(col, ${colExpr}, softHalo(p, aspect, ${pos}, vec2(${fmt(g.rx, 3)}, ${fmt(g.ry, 3)}), ${fmt(g.alpha, 3)})); // glow ${idx}`
  }).join('\n')

  const ribbonColorOrder = (r: LightAuroraRibbonConfig): string => {
    if (r.colorWeights[0] >= 1) return 'u_primary, u_secondary, u_cool'
    if (r.colorWeights[2] >= 1) return 'u_cool, u_secondary, u_primary'
    return 'u_secondary, u_primary, u_cool'
  }
  const ribbonCalls = cfg.ribbons.map((r) => `  compositeRibbon(
    col, accumAlpha, p, aspect, t,
    ${fmt(r.baseY, 3)}, ${fmt(r.tilt, 3)}, ${fmt(r.amp1, 3)}, ${fmt(r.amp2, 3)},
    ${fmt(r.freq1, 2)}, ${fmt(r.freq2, 2)}, ${fmt(r.speed1, 5)}, ${fmt(r.speed2, 5)},
    ${fmt(r.thickness, 3)}, ${fmt(r.twistFreq, 2)}, ${fmt(r.twistSpeed, 5)}, ${fmt(r.phase, 2)},
    ${fmt(r.opacity, 3)}, ${fmt(r.edgeSoftness, 3)}, ${fmt(r.haloStrength, 3)},
    ${fmt(r.ridgeStrength, 3)}, ${fmt(r.rimStrength, 3)},
    ${ribbonColorOrder(r)}
  );`).join('\n')

  return `
precision highp float;

uniform vec2 u_res;
uniform float u_time;
uniform vec3 u_canvas;
uniform vec3 u_primary;
uniform vec3 u_secondary;
uniform vec3 u_cool;
uniform vec3 u_pearl;

const float OVERLAP_LUM = ${fmt(cfg.overlapLuminousWeight, 3)};
const float OVERLAP_PEARL = ${fmt(cfg.overlapCausticPearl, 3)};
const float OVERLAP_GLOW = ${fmt(cfg.overlapShimmerGlow, 3)};
const float DITHER_AMP = ${fmt(cfg.ditherStrength, 6)};

vec3 screenBlend(vec3 baseCol, vec3 lightCol, float strength) {
  vec3 l = clamp(lightCol * strength, 0.0, 1.0);
  return 1.0 - (1.0 - baseCol) * (1.0 - l);
}

vec3 deeperPureTint(vec3 c, float satBoost, float dimFactor) {
  float maxC = max(c.r, max(c.g, c.b));
  float minC = min(c.r, min(c.g, c.b));
  float mid = (maxC + minC) * 0.5;
  vec3 boosted = mix(vec3(mid), c, satBoost);
  return clamp(boosted * dimFactor + (1.0 - dimFactor) * c, 0.0, 1.0);
}

float softHalo(vec2 p, float aspect, vec2 center, vec2 radii, float alpha) {
  vec2 d = (p - center) / max(radii, vec2(0.01));
  d.x *= 1.0 + 0.06 * (aspect - 1.777);
  float dist = length(d);
  float falloff = smoothstep(1.0, 0.0, dist);
  return falloff * falloff * alpha;
}

void compositeRibbon(
  inout vec3 col,
  inout float accumAlpha,
  vec2 p,
  float aspect,
  float t,
  float baseY,
  float tilt,
  float amp1,
  float amp2,
  float freq1,
  float freq2,
  float speed1,
  float speed2,
  float thickness,
  float twistFreq,
  float twistSpeed,
  float phase,
  float opacity,
  float edgeSoft,
  float haloAmt,
  float ridgeAmt,
  float rimAmt,
  vec3 colA,
  vec3 colB,
  vec3 colC
) {
  float x = p.x;
  float endFade = smoothstep(-0.10, 0.06, x) * smoothstep(1.10, 0.94, x);
  if (endFade <= 0.002) return;

  float w1 = sin(x * freq1 + t * speed1 + phase);
  float w2 = sin(x * freq2 - t * speed2 + phase * 1.63);
  float cy = baseY + (x - 0.5) * tilt + w1 * amp1 + w2 * amp2;

  float dw1 = cos(x * freq1 + t * speed1 + phase) * freq1 * amp1;
  float dw2 = cos(x * freq2 - t * speed2 + phase * 1.63) * freq2 * amp2;
  float slope = tilt + dw1 + dw2;
  float dyIso = slope / max(aspect, 0.5);
  float normLen = sqrt(1.0 + dyIso * dyIso);
  float dist = (p.y - cy) / normLen;

  float twistWave = sin(x * twistFreq - t * twistSpeed + phase * 1.9);
  float widthMod = 0.50 + 0.50 * (0.5 + 0.5 * twistWave);
  float halfW = max(thickness * widthMod * (0.72 + 0.28 * endFade), 0.010);
  float v = dist / halfW;
  float av = abs(v);
  if (av > 1.95) return;

  float body = (1.0 - smoothstep(1.0 - edgeSoft, 1.0 + edgeSoft * 0.28, av)) * endFade;
  float microHalo = exp(-av * av * 1.9) * (1.0 - smoothstep(0.92, 1.92, av)) * haloAmt * endFade;

  float hueShift = fract(x * 0.82 + t * 0.000018 + phase * 0.14);
  float waveGrad = 0.5 + 0.5 * sin(hueShift * 6.283185 + twistWave * 0.55);
  vec3 tint = mix(colA, colB, smoothstep(0.08, 0.62, waveGrad));
  tint = mix(tint, colC, smoothstep(0.55, 0.96, waveGrad) * 0.72);
  tint = mix(tint, u_pearl, 0.08 * (1.0 - abs(twistWave)));

  if (microHalo > 0.001) {
    vec3 haloTint = mix(tint, u_pearl, 0.34);
    col = mix(col, haloTint, microHalo);
  }
  if (body <= 0.001) return;

  float crestLight = clamp(0.48 + 0.52 * sin(x * freq1 + t * speed1 + phase + 0.85) + dyIso * 0.65, 0.0, 1.0);
  float bellyShade = smoothstep(-0.35, 0.55, v) * (1.0 - smoothstep(0.55, 1.0, v));
  vec3 deepTint = deeperPureTint(tint, 1.32, 0.92);
  vec3 ribbonCol = mix(tint, deepTint, bellyShade * 0.38);

  float edgeCrisp = exp(-pow((av - 0.88) / 0.105, 2.0)) * body;
  ribbonCol = mix(ribbonCol, deeperPureTint(tint, 1.34, 0.91), edgeCrisp * (0.28 * (0.55 + 0.45 * abs(twistWave))));

  float sheerProfile = 0.78 + 0.22 * pow(av, 1.25) + 0.14 * bellyShade;
  float alpha = clamp(opacity * body * sheerProfile, 0.0, 0.76);

  vec3 overCol = mix(col, ribbonCol, alpha);
  float overlap = accumAlpha * alpha;
  vec3 maxChroma = max(col, ribbonCol);
  vec3 blendedGlow = mix(maxChroma, (col + ribbonCol) * 0.54, 0.30);
  vec3 caustic = mix(blendedGlow, u_pearl, OVERLAP_PEARL);
  col = mix(overCol, caustic, smoothstep(0.02, 0.52, overlap) * OVERLAP_LUM);

  float ridgePos = -0.30 + 0.38 * twistWave;
  float ridgeWidth = 0.25 + 0.14 * (1.0 - abs(twistWave));
  float ridge = exp(-pow((v - ridgePos) / ridgeWidth, 2.0)) * body * (0.42 + 0.58 * crestLight);
  float filament = exp(-pow((v - (ridgePos - 0.10)) / 0.105, 2.0)) * body * (0.26 + 0.74 * crestLight * crestLight);

  float rimTop = exp(-pow((v + 0.84) / 0.125, 2.0)) * body * (0.52 + 0.48 * crestLight);
  float rimBot = exp(-pow((v - 0.86) / 0.115, 2.0)) * body * (0.30 + 0.40 * (1.0 - crestLight));

  vec3 sheenCol = mix(u_pearl, mix(tint, u_pearl, 0.78), 0.28);
  col = screenBlend(col, sheenCol, ridge * ridgeAmt + filament * ridgeAmt * 0.58);
  col = screenBlend(col, u_pearl, (rimTop + rimBot) * rimAmt);
  col = screenBlend(col, u_pearl, overlap * OVERLAP_GLOW);

  accumAlpha = 1.0 - (1.0 - accumAlpha) * (1.0 - alpha);
}

void main() {
  vec2 uv = gl_FragCoord.xy / max(u_res, vec2(1.0));
  vec2 p = vec2(uv.x, 1.0 - uv.y);
  float aspect = u_res.x / max(u_res.y, 1.0);
  float t = u_time;

  vec3 col = u_canvas;

${ambientLines}

  float accumAlpha = 0.0;
${ribbonCalls}

  float ign = fract(52.9829189 * fract(dot(gl_FragCoord.xy, vec2(0.06711056, 0.00583715))));
  col += (ign - 0.5) * DITHER_AMP;

  gl_FragColor = vec4(clamp(col, 0.0, 1.0), 1.0);
}
`
}

const FRAGMENT_SHADER_SRC = buildFragmentShaderSource()

function compileShader(gl: WebGLRenderingContext, type: number, source: string): WebGLShader | null {
  const shader = gl.createShader(type)
  if (!shader) return null
  gl.shaderSource(shader, source)
  gl.compileShader(shader)
  if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
    gl.deleteShader(shader)
    return null
  }
  return shader
}

function createWebGLRenderer(canvas: HTMLCanvasElement, probe: CanvasRenderingContext2D | null): LightAuroraRenderer | null {
  const gl = canvas.getContext('webgl', { alpha: false, antialias: false, depth: false, stencil: false, preserveDrawingBuffer: false })
  if (!gl) return null

  const vert = compileShader(gl, gl.VERTEX_SHADER, VERTEX_SHADER_SRC)
  const frag = compileShader(gl, gl.FRAGMENT_SHADER, FRAGMENT_SHADER_SRC)
  if (!vert || !frag) {
    if (vert) gl.deleteShader(vert)
    if (frag) gl.deleteShader(frag)
    return null
  }

  const program = gl.createProgram()
  if (!program) {
    gl.deleteShader(vert)
    gl.deleteShader(frag)
    return null
  }
  gl.attachShader(program, vert)
  gl.attachShader(program, frag)
  gl.linkProgram(program)
  gl.deleteShader(vert)
  gl.deleteShader(frag)
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
    gl.deleteProgram(program)
    return null
  }

  const buffer = gl.createBuffer()
  if (!buffer) {
    gl.deleteProgram(program)
    return null
  }
  gl.bindBuffer(gl.ARRAY_BUFFER, buffer)
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, -1, 1, 1, -1, 1, 1]), gl.STATIC_DRAW)

  const posLoc = gl.getAttribLocation(program, 'a_pos')
  const uRes = gl.getUniformLocation(program, 'u_res')
  const uTime = gl.getUniformLocation(program, 'u_time')
  const uCanvas = gl.getUniformLocation(program, 'u_canvas')
  const uPrimary = gl.getUniformLocation(program, 'u_primary')
  const uSecondary = gl.getUniformLocation(program, 'u_secondary')
  const uCool = gl.getUniformLocation(program, 'u_cool')
  const uPearl = gl.getUniformLocation(program, 'u_pearl')

  let pal: LightAuroraPaletteRgb = { canvas: [1, 1, 1], primary: [1, 1, 1], secondary: [1, 1, 1], cool: [1, 1, 1], pearl: [1, 1, 1] }
  let contextLost = false

  const onLost = (ev: Event) => { ev.preventDefault(); contextLost = true }
  const onRestored = () => { contextLost = false }
  canvas.addEventListener('webglcontextlost', onLost)
  canvas.addEventListener('webglcontextrestored', onRestored)

  return {
    mode: 'webgl',
    resize(cssWidth, cssHeight) {
      const [w, h] = computeCanvasSize(cssWidth, cssHeight)
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w
        canvas.height = h
      }
    },
    setPalette(raw) {
      pal = resolvePaletteRgb(raw, probe)
    },
    render(timeMs) {
      if (contextLost || canvas.width <= 0 || canvas.height <= 0) return
      gl.viewport(0, 0, canvas.width, canvas.height)
      gl.useProgram(program)
      gl.bindBuffer(gl.ARRAY_BUFFER, buffer)
      gl.enableVertexAttribArray(posLoc)
      gl.vertexAttribPointer(posLoc, 2, gl.FLOAT, false, 0, 0)
      gl.uniform2f(uRes, canvas.width, canvas.height)
      gl.uniform1f(uTime, timeMs)
      gl.uniform3f(uCanvas, pal.canvas[0], pal.canvas[1], pal.canvas[2])
      gl.uniform3f(uPrimary, pal.primary[0], pal.primary[1], pal.primary[2])
      gl.uniform3f(uSecondary, pal.secondary[0], pal.secondary[1], pal.secondary[2])
      gl.uniform3f(uCool, pal.cool[0], pal.cool[1], pal.cool[2])
      gl.uniform3f(uPearl, pal.pearl[0], pal.pearl[1], pal.pearl[2])
      gl.drawArrays(gl.TRIANGLES, 0, 6)
    },
    dispose() {
      canvas.removeEventListener('webglcontextlost', onLost)
      canvas.removeEventListener('webglcontextrestored', onRestored)
      gl.deleteBuffer(buffer)
      gl.deleteProgram(program)
    },
  }
}

function createCanvas2DFallback(canvas: HTMLCanvasElement): LightAuroraRenderer | null {
  const ctx = canvas.getContext('2d')
  if (!ctx) return null
  let rawPal: LightAuroraRawPalette = { canvas: '', primary: '', secondary: '', cool: '' }
  const SEGMENTS = 48

  const drawAmbient = (w: number, h: number, timeMs: number) => {
    if (!rawPal.canvas) return
    ctx.save()
    ctx.globalCompositeOperation = 'multiply'
    for (const g of LIGHT_AURORA_CONFIG.ambientGlows) {
      const base = g.color === 'primary' ? rawPal.primary : g.color === 'secondary' ? rawPal.secondary : g.color === 'cool' ? rawPal.cool : rawPal.canvas
      if (!base || g.color === 'pearl') continue
      const cx = (g.cx + Math.sin(timeMs * g.sx + g.phase) * g.dx) * w
      const cy = (g.cy + Math.cos(timeMs * g.sy + g.phase * 1.15) * g.dy) * h
      const r = Math.max(g.rx * w, g.ry * h)
      const grad = ctx.createRadialGradient(cx, cy, 0, cx, cy, r)
      grad.addColorStop(0, base)
      grad.addColorStop(1, rawPal.canvas)
      ctx.globalAlpha = g.alpha * 0.65
      ctx.fillStyle = grad
      ctx.fillRect(0, 0, w, h)
    }
    ctx.restore()
  }

  const drawRibbonStrip = (w: number, h: number, timeMs: number, r: LightAuroraRibbonConfig, colors: readonly [string, string, string]) => {
    if (!colors[0] || !colors[1] || !colors[2]) return
    const topPts: Array<[number, number]> = []
    const botPts: Array<[number, number]> = []
    const crestPts: Array<[number, number]> = []
    for (let i = 0; i <= SEGMENTS; i++) {
      const u = i / SEGMENTS
      const xNorm = -0.06 + u * 1.12
      const endFade = Math.sin(u * Math.PI)
      const cyNorm = r.baseY + (xNorm - 0.5) * r.tilt
        + Math.sin(xNorm * r.freq1 + timeMs * r.speed1 + r.phase) * r.amp1
        + Math.sin(xNorm * r.freq2 - timeMs * r.speed2 + r.phase * 1.63) * r.amp2
      const twist = Math.sin(xNorm * r.twistFreq - timeMs * r.twistSpeed + r.phase * 1.9)
      const halfW = r.thickness * (0.50 + 0.50 * (0.5 + 0.5 * twist)) * (0.35 + 0.65 * endFade) * h
      const px = xNorm * w
      const py = cyNorm * h
      topPts.push([px, py - halfW])
      botPts.push([px, py + halfW])
      crestPts.push([px, py + (-0.30 + 0.36 * twist) * halfW])
    }

    ctx.save()
    ctx.beginPath()
    ctx.moveTo(topPts[0][0], topPts[0][1])
    for (let i = 1; i < topPts.length; i++) ctx.lineTo(topPts[i][0], topPts[i][1])
    for (let i = botPts.length - 1; i >= 0; i--) ctx.lineTo(botPts[i][0], botPts[i][1])
    ctx.closePath()
    const bodyGrad = ctx.createLinearGradient(0, 0, w, 0)
    bodyGrad.addColorStop(0, rawPal.canvas || colors[0])
    bodyGrad.addColorStop(0.24, colors[0])
    bodyGrad.addColorStop(0.54, colors[1])
    bodyGrad.addColorStop(0.80, colors[2])
    bodyGrad.addColorStop(1, rawPal.canvas || colors[2])
    ctx.globalAlpha = r.opacity * 0.62
    ctx.fillStyle = bodyGrad
    ctx.fill()

    if (rawPal.canvas) {
      ctx.globalCompositeOperation = 'screen'
      ctx.lineCap = 'round'
      ctx.lineJoin = 'round'
      ctx.beginPath()
      ctx.moveTo(crestPts[0][0], crestPts[0][1])
      for (let i = 1; i < crestPts.length; i++) ctx.lineTo(crestPts[i][0], crestPts[i][1])
      ctx.lineWidth = Math.max(2, h * r.thickness * 0.24)
      ctx.globalAlpha = r.ridgeStrength * 0.38
      ctx.strokeStyle = rawPal.canvas
      ctx.stroke()
      ctx.beginPath()
      ctx.moveTo(topPts[0][0], topPts[0][1])
      for (let i = 1; i < topPts.length; i++) ctx.lineTo(topPts[i][0], topPts[i][1])
      ctx.lineWidth = Math.max(1, h * 0.005)
      ctx.globalAlpha = r.rimStrength * 0.50
      ctx.strokeStyle = rawPal.canvas
      ctx.stroke()
    }
    ctx.restore()
  }

  return {
    mode: 'canvas2d',
    resize(cssWidth, cssHeight) {
      const [w, h] = computeCanvasSize(cssWidth, cssHeight)
      if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h }
    },
    setPalette(raw) {
      rawPal = {
        canvas: raw.canvas.trim(),
        primary: raw.primary.trim(),
        secondary: raw.secondary.trim(),
        cool: raw.cool.trim(),
      }
    },
    render(timeMs) {
      const { width: w, height: h } = canvas
      if (w <= 0 || h <= 0) return
      ctx.globalCompositeOperation = 'source-over'
      ctx.globalAlpha = 1
      if (rawPal.canvas) {
        ctx.fillStyle = rawPal.canvas
        ctx.fillRect(0, 0, w, h)
      } else {
        ctx.clearRect(0, 0, w, h)
      }
      drawAmbient(w, h, timeMs)
      const [r0, r1, r2] = LIGHT_AURORA_CONFIG.ribbons
      drawRibbonStrip(w, h, timeMs, r0, [rawPal.primary, rawPal.secondary, rawPal.cool])
      drawRibbonStrip(w, h, timeMs, r1, [rawPal.cool, rawPal.secondary, rawPal.primary])
      drawRibbonStrip(w, h, timeMs, r2, [rawPal.secondary, rawPal.primary, rawPal.cool])
    },
    dispose() {},
  }
}

export function createLightAuroraRenderer(canvas: HTMLCanvasElement): LightAuroraRenderer | null {
  const probe = createCssColorProbe()
  return createWebGLRenderer(canvas, probe) ?? createCanvas2DFallback(canvas)
}
