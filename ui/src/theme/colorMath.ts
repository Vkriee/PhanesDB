// @role: 纯 TS 色彩解析、color-mix/calc 预计算兜底与 WCAG 对比度计算工具

export interface RgbaColor {
  r: number
  g: number
  b: number
  a: number
}

function clamp(val: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, val))
}

function clampByte(n: number): number {
  return Math.max(0, Math.min(255, Math.round(n)))
}

export function parseSimpleColor(input: string): RgbaColor | null {
  const s = input.trim().toLowerCase()
  if (!s) return null
  if (s === 'transparent') return { r: 0, g: 0, b: 0, a: 0 }

  if (s.startsWith('#')) {
    const hex = s.slice(1)
    if (/^[0-9a-f]{3}$/.test(hex)) {
      return {
        r: parseInt(hex[0] + hex[0], 16),
        g: parseInt(hex[1] + hex[1], 16),
        b: parseInt(hex[2] + hex[2], 16),
        a: 1,
      }
    }
    if (/^[0-9a-f]{4}$/.test(hex)) {
      return {
        r: parseInt(hex[0] + hex[0], 16),
        g: parseInt(hex[1] + hex[1], 16),
        b: parseInt(hex[2] + hex[2], 16),
        a: parseInt(hex[3] + hex[3], 16) / 255,
      }
    }
    if (/^[0-9a-f]{6}$/.test(hex)) {
      const n = parseInt(hex, 16)
      return { r: (n >> 16) & 255, g: (n >> 8) & 255, b: n & 255, a: 1 }
    }
    if (/^[0-9a-f]{8}$/.test(hex)) {
      return {
        r: parseInt(hex.slice(0, 2), 16),
        g: parseInt(hex.slice(2, 4), 16),
        b: parseInt(hex.slice(4, 6), 16),
        a: parseInt(hex.slice(6, 8), 16) / 255,
      }
    }
    return null
  }

  const rgbMatch = /^rgba?\(([^)]+)\)$/.exec(s)
  if (rgbMatch) {
    const inner = rgbMatch[1].trim()
    const parts = inner.includes(',')
      ? inner.split(',').map((p) => p.trim())
      : inner.replace(/\s*\/\s*/, ' ').split(/\s+/)
    if (parts.length < 3 || parts.length > 4) return null
    const parseChannel = (p: string) => {
      if (p.endsWith('%')) return (parseFloat(p) / 100) * 255
      return parseFloat(p)
    }
    const r = parseChannel(parts[0])
    const g = parseChannel(parts[1])
    const b = parseChannel(parts[2])
    let a = 1
    if (parts.length === 4) {
      a = parts[3].endsWith('%') ? parseFloat(parts[3]) / 100 : parseFloat(parts[3])
    }
    if (![r, g, b, a].every(Number.isFinite)) return null
    return {
      r: clamp(r, 0, 255),
      g: clamp(g, 0, 255),
      b: clamp(b, 0, 255),
      a: clamp(a, 0, 1),
    }
  }

  return null
}

export function formatHex6(c: RgbaColor): string {
  const r = clampByte(c.r).toString(16).padStart(2, '0')
  const g = clampByte(c.g).toString(16).padStart(2, '0')
  const b = clampByte(c.b).toString(16).padStart(2, '0')
  return `#${r}${g}${b}`
}

export function formatRgbTriplet(c: RgbaColor): string {
  return `${clampByte(c.r)}, ${clampByte(c.g)}, ${clampByte(c.b)}`
}

export function formatCssColor(c: RgbaColor): string {
  if (c.a <= 0.0005) return 'transparent'
  if (c.a >= 0.9995) return formatHex6(c)
  const alpha = Number(clamp(c.a, 0, 1).toFixed(4))
  return `rgba(${clampByte(c.r)}, ${clampByte(c.g)}, ${clampByte(c.b)}, ${alpha})`
}

function splitTopLevelCommas(expr: string): string[] {
  const out: string[] = []
  let depth = 0
  let start = 0
  for (let i = 0; i < expr.length; i++) {
    const ch = expr[i]
    if (ch === '(') depth++
    else if (ch === ')') depth--
    else if (ch === ',' && depth === 0) {
      out.push(expr.slice(start, i).trim())
      start = i + 1
    }
  }
  out.push(expr.slice(start).trim())
  return out
}

function findMatchingParen(str: string, openIdx: number): number {
  let depth = 0
  for (let i = openIdx; i < str.length; i++) {
    if (str[i] === '(') depth++
    else if (str[i] === ')') {
      depth--
      if (depth === 0) return i
    }
  }
  return -1
}

