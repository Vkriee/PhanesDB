// @role: 主页收藏夹透明度钳制与回退纯函数单元测试
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { clampHomeFavoritesEdgeSpan, clampHomeFavoritesOpacity, DEFAULT_HOME_FAVORITES_EDGE_SPAN,
  DEFAULT_HOME_FAVORITES_EDGES, DEFAULT_HOME_FAVORITES_OPACITY, describeHomeFavoritesEdges,
  getHomeFavoritesAlignment, HOME_FAVORITES_EDGE_SPAN_LIMITS, HOME_FAVORITES_OPACITY_LIMITS,
  homeFavoritesOpacityToTransparency, homeFavoritesTransparencyToOpacity, normalizeHomeFavoritesEdges,
  toggleHomeFavoritesEdge } from '../wallpaperPrefs.ts'

test('clampHomeFavoritesOpacity returns default for missing, bool, and non-finite inputs', () => {
  assert.equal(DEFAULT_HOME_FAVORITES_OPACITY, 0.88)
  assert.deepEqual(HOME_FAVORITES_OPACITY_LIMITS, { min: 0, max: 1, step: 0.01 })

  for (const bad of [undefined, null, '', true, false, Number.NaN, Number.POSITIVE_INFINITY,
    Number.NEGATIVE_INFINITY, 'abc', 'Infinity', 'NaN']) {
    assert.equal(clampHomeFavoritesOpacity(bad), DEFAULT_HOME_FAVORITES_OPACITY)
  }
})

test('clampHomeFavoritesOpacity clamps bounds and rounds to two decimals', () => {
  assert.equal(clampHomeFavoritesOpacity(-0.5), 0)
  assert.equal(clampHomeFavoritesOpacity(0), 0)
  assert.equal(clampHomeFavoritesOpacity(1), 1)
  assert.equal(clampHomeFavoritesOpacity(1.6), 1)
  assert.equal(clampHomeFavoritesOpacity(0.556), 0.56)
  assert.equal(clampHomeFavoritesOpacity('0.35'), 0.35)
  assert.equal(clampHomeFavoritesOpacity('0'), 0)
  assert.equal(clampHomeFavoritesOpacity('1'), 1)
})

test('homeFavorites opacity/transparency conversion inverts semantics cleanly', () => {
  assert.equal(homeFavoritesOpacityToTransparency(0.88), 0.12)
  assert.equal(homeFavoritesOpacityToTransparency(1), 0)
  assert.equal(homeFavoritesOpacityToTransparency(0), 1)
  assert.equal(homeFavoritesOpacityToTransparency(-0.5), 1)
  assert.equal(homeFavoritesOpacityToTransparency(1.6), 0)
  assert.equal(homeFavoritesOpacityToTransparency(0.556), 0.44)

  assert.equal(homeFavoritesTransparencyToOpacity(0.12), 0.88)
  assert.equal(homeFavoritesTransparencyToOpacity(0), 1)
  assert.equal(homeFavoritesTransparencyToOpacity(1), 0)
  assert.equal(homeFavoritesTransparencyToOpacity(-0.5), 1)
  assert.equal(homeFavoritesTransparencyToOpacity(1.6), 0)
  assert.equal(homeFavoritesTransparencyToOpacity('0.3'), 0.7)

  for (const bad of [undefined, null, '', true, false, Number.NaN, Number.POSITIVE_INFINITY,
    Number.NEGATIVE_INFINITY, 'abc']) {
    assert.equal(homeFavoritesOpacityToTransparency(bad), 0.12)
    assert.equal(homeFavoritesTransparencyToOpacity(bad), DEFAULT_HOME_FAVORITES_OPACITY)
  }

  for (let i = 0; i <= 100; i++) {
    const pct = i / 100
    assert.equal(homeFavoritesOpacityToTransparency(homeFavoritesTransparencyToOpacity(pct)), pct)
  }
})

