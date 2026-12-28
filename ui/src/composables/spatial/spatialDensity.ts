// @role: 沉浸空间画廊三档密度预设、纯函数解析与注入更新 Composable
import { computed, inject, type ComputedRef, type InjectionKey } from 'vue'
import type { SpatialRailPreferences } from '../../types/system.ts'
import { DEFAULT_SPATIAL_RAIL_PREFS } from './spatialRailLayoutCore.ts'
import { SPATIAL_RAIL_PREFS_KEY } from './useSpatialRailLayout.ts'

export type SpatialDensityTierId = 'compact' | 'standard' | 'large'

export interface SpatialDensityTier {
  readonly id: SpatialDensityTierId
  readonly label: string
  readonly shortLabel: string
  readonly rows: number
  readonly gap: number
  readonly title: string
}

export const SPATIAL_DENSITY_TIERS: readonly SpatialDensityTier[] = [
  { id: 'compact', label: '紧凑', shortLabel: '紧凑', rows: 4, gap: 8, title: '密度：紧凑（4行 · 8px）' },
  { id: 'standard', label: '标准', shortLabel: '标准', rows: 3, gap: 10, title: '密度：标准（3行 · 10px）' },
  { id: 'large', label: '大图', shortLabel: '大图', rows: 2, gap: 12, title: '密度：大图（2行 · 12px）' },
] as const

const COMPACT_TIER = SPATIAL_DENSITY_TIERS[0]
const STANDARD_TIER = SPATIAL_DENSITY_TIERS[1]
const LARGE_TIER = SPATIAL_DENSITY_TIERS[2]

export const SPATIAL_RAIL_UPDATE_KEY: InjectionKey<(next: SpatialRailPreferences) => void> = Symbol(
  'phanesdb.spatialRailUpdate',
)

export function getSpatialDensityTierById(tierId: SpatialDensityTierId): SpatialDensityTier {
  return SPATIAL_DENSITY_TIERS.find((tier) => tier.id === tierId) ?? STANDARD_TIER
}

export function getNextSpatialDensityTier(currentId: SpatialDensityTierId): SpatialDensityTier {
  const idx = SPATIAL_DENSITY_TIERS.findIndex((tier) => tier.id === currentId)
  const safeIdx = idx >= 0 ? idx : 1
  return SPATIAL_DENSITY_TIERS[(safeIdx + 1) % SPATIAL_DENSITY_TIERS.length]
}

/** 沿三档顺序（紧凑→标准→大图）步进一档，到两端即停（不循环）；direction=1 更大图，-1 更紧凑 */
export function stepSpatialDensityTier(currentId: SpatialDensityTierId, direction: 1 | -1): SpatialDensityTier {
  const idx = SPATIAL_DENSITY_TIERS.findIndex((tier) => tier.id === currentId)
  const safeIdx = idx >= 0 ? idx : 1
  const nextIdx = Math.min(SPATIAL_DENSITY_TIERS.length - 1, Math.max(0, safeIdx + direction))
  return SPATIAL_DENSITY_TIERS[nextIdx]
}

export function resolveSpatialDensityTier(prefs: SpatialRailPreferences): SpatialDensityTier {
  const exact = SPATIAL_DENSITY_TIERS.find(
    (tier) => tier.rows === prefs.rows && tier.gap === prefs.row_gap && tier.gap === prefs.col_gap,
  )
  if (exact) return exact
  if (prefs.rows >= 4) return COMPACT_TIER
  if (prefs.rows <= 2) return LARGE_TIER
  return STANDARD_TIER
}

export function buildSpatialDensityPrefs(
  prefs: SpatialRailPreferences,
  tierId: SpatialDensityTierId,
): SpatialRailPreferences {
  const tier = getSpatialDensityTierById(tierId)
  return {
    ...prefs,
    rows: tier.rows,
    row_gap: tier.gap,
    col_gap: tier.gap,
  }
}

export function buildNextSpatialDensityPrefs(
  prefs: SpatialRailPreferences,
): SpatialRailPreferences {
  const current = resolveSpatialDensityTier(prefs)
  const next = getNextSpatialDensityTier(current.id)
  return buildSpatialDensityPrefs(prefs, next.id)
}

export interface UseSpatialDensityResult {
  currentTier: ComputedRef<SpatialDensityTier>
  densityLabel: ComputedRef<string>
  densityTitle: ComputedRef<string>
  cycleDensity: () => void
  applyDensityTier: (tierId: SpatialDensityTierId) => void
  /** Ctrl/⌘ + 滚轮：上滚切到更大图一档，下滚切到更紧凑一档；带冷却防触控板连发 */
  onCtrlWheel: (ev: WheelEvent) => void
}

const CTRL_WHEEL_COOLDOWN_MS = 180

export function useSpatialDensity(): UseSpatialDensityResult {
  const railPrefs = inject(SPATIAL_RAIL_PREFS_KEY, null)
  const updateRailPrefs = inject(SPATIAL_RAIL_UPDATE_KEY, null)

  const currentPrefs = computed<SpatialRailPreferences>(
    () => railPrefs?.value ?? DEFAULT_SPATIAL_RAIL_PREFS,
  )
  const currentTier = computed<SpatialDensityTier>(() =>
    resolveSpatialDensityTier(currentPrefs.value),
  )
  const nextTier = computed<SpatialDensityTier>(() =>
    getNextSpatialDensityTier(currentTier.value.id),
  )
  const densityLabel = computed<string>(() => currentTier.value.label)
  const densityTitle = computed<string>(
    () => `密度：${currentTier.value.label}（${currentTier.value.rows}行 · ${currentTier.value.gap}px，点击切换为${nextTier.value.label}）`,
  )

  function applyDensityTier(tierId: SpatialDensityTierId): void {
    updateRailPrefs?.(buildSpatialDensityPrefs(currentPrefs.value, tierId))
  }

  function cycleDensity(): void {
    updateRailPrefs?.(buildNextSpatialDensityPrefs(currentPrefs.value))
  }

  let lastWheelStepAt = 0
  function onCtrlWheel(ev: WheelEvent): void {
    if (!ev.ctrlKey && !ev.metaKey) return
    ev.preventDefault()
    ev.stopPropagation()
    if (ev.deltaY === 0) return
    const now = Date.now()
    if (now - lastWheelStepAt < CTRL_WHEEL_COOLDOWN_MS) return
    const next = stepSpatialDensityTier(currentTier.value.id, ev.deltaY < 0 ? 1 : -1)
    if (next.id === currentTier.value.id) return
    lastWheelStepAt = now
    applyDensityTier(next.id)
  }

  return {
    currentTier,
    densityLabel,
    densityTitle,
    cycleDensity,
    applyDensityTier,
    onCtrlWheel,
  }
}