/** 轻量无 eval 递归下降解析器：求值 calc(...) 中的数字/百分比算术表达式。 */
export function evaluateCalcPercent(expr: string): number | null {
  let s = expr.trim()
  if (s.toLowerCase().startsWith('calc(') && s.endsWith(')')) {
    s = s.slice(5, -1).trim()
  }
  let idx = 0

  function skipWs() {
    while (idx < s.length && /\s/.test(s[idx])) idx++
  }

  function parseExpression(): number | null {
    let left = parseTerm()
    if (left === null) return null
    while (true) {
      skipWs()
      const op = s[idx]
      if (op !== '+' && op !== '-') break
      idx++
      const right = parseTerm()
      if (right === null) return null
      left = op === '+' ? left + right : left - right
    }
    return left
  }

  function parseTerm(): number | null {
    let left = parseFactor()
    if (left === null) return null
    while (true) {
      skipWs()
      const op = s[idx]
      if (op !== '*' && op !== '/') break
      idx++
      const right = parseFactor()
      if (right === null) return null
      if (op === '*') left = left * right
      else {
        if (Math.abs(right) < 1e-9) return null
        left = left / right
      }
    }
    return left
  }

  function parseFactor(): number | null {
    skipWs()
    if (idx >= s.length) return null
    if (s[idx] === '+') {
      idx++
      return parseFactor()
    }
    if (s[idx] === '-') {
      idx++
      const v = parseFactor()
      return v === null ? null : -v
    }
    if (s[idx] === '(') {
      idx++
      const inner = parseExpression()
      skipWs()
      if (s[idx] !== ')') return null
      idx++
      return inner
    }
    const numMatch = /^\d+(?:\.\d+)?%?/.exec(s.slice(idx))
    if (!numMatch) return null
    idx += numMatch[0].length
    const raw = numMatch[0]
    const n = parseFloat(raw)
    return Number.isFinite(n) ? n : null
  }

  const res = parseExpression()
  skipWs()
  if (res === null || idx !== s.length || !Number.isFinite(res)) return null
  return res
}

function parseColorMixStop(
  stop: string,
  resolveColor: (expr: string) => RgbaColor | null,
): { color: RgbaColor; pct: number | null } | null {
  const s = stop.trim()
  // 切分末尾独立的百分比或 calc(...) 百分比
  let pct: number | null = null
  let colorPart = s

  // 情况 1: 末尾为 calc(...)
  const calcMatch = /\s+(calc\([^)]*(?:\([^)]*\)[^)]*)*\))$/i.exec(s)
  if (calcMatch) {
    const val = evaluateCalcPercent(calcMatch[1])
    if (val !== null) {
      pct = clamp(val, 0, 100)
      colorPart = s.slice(0, calcMatch.index).trim()
    }
  } else {
    // 情况 2: 末尾为 16% / 84.5%
    const pctMatch = /\s+(\d+(?:\.\d+)?)%$/.exec(s)
    if (pctMatch) {
      pct = clamp(parseFloat(pctMatch[1]), 0, 100)
      colorPart = s.slice(0, pctMatch.index).trim()
    }
  }

  const color = resolveColor(colorPart)
  if (!color) return null
  return { color, pct }
}

/** 按 CSS Color 5 规范计算 sRGB 预乘色混合。 */
export function mixSrgb(c1: RgbaColor, p1Pct: number | null, c2: RgbaColor, p2Pct: number | null): RgbaColor {
  let p1: number
  let p2: number
  if (p1Pct === null && p2Pct === null) {
    p1 = 50
    p2 = 50
  } else if (p1Pct !== null && p2Pct === null) {
    p1 = clamp(p1Pct, 0, 100)
    p2 = 100 - p1
  } else if (p1Pct === null && p2Pct !== null) {
    p2 = clamp(p2Pct, 0, 100)
    p1 = 100 - p2
  } else {
    p1 = clamp(p1Pct!, 0, 100)
    p2 = clamp(p2Pct!, 0, 100)
  }

  const sum = p1 + p2
  if (sum <= 0) return { r: 0, g: 0, b: 0, a: 0 }

  let alphaMultiplier = 1
  if (sum < 100) {
    alphaMultiplier = sum / 100
  }
  const w1 = p1 / sum
  const w2 = p2 / sum

  const premulA = c1.a * w1 + c2.a * w2
  const outA = clamp(premulA * alphaMultiplier, 0, 1)
  if (premulA <= 1e-6 || outA <= 1e-6) {
    return { r: 0, g: 0, b: 0, a: 0 }
  }

  return {
    r: clamp((c1.r * c1.a * w1 + c2.r * c2.a * w2) / premulA, 0, 255),
    g: clamp((c1.g * c1.a * w1 + c2.g * c2.a * w2) / premulA, 0, 255),
    b: clamp((c1.b * c1.a * w1 + c2.b * c2.a * w2) / premulA, 0, 255),
    a: outA,
  }
}