test('home favorites showcase applies opacity variable uniformly to all components', () => {
  const mosaic = readFileSync(new URL('../../../components/spatial/SpatialMosaicWall.vue', import.meta.url), 'utf8')
  assert.match(mosaic, /\.mosaic-slot-inner\s*\{[^}]*opacity:\s*var\(--mosaic-slot-opacity\)/)
  assert.match(mosaic, /\.mosaic-slot:hover\s+\.mosaic-slot-inner\s*\{[^}]*opacity:\s*1/)
  assert.match(mosaic, /\.mosaic-img\s*\{[^}]*opacity:\s*1;/)
  assert.doesNotMatch(mosaic, /var\(--mosaic-img-opacity\)/)

  const home = readFileSync(new URL('../../../components/spatial/SpatialHomeStage.vue', import.meta.url), 'utf8')
  assert.match(home, /\.ribbon-favorites\s*\{[^}]*opacity:\s*var\(--home-favorites-opacity\)/)
  assert.match(home, /\.spatial-home-stage\.is-favorites\s+\.stage-glass-pill,\s*\.spatial-home-stage\.is-favorites\s+\.stage-empty-card\s*\{[^}]*opacity:\s*var\(--home-favorites-opacity\)/)
  assert.doesNotMatch(home, /\.theme-light\s+\.ribbon-favorites\s*\{/)
})

test('normalizeHomeFavoritesEdges, toggleHomeFavoritesEdge, and clampHomeFavoritesEdgeSpan handle valid and invalid inputs', () => {
  assert.deepEqual(DEFAULT_HOME_FAVORITES_EDGES, [])
  assert.equal(DEFAULT_HOME_FAVORITES_EDGE_SPAN, 0.42)
  assert.deepEqual(HOME_FAVORITES_EDGE_SPAN_LIMITS, { min: 0.25, max: 0.65, step: 0.01 })

  for (const bad of [undefined, null, 'left', 42, {}, true, false]) {
    assert.deepEqual(normalizeHomeFavoritesEdges(bad), [])
  }
  assert.deepEqual(normalizeHomeFavoritesEdges(['RIGHT', 'left', 'top', 'right', 'bogus', 1, ' bottom ']),
    ['top', 'bottom', 'left', 'right'])

  assert.deepEqual(toggleHomeFavoritesEdge([], 'left'), ['left'])
  assert.deepEqual(toggleHomeFavoritesEdge(['left'], 'right'), ['left', 'right'])
  assert.deepEqual(toggleHomeFavoritesEdge(['left', 'right'], 'top'), ['top', 'left', 'right'])
  assert.deepEqual(toggleHomeFavoritesEdge(['left', 'right'], 'center'), [])
  assert.deepEqual(toggleHomeFavoritesEdge(['left'], 'left'), [])

  for (const bad of [undefined, null, '', true, false, Number.NaN, Number.POSITIVE_INFINITY, 'abc']) {
    assert.equal(clampHomeFavoritesEdgeSpan(bad), DEFAULT_HOME_FAVORITES_EDGE_SPAN)
  }
  assert.equal(clampHomeFavoritesEdgeSpan(0.05), 0.25)
  assert.equal(clampHomeFavoritesEdgeSpan(0.95), 0.65)
  assert.equal(clampHomeFavoritesEdgeSpan(0.476), 0.48)
  assert.equal(clampHomeFavoritesEdgeSpan('0.35'), 0.35)
})

test('describeHomeFavoritesEdges and getHomeFavoritesAlignment cover single, dual, corner, and frame states', () => {
  assert.equal(describeHomeFavoritesEdges([]), '居中')
  assert.equal(describeHomeFavoritesEdges(['left']), '靠左')
  assert.equal(describeHomeFavoritesEdges(['right']), '靠右')
  assert.equal(describeHomeFavoritesEdges(['top']), '靠上')
  assert.equal(describeHomeFavoritesEdges(['bottom']), '靠下')
  assert.equal(describeHomeFavoritesEdges(['left', 'right']), '双侧避中')
  assert.equal(describeHomeFavoritesEdges(['top', 'bottom']), '上下夹框')
  assert.equal(describeHomeFavoritesEdges(['top', 'left']), '左上')
  assert.equal(describeHomeFavoritesEdges(['bottom', 'right']), '右下')
  assert.equal(describeHomeFavoritesEdges(['top', 'left', 'right']), '上左右环绕')
  assert.equal(describeHomeFavoritesEdges(['top', 'bottom', 'left', 'right']), '四周框景')

  assert.deepEqual(getHomeFavoritesAlignment([]), { horizontal: 'center', vertical: 'center', dockRibbonBottom: false })
  assert.deepEqual(getHomeFavoritesAlignment(['left']), { horizontal: 'start', vertical: 'center', dockRibbonBottom: false })
  assert.deepEqual(getHomeFavoritesAlignment(['right']), { horizontal: 'end', vertical: 'center', dockRibbonBottom: false })
  assert.deepEqual(getHomeFavoritesAlignment(['top']), { horizontal: 'center', vertical: 'top', dockRibbonBottom: false })
  assert.deepEqual(getHomeFavoritesAlignment(['bottom']), { horizontal: 'center', vertical: 'bottom', dockRibbonBottom: true })
  assert.deepEqual(getHomeFavoritesAlignment(['left', 'right']), { horizontal: 'center', vertical: 'center', dockRibbonBottom: false })
  assert.deepEqual(getHomeFavoritesAlignment(['top', 'left']), { horizontal: 'start', vertical: 'top', dockRibbonBottom: false })
  assert.deepEqual(getHomeFavoritesAlignment(['bottom', 'right']), { horizontal: 'end', vertical: 'bottom', dockRibbonBottom: false })
})
