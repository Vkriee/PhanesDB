// @role: 主题派生、校验、DOM 应用、JS 兜底与首屏防闪缓存引擎

import {
  contrastRatio,
  evaluateColorExpression,
  evaluateCompositeCssValue,
  formatCssColor,
  formatHex6,
  parseSimpleColor,
  type RgbaColor,
} from './colorMath.ts'
import {
  DEFAULT_ACCENT_HEX,
  DEFAULT_PRESET_ID,
  DEFAULT_THEME_PRESET,
  THEME_PRESET_MAP,
} from './presets/index.ts'
import {
  TOKEN_REGISTRY,
  TOKEN_REGISTRY_MAP,
  getTokenDeriveExpr,
} from './tokenRegistry.ts'
import type { ThemeCacheSummary, ThemeConfig, ThemeMode, ThemePresetId } from './types.ts'

export const THEME_SCHEMA_VERSION = 1
export const THEME_STORAGE_CACHE_KEY = 'phanesdb.theme.cache.v1'

const HEX6_RE = /^#([0-9a-fA-F]{6})$/
const HEX_ANY_RE = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/
const TOKEN_NAME_RE = /^--[a-z][a-z0-9-]{1,62}$/
const CSS_FUNC_RE = /^(?:rgb|rgba|hsl|hsla|hwb|lab|lch|oklab|oklch|color|color-mix|var)\(.+\)$/i
const SAFE_KEYWORDS = new Set(['transparent', 'currentcolor', 'inherit'])
const FORBIDDEN_SNIPPETS = [';', '{', '}', '<', '>', '\n', '\r', '/*', '*/', 'url(', 'expression(', '@import', 'javascript:']

export type CssSupportsFn = (prop: string, value: string) => boolean

function hasBalancedParens(text: string): boolean {
  let depth = 0
  for (let i = 0; i < text.length; i++) {
    if (text[i] === '(') depth++
    else if (text[i] === ')') {
      depth--
      if (depth < 0) return false
    }
  }
  return depth === 0
}

export function normalizeHex6(value: unknown, fallback: string): string {
  if (typeof value === 'string') {
    const m = HEX6_RE.exec(value.trim())
    if (m) return `#${m[1].toLowerCase()}`
  }
  return fallback.toLowerCase()
}

