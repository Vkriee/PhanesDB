// @role: 横向多行不等高不等宽排版算法与边界故障注入单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  clampAspectRatio,
  computeIndexScrollLeft,
  computePageScrollTarget,
  computeSpatialRailLayout,
  DEFAULT_SPATIAL_RAIL_PREFS,
  estimateCurrentFirstIndex,
  MIN_RAIL_VIEWPORT_WIDTH,
  normalizeSpatialRailPrefs,
  resolveRailEdgeInsets,
  sliceVisibleRailCards,
  spatialItemKey,
  SPATIAL_RAIL_LIMITS,
  type SpatialRailCard,
} from '../spatialRailLayoutCore.ts'
import type { WorkItem } from '../../../types/media.ts'

function makeWorkItem(
  index: number,
  overrides: Partial<WorkItem> = {},
): WorkItem {
  const aspectPairs = [
    [1600, 900],
    [900, 1600],
    [1200, 1200],
    [1400, 1000],
    [800, 1200],
    [1800, 820],
  ]
  const [w, h] = aspectPairs[index % aspectPairs.length]
  return {
    id: index + 1,
    source: 'twitter',
    work_id: `w_${index + 1}`,
    creator_id: 1,
    title: `Work ${index + 1}`,
    content_text: '',
    is_favorite: false,
    published_at: 1700000000 + index,
    media_count: 1,
    has_video: false,
    cover_rel_path: `covers/${index + 1}.jpg`,
    cover_type: 'image',
    cover_width: w,
    cover_height: h,
    cover_duration_ms: 0,
    tags: [],
    author_handle: '@tester',
    author_name: 'Tester',
    like_count: 0,
    retweet_count: 0,
    view_count: 0,
    ...overrides,
  }
}

function rectsOverlap(a: SpatialRailCard, b: SpatialRailCard): boolean {
  const horizOverlap = a.x < b.x + b.width && a.x + a.width > b.x
  const vertOverlap = a.y < b.y + b.height && a.y + a.height > b.y
  return horizOverlap && vertOverlap
}

test('empty item list returns safe empty layout and scroll helpers', () => {
  const layout = computeSpatialRailLayout([], {}, {
    viewportWidth: 1280,
    viewportHeight: 720,
    density: 'active',
  })

  assert.equal(layout.cards.length, 0)
  assert.equal(layout.lanes.length, 0)
  assert.equal(layout.itemXByIndex.length, 0)
  assert.equal(layout.itemWidthByIndex.length, 0)
  assert.equal(layout.totalWidth, 0)
  assert.equal(layout.contentHeight, 0)
  assert.equal(layout.laneCount, 0)

  assert.deepEqual(sliceVisibleRailCards(layout, 0, 1280, 480), [])
  assert.equal(computeIndexScrollLeft(layout, 5, 1280, 'start'), 0)
  assert.equal(computeIndexScrollLeft(layout, -3, 1280, 'center'), 0)
  assert.equal(estimateCurrentFirstIndex(layout, 240), 0)
  assert.equal(
    computePageScrollTarget({
      scrollLeft: 0,
      viewportWidth: 1280,
      totalWidth: 0,
      direction: 'right',
    }),
    0,
  )
})

test('cards have uneven widths/heights and strict pairwise zero overlap', () => {
  const items = Array.from({ length: 120 }, (_, i) => makeWorkItem(i))
  const layout = computeSpatialRailLayout(items, {}, {
    viewportWidth: 1280,
    viewportHeight: 720,
    density: 'ambient',
  })

  assert.equal(layout.cards.length, items.length)
  assert.ok(layout.laneCount >= 2 && layout.laneCount <= 4)

  const uniqueWidths = new Set(layout.cards.map((c) => c.width))
  const uniqueHeights = new Set(layout.cards.map((c) => c.height))
  assert.ok(uniqueWidths.size > 10, `expected varied widths, got ${uniqueWidths.size}`)
  assert.ok(uniqueHeights.size > 10, `expected varied heights, got ${uniqueHeights.size}`)

  for (let i = 0; i < layout.cards.length; i++) {
    const a = layout.cards[i]
    for (let j = i + 1; j < layout.cards.length; j++) {
      const b = layout.cards[j]
      assert.equal(
        rectsOverlap(a, b),
        false,
        `cards #${a.index} (lane ${a.lane}) and #${b.index} (lane ${b.lane}) overlap`,
      )
    }
  }
})

