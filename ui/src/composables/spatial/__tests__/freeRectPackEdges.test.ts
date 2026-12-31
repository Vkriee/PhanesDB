// @role: 主页收藏夹贴边对齐与内凹协调边缘装箱纯函数单测
import test from 'node:test'
import assert from 'node:assert/strict'
import type { HomeFavoritesEdge, WorkItem } from '../../../types/index.ts'
import { computeAspectMismatch, computeFreeRectPackLayout, resolveSafeAspectRatio,
  type PackedRectSlot } from '../freeRectPackCore.ts'

function makeMixedWorks(count: number): WorkItem[] {
  const sizes: Array<[number, number]> = [[900, 1600], [1600, 900], [1200, 1200], [800, 1200], [1800, 1000],
    [1000, 1400], [1400, 1000], [720, 1280], [1600, 1200], [1100, 1100], [1500, 1000], [850, 1300]]
  return Array.from({ length: count }, (_, idx) => {
    const [w, h] = sizes[idx % sizes.length]
    const id = idx + 1
    return { id, source: idx % 2 === 0 ? 'twitter' : 'pixiv', work_id: `w_${id}`, creator_id: 1, title: `W${id}`,
      content_text: '', is_favorite: true, published_at: 1700000000 + id, media_count: 1, has_video: false,
      cover_rel_path: `c/${id}.jpg`, cover_type: 'image', cover_width: w, cover_height: h, cover_duration_ms: 0,
      tags: [], author_handle: 'a', author_name: 'A', like_count: 0, retweet_count: 0, view_count: 0 }
  })
}

function assertNoOverlap(slots: ReadonlyArray<PackedRectSlot>): void {
  for (let i = 0; i < slots.length; i++) {
    for (let j = i + 1; j < slots.length; j++) {
      const a = slots[i]
      const b = slots[j]
      const separated = a.x + a.width <= b.x || b.x + b.width <= a.x || a.y + a.height <= b.y || b.y + b.height <= a.y
      assert.ok(separated, `overlap between ${a.slotId} (${a.x},${a.y},${a.width},${a.height}) and ${b.slotId} (${b.x},${b.y},${b.width},${b.height})`)
    }
  }
}

function assertUniqueAndAspectPreserved(slots: ReadonlyArray<PackedRectSlot>, items: ReadonlyArray<WorkItem>): void {
  const byKey = new Map(items.map((it) => [`${it.source}::${it.work_id}`, it]))
  const seen = new Set<string>()
  for (const s of slots) {
    assert.ok(s.width > 0 && s.height > 0, `non-positive size on ${s.slotId}`)
    if (s.preferredItemKey) {
      assert.ok(!seen.has(s.preferredItemKey), `duplicate work ${s.preferredItemKey}`)
      seen.add(s.preferredItemKey)
      const item = byKey.get(s.preferredItemKey)!
      const mismatch = computeAspectMismatch(s.aspect, resolveSafeAspectRatio(item))
      assert.ok(mismatch <= 0.08, `${s.slotId} distorted mismatch=${mismatch.toFixed(4)}`)
    }
  }
}

function groupRows(slots: ReadonlyArray<PackedRectSlot>): PackedRectSlot[][] {
  const sorted = slots.slice().sort((a, b) => a.y - b.y || a.x - b.x)
  const rows: PackedRectSlot[][] = []
  for (const s of sorted) {
    const last = rows[rows.length - 1]
    if (!last || Math.abs(last[0].y - s.y) > 8) rows.push([s])
    else last.push(s)
  }
  return rows
}

function groupCols(slots: ReadonlyArray<PackedRectSlot>): PackedRectSlot[][] {
  const sorted = slots.slice().sort((a, b) => a.x - b.x || a.y - b.y)
  const cols: PackedRectSlot[][] = []
  for (const s of sorted) {
    const last = cols[cols.length - 1]
    if (!last || Math.abs(last[0].x - s.x) > 8) cols.push([s])
    else last.push(s)
  }
  return cols
}