export function isValidCssTokenValue(
  tokenName: string,
  value: unknown,
  cssSupports?: CssSupportsFn,
): boolean {
  if (typeof value !== 'string') return false
  const s = value.trim()
  if (!s || s.length > 240) return false
  const low = s.toLowerCase()
  for (const bad of FORBIDDEN_SNIPPETS) {
    if (low.includes(bad)) return false
  }
  if (!hasBalancedParens(s)) return false

  const def = TOKEN_REGISTRY_MAP[tokenName]
  const isShadow = def ? Boolean(def.isShadow) : tokenName.startsWith('--shadow-')

  const supportsFn: CssSupportsFn | undefined =
    cssSupports ||
    (typeof CSS !== 'undefined' && typeof CSS.supports === 'function'
      ? (p, v) => CSS.supports(p, v)
      : undefined)

  if (isShadow) {
    if (low === 'none') return true
    if (supportsFn && !s.includes('var(')) {
      return supportsFn('box-shadow', s)
    }
    return /\b\d+(?:\.\d+)?px\b/i.test(s) || HEX_ANY_RE.test(s) || /(?:rgb|rgba|hsl|hsla|color-mix|var)\(/i.test(s)
  }

  if (SAFE_KEYWORDS.has(low)) return true
  if (HEX_ANY_RE.test(s)) return true
  if (low.startsWith('var(') && s.endsWith(')')) {
    const inner = s.slice(4, -1).trim()
    return TOKEN_NAME_RE.test(inner)
  }

  if (supportsFn && !s.includes('var(')) {
    return supportsFn('color', s)
  }

  if (CSS_FUNC_RE.test(s)) {
    // 无浏览器环境（单测）下对 rgb/rgba 做基础结构验证，避免接受 rgb(foo, bar)
    if (/^rgba?\(/i.test(s) && !s.includes('var(')) {
      return parseSimpleColor(s) !== null
    }
    return true
  }

  return false
}

export function resolveSystemColorMode(): ThemeMode {
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    try {
      return window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark'
    } catch {
      return 'dark'
    }
  }
  return 'dark'
}

export function resolveEffectiveThemeParams(
  config: ThemeConfig,
  systemMode?: ThemeMode,
): { mode: ThemeMode; accent: string; neutral: string } {
  if (config.preset === 'system') {
    const mode: ThemeMode = systemMode || resolveSystemColorMode()
    const basePreset = THEME_PRESET_MAP[mode] || DEFAULT_THEME_PRESET
    const systemPreset = THEME_PRESET_MAP.system || DEFAULT_THEME_PRESET
    const accent =
      config.seed.accent === systemPreset.seed.accent ? basePreset.seed.accent : config.seed.accent
    const neutral =
      config.seed.neutral === systemPreset.seed.neutral ? basePreset.seed.neutral : config.seed.neutral
    return { mode, accent, neutral }
  }
  return { mode: config.seed.mode, accent: config.seed.accent, neutral: config.seed.neutral }
}

export function createDefaultThemeConfig(presetId: string = DEFAULT_PRESET_ID): ThemeConfig {
  const preset = THEME_PRESET_MAP[presetId] || DEFAULT_THEME_PRESET
  return {
    version: THEME_SCHEMA_VERSION,
    preset: preset.id as ThemePresetId,
    seed: {
      accent: preset.seed.accent.toLowerCase(),
      neutral: preset.seed.neutral.toLowerCase(),
      mode: preset.seed.mode,
    },
    overrides: {},
    appBgOpacity: preset.appBgOpacity,
  }
}

export function normalizeThemeConfig(raw: unknown, cssSupports?: CssSupportsFn): ThemeConfig {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return createDefaultThemeConfig()
  }
  const obj = raw as Record<string, unknown>

  if (obj.version !== undefined) {
    if (
      typeof obj.version !== 'number' ||
      !Number.isInteger(obj.version) ||
      obj.version < 1 ||
      obj.version > THEME_SCHEMA_VERSION
    ) {
      return createDefaultThemeConfig()
    }
  }

  // 已废弃的旧预设 ID 直接干净切换到新版 dark 体系，不沿用旧色板或覆盖层
  if (typeof obj.preset !== 'string' || !THEME_PRESET_MAP[obj.preset]) {
    return createDefaultThemeConfig(DEFAULT_PRESET_ID)
  }
  const presetId = obj.preset as ThemePresetId
  const preset = THEME_PRESET_MAP[presetId]

  const rawSeed = (obj.seed && typeof obj.seed === 'object' ? obj.seed : {}) as Record<string, unknown>
  const mode: ThemeMode =
    rawSeed.mode === 'dark' || rawSeed.mode === 'light' ? rawSeed.mode : preset.seed.mode

  const seed = {
    accent: normalizeHex6(rawSeed.accent, preset.seed.accent),
    neutral: normalizeHex6(rawSeed.neutral, preset.seed.neutral),
    mode,
  }

  const overrides: Record<string, string> = {}
  if (obj.overrides && typeof obj.overrides === 'object' && !Array.isArray(obj.overrides)) {
    for (const [k, v] of Object.entries(obj.overrides as Record<string, unknown>)) {
      if (TOKEN_NAME_RE.test(k) && isValidCssTokenValue(k, v, cssSupports)) {
        overrides[k] = (v as string).trim()
      }
    }
  }

  let appBgOpacity = preset.appBgOpacity
  if (typeof obj.appBgOpacity === 'number' && Number.isFinite(obj.appBgOpacity)) {
    appBgOpacity = Number(Math.max(0, Math.min(1, obj.appBgOpacity)).toFixed(2))
  }

  return {
    version: THEME_SCHEMA_VERSION,
    preset: presetId,
    seed,
    overrides,
    appBgOpacity,
  }
}

