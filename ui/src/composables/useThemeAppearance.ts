// @role: 主题状态管理、实时预览、防抖落盘、WS 多窗同步与宿主材质 IPC 桥接

import { ref, watch, type Ref } from 'vue'
import { api, postHostMessage } from '../api'
import {
  THEME_STORAGE_CACHE_KEY,
  applyTheme,
  createDefaultThemeConfig,
  isValidCssTokenValue,
  normalizeThemeConfig,
  parseImportedThemeJson,
  resolveComputedTokens,
  type ComputedThemeResult,
  type ThemeCacheSummary,
  type ThemeConfig,
  type ThemeSeed,
} from '../theme'
import type { AppSettings } from '../types'

const SAVE_DEBOUNCE_MS = 300

function loadInitialThemeFromCache(): ThemeConfig {
  if (typeof localStorage === 'undefined') return createDefaultThemeConfig()
  try {
    const raw = localStorage.getItem(THEME_STORAGE_CACHE_KEY)
    if (!raw) return createDefaultThemeConfig()
    const parsed = JSON.parse(raw) as Partial<ThemeCacheSummary>
    return normalizeThemeConfig({
      version: parsed.version,
      preset: parsed.preset,
      seed: {
        accent: parsed.seedAccent,
        neutral: parsed.seedNeutral,
        mode: parsed.mode,
      },
      appBgOpacity: parsed.appBgOpacity,
      overrides: parsed.overrides || {},
    })
  } catch {
    return createDefaultThemeConfig()
  }
}