test('ambient density uses larger spacing and smaller card heights than active', () => {
  const items = Array.from({ length: 60 }, (_, i) => makeWorkItem(i))
  const ambient = computeSpatialRailLayout(items, {}, {
    viewportWidth: 1280,
    viewportHeight: 800,
    density: 'ambient',
  })
  const active = computeSpatialRailLayout(items, {}, {
    viewportWidth: 1280,
    viewportHeight: 800,
    density: 'active',
  })

  const avgHeight = (cards: SpatialRailCard[]) =>
    cards.reduce((sum, c) => sum + c.height, 0) / cards.length

  const minSameLaneGap = (lanes: SpatialRailCard[][]) => {
    let minGap = Number.POSITIVE_INFINITY
    for (const lane of lanes) {
      for (let i = 1; i < lane.length; i++) {
        const prev = lane[i - 1]
        const curr = lane[i]
        minGap = Math.min(minGap, curr.x - (prev.x + prev.width))
      }
    }
    return minGap
  }

  assert.ok(avgHeight(ambient.cards) < avgHeight(active.cards))
  assert.ok(minSameLaneGap(ambient.lanes) > minSameLaneGap(active.lanes))
  assert.ok(ambient.cards[0].x > active.cards[0].x)
})

test('fault injection safely clamps degenerate and extreme aspect ratios', () => {
  assert.equal(clampAspectRatio(0, 100), 1.0)
  assert.equal(clampAspectRatio(100, 0), 1.0)
  assert.equal(clampAspectRatio(-500, 400), 1.0)
  assert.equal(clampAspectRatio(Number.NaN, 100), 1.0)
  assert.equal(clampAspectRatio(Number.POSITIVE_INFINITY, 100), 1.0)
  assert.equal(clampAspectRatio(10000, 10), 2.4)
  assert.equal(clampAspectRatio(10, 10000), 0.45)
  assert.equal(clampAspectRatio(100, 100, 99), 2.4)
  assert.equal(clampAspectRatio(100, 100, 0.01), 0.45)
  assert.equal(clampAspectRatio(100, 100, Number.NaN), 1.0)

  const faultItems: WorkItem[] = [
    makeWorkItem(0, { cover_width: 0, cover_height: 0 }),
    makeWorkItem(1, { cover_width: -800, cover_height: 600 }),
    makeWorkItem(2, { cover_width: Number.NaN, cover_height: Number.POSITIVE_INFINITY }),
    makeWorkItem(3, { cover_width: 10000, cover_height: 10 }),
    makeWorkItem(4, { cover_width: 10, cover_height: 10000 }),
  ]
  const ratios: Record<string, number> = {
    [spatialItemKey(faultItems[0])]: Number.NEGATIVE_INFINITY,
    [spatialItemKey(faultItems[3])]: 100,
    [spatialItemKey(faultItems[4])]: 0.02,
  }

  const layout = computeSpatialRailLayout(faultItems, ratios, {
    viewportWidth: 1000,
    viewportHeight: 120,
    density: 'active',
  })

  for (const card of layout.cards) {
    assert.ok(Number.isFinite(card.x) && card.x >= 0)
    assert.ok(Number.isFinite(card.y) && card.y >= 0)
    assert.ok(Number.isFinite(card.width) && card.width >= 54)
    assert.ok(Number.isFinite(card.height) && card.height >= 48)
  }
})