export function isGlassPreset(_presetId: string): boolean {
  return false
}

export interface ResolveThemeOptions {
  cssSupports?: CssSupportsFn
  systemMode?: ThemeMode
}

/**
 * 解析需要写入 :root 的覆盖层（仅含种子、明暗锚点、预设覆盖与用户覆盖）。
 * 当浏览器支持 color-mix() 时，仅写入该极简集合，其余派生由 tokens.css 原生计算。
 */
export function resolveThemeOverlay(
  rawConfig: ThemeConfig,
  cssSupports?: CssSupportsFn,
  systemMode?: ThemeMode,
): Record<string, string> {
  const config = normalizeThemeConfig(rawConfig, cssSupports)
  const preset = THEME_PRESET_MAP[config.preset] || DEFAULT_THEME_PRESET
  const effective = resolveEffectiveThemeParams(config, systemMode)
  const mode = effective.mode

  const overlay: Record<string, string> = {
    '--seed-accent': effective.accent,
    '--seed-neutral': effective.neutral,
    '--app-bg-opacity': String(config.appBgOpacity),
  }

  // 明暗模式差异锚点（L1/L2 中具有 deriveLight 的 token）
  for (const def of TOKEN_REGISTRY) {
    if (def.deriveLight) {
      overlay[def.name] = getTokenDeriveExpr(def, mode)
    }
  }

  // 叠加预设覆盖
  for (const [k, v] of Object.entries(preset.overrides || {})) {
    if (isValidCssTokenValue(k, v, cssSupports)) {
      overlay[k] = v
    }
  }

  // 叠加用户手动覆盖
  for (const [k, v] of Object.entries(config.overrides)) {
    if (isValidCssTokenValue(k, v, cssSupports)) {
      overlay[k] = v
    }
  }

  return overlay
}

export interface HostThemePalette {
  mode: ThemeMode
  windowBg: string
  trayBg: string
  trayBorder: string
  trayHover: string
  trayFg: string
  trayDanger: string
}

export interface ComputedThemeResult {
  config: ThemeConfig
  effectiveMode: ThemeMode
  expressions: Record<string, string>
  resolved: Record<string, string>
  windowSolidHex: string
  textPrimaryHex: string
  hostPalette: HostThemePalette
  isGlass: boolean
  contrast: {
    textOnApp: number
    textOnCard: number
    accentOnCard: number
    textOnAccent: number
  }
}

function alphaOver(fg: RgbaColor, bg: RgbaColor): RgbaColor {
  const a = Math.max(0, Math.min(1, fg.a))
  return {
    r: fg.r * a + bg.r * (1 - a),
    g: fg.g * a + bg.g * (1 - a),
    b: fg.b * a + bg.b * (1 - a),
    a: 1,
  }
}

/**
 * 确定性计算全部 84 个 Token 的实际色值（供 JS 兜底、宿主底色、对比度提示与单测使用）。
 */