test('left and right layouts align outer edge strictly and form concave curve (ends wider than middle)', () => {
  const items = makeMixedWorks(36)
  const leftLayout = computeFreeRectPackLayout({ containerWidth: 1520, containerHeight: 776, itemCount: items.length,
    items, edgePadding: 36, seed: 20260417, edges: ['left'], edgeSpan: 0.42 })
  assert.ok(leftLayout.slots.length >= 3)
  assertNoOverlap(leftLayout.slots)
  assertUniqueAndAspectPreserved(leftLayout.slots, items)

  const leftRows = groupRows(leftLayout.slots)
  assert.ok(leftRows.length >= 3, `expected >=3 rows, got ${leftRows.length}`)
  for (const row of leftRows) {
    assert.equal(row[0].x, leftLayout.safeBounds.minX, 'every left-edge row must flush to safeBounds.minX')
  }
  const leftWidths = leftRows.map((row) => Math.max(...row.map((s) => s.x + s.width)) - leftLayout.safeBounds.minX)
  const leftMid = leftWidths[Math.floor(leftWidths.length / 2)]
  assert.ok(leftWidths[0] > leftMid, `top row width ${leftWidths[0]} should exceed middle ${leftMid}`)
  assert.ok(leftWidths[leftWidths.length - 1] > leftMid, `bottom row width ${leftWidths[leftWidths.length - 1]} should exceed middle ${leftMid}`)

  const rightLayout = computeFreeRectPackLayout({ containerWidth: 1520, containerHeight: 776, itemCount: items.length,
    items, edgePadding: 36, seed: 20260417, edges: ['right'], edgeSpan: 0.42 })
  assertNoOverlap(rightLayout.slots)
  assertUniqueAndAspectPreserved(rightLayout.slots, items)
  const rightRows = groupRows(rightLayout.slots)
  assert.ok(rightRows.length >= 3)
  for (const row of rightRows) {
    const rightEdge = Math.max(...row.map((s) => s.x + s.width))
    assert.equal(rightEdge, rightLayout.safeBounds.maxX, 'every right-edge row must flush to safeBounds.maxX')
  }
  const rightWidths = rightRows.map((row) => rightLayout.safeBounds.maxX - Math.min(...row.map((s) => s.x)))
  const rightMid = rightWidths[Math.floor(rightWidths.length / 2)]
  assert.ok(rightWidths[0] > rightMid, `top row width ${rightWidths[0]} should exceed middle ${rightMid}`)
  assert.ok(rightWidths[rightWidths.length - 1] > rightMid, `bottom row width ${rightWidths[rightWidths.length - 1]} should exceed middle ${rightMid}`)
})

test('top and bottom layouts align outer edge strictly and form concave curve (corners taller than middle)', () => {
  const items = makeMixedWorks(36)
  const topLayout = computeFreeRectPackLayout({ containerWidth: 1520, containerHeight: 776, itemCount: items.length,
    items, edgePadding: 36, seed: 20260417, edges: ['top'], edgeSpan: 0.42 })
  assertNoOverlap(topLayout.slots)
  assertUniqueAndAspectPreserved(topLayout.slots, items)
  const topCols = groupCols(topLayout.slots)
  assert.ok(topCols.length >= 3, `expected >=3 cols, got ${topCols.length}`)
  for (const col of topCols) {
    assert.equal(col[0].y, topLayout.safeBounds.minY, 'every top-edge col must flush to safeBounds.minY')
  }
  const topHeights = topCols.map((col) => Math.max(...col.map((s) => s.y + s.height)) - topLayout.safeBounds.minY)
  const topMid = topHeights[Math.floor(topHeights.length / 2)]
  assert.ok(topHeights[0] > topMid, `left col height ${topHeights[0]} should exceed middle ${topMid}`)
  assert.ok(topHeights[topHeights.length - 1] > topMid, `right col height ${topHeights[topHeights.length - 1]} should exceed middle ${topMid}`)

  const bottomLayout = computeFreeRectPackLayout({ containerWidth: 1520, containerHeight: 776, itemCount: items.length,
    items, edgePadding: 36, seed: 20260417, edges: ['bottom'], edgeSpan: 0.42 })
  assertNoOverlap(bottomLayout.slots)
  assertUniqueAndAspectPreserved(bottomLayout.slots, items)
  const botCols = groupCols(bottomLayout.slots)
  assert.ok(botCols.length >= 3)
  for (const col of botCols) {
    const botEdge = Math.max(...col.map((s) => s.y + s.height))
    assert.equal(botEdge, bottomLayout.safeBounds.maxY, 'every bottom-edge col must flush to safeBounds.maxY')
  }
  const botHeights = botCols.map((col) => bottomLayout.safeBounds.maxY - Math.min(...col.map((s) => s.y)))
  const botMid = botHeights[Math.floor(botHeights.length / 2)]
  assert.ok(botHeights[0] > botMid, `left col height ${botHeights[0]} should exceed middle ${botMid}`)
  assert.ok(botHeights[botHeights.length - 1] > botMid, `right col height ${botHeights[botHeights.length - 1]} should exceed middle ${botMid}`)
})