/** 展开字符串中的所有 var(--xxx) 引用（带循环保护）。 */
export function expandVarReferences(
  expr: string,
  lookup: (name: string) => string | undefined,
  depth = 0,
): string {
  if (depth > 16 || !expr.includes('var(')) return expr
  let out = ''
  let i = 0
  while (i < expr.length) {
    const pos = expr.indexOf('var(', i)
    if (pos < 0) {
      out += expr.slice(i)
      break
    }
    out += expr.slice(i, pos)
    const closeIdx = findMatchingParen(expr, pos + 3)
    if (closeIdx < 0) {
      out += expr.slice(pos)
      break
    }
    const inner = expr.slice(pos + 4, closeIdx).trim()
    const commaIdx = inner.indexOf(',')
    const varName = (commaIdx >= 0 ? inner.slice(0, commaIdx) : inner).trim()
    const fallback = commaIdx >= 0 ? inner.slice(commaIdx + 1).trim() : ''
    const resolved = lookup(varName)
    if (resolved !== undefined) {
      out += expandVarReferences(resolved, lookup, depth + 1)
    } else if (fallback) {
      out += expandVarReferences(fallback, lookup, depth + 1)
    } else {
      out += expr.slice(pos, closeIdx + 1)
    }
    i = closeIdx + 1
  }
  return out
}

/** 解析单个 CSS 颜色表达式（支持嵌套 color-mix 与 var）。 */
export function evaluateColorExpression(
  expr: string,
  lookup: (name: string) => string | undefined,
): RgbaColor | null {
  const expanded = expandVarReferences(expr, lookup).trim()
  const simple = parseSimpleColor(expanded)
  if (simple) return simple

  if (expanded.toLowerCase().startsWith('color-mix(') && expanded.endsWith(')')) {
    const inner = expanded.slice('color-mix('.length, -1).trim()
    const parts = splitTopLevelCommas(inner)
    if (parts.length !== 3) return null
    const space = parts[0].toLowerCase().replace(/\s+/g, ' ')
    if (space !== 'in srgb') return null
    const s1 = parseColorMixStop(parts[1], (e) => evaluateColorExpression(e, lookup))
    const s2 = parseColorMixStop(parts[2], (e) => evaluateColorExpression(e, lookup))
    if (!s1 || !s2) return null
    return mixSrgb(s1.color, s1.pct, s2.color, s2.pct)
  }

  return null
}

/** 将阴影或其他复合值中内嵌的 color-mix(...) / var(...) 替换为具体 rgba/hex 值。 */
export function evaluateCompositeCssValue(
  expr: string,
  lookup: (name: string) => string | undefined,
): string {
  const expanded = expandVarReferences(expr, lookup).trim()
  const direct = evaluateColorExpression(expanded, lookup)
  if (direct) return formatCssColor(direct)

  // 替换字符串中所有独立的 color-mix(...) 片段（如 box-shadow 中的色值）
  let out = ''
  let i = 0
  const low = expanded.toLowerCase()
  while (i < expanded.length) {
    const pos = low.indexOf('color-mix(', i)
    if (pos < 0) {
      out += expanded.slice(i)
      break
    }
    out += expanded.slice(i, pos)
    const closeIdx = findMatchingParen(expanded, pos + 'color-mix'.length)
    if (closeIdx < 0) {
      out += expanded.slice(pos)
      break
    }
    const chunk = expanded.slice(pos, closeIdx + 1)
    const col = evaluateColorExpression(chunk, lookup)
    out += col ? formatCssColor(col) : chunk
    i = closeIdx + 1
  }
  return out
}

function relativeLuminance(c: RgbaColor): number {
  const toLin = (ch: number) => {
    const s = clamp(ch / 255, 0, 1)
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4)
  }
  return 0.2126 * toLin(c.r) + 0.7152 * toLin(c.g) + 0.0722 * toLin(c.b)
}

/** 将前景色叠加到背景色上后计算 WCAG 2.1 对比度（1.0 ~ 21.0）。 */
export function contrastRatio(fg: RgbaColor, bg: RgbaColor): number {
  const bgOpaque: RgbaColor = { r: bg.r, g: bg.g, b: bg.b, a: 1 }
  const a = clamp(fg.a, 0, 1)
  const compositeFg: RgbaColor = {
    r: fg.r * a + bgOpaque.r * (1 - a),
    g: fg.g * a + bgOpaque.g * (1 - a),
    b: fg.b * a + bgOpaque.b * (1 - a),
    a: 1,
  }
  const l1 = relativeLuminance(compositeFg)
  const l2 = relativeLuminance(bgOpaque)
  const lighter = Math.max(l1, l2)
  const darker = Math.min(l1, l2)
  return Number(((lighter + 0.05) / (darker + 0.05)).toFixed(2))
}