export function resolveComputedTokens(
  rawConfig: ThemeConfig,
  cssSupports?: CssSupportsFn,
  systemMode?: ThemeMode,
): ComputedThemeResult {
  const config = normalizeThemeConfig(rawConfig, cssSupports)
  const effective = resolveEffectiveThemeParams(config, systemMode)
  const overlay = resolveThemeOverlay(config, cssSupports, systemMode)
  const mode = effective.mode

  const expressions: Record<string, string> = {
    '--seed-accent': effective.accent,
    '--seed-neutral': effective.neutral,
    '--app-bg-opacity': String(config.appBgOpacity),
  }

  for (const def of TOKEN_REGISTRY) {
    expressions[def.name] = getTokenDeriveExpr(def, mode)
  }
  Object.assign(expressions, overlay)

  const lookup = (name: string): string | undefined => expressions[name]
  const resolved: Record<string, string> = {
    '--seed-accent': effective.accent,
    '--seed-neutral': effective.neutral,
    '--app-bg-opacity': String(config.appBgOpacity),
  }

  for (const def of TOKEN_REGISTRY) {
    const rawExpr = expressions[def.name]
    resolved[def.name] = evaluateCompositeCssValue(rawExpr, lookup)
  }
  for (const [k, v] of Object.entries(config.overrides)) {
    if (!(k in resolved)) {
      resolved[k] = evaluateCompositeCssValue(v, lookup)
    }
  }

  const getRgba = (name: string, fallbackHex: string) =>
    evaluateColorExpression(expressions[name] || fallbackHex, lookup) ||
    parseSimpleColor(fallbackHex)!

  const palInkDef = TOKEN_REGISTRY_MAP['--pal-ink']
  const palDangerDef = TOKEN_REGISTRY_MAP['--pal-danger']
  const textOnAccentDef = TOKEN_REGISTRY_MAP['--text-on-accent']
  const neutralSeedRgba = parseSimpleColor(effective.neutral)!
  const windowSolidRgba = getRgba('--bg-window-solid', effective.neutral)
  const textPrimaryRgba = getRgba('--text-primary', getTokenDeriveExpr(palInkDef, mode))
  const bgAppRgba = getRgba('--bg-app', effective.neutral)
  const bgCardRgba = getRgba('--bg-card', effective.neutral)
  const bgMenuRgba = getRgba('--bg-menu', effective.neutral)
  const borderMenuRgba = getRgba('--border-menu', getTokenDeriveExpr(palInkDef, mode))
  const bgHoverRgba = getRgba('--bg-hover', getTokenDeriveExpr(palInkDef, mode))
  const statusDangerRgba = getRgba('--status-danger', getTokenDeriveExpr(palDangerDef, mode))
  const accentRgba = getRgba('--accent', effective.accent)
  const textOnAccentRgba = getRgba('--text-on-accent', getTokenDeriveExpr(textOnAccentDef, mode))

  // 对齐半透明背景叠底后的可读对比度与宿主 WinForms 实色托盘色板
  const solidBase: RgbaColor =
    windowSolidRgba.a < 0.9995
      ? alphaOver(windowSolidRgba, neutralSeedRgba)
      : { r: windowSolidRgba.r, g: windowSolidRgba.g, b: windowSolidRgba.b, a: 1 }
  const compositeCard = alphaOver(bgCardRgba, solidBase)
  const compositeApp = alphaOver(bgAppRgba, solidBase)
  const solidTrayBg = alphaOver(bgMenuRgba, solidBase)
  const solidTrayBorder = alphaOver(borderMenuRgba, solidTrayBg)
  const solidTrayHover = alphaOver(bgHoverRgba, solidTrayBg)
  const solidTrayFg = alphaOver(textPrimaryRgba, solidTrayBg)
  const solidTrayDanger = alphaOver(statusDangerRgba, solidTrayBg)
  const windowSolidHex = formatHex6(solidBase)

  return {
    config,
    effectiveMode: mode,
    expressions,
    resolved,
    windowSolidHex,
    textPrimaryHex: formatHex6(textPrimaryRgba),
    hostPalette: {
      mode,
      windowBg: windowSolidHex,
      trayBg: formatHex6(solidTrayBg),
      trayBorder: formatHex6(solidTrayBorder),
      trayHover: formatHex6(solidTrayHover),
      trayFg: formatHex6(solidTrayFg),
      trayDanger: formatHex6(solidTrayDanger),
    },
    isGlass: false,
    contrast: {
      textOnApp: contrastRatio(textPrimaryRgba, compositeApp),
      textOnCard: contrastRatio(textPrimaryRgba, compositeCard),
      accentOnCard: contrastRatio(accentRgba, compositeCard),
      textOnAccent: contrastRatio(textOnAccentRgba, accentRgba),
    },
  }
}