test('12,000-item virtualization matches brute-force slice exactly and stays fast', () => {
  const items = Array.from({ length: 12000 }, (_, i) => makeWorkItem(i))
  const layout = computeSpatialRailLayout(items, {}, {
    viewportWidth: 1440,
    viewportHeight: 820,
    density: 'active',
  })

  const scrollLeft = Math.floor(layout.totalWidth * 0.42)
  const viewportWidth = 1440
  const overscanPx = 480
  const minX = scrollLeft - overscanPx
  const maxX = scrollLeft + viewportWidth + overscanPx

  const startMs = performance.now()
  let sliced: SpatialRailCard[] = []
  for (let i = 0; i < 20; i++) {
    sliced = sliceVisibleRailCards(layout, scrollLeft, viewportWidth, overscanPx)
  }
  const elapsedMs = performance.now() - startMs

  const bruteForceKeys = new Set(
    layout.cards
      .filter((c) => c.x + c.width >= minX && c.x <= maxX)
      .map((c) => c.key),
  )
  const slicedKeys = new Set(sliced.map((c) => c.key))

  assert.equal(sliced.length, slicedKeys.size)
  assert.deepEqual(slicedKeys, bruteForceKeys)
  assert.ok(elapsedMs < 200, `20 binary-search slices took ${elapsedMs.toFixed(1)}ms`)
})

test('computePageScrollTarget clamps left, right, and short content accurately', () => {
  assert.equal(
    computePageScrollTarget({
      scrollLeft: 200,
      viewportWidth: 1000,
      totalWidth: 4000,
      direction: 'right',
    }),
    920,
  )
  assert.equal(
    computePageScrollTarget({
      scrollLeft: 200,
      viewportWidth: 1000,
      totalWidth: 4000,
      direction: 'left',
    }),
    0,
  )
  assert.equal(
    computePageScrollTarget({
      scrollLeft: 2800,
      viewportWidth: 1000,
      totalWidth: 4000,
      direction: 'right',
    }),
    3000,
  )
  assert.equal(
    computePageScrollTarget({
      scrollLeft: 0,
      viewportWidth: 1200,
      totalWidth: 800,
      direction: 'right',
    }),
    0,
  )
})

test('computeIndexScrollLeft and estimateCurrentFirstIndex handle bounds and centering', () => {
  const items = Array.from({ length: 200 }, (_, i) => makeWorkItem(i))
  const layout = computeSpatialRailLayout(items, {}, {
    viewportWidth: 1200,
    viewportHeight: 720,
    density: 'active',
  })
  const maxScroll = Math.max(0, layout.totalWidth - 1200)

  assert.equal(computeIndexScrollLeft(layout, -50, 1200, 'start'), layout.itemXByIndex[0])
  assert.equal(computeIndexScrollLeft(layout, -50, 1200, 'center'), 0)
  assert.equal(computeIndexScrollLeft(layout, 99999, 1200, 'start'), maxScroll)

  const mid = 80
  const startLeft = computeIndexScrollLeft(layout, mid, 1200, 'start')
  const centerLeft = computeIndexScrollLeft(layout, mid, 1200, 'center')
  assert.equal(startLeft, layout.itemXByIndex[mid])
  assert.ok(centerLeft < startLeft)
  assert.equal(estimateCurrentFirstIndex(layout, 0), 0)
  assert.equal(estimateCurrentFirstIndex(layout, -100), 0)
  assert.equal(estimateCurrentFirstIndex(layout, layout.totalWidth + 500), items.length - 1)
  assert.equal(estimateCurrentFirstIndex(layout, startLeft), mid)
})

