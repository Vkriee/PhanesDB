// @role: 沉浸空间画廊三档密度预设解析与循环切换纯函数单测
import test from 'node:test'
import assert from 'node:assert/strict'
import type { SpatialRailPreferences } from '../../../types/system.ts'
import {
  SPATIAL_DENSITY_TIERS,
  buildNextSpatialDensityPrefs,
  buildSpatialDensityPrefs,
  resolveSpatialDensityTier,
  stepSpatialDensityTier,
} from '../spatialDensity.ts'

function makePrefs(overrides: Partial<SpatialRailPreferences> = {}): SpatialRailPreferences {
  return {
    rows: 3,
    row_gap: 10,
    col_gap: 10,
    padding_top: 18,
    padding_bottom: 14,
    padding_left: 84,
    padding_right: 92,
    mosaic_edge_padding: 40,
    layout_mode: 'separated',
    ...overrides,
  }
}

test('SPATIAL_DENSITY_TIERS defines compact(4/8) -> standard(3/10) -> large(2/12) order', () => {
  assert.deepEqual(
    SPATIAL_DENSITY_TIERS.map(({ id, label, rows, gap }) => ({ id, label, rows, gap })),
    [
      { id: 'compact', label: '紧凑', rows: 4, gap: 8 },
      { id: 'standard', label: '标准', rows: 3, gap: 10 },
      { id: 'large', label: '大图', rows: 2, gap: 12 },
    ],
  )
})

test('resolveSpatialDensityTier matches exact rows and gaps for all three tiers', () => {
  assert.equal(resolveSpatialDensityTier(makePrefs({ rows: 4, row_gap: 8, col_gap: 8 })).id, 'compact')
  assert.equal(resolveSpatialDensityTier(makePrefs({ rows: 3, row_gap: 10, col_gap: 10 })).id, 'standard')
  assert.equal(resolveSpatialDensityTier(makePrefs({ rows: 2, row_gap: 12, col_gap: 12 })).id, 'large')
})

test('resolveSpatialDensityTier falls back by row count for legacy or custom gaps', () => {
  assert.equal(resolveSpatialDensityTier(makePrefs({ rows: 3, row_gap: 13, col_gap: 16 })).id, 'standard')
  assert.equal(resolveSpatialDensityTier(makePrefs({ rows: 5, row_gap: 20, col_gap: 20 })).id, 'compact')
  assert.equal(resolveSpatialDensityTier(makePrefs({ rows: 4, row_gap: 12, col_gap: 12 })).id, 'compact')
  assert.equal(resolveSpatialDensityTier(makePrefs({ rows: 2, row_gap: 4, col_gap: 6 })).id, 'large')
  assert.equal(resolveSpatialDensityTier(makePrefs({ rows: 1, row_gap: 0, col_gap: 0 })).id, 'large')
})

test('buildNextSpatialDensityPrefs cycles compact -> standard -> large -> compact', () => {
  const step1 = buildNextSpatialDensityPrefs(makePrefs({ rows: 4, row_gap: 8, col_gap: 8 }))
  assert.equal(step1.rows, 3)
  assert.equal(step1.row_gap, 10)
  assert.equal(step1.col_gap, 10)

  const step2 = buildNextSpatialDensityPrefs(step1)
  assert.equal(step2.rows, 2)
  assert.equal(step2.row_gap, 12)
  assert.equal(step2.col_gap, 12)

  const step3 = buildNextSpatialDensityPrefs(step2)
  assert.equal(step3.rows, 4)
  assert.equal(step3.row_gap, 8)
  assert.equal(step3.col_gap, 8)
})

test('stepSpatialDensityTier moves one tier at a time and clamps at both ends', () => {
  assert.equal(stepSpatialDensityTier('compact', 1).id, 'standard')
  assert.equal(stepSpatialDensityTier('standard', 1).id, 'large')
  assert.equal(stepSpatialDensityTier('large', 1).id, 'large')
  assert.equal(stepSpatialDensityTier('large', -1).id, 'standard')
  assert.equal(stepSpatialDensityTier('standard', -1).id, 'compact')
  assert.equal(stepSpatialDensityTier('compact', -1).id, 'compact')
})

test('buildSpatialDensityPrefs preserves all unrelated padding and layout_mode fields', () => {
  const base = makePrefs({
    rows: 3,
    row_gap: 13,
    col_gap: 16,
    padding_top: 22,
    padding_bottom: 19,
    padding_left: 64,
    padding_right: 72,
    mosaic_edge_padding: 28,
    layout_mode: 'separated',
  })

  const updated = buildSpatialDensityPrefs(base, 'compact')
  assert.deepEqual(updated, {
    rows: 4,
    row_gap: 8,
    col_gap: 8,
    padding_top: 22,
    padding_bottom: 19,
    padding_left: 64,
    padding_right: 72,
    mosaic_edge_padding: 28,
    layout_mode: 'separated',
  })
  assert.notEqual(updated, base)
  assert.equal(base.rows, 3)
})
