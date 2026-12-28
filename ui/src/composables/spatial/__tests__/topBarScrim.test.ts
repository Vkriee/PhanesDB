// @role: 沉浸空间顶栏跟随壁纸遮罩暗度联动纯函数单测
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  DEFAULT_TOPBAR_SCRIM_OPACITY,
  DEFAULT_WALLPAPER_DIM,
  TOPBAR_SCRIM_BASE_OVERLAY,
  TOPBAR_SCRIM_MAX_COMPOSITE,
  WALLPAPER_DIM_MAX,
  clampWallpaperDim,
  computeTopBarScrim,
} from '../topBarScrim.ts'

test('clampWallpaperDim handles valid range, custom max, and invalid values safely', () => {
  assert.equal(clampWallpaperDim(0), 0)
  assert.equal(clampWallpaperDim(0.45), 0.45)
  assert.equal(clampWallpaperDim(0.9), 0.9)
  assert.equal(clampWallpaperDim(1), WALLPAPER_DIM_MAX)
  assert.equal(clampWallpaperDim(1, 1), 1)
  assert.equal(clampWallpaperDim(-0.3), 0)
  assert.equal(clampWallpaperDim(Number.NaN), 0)
  assert.equal(clampWallpaperDim(Number.POSITIVE_INFINITY), 0)
  assert.equal(clampWallpaperDim(Number.NEGATIVE_INFINITY), 0)
})

test('computeTopBarScrim keeps overlay strictly 0 across all dim levels in dark mode', () => {
  const stops = [0, 0.2, 0.45, 0.5, 0.8, 0.9, 1]
  for (const dim of stops) {
    const res = computeTopBarScrim(dim, { maxWallpaperDim: WALLPAPER_DIM_MAX })
    const expectedDim = Math.min(dim, WALLPAPER_DIM_MAX)
    assert.equal(res.wallpaperDim, expectedDim)
    assert.equal(res.overlayOpacity, 0)
    assert.equal(res.compositeOpacity, expectedDim)
  }
  assert.equal(TOPBAR_SCRIM_BASE_OVERLAY, 0)
  assert.equal(DEFAULT_TOPBAR_SCRIM_OPACITY, 0)
  assert.equal(
    computeTopBarScrim(DEFAULT_WALLPAPER_DIM, { maxWallpaperDim: WALLPAPER_DIM_MAX }).overlayOpacity,
    0,
  )
})

test('computeTopBarScrim respects suppressScrim and keeps overlay 0', () => {
  for (const dim of [0, 0.45, 0.9]) {
    const res = computeTopBarScrim(dim, { suppressScrim: true, maxWallpaperDim: WALLPAPER_DIM_MAX })
    assert.equal(res.wallpaperDim, 0)
    assert.equal(res.overlayOpacity, 0)
    assert.equal(res.compositeOpacity, 0)
  }
})

test('computeTopBarScrim clamps invalid inputs without returning NaN or out-of-bounds values', () => {
  for (const invalid of [-1, -0.01, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY]) {
    const res = computeTopBarScrim(invalid)
    assert.equal(res.wallpaperDim, 0)
    assert.equal(res.overlayOpacity, 0)
    assert.equal(res.compositeOpacity, 0)
  }

  const over = computeTopBarScrim(2.5, { maxWallpaperDim: WALLPAPER_DIM_MAX })
  assert.equal(over.wallpaperDim, WALLPAPER_DIM_MAX)
  assert.equal(over.overlayOpacity, 0)
  assert.ok(over.compositeOpacity <= TOPBAR_SCRIM_MAX_COMPOSITE)
})

test('computeTopBarScrim ignores wallpaper dim and keeps overlay 0 in light mode', () => {
  for (const dim of [0, 0.45, 0.9]) {
    const res = computeTopBarScrim(dim, { mode: 'light', maxWallpaperDim: WALLPAPER_DIM_MAX })
    assert.equal(res.wallpaperDim, 0)
    assert.equal(res.overlayOpacity, 0)
    assert.equal(res.compositeOpacity, 0)
  }

  const suppressed = computeTopBarScrim(0.45, {
    mode: 'light',
    suppressScrim: true,
    maxWallpaperDim: WALLPAPER_DIM_MAX,
  })
  assert.equal(suppressed.wallpaperDim, 0)
  assert.equal(suppressed.overlayOpacity, 0)
  assert.equal(suppressed.compositeOpacity, 0)
})