test('dataset switch regression keeps slice and index helpers bounded on reset and shorter datasets', () => {
  const prevItems = Array.from({ length: 120 }, (_, i) => makeWorkItem(i, { source: 'site_a' }))
  const nextItems = Array.from({ length: 8 }, (_, i) => makeWorkItem(i, { source: 'site_b' }))
  const prevLayout = computeSpatialRailLayout(prevItems, {}, {
    viewportWidth: 1200,
    viewportHeight: 720,
    density: 'ambient',
  })
  const nextLayout = computeSpatialRailLayout(nextItems, {}, {
    viewportWidth: 1200,
    viewportHeight: 720,
    density: 'active',
  })

  const prevScrollLeft = computeIndexScrollLeft(prevLayout, 80, 1200, 'start')
  assert.ok(prevScrollLeft > 0)

  const staleSlice = sliceVisibleRailCards(nextLayout, prevScrollLeft, 1200, 480)
  assert.equal(staleSlice.length, 0)

  const resetSlice = sliceVisibleRailCards(nextLayout, 0, 1200, 480)
  assert.equal(resetSlice.length, nextItems.length)
  assert.equal(resetSlice[0].key, spatialItemKey(nextItems[0]))
  assert.equal(estimateCurrentFirstIndex(nextLayout, 0), 0)

  // 同 id 不同 source 应产生不同的复合键
  assert.notEqual(spatialItemKey(prevItems[0]), spatialItemKey(nextItems[0]))
})

test('DEFAULT_SPATIAL_RAIL_PREFS and normalizeSpatialRailPrefs enforce safe defaults and bounds', () => {
  assert.deepEqual(DEFAULT_SPATIAL_RAIL_PREFS, {
    rows: 3,
    row_gap: 10,
    col_gap: 10,
    padding_top: 16,
    padding_bottom: 11,
    padding_left: 97,
    padding_right: 97,
    mosaic_edge_padding: 36,
    layout_mode: 'interlocked',
  })

  assert.deepEqual(normalizeSpatialRailPrefs(null), DEFAULT_SPATIAL_RAIL_PREFS)
  assert.deepEqual(
    normalizeSpatialRailPrefs({
      rows: 99,
      row_gap: -8,
      col_gap: Number.NaN,
      padding_top: true as unknown as number,
      padding_bottom: Number.POSITIVE_INFINITY,
      padding_left: 500,
      padding_right: 120,
      mosaic_edge_padding: 999,
      layout_mode: 'unknown' as 'interlocked',
    }),
    {
      rows: 6,
      row_gap: 0,
      col_gap: 10,
      padding_top: 16,
      padding_bottom: 11,
      padding_left: 240,
      padding_right: 120,
      mosaic_edge_padding: 160,
      layout_mode: 'interlocked',
    },
  )
  assert.equal(normalizeSpatialRailPrefs({ layout_mode: 'separated' }).layout_mode, 'separated')
})

test('interlocked and separated modes honor explicit rows, paddings, gaps, and zero overlap', () => {
  const items = Array.from({ length: 90 }, (_, i) => makeWorkItem(i))
  for (const mode of ['interlocked', 'separated'] as const) {
    for (const rows of [1, 3, 6]) {
      const layout = computeSpatialRailLayout(items, {}, {
        viewportWidth: 1440,
        viewportHeight: 820,
        density: 'ambient',
        rows,
        gapY: 13,
        gapX: 16,
        paddingTop: 16,
        paddingBottom: 11,
        paddingLeft: 97,
        paddingRight: 84,
        layoutMode: mode,
      })

      assert.equal(layout.laneCount, rows, `mode=${mode} expected ${rows} lanes`)
      assert.equal(layout.cards.length, items.length)
      assert.equal(layout.cards[0].x, 97, `mode=${mode} left padding must start at 97`)

      let maxRight = 0
      for (const c of layout.cards) {
        assert.ok(c.y >= 16, `mode=${mode} card #${c.index} above paddingTop`)
        assert.ok(c.y + c.height <= 820 - 11 + 1, `mode=${mode} card #${c.index} below paddingBottom`)
        maxRight = Math.max(maxRight, c.x + c.width)
      }
      assert.equal(layout.totalWidth, maxRight + 84)

      for (let i = 0; i < layout.cards.length; i++) {
        const a = layout.cards[i]
        for (let j = i + 1; j < layout.cards.length; j++) {
          assert.equal(
            rectsOverlap(a, layout.cards[j]),
            false,
            `mode=${mode} rows=${rows} overlap between #${a.index} and #${j}`,
          )
        }
      }
    }
  }
})