export function supportsColorMix(): boolean {
  if (typeof CSS === 'undefined' || typeof CSS.supports !== 'function') return false
  try {
    return CSS.supports('color', `color-mix(in srgb, ${DEFAULT_ACCENT_HEX} 50%, transparent)`)
  } catch {
    return false
  }
}

const _appliedProps = new Set<string>()

export interface ApplyThemeOptions {
  root?: HTMLElement
  persistCache?: boolean
  forceJsFallback?: boolean
  systemMode?: ThemeMode
}

/**
 * 将主题配置应用到 DOM :root，并刷新首屏防闪 localStorage 缓存。
 */
export function applyTheme(
  rawConfig: ThemeConfig,
  opts: ApplyThemeOptions = {},
): ComputedThemeResult {
  const computed = resolveComputedTokens(rawConfig, undefined, opts.systemMode)
  const { config, effectiveMode, isGlass } = computed
  const root = opts.root || (typeof document !== 'undefined' ? document.documentElement : undefined)

  if (root) {
    const useNativeMix = !opts.forceJsFallback && supportsColorMix()
    const nextProps: Record<string, string> = useNativeMix
      ? resolveThemeOverlay(config, undefined, opts.systemMode)
      : computed.resolved

    // 清理已被移除的旧内联覆盖，使其立即恢复跟随 CSS 派生
    for (const oldKey of Array.from(_appliedProps)) {
      if (!(oldKey in nextProps)) {
        root.style.removeProperty(oldKey)
        _appliedProps.delete(oldKey)
      }
    }

    for (const [k, v] of Object.entries(nextProps)) {
      root.style.setProperty(k, v)
      _appliedProps.add(k)
    }

    root.dataset.themePreset = config.preset
    root.dataset.themeMode = effectiveMode
    root.style.colorScheme = effectiveMode

    root.classList.toggle('theme-light', effectiveMode === 'light')
    root.classList.toggle('theme-contrast', false)
    root.classList.toggle('theme-glass', false)
    root.classList.toggle('theme-glass-light', false)
    root.classList.toggle('bg-translucent', false)
  }

  if (opts.persistCache !== false && typeof localStorage !== 'undefined') {
    try {
      const summary: ThemeCacheSummary = {
        version: THEME_SCHEMA_VERSION,
        preset: config.preset,
        mode: effectiveMode,
        isGlass,
        bgWindowSolid: computed.windowSolidHex,
        textPrimary: computed.textPrimaryHex,
        seedAccent: config.seed.accent,
        seedNeutral: config.seed.neutral,
        appBgOpacity: config.appBgOpacity,
        overrides: config.overrides,
      }
      localStorage.setItem(THEME_STORAGE_CACHE_KEY, JSON.stringify(summary))
    } catch {
      // 隐私模式或存储受限时静默忽略
    }
  }

  return computed
}

/** 供导出/导入校验使用：将 JSON 字符串解析并规范化为安全 ThemeConfig。 */
export function parseImportedThemeJson(jsonText: string): { ok: true; config: ThemeConfig } | { ok: false; error: string } {
  try {
    const parsed = JSON.parse(jsonText)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { ok: false, error: '导入内容必须是有效的主题 JSON 对象' }
    }
    const obj = parsed as Record<string, unknown>
    if (obj.version !== undefined && (typeof obj.version !== 'number' || obj.version > THEME_SCHEMA_VERSION || obj.version < 1)) {
      return { ok: false, error: `不支持的主题配置版本: ${String(obj.version)}` }
    }
    return { ok: true, config: normalizeThemeConfig(obj) }
  } catch (err: any) {
    return { ok: false, error: `JSON 解析失败: ${err?.message || err}` }
  }
}

export function formatComputedHex(cssValue: string): string | null {
  const c = parseSimpleColor(cssValue)
  if (!c) return null
  return formatHex6(c)
}

export function formatResolvedValue(cssValue: string): string {
  const c = parseSimpleColor(cssValue)
  return c ? formatCssColor(c) : cssValue
}
