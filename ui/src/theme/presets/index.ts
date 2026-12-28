// @role: 内置主题预设（仅 dark/light/system 三态）与种子快选色板聚合导出

import type { ColorSwatch, ThemePreset, ThemePresetId } from '../types.ts'
import darkRaw from './dark.json' with { type: 'json' }
import lightRaw from './light.json' with { type: 'json' }
import systemRaw from './system.json' with { type: 'json' }

export const DEFAULT_PRESET_ID: ThemePresetId = 'dark'

export const THEME_PRESETS: readonly ThemePreset[] = [
  darkRaw as ThemePreset,
  lightRaw as ThemePreset,
  systemRaw as ThemePreset,
]

export const THEME_PRESET_MAP: Readonly<Record<string, ThemePreset>> = Object.fromEntries(
  THEME_PRESETS.map((p) => [p.id, p]),
)

export const DEFAULT_THEME_PRESET: ThemePreset = THEME_PRESET_MAP[DEFAULT_PRESET_ID]

export const DEFAULT_ACCENT_HEX = DEFAULT_THEME_PRESET.seed.accent
export const DEFAULT_NEUTRAL_HEX = DEFAULT_THEME_PRESET.seed.neutral

export const ACCENT_SEED_SWATCHES: readonly ColorSwatch[] = [
  { label: '柔和玫粉', value: '#f07197' },
  { label: '樱桃粉', value: '#db2777' },
  { label: '晴空蓝', value: '#60cdff' },
  { label: '青绿', value: '#4cd7c4' },
  { label: '清新绿', value: '#6ccb5f' },
  { label: '琥珀橙', value: '#ffa24d' },
  { label: '暮紫', value: '#a855f7' },
]

export const NEUTRAL_SEED_SWATCHES: readonly ColorSwatch[] = [
  { label: '纯深黑', value: '#0e0e11' },
  { label: '曜石黑', value: '#09090b' },
  { label: '暖岩深黑', value: '#121010' },
  { label: '冷夜深黑', value: '#0d1015' },
  { label: '云雾浅灰', value: '#f4f5f7' },
  { label: '暖纸白', value: '#f6f4ef' },
]