test('interlocked mode removes rigid vertical slack gaps compared to separated mode', () => {
  const items = Array.from({ length: 80 }, (_, i) => makeWorkItem(i))
  const common = {
    viewportWidth: 1440,
    viewportHeight: 820,
    density: 'ambient' as const,
    rows: 3,
    gapY: 13,
    gapX: 16,
    paddingTop: 16,
    paddingBottom: 11,
    paddingLeft: 97,
    paddingRight: 97,
  }
  const interlocked = computeSpatialRailLayout(items, {}, { ...common, layoutMode: 'interlocked' })
  const separated = computeSpatialRailLayout(items, {}, { ...common, layoutMode: 'separated' })

  const totalArea = (cards: SpatialRailCard[]) =>
    cards.reduce((sum, c) => sum + c.width * c.height, 0)
  const fillRatio = (layout: ReturnType<typeof computeSpatialRailLayout>) =>
    totalArea(layout.cards) / (layout.totalWidth * layout.contentHeight)

  assert.ok(
    fillRatio(interlocked) > fillRatio(separated),
    `expected interlocked fillRatio (${fillRatio(interlocked).toFixed(3)}) > separated (${fillRatio(separated).toFixed(3)})`,
  )
})

test('interlocked fault injection safely clamps lane count on tiny viewport height', () => {
  const items = Array.from({ length: 20 }, (_, i) => makeWorkItem(i))
  const layout = computeSpatialRailLayout(items, {}, {
    viewportWidth: 800,
    viewportHeight: 120,
    density: 'active',
    rows: 6,
    gapY: 13,
    gapX: 16,
    paddingTop: 16,
    paddingBottom: 11,
    paddingLeft: 97,
    paddingRight: 97,
    layoutMode: 'interlocked',
  })

  assert.equal(layout.laneCount, 1)
  for (const c of layout.cards) {
    assert.ok(Number.isFinite(c.x) && c.x >= 97)
    assert.ok(Number.isFinite(c.y) && c.y >= 16)
    assert.ok(Number.isFinite(c.width) && c.width >= 54)
    assert.ok(Number.isFinite(c.height) && c.height >= 48)
  }
})

test('12,000-item interlocked layout virtualization matches brute force slice exactly', () => {
  const items = Array.from({ length: 12000 }, (_, i) => makeWorkItem(i))
  const layout = computeSpatialRailLayout(items, {}, {
    viewportWidth: 1440,
    viewportHeight: 820,
    density: 'ambient',
    rows: 3,
    gapY: 13,
    gapX: 16,
    paddingTop: 16,
    paddingBottom: 11,
    paddingLeft: 97,
    paddingRight: 97,
    layoutMode: 'interlocked',
  })

  assert.equal(layout.laneCount, 3)
  const scrollLeft = Math.floor(layout.totalWidth * 0.55)
  const minX = scrollLeft - 480
  const maxX = scrollLeft + 1440 + 480

  const sliced = sliceVisibleRailCards(layout, scrollLeft, 1440, 480)
  const brute = new Set(
    layout.cards.filter((c) => c.x + c.width >= minX && c.x <= maxX).map((c) => c.key),
  )
  const slicedSet = new Set(sliced.map((c) => c.key))
  assert.equal(sliced.length, slicedSet.size)
  assert.deepEqual(slicedSet, brute)
})

