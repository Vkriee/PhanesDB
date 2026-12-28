// @role: 主页收藏拼图取消收藏重装箱与替补保比例回归单测
import test from 'node:test'
import assert from 'node:assert/strict'
import type { WorkItem } from '../../../types/media.ts'
import {
  computeAspectMismatch,
  computeFreeRectPackLayout,
  createSeededRng,
  DEFAULT_MAX_REPLACEMENT_MISMATCH,
  findBestReplacementWork,
  resolveSafeAspectRatio,
  workIdentityKey,
  type PackedRectSlot,
} from '../freeRectPackCore.ts'
import { createMosaicShuffleController, type MosaicTimerApi } from '../mosaicShuffleCore.ts'

function makeItem(id: number, cover_width: number, cover_height: number): WorkItem {
  return {
    id,
    source: 'twitter',
    work_id: `w_${id}`,
    creator_id: 1,
    title: `Work ${id}`,
    content_text: '',
    is_favorite: true,
    published_at: 1700000000 + id,
    media_count: 1,
    has_video: false,
    cover_rel_path: `covers/${id}.jpg`,
    cover_type: 'image',
    cover_width,
    cover_height,
    cover_duration_ms: 0,
    tags: [],
    author_handle: 'tester',
    author_name: 'Tester',
    like_count: 0,
    retweet_count: 0,
    view_count: 0,
  }
}

function makeRect(
  slotId: string,
  index: number,
  x: number,
  y: number,
  width: number,
  height: number,
  preferredItemKey?: string,
): PackedRectSlot {
  return {
    slotId,
    index,
    x,
    y,
    width,
    height,
    aspect: width / height,
    area: width * height,
    ...(preferredItemKey ? { preferredItemKey } : {}),
  }
}

function makeFakeTimers() {
  let nextId = 1
  const queue = new Map<number, () => void>()
  const api: MosaicTimerApi = {
    setTimeout(fn) {
      const id = nextId++
      queue.set(id, fn)
      return id
    },
    clearTimeout(handle) {
      if (typeof handle === 'number') queue.delete(handle)
    },
  }
  return { api, pendingCount: () => queue.size }
}

test('unfavoriting from mixed 10-11 item pool and repacking preserves aspect ratio (mismatch <= 0.18) across all slots', () => {
  const timers = makeFakeTimers()
  const mixedAspects: Array<[number, number]> = [
    [900, 1600],
    [1600, 900],
    [1200, 1200],
    [720, 1440],
    [1800, 1000],
    [1000, 1400],
    [1400, 1000],
    [800, 1200],
    [1600, 1200],
    [600, 1200],
    [1920, 1080],
  ]
  const pool = mixedAspects.map(([w, h], i) => makeItem(i + 1, w, h))
  const controller = createMosaicShuffleController({
    timers: timers.api,
    now: () => 0,
    random: createSeededRng(42),
    resolveThumbUrl: (w) => `/thumb/${w.source}/${w.id}`,
  })
  const pack = (items: ReadonlyArray<WorkItem>) =>
    computeFreeRectPackLayout({
      containerWidth: 1440,
      containerHeight: 820,
      itemCount: items.length,
      items,
      edgePadding: 36,
      seed: 20260417,
    })

  const initialLayout = pack(pool)
  controller.syncLayout(initialLayout.slots, pool)

  for (let removeIdx = 0; removeIdx < pool.length; removeIdx++) {
    const reduced = pool.filter((_, idx) => idx !== removeIdx)
    const nextLayout = pack(reduced)
    controller.syncLayout(nextLayout.slots, reduced)
    const metaById = new Map(nextLayout.slots.map((s) => [s.slotId, s]))
    const current = controller.getSlots()
    assert.equal(current.length, nextLayout.slots.length)
    assert.equal(new Set(current.map((s) => s.itemKey)).size, current.length)
    for (const s of current) {
      const mismatch = computeAspectMismatch(metaById.get(s.slotId)!.aspect, resolveSafeAspectRatio(s.work))
      assert.ok(mismatch <= 0.18, `removeIdx=${removeIdx}, ${s.slotId} mismatch=${mismatch.toFixed(4)} > 0.18`)
    }
    controller.syncLayout(initialLayout.slots, pool)
  }

  controller.dispose()
  assert.equal(timers.pendingCount(), 0)
})

