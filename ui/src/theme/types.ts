// @role: 主题四层 Token 体系核心类型定义

export type ThemeMode = 'dark' | 'light'

export type ThemePresetId = 'dark' | 'light' | 'system'

export type TokenLayer = 'palette' | 'semantic' | 'component'

export type TokenGroup =
  | 'neutral'
  | 'surface'
  | 'text'
  | 'border'
  | 'accent'
  | 'status'
  | 'overlay'
  | 'shadow'
  | 'scrollbar'
  | 'detail'

export interface ThemeSeed {
  accent: string
  neutral: string
  mode: ThemeMode
}

export interface ThemeConfig {
  version: number
  preset: ThemePresetId
  seed: ThemeSeed
  overrides: Record<string, string>
  appBgOpacity: number
}

export interface ThemePreset {
  id: ThemePresetId
  label: string
  description: string
  isGlass?: boolean
  seed: ThemeSeed
  appBgOpacity: number
  overrides: Record<string, string>
}

export interface TokenDef {
  name: string
  layer: TokenLayer
  group: TokenGroup
  label: string
  derive: string
  deriveLight?: string
  overridable: boolean
  needsAlpha?: boolean
  isShadow?: boolean
}

export interface TokenGroupMeta {
  id: TokenGroup
  label: string
  description: string
}

export interface ColorSwatch {
  label: string
  value: string
}

export interface ThemeCacheSummary {
  version: number
  preset: ThemePresetId
  mode: ThemeMode
  isGlass: boolean
  bgWindowSolid: string
  textPrimary: string
  seedAccent: string
  seedNeutral: string
  appBgOpacity: number
  overrides: Record<string, string>
}