test('resolveRailEdgeInsets handles default, max, asymmetric, narrow, tiny, and fault inputs', () => {
  assert.deepEqual(resolveRailEdgeInsets(1440, 97, 97), { left: 97, right: 97 })
  assert.deepEqual(resolveRailEdgeInsets(1440, 240, 240), { left: 240, right: 240 })
  assert.deepEqual(resolveRailEdgeInsets(1440, 240, 0), { left: 240, right: 0 })
  assert.deepEqual(resolveRailEdgeInsets(1440, 0, 240), { left: 0, right: 240 })
  assert.deepEqual(resolveRailEdgeInsets(1440, 0, 0), { left: 0, right: 0 })

  const narrow = resolveRailEdgeInsets(500, 240, 240)
  assert.deepEqual(narrow, { left: 130, right: 130 })
  assert.equal(500 - narrow.left - narrow.right, MIN_RAIL_VIEWPORT_WIDTH)

  const tiny = resolveRailEdgeInsets(200, 240, 240)
  assert.deepEqual(tiny, { left: 0, right: 0 })

  // 故障注入：负数 / NaN / Infinity / 非法容器宽
  assert.deepEqual(resolveRailEdgeInsets(1440, -50, Number.NaN), { left: 0, right: 0 })
  assert.deepEqual(resolveRailEdgeInsets(1440, Number.POSITIVE_INFINITY, 120), { left: 0, right: 120 })
  assert.deepEqual(resolveRailEdgeInsets(0, 97, 97), { left: 97, right: 97 })
  assert.deepEqual(resolveRailEdgeInsets(Number.NaN, 240, 240), { left: 240, right: 240 })
  assert.deepEqual(resolveRailEdgeInsets(1440, 240, 240, -10), { left: 240, right: 240 })

  // 不对称窄窗比例收缩且不越界
  const asymNarrow = resolveRailEdgeInsets(440, 240, 120)
  assert.ok(asymNarrow.left + asymNarrow.right <= 440 - MIN_RAIL_VIEWPORT_WIDTH)
  assert.ok(asymNarrow.left > asymNarrow.right)
})

test('both interlocked and separated modes keep symmetric left/right margins across zero, default, and max padding', () => {
  const items = Array.from({ length: 60 }, (_, i) => makeWorkItem(i))
  const hostWidth = 1440
  const maxPad = SPATIAL_RAIL_LIMITS.padding_left.max
  const cases = [
    { left: 0, right: 0 },
    { left: DEFAULT_SPATIAL_RAIL_PREFS.padding_left, right: DEFAULT_SPATIAL_RAIL_PREFS.padding_right },
    { left: maxPad, right: maxPad },
    { left: maxPad, right: 0 },
  ]

  for (const mode of ['interlocked', 'separated'] as const) {
    for (const pad of cases) {
      // 直接排版模式：首列左边界与末列右边界精确等于 paddingLeft / paddingRight
      const direct = computeSpatialRailLayout(items, {}, {
        viewportWidth: hostWidth,
        viewportHeight: 820,
        density: 'ambient',
        rows: 3,
        gapY: 13,
        gapX: 16,
        paddingTop: 16,
        paddingBottom: 11,
        paddingLeft: pad.left,
        paddingRight: pad.right,
        layoutMode: mode,
      })

      let minX = Number.POSITIVE_INFINITY
      let maxRight = 0
      for (const lane of direct.lanes) {
        if (lane.length === 0) continue
        assert.equal(lane[0].x, pad.left, `mode=${mode} pad=(${pad.left},${pad.right}) lane start must equal paddingLeft`)
      }
      for (const c of direct.cards) {
        minX = Math.min(minX, c.x)
        maxRight = Math.max(maxRight, c.x + c.width)
      }
      assert.equal(minX, pad.left)
      assert.equal(direct.totalWidth - maxRight, pad.right)
      assert.ok(direct.cards[0].y >= 16)
      assert.ok(direct.cards.every((c) => c.y + c.height <= 820 - 11 + 1))

      // 视口留白模式（SpatialMasonryRail 实际运行方式）：画布 0 基准 + 外层视口 inset
      const insets = resolveRailEdgeInsets(hostWidth, pad.left, pad.right)
      const innerViewportW = hostWidth - insets.left - insets.right
      const insetLayout = computeSpatialRailLayout(items, {}, {
        viewportWidth: innerViewportW,
        viewportHeight: 820,
        density: 'ambient',
        rows: 3,
        gapY: 13,
        gapX: 16,
        paddingTop: 16,
        paddingBottom: 11,
        paddingLeft: 0,
        paddingRight: 0,
        layoutMode: mode,
      })
      const insetMaxScroll = Math.max(0, insetLayout.totalWidth - innerViewportW)
      const visualStartLeft = insets.left + insetLayout.cards[0].x
      const insetMaxRight = insetLayout.cards.reduce((m, c) => Math.max(m, c.x + c.width), 0)
      const visualEndRight = insets.left + (insetMaxRight - insetMaxScroll)
      assert.equal(visualStartLeft, pad.left)
      assert.equal(hostWidth - visualEndRight, pad.right)
      assert.equal(computeIndexScrollLeft(insetLayout, 0, innerViewportW, 'start'), 0)
      assert.equal(estimateCurrentFirstIndex(insetLayout, insetMaxScroll) > 0, insetMaxScroll > 0)

      // 虚拟切片与暴力筛选严格一致
      const midScroll = Math.floor(insetMaxScroll * 0.5)
      const sliced = sliceVisibleRailCards(insetLayout, midScroll, innerViewportW, 480)
      const brute = new Set(
        insetLayout.cards
          .filter((c) => c.x + c.width >= midScroll - 480 && c.x <= midScroll + innerViewportW + 480)
          .map((c) => c.key),
      )
      assert.deepEqual(new Set(sliced.map((c) => c.key)), brute)
    }
  }
})

