// @role: 主题三态预设(dark/light/system)、派生引擎、旧预设切换与 DOM 兜底单测（node --test）

import assert from 'node:assert/strict'
import test from 'node:test'
import {
  THEME_PRESETS,
  THEME_SCHEMA_VERSION,
  TOKEN_REGISTRY,
  applyTheme,
  createDefaultThemeConfig,
  isValidCssTokenValue,
  normalizeThemeConfig,
  parseImportedThemeJson,
  resolveComputedTokens,
} from '../index.ts'

test('only three presets (dark, light, system) are registered and all tokens resolve cleanly', () => {
  assert.deepEqual(
    THEME_PRESETS.map((p) => p.id),
    ['dark', 'light', 'system'],
  )
  for (const preset of THEME_PRESETS) {
    const cfg = createDefaultThemeConfig(preset.id)
    const computed = resolveComputedTokens(cfg)
    for (const def of TOKEN_REGISTRY) {
      const val = computed.resolved[def.name]
      assert.ok(val && val.length > 0, `${preset.id}: ${def.name} should resolve`)
      assert.ok(!val.includes('var('), `${preset.id}: ${def.name} has unresolved var(): ${val}`)
      assert.ok(!val.includes('NaN'), `${preset.id}: ${def.name} produced NaN: ${val}`)
    }
    assert.match(computed.windowSolidHex, /^#[0-9a-f]{6}$/)
    assert.match(computed.textPrimaryHex, /^#[0-9a-f]{6}$/)
    assert.equal(computed.resolved['--surface-transparent'], 'transparent')
    assert.equal(computed.resolved['--border-transparent'], 'transparent')
    assert.equal(computed.isGlass, false)
  }
})

test('deprecated legacy presets cleanly switch to new dark preset without carrying old seed', () => {
  for (const oldPreset of ['fluent-dark', 'spatial-dark', 'contrast', 'glass', 'glass-light']) {
    const norm = normalizeThemeConfig({
      version: THEME_SCHEMA_VERSION,
      preset: oldPreset,
      seed: { accent: '#60cdff', neutral: '#1c1c1e', mode: 'dark' },
      overrides: { '--bg-card': '#123456' },
      appBgOpacity: 0.78,
    })
    assert.deepEqual(norm, createDefaultThemeConfig('dark'))
    assert.equal(norm.seed.accent, '#f07197')
    assert.equal(norm.seed.neutral, '#0e0e11')
  }
})

test('seed accent and neutral mutations cascade deterministically across layers', () => {
  const base = resolveComputedTokens(createDefaultThemeConfig('dark'))
  const extremeCfg = {
    ...createDefaultThemeConfig('dark'),
    seed: { accent: '#ff00ff', neutral: '#203040', mode: 'dark' as const },
  }
  const extreme = resolveComputedTokens(extremeCfg)

  assert.equal(extreme.resolved['--accent'], '#ff00ff')
  assert.notEqual(extreme.resolved['--accent-soft'], base.resolved['--accent-soft'])
  assert.notEqual(extreme.resolved['--accent-border'], base.resolved['--accent-border'])
  assert.notEqual(extreme.resolved['--text-link'], base.resolved['--text-link'])
  assert.notEqual(extreme.resolved['--bg-card'], base.resolved['--bg-card'])
  assert.notEqual(extreme.windowSolidHex, base.windowSolidHex)
})

test('invalid color overrides are rejected and dropped individually', () => {
  assert.equal(isValidCssTokenValue('--accent', '#f07197'), true)
  assert.equal(isValidCssTokenValue('--accent', 'color-mix(in srgb, var(--accent) 20%, transparent)'), true)
  assert.equal(isValidCssTokenValue('--accent', 'not-a-color'), false)
  assert.equal(isValidCssTokenValue('--accent', '#zzz'), false)
  assert.equal(isValidCssTokenValue('--accent', '#fff; color: red'), false)
  assert.equal(isValidCssTokenValue('--shadow-card', '0 8px 22px rgba(0, 0, 0, 0.35)'), true)

  const norm = normalizeThemeConfig({
    version: THEME_SCHEMA_VERSION,
    preset: 'dark',
    seed: { accent: 'bad-hex', neutral: '#102030', mode: 'dark' },
    overrides: {
      '--bg-card': '#123456',
      '--accent': 'rgb(not, valid, color)',
      '--text-primary': 'url(evil.png)',
    },
    appBgOpacity: 1.0,
  })

  assert.equal(norm.seed.accent, '#f07197')
  assert.equal(norm.seed.neutral, '#102030')
  assert.deepEqual(norm.overrides, { '--bg-card': '#123456' })
})

test('unrecognized future schema version falls back to default dark preset', () => {
  const norm = normalizeThemeConfig({
    version: 99,
    preset: 'light',
    seed: { accent: '#ff0000', neutral: '#ffffff', mode: 'light' },
    overrides: { '--bg-card': '#000000' },
    appBgOpacity: 0.5,
  })
  assert.deepEqual(norm, createDefaultThemeConfig('dark'))

  const parsed = parseImportedThemeJson(JSON.stringify({ version: 99, preset: 'light' }))
  assert.equal(parsed.ok, false)
})

test('system preset switches cleanly between dark and light palettes', () => {
  const sysCfg = createDefaultThemeConfig('system')
  const sysDark = resolveComputedTokens(sysCfg, undefined, 'dark')
  const sysLight = resolveComputedTokens(sysCfg, undefined, 'light')
  assert.equal(sysDark.effectiveMode, 'dark')
  assert.equal(sysLight.effectiveMode, 'light')
  assert.equal(sysDark.resolved['--accent'], '#f07197')
  assert.equal(sysLight.resolved['--accent'], '#db2777')
  assert.notEqual(sysDark.windowSolidHex, sysLight.windowSolidHex)
  assert.notEqual(sysDark.resolved['--dialog-panel-bg'], sysLight.resolved['--dialog-panel-bg'])
})

test('applyTheme clears removed overrides and removes legacy glass classes', () => {
  const props = new Map<string, string>()
  const classes = new Set<string>()
  const fakeRoot = {
    dataset: {} as Record<string, string>,
    style: {
      colorScheme: '',
      setProperty(k: string, v: string) {
        props.set(k, v)
      },
      removeProperty(k: string) {
        props.delete(k)
      },
    },
    classList: {
      toggle(cls: string, force?: boolean) {
        if (force) classes.add(cls)
        else classes.delete(cls)
      },
    },
  } as unknown as HTMLElement

  applyTheme(
    {
      ...createDefaultThemeConfig('light'),
      overrides: { '--bg-card': '#fefefe' },
    },
    { root: fakeRoot, persistCache: false, forceJsFallback: true },
  )
  assert.equal(props.get('--bg-card'), '#fefefe')
  assert.equal(fakeRoot.dataset.themeMode, 'light')
  assert.equal(classes.has('theme-light'), true)
  assert.equal(classes.has('theme-glass'), false)
  assert.equal(classes.has('theme-contrast'), false)
  assert.equal(classes.has('bg-translucent'), false)

  applyTheme(createDefaultThemeConfig('dark'), {
    root: fakeRoot,
    persistCache: false,
    forceJsFallback: true,
  })
  assert.notEqual(props.get('--bg-card'), '#fefefe')
  assert.equal(fakeRoot.dataset.themeMode, 'dark')
  assert.equal(classes.has('theme-light'), false)
})

test('hostPalette produces opaque sRGB hex values aligned with reference dark defaults', () => {
  const darkDefault = resolveComputedTokens(createDefaultThemeConfig('dark'))
  assert.deepEqual(darkDefault.hostPalette, {
    mode: 'dark',
    windowBg: '#09090b',
    trayBg: '#0e0e11',
    trayBorder: '#212124',
    trayHover: '#1a1a1d',
    trayFg: '#f3f3f3',
    trayDanger: '#ef4444',
  })

  const lightPreset = resolveComputedTokens(createDefaultThemeConfig('light'))
  assert.equal(lightPreset.hostPalette.mode, 'light')
  for (const hex of Object.values(lightPreset.hostPalette)) {
    if (hex === 'light') continue
    assert.match(hex, /^#[0-9a-f]{6}$/)
  }
  assert.notEqual(lightPreset.hostPalette.windowBg, darkDefault.hostPalette.windowBg)
  assert.notEqual(lightPreset.hostPalette.trayBg, darkDefault.hostPalette.trayBg)
  assert.notEqual(lightPreset.hostPalette.trayFg, darkDefault.hostPalette.trayFg)
})

test('new dialog, transparent surface and single-layer detail scrim tokens resolve cleanly', () => {
  const requiredTokens = [
    '--surface-transparent',
    '--border-transparent',
    '--dialog-panel-bg',
    '--dialog-sidebar-bg',
    '--dialog-card-bg',
    '--dialog-nav-active-bg',
    '--dialog-seg-track-bg',
    '--dialog-seg-active-bg',
    '--dialog-border',
    '--dialog-divider',
    '--detail-backdrop-scrim',
  ] as const

  const darkComputed = resolveComputedTokens(createDefaultThemeConfig('dark'))
  const lightComputed = resolveComputedTokens(createDefaultThemeConfig('light'))

  for (const name of requiredTokens) {
    assert.ok(TOKEN_REGISTRY.some((t) => t.name === name), `${name} should be registered`)
    assert.ok(darkComputed.resolved[name] && !darkComputed.resolved[name].includes('var('))
    assert.ok(lightComputed.resolved[name] && !lightComputed.resolved[name].includes('var('))
  }
  assert.equal(darkComputed.resolved['--dialog-panel-bg'], '#0e0e11')
  assert.equal(darkComputed.resolved['--dialog-sidebar-bg'], '#09090b')
  assert.equal(darkComputed.resolved['--dialog-card-bg'], '#131316')
  assert.equal(darkComputed.resolved['--dialog-nav-active-bg'], '#16161b')
  assert.equal(darkComputed.resolved['--dialog-seg-track-bg'], '#09090b')
  assert.equal(darkComputed.resolved['--dialog-seg-active-bg'], '#1a1a20')
  assert.equal(darkComputed.resolved['--bg-input'], '#09090b')
  assert.equal(darkComputed.resolved['--bg-modal'], '#0e0e11')
  assert.equal(darkComputed.resolved['--bg-menu'], '#0e0e11')
  assert.equal(darkComputed.resolved['--switch-track-bg'], '#1a1a20')
  assert.equal(darkComputed.resolved['--text-on-accent'], '#09090b')
  assert.equal(darkComputed.resolved['--surface-transparent'], 'transparent')
  assert.equal(darkComputed.resolved['--border-transparent'], 'transparent')
  assert.equal(darkComputed.resolved['--spatial-surface-float'], 'transparent')
  assert.equal(darkComputed.resolved['--spatial-dock-bg'], 'transparent')
})

test('light preset uses pure white canvas, transparent wallpaper dim, bright accent-light and clear dialog hierarchy', () => {
  const light = resolveComputedTokens(createDefaultThemeConfig('light'))
  assert.equal(light.windowSolidHex, '#ffffff')
  assert.equal(light.resolved['--text-primary'], '#000000')
  assert.equal(light.textPrimaryHex, '#000000')
  assert.equal(light.resolved['--text-secondary'], '#5d626c')
  assert.equal(light.resolved['--text-muted'], '#7a7e86')
  assert.equal(light.resolved['--pal-neutral-deep'], '#ffffff')
  assert.equal(light.resolved['--bg-window-solid'], '#ffffff')
  assert.equal(light.resolved['--wallpaper-vignette'], 'transparent')
  assert.equal(light.resolved['--wallpaper-dim-color'], 'transparent')
  assert.match(light.resolved['--detail-backdrop-scrim'], /255,\s*255,\s*255/)
  assert.equal(light.resolved['--spatial-legibility-halo'], 'transparent')
  assert.notEqual(light.resolved['--pal-accent-light'], light.resolved['--accent'])
  const toLumSum = (hex: string) =>
    parseInt(hex.slice(1, 3), 16) + parseInt(hex.slice(3, 5), 16) + parseInt(hex.slice(5, 7), 16)
  assert.ok(toLumSum(light.resolved['--pal-accent-light']) > toLumSum(light.resolved['--accent']))
  assert.notEqual(light.resolved['--dialog-sidebar-bg'], '#ffffff')
  assert.notEqual(light.resolved['--dialog-card-bg'], '#ffffff')
  assert.equal(light.resolved['--dialog-panel-bg'], '#ffffff')
})