export function useThemeAppearance(settings: Ref<AppSettings>) {
  const initialConfig = loadInitialThemeFromCache()
  const themeConfig = ref<ThemeConfig>(initialConfig)
  const computedTheme = ref<ComputedThemeResult>(resolveComputedTokens(initialConfig))

  let saveTimer: ReturnType<typeof setTimeout> | null = null
  let lastSyncVersion = 0
  let systemMediaQuery: MediaQueryList | null = null

  function applyThemeAppearance() {
    const computed = applyTheme(themeConfig.value)
    computedTheme.value = computed

    // 宿主窗底、DWM 明暗标志与系统托盘菜单色板统一派生自全局 Token
    const p = computed.hostPalette
    postHostMessage(
      `host_backdrop:0:${p.windowBg}:${p.mode}:${p.trayBg}:${p.trayBorder}:${p.trayHover}:${p.trayFg}:${p.trayDanger}`,
    )
  }

  function onSystemColorSchemeChange() {
    if (themeConfig.value.preset === 'system') {
      applyThemeAppearance()
    }
  }

  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    systemMediaQuery = window.matchMedia('(prefers-color-scheme: light)')
    if (typeof systemMediaQuery.addEventListener === 'function') {
      systemMediaQuery.addEventListener('change', onSystemColorSchemeChange)
    } else if (typeof (systemMediaQuery as any).addListener === 'function') {
      ;(systemMediaQuery as any).addListener(onSystemColorSchemeChange)
    }
  }

  function scheduleSave(next: ThemeConfig, immediate = false) {
    if (saveTimer) {
      clearTimeout(saveTimer)
      saveTimer = null
    }
    const doSave = async () => {
      try {
        const saved = await api.saveTheme(next)
        if (saved && typeof saved === 'object') {
          const norm = normalizeThemeConfig(saved)
          themeConfig.value = norm
          applyThemeAppearance()
        }
      } catch {
        // 网络/后端瞬时异常时保留当前内存态，待下次操作重试
      }
    }
    if (immediate) {
      void doSave()
    } else {
      saveTimer = setTimeout(() => {
        saveTimer = null
        void doSave()
      }, SAVE_DEBOUNCE_MS)
    }
  }

  function updateTheme(next: ThemeConfig, opts: { immediate?: boolean } = {}) {
    const normalized = normalizeThemeConfig(next)
    themeConfig.value = normalized
    applyThemeAppearance()
    scheduleSave(normalized, Boolean(opts.immediate))
  }

  function selectPreset(presetId: string) {
    const next = createDefaultThemeConfig(presetId)
    updateTheme(next, { immediate: true })
  }

  function updateSeed(patch: Partial<ThemeSeed>) {
    const cur = themeConfig.value
    updateTheme(
      {
        ...cur,
        seed: {
          ...cur.seed,
          ...patch,
        },
      },
      { immediate: false },
    )
  }

  function updateBgOpacity(opacity: number) {
    if (!Number.isFinite(opacity)) return
    const clamped = Number(Math.max(0, Math.min(1, opacity)).toFixed(2))
    updateTheme(
      {
        ...themeConfig.value,
        appBgOpacity: clamped,
      },
      { immediate: false },
    )
  }

  function setTokenOverride(tokenName: string, value: string): boolean {
    if (!isValidCssTokenValue(tokenName, value)) return false
    const cur = themeConfig.value
    updateTheme(
      {
        ...cur,
        overrides: {
          ...cur.overrides,
          [tokenName]: value.trim(),
        },
      },
      { immediate: false },
    )
    return true
  }

  function clearTokenOverride(tokenName: string) {
    const cur = themeConfig.value
    if (!(tokenName in cur.overrides)) return
    const nextOverrides = { ...cur.overrides }
    delete nextOverrides[tokenName]
    updateTheme(
      {
        ...cur,
        overrides: nextOverrides,
      },
      { immediate: true },
    )
  }

  function clearAllOverrides() {
    const cur = themeConfig.value
    if (Object.keys(cur.overrides).length === 0) return
    updateTheme(
      {
        ...cur,
        overrides: {},
      },
      { immediate: true },
    )
  }

  async function resetTheme(): Promise<ThemeConfig> {
    if (saveTimer) {
      clearTimeout(saveTimer)
      saveTimer = null
    }
    try {
      const res = await api.resetTheme()
      const norm = normalizeThemeConfig(res?.theme || createDefaultThemeConfig())
      themeConfig.value = norm
      applyThemeAppearance()
      return norm
    } catch {
      const def = createDefaultThemeConfig()
      themeConfig.value = def
      applyThemeAppearance()
      return def
    }
  }

  async function loadThemeFromBackend(): Promise<void> {
    try {
      const remote = await api.getTheme()
      if (remote && typeof remote === 'object') {
        themeConfig.value = normalizeThemeConfig(remote)
        applyThemeAppearance()
      }
    } catch {
      // 离线/启动早期后端尚未就绪时继续使用缓存或默认预设
    }
  }

  function onThemeChangedFromWs(data: unknown, version?: number) {
    if (typeof version === 'number' && Number.isFinite(version)) {
      if (version < lastSyncVersion) return
      lastSyncVersion = version
    }
    // 正在本地防抖拖拽取色时避免旧回包打断当前预览
    if (saveTimer) return
    themeConfig.value = normalizeThemeConfig(data)
    applyThemeAppearance()
  }

  function importThemeJson(jsonText: string): { ok: true; config: ThemeConfig } | { ok: false; error: string } {
    const parsed = parseImportedThemeJson(jsonText)
    if (!parsed.ok) return parsed
    updateTheme(parsed.config, { immediate: true })
    return parsed
  }

  function exportThemeJson(): string {
    return JSON.stringify(themeConfig.value, null, 2) + '\n'
  }

  function cleanupThemeTimers() {
    if (saveTimer) {
      clearTimeout(saveTimer)
      saveTimer = null
    }
    if (systemMediaQuery) {
      if (typeof systemMediaQuery.removeEventListener === 'function') {
        systemMediaQuery.removeEventListener('change', onSystemColorSchemeChange)
      } else if (typeof (systemMediaQuery as any).removeListener === 'function') {
        ;(systemMediaQuery as any).removeListener(onSystemColorSchemeChange)
      }
      systemMediaQuery = null
    }
  }

  watch(
    () => Number(settings.value.preferences.font_scale || 1),
    (scale) => {
      const safe = Number.isFinite(scale) ? Math.min(1.5, Math.max(0.85, scale)) : 1
      document.documentElement.style.setProperty('--font-scale', String(safe))
    },
    { immediate: true },
  )

  watch(
    () => settings.value.preferences.info_visibility,
    (mode) => {
      document.documentElement.dataset.infoMode = mode === 'compact' ? 'compact' : 'detailed'
    },
    { immediate: true },
  )

  watch(
    () => settings.value.preferences.transparency_mode,
    () => applyThemeAppearance(),
    { immediate: true },
  )

  return {
    themeConfig,
    computedTheme,
    applyThemeAppearance,
    loadThemeFromBackend,
    onThemeChangedFromWs,
    updateTheme,
    selectPreset,
    updateSeed,
    updateBgOpacity,
    setTokenOverride,
    clearTokenOverride,
    clearAllOverrides,
    resetTheme,
    importThemeJson,
    exportThemeJson,
    cleanupThemeTimers,
  }
}

export type ThemeAppearanceApi = ReturnType<typeof useThemeAppearance>