test('horizontal padding fault injection never yields NaN or negative coordinates', () => {
  const items = Array.from({ length: 12 }, (_, i) => makeWorkItem(i))
  for (const mode of ['interlocked', 'separated'] as const) {
    const layout = computeSpatialRailLayout(items, {}, {
      viewportWidth: 1200,
      viewportHeight: 600,
      density: 'active',
      rows: 3,
      paddingLeft: Number.NaN,
      paddingRight: -999,
      paddingX: Number.NEGATIVE_INFINITY,
      layoutMode: mode,
    })
    assert.ok(Number.isFinite(layout.totalWidth) && layout.totalWidth > 0)
    for (const c of layout.cards) {
      assert.ok(Number.isFinite(c.x) && c.x >= 0)
      assert.ok(Number.isFinite(c.y) && c.y >= 0)
    }
  }
})

function assertNoOverlap(cards: SpatialRailCard[], label: string): void {
  for (let i = 0; i < cards.length; i++)
    for (let j = i + 1; j < cards.length; j++)
      assert.equal(rectsOverlap(cards[i], cards[j]), false, `${label}: #${cards[i].index}/#${cards[j].index}`)
}
const laneRightEnds = (l: ReturnType<typeof computeSpatialRailLayout>): number[] =>
  l.lanes.map((lane) => (lane.length > 0 ? lane[lane.length - 1].x + lane[lane.length - 1].width : 0))
const railCfg = (rows: number, layoutMode: 'interlocked' | 'separated', padX = 0) => ({
  viewportWidth: 1440, viewportHeight: 720, density: 'ambient' as const,
  rows, gapY: 13, gapX: 16, paddingTop: 16, paddingBottom: 11, paddingLeft: padX, paddingRight: padX, layoutMode,
})

test('3-row (and 2/4/5/6-row) interlocked layout never degenerates to N-1 rows at the tail', () => {
  for (const rows of [2, 3, 4, 5, 6]) {
    for (const count of [120, 600, 2000]) {
      const items = Array.from({ length: count }, (_, i) => makeWorkItem(i))
      const layout = computeSpatialRailLayout(items, {}, railCfg(rows, 'interlocked'))
      assert.equal(layout.laneCount, rows); assert.equal(layout.cards.length, count)
      const ends = laneRightEnds(layout), minEnd = Math.min(...ends), maxEnd = Math.max(...ends)
      const avgH = layout.lanes.map((l) => l.reduce((s, c) => s + c.height, 0) / l.length)
      assert.ok(layout.lanes.every((l) => l.length > 0), `rows=${rows} n=${count}: empty lane`)
      assert.ok(maxEnd - minEnd <= 900 && minEnd / maxEnd >= 0.9, `rows=${rows} n=${count}: tailGap=${maxEnd - minEnd}`)
      assert.ok(Math.min(...avgH) / Math.max(...avgH) >= 0.85, `rows=${rows} n=${count}: avgH=${avgH.map((v) => +v.toFixed(1))}`)
      for (const lane of layout.lanes) for (let i = 1; i < lane.length; i++) assert.ok(lane[i].x >= lane[i - 1].x + lane[i - 1].width)
      if (count <= 600) assertNoOverlap(layout.cards, `interlocked rows=${rows} n=${count}`)
    }
  }
})