test('split, opposite, corner, 3-edge, and 4-edge combinations leave center clear with zero overlaps or duplicates', () => {
  const items = makeMixedWorks(48)
  const combos: HomeFavoritesEdge[][] = [['left', 'right'], ['top', 'bottom'], ['top', 'left'], ['top', 'right'],
    ['bottom', 'left'], ['bottom', 'right'], ['top', 'left', 'right'], ['bottom', 'left', 'right'],
    ['top', 'bottom', 'left'], ['top', 'bottom', 'right'], ['top', 'bottom', 'left', 'right']]
  for (const edges of combos) {
    const res = computeFreeRectPackLayout({ containerWidth: 1520, containerHeight: 776, itemCount: items.length,
      items, edgePadding: 36, seed: 20260417, edges, edgeSpan: 0.42 })
    assert.ok(res.slots.length >= 2, `edges=${edges.join('+')} should produce slots`)
    assertNoOverlap(res.slots)
    assertUniqueAndAspectPreserved(res.slots, items)
    for (const s of res.slots) {
      assert.ok(s.x >= res.safeBounds.minX && s.y >= res.safeBounds.minY)
      assert.ok(s.x + s.width <= res.safeBounds.maxX && s.y + s.height <= res.safeBounds.maxY)
    }
  }

  // 双侧避中即使将滑块拉满 0.65，也必须保留清晰的中央通道
  const maxSplit = computeFreeRectPackLayout({ containerWidth: 1520, containerHeight: 776, itemCount: items.length,
    items, edgePadding: 36, seed: 20260417, edges: ['left', 'right'], edgeSpan: 0.65 })
  const midX = (maxSplit.safeBounds.minX + maxSplit.safeBounds.maxX) / 2
  for (const s of maxSplit.slots) {
    assert.ok(s.x + s.width < midX - 20 || s.x > midX + 20, `split wing intruded into center corridor: ${JSON.stringify(s)}`)
  }
})

test('edge-anchored layout handles empty, tiny pools, tiny containers, and deterministic output', () => {
  const empty = computeFreeRectPackLayout({ containerWidth: 1520, containerHeight: 776, itemCount: 0, items: [],
    edges: ['left'], edgeSpan: 0.42 })
  assert.equal(empty.slots.length, 0)

  const one = makeMixedWorks(1)
  const single = computeFreeRectPackLayout({ containerWidth: 1520, containerHeight: 776, itemCount: 1, items: one,
    edges: ['left'], edgeSpan: 0.42 })
  assert.equal(single.slots.length, 1)
  assert.equal(single.slots[0].x, single.safeBounds.minX)
  assertUniqueAndAspectPreserved(single.slots, one)

  const tinyItems = makeMixedWorks(8)
  const tiny = computeFreeRectPackLayout({ containerWidth: 260, containerHeight: 180, itemCount: tinyItems.length,
    items: tinyItems, edgePadding: 8, edges: ['top', 'bottom', 'left', 'right'], edgeSpan: 0.42 })
  assertNoOverlap(tiny.slots)

  const many = makeMixedWorks(24)
  const a = computeFreeRectPackLayout({ containerWidth: 1520, containerHeight: 776, itemCount: many.length,
    items: many, edges: ['left', 'right'], edgeSpan: 0.42, seed: 99 })
  const b = computeFreeRectPackLayout({ containerWidth: 1520, containerHeight: 776, itemCount: many.length,
    items: many, edges: ['left', 'right'], edgeSpan: 0.42, seed: 99 })
  assert.deepEqual(a.slots, b.slots)
})

test('edge-anchored layouts enforce minimum thumbnail short side even in narrow wings or max span', () => {
  const items = makeMixedWorks(48)
  const combos: HomeFavoritesEdge[][] = [['left'], ['right'], ['top'], ['bottom'], ['left', 'right'], ['top', 'bottom'],
    ['top', 'left'], ['top', 'left', 'right'], ['top', 'bottom', 'left'], ['top', 'bottom', 'left', 'right']]
  for (const span of [0.25, 0.42, 0.65]) {
    for (const edges of combos) {
      const res = computeFreeRectPackLayout({ containerWidth: 1920, containerHeight: 1000, itemCount: items.length,
        items, edgePadding: 36, seed: 20260417, edges, edgeSpan: span })
      assert.ok(res.slots.length >= 2, `edges=${edges.join('+')} span=${span} should render cards`)
      assertNoOverlap(res.slots)
      assertUniqueAndAspectPreserved(res.slots, items)
      for (const s of res.slots) {
        const minSide = Math.min(s.width, s.height)
        assert.ok(minSide >= 120, `thumbnail too small (${s.width}x${s.height}) for edges=${edges.join('+')} span=${span}`)
      }
    }
  }
})
