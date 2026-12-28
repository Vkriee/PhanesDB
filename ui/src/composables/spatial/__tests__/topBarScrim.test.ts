// @role: 沉浸空间顶栏跟随壁纸遮罩暗度联动纯函数单测
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  DEFAULT_TOPBAR_SCRIM_OPACITY,
  DEFAULT_WALLPAPER_DIM,
  TOPBAR_SCRIM_BASE_OVERLAY,
  TOPBAR_SCRIM_MAX_COMPOSITE,
  WALLPAPER_DIM_LIGHT_ALPHA,
  WALLPAPER_DIM_MAX,
  clampWallpaperDim,
  computeCompositeScrimOpacity,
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

test('computeTopBarScrim provides gentle readable scrim at 0% wallpaper dim', () => {
  const res = computeTopBarScrim(0, { maxWallpaperDim: WALLPAPER_DIM_MAX })
  assert.equal(res.wallpaperDim, 0)
  assert.equal(res.overlayOpacity, TOPBAR_SCRIM_BASE_OVERLAY)
  assert.equal(res.compositeOpacity, TOPBAR_SCRIM_BASE_OVERLAY)
  assert.ok(res.compositeOpacity > res.wallpaperDim)
})

test('computeTopBarScrim increases monotonically and stays strictly deeper than wallpaper scrim across 0%~90% UI range', () => {
  const stops = [0, 0.2, 0.45, 0.5, 0.8, 0.9]
  let prevOverlay = -1
  let prevComposite = -1

  for (const dim of stops) {
    const res = computeTopBarScrim(dim, { maxWallpaperDim: WALLPAPER_DIM_MAX })
    assert.equal(res.wallpaperDim, dim)
    assert.ok(res.overlayOpacity > prevOverlay, `overlay should increase at ${dim}`)
    assert.ok(res.compositeOpacity > prevComposite, `composite should increase at ${dim}`)
    assert.ok(res.compositeOpacity > res.wallpaperDim, `composite must exceed wallpaper dim at ${dim}`)
    assert.ok(
      res.compositeOpacity <= TOPBAR_SCRIM_MAX_COMPOSITE,
      `composite must not exceed max ${TOPBAR_SCRIM_MAX_COMPOSITE} at ${dim}`,
    )
    assert.equal(
      res.compositeOpacity,
      computeCompositeScrimOpacity(res.wallpaperDim, res.overlayOpacity),
    )
    prevOverlay = res.overlayOpacity
    prevComposite = res.compositeOpacity
  }

  assert.equal(
    computeTopBarScrim(DEFAULT_WALLPAPER_DIM, { maxWallpaperDim: WALLPAPER_DIM_MAX }).overlayOpacity,
    DEFAULT_TOPBAR_SCRIM_OPACITY,
  )
})

test('computeTopBarScrim clamps 100% safely for both rendered (0.9 cap) and raw (1.0 cap) modes', () => {
  const renderedMax = computeTopBarScrim(1, { maxWallpaperDim: WALLPAPER_DIM_MAX })
  assert.equal(renderedMax.wallpaperDim, WALLPAPER_DIM_MAX)
  assert.ok(renderedMax.compositeOpacity > WALLPAPER_DIM_MAX)
  assert.ok(renderedMax.compositeOpacity <= TOPBAR_SCRIM_MAX_COMPOSITE)

  const nearOne = computeTopBarScrim(0.95, { maxWallpaperDim: 1 })
  assert.equal(nearOne.wallpaperDim, 0.95)
  assert.equal(nearOne.compositeOpacity, TOPBAR_SCRIM_MAX_COMPOSITE)
  assert.ok(nearOne.compositeOpacity > nearOne.wallpaperDim)

  const atOne = computeTopBarScrim(1, { maxWallpaperDim: 1 })
  assert.equal(atOne.wallpaperDim, 1)
  assert.equal(atOne.overlayOpacity, 0)
  assert.equal(atOne.compositeOpacity, 1)
})