test('extreme aspect ratio mixes stay balanced across all rows in both modes', () => {
  const scenarios: Array<[string, (i: number) => [number, number]]> = [
    ['all-wide-2.4', () => [2400, 1000]], ['all-tall-0.45', () => [450, 1000]],
    ['alt-extreme', (i) => (i % 2 === 0 ? [2400, 1000] : [450, 1000])],
    ['tall-with-wide-bursts', (i) => (i % 10 === 0 ? [2400, 1000] : [600, 1200])],
    ['wide-tail-surge', (i) => (i >= 240 ? [2400, 1000] : [800, 1200])],
  ]
  for (const mode of ['interlocked', 'separated'] as const) for (const rows of [2, 3, 4]) for (const [name, dims] of scenarios) {
    const items = Array.from({ length: 300 }, (_, i) => {
      const [cover_width, cover_height] = dims(i); return makeWorkItem(i, { cover_width, cover_height })
    })
    const layout = computeSpatialRailLayout(items, {}, railCfg(rows, mode))
    const ends = laneRightEnds(layout), minEnd = Math.min(...ends), maxEnd = Math.max(...ends)
    assert.ok(layout.lanes.every((l) => l.length > 0), `${mode} rows=${rows} ${name}: empty lane`)
    assert.ok(maxEnd - minEnd <= 1050 && minEnd / maxEnd >= 0.88, `${mode} rows=${rows} ${name}: tailGap=${maxEnd - minEnd}`)
    for (const c of layout.cards) assert.ok(c.y >= 16 && c.y + c.height <= 710 && c.height >= 48 && c.width >= 54)
    assertNoOverlap(layout.cards, `${mode} rows=${rows} ${name}`)
  }
})

test('small item counts >= rows populate every requested row without overlap', () => {
  for (const mode of ['interlocked', 'separated'] as const) for (const rows of [2, 3, 4]) for (const count of [rows, rows + 1, rows + 2, rows * 2 - 1]) {
    const items = Array.from({ length: count }, (_, i) => {
      const [cover_width, cover_height] = i === 0 ? [450, 1000] : i === 1 ? [2400, 1000] : [1200, 1200]
      return makeWorkItem(i, { cover_width, cover_height })
    })
    const layout = computeSpatialRailLayout(items, {}, railCfg(rows, mode, 97))
    assert.equal(layout.laneCount, rows); assert.equal(layout.cards.length, count)
    for (let r = 0; r < rows; r++) assert.ok(layout.lanes[r].length >= 1 && layout.lanes[r][0].x === 97, `${mode} rows=${rows} count=${count}`)
    assertNoOverlap(layout.cards, `${mode} small rows=${rows} count=${count}`)
  }
})

test('interlocked mode keeps strict bounds and zero overlap across ratio drift updates', () => {
  const items = Array.from({ length: 120 }, (_, i) => makeWorkItem(i))
  const ratios: Record<string, number> = {}
  for (let i = 0; i < items.length; i += 5) ratios[spatialItemKey(items[i])] = i % 2 === 0 ? 2.4 : 0.45
  const layout = computeSpatialRailLayout(items, ratios, railCfg(3, 'interlocked'))
  const ends = laneRightEnds(layout)
  assert.ok(Math.max(...ends) - Math.min(...ends) <= 900, `ends=${JSON.stringify(ends)}`)
  assertNoOverlap(layout.cards, 'interlocked ratio drift')
  assert.equal(new Set(sliceVisibleRailCards(layout, layout.totalWidth - 1440, 1440, 0).map((c) => c.lane)).size, 3)
})