test('syncLayout preserves aspect ratio when container resize reorders mosaic-slot indices and prioritizes preferredItemKey', () => {
  const timers = makeFakeTimers()
  const portrait = makeItem(1, 800, 1600)
  const landscape = makeItem(2, 1800, 900)
  const square = makeItem(3, 1200, 1200)
  const pool = [portrait, landscape, square]
  const controller = createMosaicShuffleController({
    timers: timers.api,
    now: () => 0,
    random: createSeededRng(7),
    resolveThumbUrl: (w) => `/thumb/${w.source}/${w.id}`,
  })

  const assertSlotsMatch = (slots: ReadonlyArray<PackedRectSlot>) => {
    const metaById = new Map(slots.map((s) => [s.slotId, s]))
    for (const s of controller.getSlots()) {
      assert.ok(computeAspectMismatch(metaById.get(s.slotId)!.aspect, resolveSafeAspectRatio(s.work)) <= 0.18)
    }
  }

  controller.syncLayout(
    [
      makeRect('mosaic-slot-0', 0, 0, 0, 150, 300, workIdentityKey(portrait)),
      makeRect('mosaic-slot-1', 1, 160, 0, 320, 160, workIdentityKey(landscape)),
      makeRect('mosaic-slot-2', 2, 490, 0, 200, 200, workIdentityKey(square)),
    ],
    pool,
  )
  assert.equal(controller.getSlots().find((s) => s.slotId === 'mosaic-slot-0')?.itemKey, workIdentityKey(portrait))

  // resize 后 slot-0 与 slot-1 坐标/比例互换，优先按 preferredItemKey 复用且严格保比例
  const swapped: PackedRectSlot[] = [
    makeRect('mosaic-slot-0', 0, 0, 0, 320, 160, workIdentityKey(landscape)),
    makeRect('mosaic-slot-1', 1, 330, 0, 150, 300, workIdentityKey(portrait)),
    makeRect('mosaic-slot-2', 2, 490, 0, 200, 200, workIdentityKey(square)),
  ]
  controller.syncLayout(swapped, pool)
  assertSlotsMatch(swapped)
  assert.equal(controller.getSlots().find((s) => s.slotId === 'mosaic-slot-0')?.itemKey, workIdentityKey(landscape))
  assert.equal(controller.getSlots().find((s) => s.slotId === 'mosaic-slot-1')?.itemKey, workIdentityKey(portrait))

  // 无 preferredItemKey 时，第二轮旧 slotId 保底同样拒绝跨比例保留
  const noPref: PackedRectSlot[] = [
    makeRect('mosaic-slot-0', 0, 0, 0, 150, 300),
    makeRect('mosaic-slot-1', 1, 160, 0, 320, 160),
    makeRect('mosaic-slot-2', 2, 490, 0, 200, 200),
  ]
  controller.syncLayout(noPref, pool)
  assertSlotsMatch(noPref)

  // 多尺寸真实 resize 压力测试（11 张混排）
  const sizes: Array<[number, number]> = [[800, 1600], [1800, 900], [1200, 1200], [720, 1400], [1600, 1000], [960, 1400], [1400, 1050], [900, 1600], [1920, 1080], [750, 1500], [1100, 1100]]
  const mixed = sizes.map(([w, h], i) => makeItem(100 + i, w, h))
  for (const [w, h] of [[1920, 900], [1280, 720], [900, 900], [560, 900]] as const) {
    const layout = computeFreeRectPackLayout({ containerWidth: w, containerHeight: h, itemCount: mixed.length, items: mixed, seed: 2026 })
    controller.syncLayout(layout.slots, mixed)
    assertSlotsMatch(layout.slots)
  }

  controller.dispose()
  assert.equal(timers.pendingCount(), 0)
})

test('findBestReplacementWork rejects extreme mismatch and large-pool syncCandidates signals needsRelayout without distorting slots', () => {
  assert.equal(DEFAULT_MAX_REPLACEMENT_MISMATCH, 0.22)
  const tallWork = makeItem(1, 800, 1600)
  const widePool = Array.from({ length: 30 }, (_, i) => makeItem(i + 2, 1800, 900))

  // 离屏仅有横图（aspect=2.0），为竖槽（aspect=0.5）寻找替代品必须返回 null
  assert.equal(findBestReplacementWork(0.5, widePool, new Set(), undefined, createSeededRng(1)), null)
  assert.ok(findBestReplacementWork(0.5, widePool, new Set(), undefined, createSeededRng(1), 8, 2.0))

  const timers = makeFakeTimers()
  const largePool = [tallWork, ...widePool]
  const tallKey = workIdentityKey(tallWork)
  const initialSlots: PackedRectSlot[] = [
    makeRect('mosaic-slot-0', 0, 0, 0, 160, 320, tallKey),
    ...widePool.slice(0, 5).map((w, i) =>
      makeRect(`mosaic-slot-${i + 1}`, i + 1, 170 + (i % 3) * 330, Math.floor(i / 3) * 170, 320, 160, workIdentityKey(w)),
    ),
  ]
  const controller = createMosaicShuffleController({
    timers: timers.api,
    now: () => 0,
    random: createSeededRng(55),
    resolveThumbUrl: (w) => `/thumb/${w.source}/${w.id}`,
  })
  controller.syncLayout(initialSlots, largePool)
  const tallSlot = controller.getSlots().find((s) => s.itemKey === tallKey)
  assert.ok(tallSlot)

  // 移除唯一竖图：大池 syncCandidates 必须返回 needsRelayout=true 且拒绝跨比例硬塞横图
  const res = controller.syncCandidates(widePool)
  assert.equal(res.needsRelayout, true)
  assert.equal(controller.getSlots().find((s) => s.slotId === tallSlot!.slotId)?.itemKey, tallKey)

  // 上层响应 needsRelayout 后刷新装箱并 syncLayout，全部槽位严格保比例
  const relayout = computeFreeRectPackLayout({ containerWidth: 1440, containerHeight: 820, itemCount: widePool.length, items: widePool, seed: 55 })
  controller.syncLayout(relayout.slots, widePool)
  const metaMap = new Map(relayout.slots.map((s) => [s.slotId, s]))
  for (const s of controller.getSlots()) {
    assert.notEqual(s.itemKey, tallKey)
    assert.ok(computeAspectMismatch(metaMap.get(s.slotId)!.aspect, resolveSafeAspectRatio(s.work)) <= 0.18)
  }

  controller.dispose()
  assert.equal(timers.pendingCount(), 0)
})