test('computeTopBarScrim handles suppressScrim (detail open) while still following wallpaper dim', () => {
  const low = computeTopBarScrim(0, { suppressScrim: true, maxWallpaperDim: WALLPAPER_DIM_MAX })
  const mid = computeTopBarScrim(0.45, { suppressScrim: true, maxWallpaperDim: WALLPAPER_DIM_MAX })
  const high = computeTopBarScrim(0.9, { suppressScrim: true, maxWallpaperDim: WALLPAPER_DIM_MAX })

  assert.equal(low.wallpaperDim, 0)
  assert.equal(mid.wallpaperDim, 0)
  assert.equal(high.wallpaperDim, 0)
  assert.ok(low.overlayOpacity > 0)
  assert.ok(mid.overlayOpacity > low.overlayOpacity)
  assert.ok(high.overlayOpacity > mid.overlayOpacity)
  assert.equal(mid.compositeOpacity, mid.overlayOpacity)
  // 叠加在大图暗色遮罩 (0.64) 上仍严格更深
  assert.ok(computeCompositeScrimOpacity(0.64, mid.overlayOpacity) > 0.64)
})

test('computeTopBarScrim clamps invalid inputs without returning NaN or out-of-bounds values', () => {
  for (const invalid of [-1, -0.01, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY]) {
    const res = computeTopBarScrim(invalid)
    assert.equal(res.wallpaperDim, 0)
    assert.equal(res.overlayOpacity, TOPBAR_SCRIM_BASE_OVERLAY)
    assert.equal(res.compositeOpacity, TOPBAR_SCRIM_BASE_OVERLAY)
  }

  const over = computeTopBarScrim(2.5, { maxWallpaperDim: WALLPAPER_DIM_MAX })
  assert.equal(over.wallpaperDim, WALLPAPER_DIM_MAX)
  assert.ok(over.compositeOpacity <= TOPBAR_SCRIM_MAX_COMPOSITE)
  assert.ok(over.compositeOpacity > over.wallpaperDim)
})

test('computeTopBarScrim composites same-polarity pure white wallpaper veil and topbar scrim in light mode', () => {
  const low = computeTopBarScrim(0, { mode: 'light', maxWallpaperDim: WALLPAPER_DIM_MAX })
  const mid = computeTopBarScrim(0.45, { mode: 'light', maxWallpaperDim: WALLPAPER_DIM_MAX })
  const high = computeTopBarScrim(0.9, { mode: 'light', maxWallpaperDim: WALLPAPER_DIM_MAX })

  assert.equal(low.wallpaperDim, 0)
  assert.equal(mid.wallpaperDim, Math.round(0.45 * WALLPAPER_DIM_LIGHT_ALPHA * 10000) / 10000)
  assert.equal(high.wallpaperDim, Math.round(0.9 * WALLPAPER_DIM_LIGHT_ALPHA * 10000) / 10000)
  assert.ok(mid.overlayOpacity > low.overlayOpacity)
  assert.ok(high.overlayOpacity > mid.overlayOpacity)
  assert.equal(mid.compositeOpacity, computeCompositeScrimOpacity(mid.wallpaperDim, mid.overlayOpacity))
  assert.equal(high.compositeOpacity, computeCompositeScrimOpacity(high.wallpaperDim, high.overlayOpacity))
  assert.ok(mid.compositeOpacity > mid.wallpaperDim)
  assert.ok(high.compositeOpacity > high.wallpaperDim)

  const suppressed = computeTopBarScrim(0.45, {
    mode: 'light',
    suppressScrim: true,
    maxWallpaperDim: WALLPAPER_DIM_MAX,
  })
  assert.equal(suppressed.wallpaperDim, 0)
  assert.equal(suppressed.overlayOpacity, mid.overlayOpacity)
  assert.equal(suppressed.compositeOpacity, mid.overlayOpacity)
})
