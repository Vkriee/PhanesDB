// @role: 主页自由矩形装箱算法与定时随机淡化轮播状态机单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import type { WorkItem } from '../../../types/media.ts'
import {
  assignWorksToPackedSlots,
  computeAspectMismatch,
  computeFreeRectPackLayout,
  createSeededRng,
  dedupeWorksByIdentity,
  DEFAULT_MOSAIC_EDGE_PADDING,
  findBestReplacementWork,
  resolveSafeAspectRatio,
  workIdentityKey,
  type PackedRectSlot,
} from '../freeRectPackCore.ts'
import {
  buildTinyFallbackCluster,
} from '../freeRectPackCluster.ts'
import {
  createMosaicShuffleController,
  SHUFFLE_MAX_BATCH,
  SHUFFLE_MAX_INTERVAL_MS,
  SHUFFLE_MIN_BATCH,
  SHUFFLE_MIN_INTERVAL_MS,
  type MosaicSlotState,
  type MosaicTimerApi,
} from '../mosaicShuffleCore.ts'

function makeWork(
  id: number,
  overrides: Partial<WorkItem> = {},
): WorkItem {
  const aspects: Array<[number, number]> = [
    [1600, 900],
    [900, 1600],
    [1200, 1200],
    [1400, 1000],
    [800, 1200],
    [1920, 1080],
  ]
  const [w, h] = aspects[id % aspects.length]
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
    cover_width: w,
    cover_height: h,
    cover_duration_ms: 0,
    tags: [],
    author_handle: 'tester',
    author_name: 'Tester',
    like_count: 0,
    retweet_count: 0,
    view_count: 0,
    ...overrides,
  }
}

function makeFakeTimers() {
  let nextId = 1
  let nowMs = 0
  const queue = new Map<number, { fn: () => void; at: number }>()

  const api: MosaicTimerApi = {
    setTimeout(fn, delayMs) {
      const id = nextId++
      queue.set(id, { fn, at: nowMs + Math.max(0, delayMs) })
      return id
    },
    clearTimeout(handle) {
      if (typeof handle === 'number') {
        queue.delete(handle)
      }
    },
  }

  function advanceBy(ms: number): void {
    const target = nowMs + ms
    let guard = 10_000
    while (guard-- > 0) {
      let earliestId: number | null = null
      let earliestAt = Number.POSITIVE_INFINITY
      for (const [id, entry] of queue.entries()) {
        if (entry.at < earliestAt) {
          earliestAt = entry.at
          earliestId = id
        }
      }
      if (earliestId === null || earliestAt > target) break
      const entry = queue.get(earliestId)!
      queue.delete(earliestId)
      nowMs = entry.at
      entry.fn()
    }
    nowMs = target
  }

  return {
    api,
    now: () => nowMs,
    pendingCount: () => queue.size,
    advanceBy,
  }
}

async function flushMicrotasks(): Promise<void> {
  await Promise.resolve()
  await Promise.resolve()
  await Promise.resolve()
}

function assertNoOverlap(slots: ReadonlyArray<PackedRectSlot>, minGapX = 0, minGapY = 0): void {
  for (let i = 0; i < slots.length; i++) {
    const a = slots[i]
    for (let j = i + 1; j < slots.length; j++) {
      const b = slots[j]
      const separatedX = a.x + a.width + minGapX <= b.x || b.x + b.width + minGapX <= a.x
      const separatedY = a.y + a.height + minGapY <= b.y || b.y + b.height + minGapY <= a.y
      assert.ok(
        separatedX || separatedY,
        `Slots ${a.slotId} (${a.x},${a.y},${a.width}x${a.height}) and ${b.slotId} (${b.x},${b.y},${b.width}x${b.height}) overlap`,
      )
    }
  }
}

function assertClusterConnected(
  slots: ReadonlyArray<PackedRectSlot>,
  gapX: number,
  gapY: number,
): void {
  if (slots.length <= 1) return
  const tol = 2
  const touches = (a: PackedRectSlot, b: PackedRectSlot): boolean => {
    const overlapY = Math.min(a.y + a.height, b.y + b.height) - Math.max(a.y, b.y)
    const overlapX = Math.min(a.x + a.width, b.x + b.width) - Math.max(a.x, b.x)
    const sideX =
      Math.abs(a.x + a.width + gapX - b.x) <= tol ||
      Math.abs(b.x + b.width + gapX - a.x) <= tol
    const sideY =
      Math.abs(a.y + a.height + gapY - b.y) <= tol ||
      Math.abs(b.y + b.height + gapY - a.y) <= tol
    return (sideX && overlapY > 0) || (sideY && overlapX > 0)
  }

  const visited = new Set<number>([0])
  const queue = [0]
  while (queue.length > 0) {
    const cur = queue.shift()!
    for (let i = 0; i < slots.length; i++) {
      if (visited.has(i)) continue
      if (touches(slots[cur], slots[i])) {
        visited.add(i)
        queue.push(i)
      }
    }
  }
  assert.equal(
    visited.size,
    slots.length,
    `expected single tight connected cluster with no islands (${visited.size}/${slots.length})`,
  )
}

test('computeFreeRectPackLayout produces centered tight organic cluster with zero overlap and no islands', () => {
  const configs = [
    { containerWidth: 1440, containerHeight: 720, gapX: 10, gapY: 10, edgePadding: 36 },
    { containerWidth: 1920, containerHeight: 900, gapX: 12, gapY: 12, edgePadding: 48 },
    { containerWidth: 900, containerHeight: 900, gapX: 0, gapY: 0, edgePadding: 0 },
    { containerWidth: 480, containerHeight: 820, gapX: 8, gapY: 8, edgePadding: 20 },
  ]

  for (const cfg of configs) {
    const res = computeFreeRectPackLayout({ ...cfg, itemCount: 50, seed: 42 })
    assert.ok(res.slots.length >= 6 && res.slots.length <= 18, `unexpected slot count: ${res.slots.length}`)
    assertNoOverlap(res.slots, cfg.gapX, cfg.gapY)
    assertClusterConnected(res.slots, cfg.gapX, cfg.gapY)

    let sumArea = 0
    for (const s of res.slots) {
      assert.ok(s.width > 0 && s.height > 0)
      assert.ok(s.x >= cfg.edgePadding, `${s.slotId}.x=${s.x} < edgePadding=${cfg.edgePadding}`)
      assert.ok(s.y >= cfg.edgePadding, `${s.slotId}.y=${s.y} < edgePadding=${cfg.edgePadding}`)
      assert.ok(s.x + s.width <= cfg.containerWidth - cfg.edgePadding)
      assert.ok(s.y + s.height <= cfg.containerHeight - cfg.edgePadding)
      sumArea += s.area
    }

    // 居中校验：聚簇中心应紧贴安全区中心（允许舍入误差 <= 2px）
    const safeCx = (res.safeBounds.minX + res.safeBounds.maxX) / 2
    const safeCy = (res.safeBounds.minY + res.safeBounds.maxY) / 2
    const clusterCx = (res.clusterBounds.minX + res.clusterBounds.maxX) / 2
    const clusterCy = (res.clusterBounds.minY + res.clusterBounds.maxY) / 2
    assert.ok(Math.abs(clusterCx - safeCx) <= 2, `cluster not horizontally centered: ${clusterCx} vs ${safeCx}`)
    assert.ok(Math.abs(clusterCy - safeCy) <= 2, `cluster not vertically centered: ${clusterCy} vs ${safeCy}`)

    // 紧密度校验：聚簇外接框内部填充率高（无大块空洞）
    const bboxArea = Math.max(1, res.clusterBounds.width * res.clusterBounds.height)
    const minFill = cfg.gapX === 0 && cfg.gapY === 0 ? 0.65 : 0.6
    assert.ok(
      sumArea / bboxArea >= minFill,
      `cluster internal fill ratio too low: ${(sumArea / bboxArea).toFixed(3)} < ${minFill}`,
    )
  }
})

test('computeFreeRectPackLayout respects adjustable edgePadding (0 vs 48 vs 120) and resizes cluster accordingly', () => {
  const items = Array.from({ length: 40 }, (_, i) => makeWork(i + 1))
  const r0 = computeFreeRectPackLayout({ containerWidth: 1440, containerHeight: 820, itemCount: items.length, items, edgePadding: 0, seed: 2026 })
  const r48 = computeFreeRectPackLayout({ containerWidth: 1440, containerHeight: 820, itemCount: items.length, items, edgePadding: 48, seed: 2026 })
  const r120 = computeFreeRectPackLayout({ containerWidth: 1440, containerHeight: 820, itemCount: items.length, items, edgePadding: 120, seed: 2026 })

  for (const [pad, res] of [[0, r0], [48, r48], [120, r120]] as const) {
    assertNoOverlap(res.slots, 10, 10)
    assert.equal(res.safeBounds.minX, pad)
    assert.equal(res.safeBounds.minY, pad)
    assert.equal(res.safeBounds.maxX, 1440 - pad)
    assert.equal(res.safeBounds.maxY, 820 - pad)
    for (const s of res.slots) {
      assert.ok(s.x >= pad && s.y >= pad)
      assert.ok(s.x + s.width <= 1440 - pad && s.y + s.height <= 820 - pad)
    }
  }

  // 边距增大时，安全区与聚簇尺寸应单调收敛
  assert.ok(r0.clusterBounds.width > r48.clusterBounds.width)
  assert.ok(r48.clusterBounds.width > r120.clusterBounds.width)
  assert.ok(r0.clusterBounds.height >= r48.clusterBounds.height)
  assert.ok(r48.clusterBounds.height > r120.clusterBounds.height)
  assert.equal(DEFAULT_MOSAIC_EDGE_PADDING, 36)
})

test('computeFreeRectPackLayout preserves natural aspect ratios of provided works with minimal mismatch', () => {
  const items = Array.from({ length: 30 }, (_, i) =>
    makeWork(i + 1, {
      cover_width: [1920, 720, 1200, 1600, 800, 1000][i % 6],
      cover_height: [1080, 1560, 1200, 1000, 1300, 1500][i % 6],
    }),
  )
  const res = computeFreeRectPackLayout({
    containerWidth: 1440,
    containerHeight: 820,
    itemCount: items.length,
    items,
    edgePadding: 36,
    seed: 99,
  })
  const assigned = assignWorksToPackedSlots(res.slots, items, undefined, 99)
  assert.equal(assigned.size, res.slots.length)
  assert.equal(new Set(Array.from(assigned.values()).map((w) => workIdentityKey(w))).size, res.slots.length)

  let maxMismatch = 0
  let sumMismatch = 0
  for (const s of res.slots) {
    const work = assigned.get(s.slotId)!
    const mismatch = computeAspectMismatch(s.aspect, resolveSafeAspectRatio(work))
    maxMismatch = Math.max(maxMismatch, mismatch)
    sumMismatch += mismatch
  }
  const avgMismatch = sumMismatch / res.slots.length
  assert.ok(avgMismatch < 0.05, `avg aspect mismatch should be tiny, got ${avgMismatch.toFixed(4)}`)
  assert.ok(maxMismatch < 0.12, `max aspect mismatch should be tiny, got ${maxMismatch.toFixed(4)}`)
})

test('computeFreeRectPackLayout is deterministic for identical seed and degrades safely for tiny/empty inputs', () => {
  const a = computeFreeRectPackLayout({ containerWidth: 1280, containerHeight: 640, itemCount: 40, seed: 777 })
  const b = computeFreeRectPackLayout({ containerWidth: 1280, containerHeight: 640, itemCount: 40, seed: 777 })
  assert.deepEqual(a.slots, b.slots)

  assert.equal(computeFreeRectPackLayout({ containerWidth: 0, containerHeight: 600, itemCount: 10 }).slots.length, 0)
  assert.equal(computeFreeRectPackLayout({ containerWidth: 800, containerHeight: 0, itemCount: 10 }).slots.length, 0)
  assert.equal(computeFreeRectPackLayout({ containerWidth: 800, containerHeight: 600, itemCount: 0 }).slots.length, 0)

  // 极小容器应安全降级，不越界、不产生负尺寸
  const tiny = computeFreeRectPackLayout({
    containerWidth: 96,
    containerHeight: 72,
    itemCount: 20,
    paddingLeft: 97,
    paddingRight: 97,
    paddingTop: 40,
    paddingBottom: 40,
    gapX: 16,
    gapY: 16,
  })
  assert.ok(tiny.slots.length >= 1)
  assertNoOverlap(tiny.slots)
  for (const s of tiny.slots) {
    assert.ok(s.width > 0 && s.height > 0)
    assert.ok(s.x >= 0 && s.y >= 0)
    assert.ok(s.x + s.width <= 96 && s.y + s.height <= 72)
  }

  // 仅 2 张作品时槽位数不超过 2
  const few = computeFreeRectPackLayout({ containerWidth: 1280, containerHeight: 640, itemCount: 2 })
  assert.equal(few.slots.length, 2)
  assertNoOverlap(few.slots)
})

test('assignWorksToPackedSlots and findBestReplacementWork dedupe by (source, work_id) and match aspect ratios', () => {
  const items: WorkItem[] = [
    makeWork(1, { source: 'twitter', work_id: 'same_id', cover_width: 1800, cover_height: 800 }),
    makeWork(2, { source: 'pixiv', work_id: 'same_id', cover_width: 800, cover_height: 1800 }),
    makeWork(3, { source: 'twitter', work_id: 'same_id', cover_width: 1000, cover_height: 1000 }), // 重复联合键
  ]
  const deduped = dedupeWorksByIdentity(items)
  assert.equal(deduped.length, 2)
  assert.notEqual(workIdentityKey(deduped[0]), workIdentityKey(deduped[1]))

  const slots: PackedRectSlot[] = [
    { slotId: 'wide', index: 0, x: 0, y: 0, width: 400, height: 180, aspect: 400 / 180, area: 72000 },
    { slotId: 'tall', index: 1, x: 412, y: 0, width: 180, height: 400, aspect: 180 / 400, area: 72000 },
  ]
  const assigned = assignWorksToPackedSlots(slots, items, undefined, 1)
  assert.equal(assigned.get('wide')?.source, 'twitter')
  assert.equal(assigned.get('tall')?.source, 'pixiv')
  assert.ok(computeAspectMismatch(2, 2) < computeAspectMismatch(2, 0.5))

  const excluded = new Set([workIdentityKey(items[0])])
  const picked = findBestReplacementWork(0.5, items, excluded, undefined, createSeededRng(9), 1)
  assert.ok(picked)
  assert.equal(picked.source, 'pixiv')
})

test('mosaicShuffleController schedules strictly within [10000, 15000]ms and swaps [3, 5] unique works per tick', async () => {
  const timers = makeFakeTimers()
  const samples = [0, 0.999999, 0.5, 0.2, 0.8]
  let sampleIdx = 0
  const rng = () => samples[sampleIdx++ % samples.length]

  const layout = computeFreeRectPackLayout({ containerWidth: 1440, containerHeight: 720, itemCount: 40, seed: 101 })
  const items = Array.from({ length: 40 }, (_, i) =>
    makeWork(i + 1, {
      source: i % 2 === 0 ? 'twitter' : 'pixiv',
      work_id: `shared_${Math.floor(i / 2)}`,
    }),
  )

  const changedSnapshots: Array<ReadonlyArray<MosaicSlotState>> = []
  const controller = createMosaicShuffleController({
    timers: timers.api,
    now: timers.now,
    random: rng,
    resolveThumbUrl: (w) => `/thumb/${w.source}/${w.work_id}`,
    preloadImage: async () => true,
    onChange: (s) => changedSnapshots.push(s),
  })

  controller.syncLayout(layout.slots, items)
  const initialSlots = controller.getSlots()
  assert.equal(initialSlots.length, layout.slots.length)
  assert.equal(new Set(initialSlots.map((s) => s.itemKey)).size, initialSlots.length)

  // 验证极端随机值下间隔严格落在 [10000, 15000]
  const firstDelay = controller.getNextDelayMs()
  assert.ok(firstDelay !== null)
  assert.ok(firstDelay >= SHUFFLE_MIN_INTERVAL_MS && firstDelay <= SHUFFLE_MAX_INTERVAL_MS)

  const beforeKeys = new Map(initialSlots.map((s) => [s.slotId, s.itemKey]))
  timers.advanceBy(firstDelay)
  await flushMicrotasks()

  // loading -> fading-out -> swap -> fading-in -> idle
  const mid = controller.getSlots()
  const transitioning = mid.filter((s) => s.phase === 'fading-out')
  assert.ok(
    transitioning.length >= SHUFFLE_MIN_BATCH && transitioning.length <= SHUFFLE_MAX_BATCH,
    `expected batch in [3, 5], got ${transitioning.length}`,
  )
  // loading / fading-out 期间旧图仍保持未篡改，防闪烁/白屏
  for (const s of transitioning) {
    assert.equal(s.itemKey, beforeKeys.get(s.slotId))
    assert.ok(s.pendingItemKey)
  }

  // 推进 fadeOut + fadeIn
  timers.advanceBy(1200)
  const after = controller.getSlots()
  assert.equal(new Set(after.map((s) => s.itemKey)).size, after.length, 'must have zero duplicate (source, work_id) on screen')
  let swappedCount = 0
  for (const s of after) {
    assert.equal(s.phase, 'idle')
    if (s.itemKey !== beforeKeys.get(s.slotId)) swappedCount++
  }
  assert.ok(
    swappedCount >= SHUFFLE_MIN_BATCH && swappedCount <= SHUFFLE_MAX_BATCH,
    `expected swapped count in [3, 5], got ${swappedCount}`,
  )

  const secondDelay = controller.getNextDelayMs()
  assert.ok(secondDelay !== null)
  assert.ok(secondDelay >= SHUFFLE_MIN_INTERVAL_MS && secondDelay <= SHUFFLE_MAX_INTERVAL_MS)
  assert.ok(changedSnapshots.length > 0)

  controller.dispose()
  assert.equal(timers.pendingCount(), 0)
})

test('mosaicShuffleController degrades safely for low item counts (0, 2, <= visible slots)', async () => {
  const timers = makeFakeTimers()
  const controller = createMosaicShuffleController({
    timers: timers.api,
    now: timers.now,
    random: createSeededRng(7),
    resolveThumbUrl: (w) => `/thumb/${w.source}/${w.id}`,
    preloadImage: async () => true,
  })

  // 0 张
  controller.syncLayout([], [])
  assert.equal(controller.getSlots().length, 0)
  assert.equal(controller.triggerNow(), 0)

  // 2 张（少于默认批次 3）
  const layout2 = computeFreeRectPackLayout({ containerWidth: 1200, containerHeight: 600, itemCount: 2 })
  const items2 = [makeWork(1), makeWork(2)]
  controller.syncLayout(layout2.slots, items2)
  assert.equal(controller.getSlots().length, 2)
  assert.equal(controller.triggerNow(), 0) // 无未在屏候选，安全跳过

  // 候选池恰好只多 1 张，只替换 1 张而非死循环凑 3 张
  const items3 = [makeWork(1), makeWork(2), makeWork(3)]
  controller.syncCandidates(items3)
  assert.equal(controller.triggerNow(), 1)
  await flushMicrotasks()
  timers.advanceBy(1500)
  const keys = controller.getSlots().map((s) => s.itemKey)
  assert.equal(new Set(keys).size, 2)

  controller.dispose()
  assert.equal(timers.pendingCount(), 0)
})

test('mosaicShuffleController pauses on paused/hidden/disabled and resets schedule without burst on resume', async () => {
  const timers = makeFakeTimers()
  const layout = computeFreeRectPackLayout({ containerWidth: 1280, containerHeight: 640, itemCount: 30, seed: 3 })
  const items = Array.from({ length: 30 }, (_, i) => makeWork(i + 1))

  const controller = createMosaicShuffleController({
    timers: timers.api,
    now: timers.now,
    random: createSeededRng(11),
    resolveThumbUrl: (w) => `/thumb/${w.source}/${w.id}`,
    preloadImage: async () => true,
  })

  controller.syncLayout(layout.slots, items)
  assert.ok(timers.pendingCount() === 1)

  // paused 暂停立即清定时器
  controller.setPaused(true)
  assert.equal(timers.pendingCount(), 0)
  assert.equal(controller.triggerNow(), 0)
  timers.advanceBy(60_000)
  assert.equal(controller.getSlots().every((s) => s.phase === 'idle'), true)

  // 恢复后安排完整新的一轮 [10000, 15000]ms，不瞬间连爆
  controller.setPaused(false)
  const resumedDelay = controller.getNextDelayMs()
  assert.ok(resumedDelay !== null && resumedDelay >= SHUFFLE_MIN_INTERVAL_MS && resumedDelay <= SHUFFLE_MAX_INTERVAL_MS)
  assert.equal(timers.pendingCount(), 1)

  // hidden 与 disabled 同样立即暂停
  controller.setHidden(true)
  assert.equal(timers.pendingCount(), 0)
  controller.setHidden(false)
  assert.equal(timers.pendingCount(), 1)

  controller.setEnabled(false)
  assert.equal(timers.pendingCount(), 0)
  controller.setEnabled(true)
  assert.equal(timers.pendingCount(), 1)

  // 正在 fading-out 时暂停会安全收敛回 idle，不卡在半透明态
  controller.triggerNow()
  await flushMicrotasks()
  assert.ok(controller.getSlots().some((s) => s.phase === 'fading-out'))
  controller.setPaused(true)
  assert.equal(controller.getSlots().every((s) => s.phase === 'idle' && s.pendingWork === null), true)
  assert.equal(timers.pendingCount(), 0)

  controller.dispose()
  assert.equal(timers.pendingCount(), 0)
})

test('mosaicShuffleController falls back gracefully on image load failures (false, throw, reject, timeout)', async () => {
  const timers = makeFakeTimers()
  const layout = computeFreeRectPackLayout({ containerWidth: 1280, containerHeight: 640, itemCount: 25, seed: 5 })
  const items = Array.from({ length: 25 }, (_, i) => makeWork(i + 1))

  let callIndex = 0
  const controller = createMosaicShuffleController({
    timers: timers.api,
    now: timers.now,
    random: createSeededRng(17),
    loadTimeoutMs: 1000,
    resolveThumbUrl: (w) => `/thumb/${w.source}/${w.id}`,
    preloadImage: () => {
      const mode = callIndex++ % 4
      if (mode === 0) return Promise.resolve(false)
      if (mode === 1) throw new Error('sync boom')
      if (mode === 2) return Promise.reject(new Error('network error'))
      return new Promise<boolean>(() => {}) // never resolves -> timeout
    },
  })

  controller.syncLayout(layout.slots, items)
  const initialKeys = new Map(controller.getSlots().map((s) => [s.slotId, s.itemKey]))

  const started = controller.triggerNow()
  assert.ok(started >= 3 && started <= 5)
  await flushMicrotasks()
  timers.advanceBy(1200)

  // 所有失败/超时的槽位都安全回退保留原图且 phase 回到 idle
  for (const slot of controller.getSlots()) {
    assert.equal(slot.itemKey, initialKeys.get(slot.slotId))
    assert.equal(slot.phase, 'idle')
    assert.equal(slot.pendingWork, null)
  }

  controller.dispose()
  assert.equal(timers.pendingCount(), 0)
})

test('mosaicShuffleController honors reducedMotion by swapping directly without fade timers', async () => {
  const timers = makeFakeTimers()
  const layout = computeFreeRectPackLayout({ containerWidth: 1280, containerHeight: 640, itemCount: 25, seed: 13 })
  const items = Array.from({ length: 25 }, (_, i) => makeWork(i + 1))

  const controller = createMosaicShuffleController({
    timers: timers.api,
    now: timers.now,
    random: createSeededRng(19),
    reducedMotion: () => true,
    resolveThumbUrl: (w) => `/thumb/${w.source}/${w.id}`,
    preloadImage: async () => true,
  })

  controller.syncLayout(layout.slots, items)
  const before = new Map(controller.getSlots().map((s) => [s.slotId, s.itemKey]))
  const started = controller.triggerNow()
  await flushMicrotasks()

  assert.ok(started >= 3 && started <= 5)
  let swapped = 0
  for (const s of controller.getSlots()) {
    assert.equal(s.phase, 'idle')
    if (s.itemKey !== before.get(s.slotId)) swapped++
  }
  assert.equal(swapped, started)
  controller.dispose()
})

test('computeFreeRectPackLayout never collapses into a single row for portrait, landscape, or wide mixed seeds', () => {
  const mk = (n: number, base: number, ws: number[], hs: number[]) =>
    Array.from({ length: n }, (_, i) => makeWork(base + i, { cover_width: ws[i % ws.length], cover_height: hs[i % hs.length] }))
  const portrait = mk(60, 1, [800, 900, 720, 1000, 850, 600], [1400, 1600, 1280, 1500, 1200, 1200])
  const landscape = mk(60, 101, [1600, 1920, 1400, 1280], [900, 1080, 1000, 720])
  const mixed = mk(60, 201, [1600, 900, 1200, 800, 700, 1000], [900, 1600, 1200, 1400, 1200, 1500])

  const cases = [
    ...Array.from({ length: 10 }, (_, seed) => ({ label: `portrait-${seed}`, items: portrait, w: 1920, h: 840, gap: 10, pad: 36, seed })),
    ...Array.from({ length: 6 }, (_, seed) => ({ label: `landscape-${seed}`, items: landscape, w: 1920, h: 840, gap: 10, pad: 36, seed })),
    ...[51, 60, 66, 75, 129].map((seed) => ({ label: `mixed-${seed}`, items: mixed, w: 1920, h: 840, gap: 10, pad: 36, seed })),
    { label: 'mixed-wide-gap', items: mixed, w: 1920, h: 900, gap: 24, pad: 100, seed: 2 },
  ]
  for (const tc of cases) {
    const res = computeFreeRectPackLayout({ containerWidth: tc.w, containerHeight: tc.h, itemCount: tc.items.length, items: tc.items, gapX: tc.gap, gapY: tc.gap, edgePadding: tc.pad, seed: tc.seed })
    assert.ok(res.slots.length >= 6, `${tc.label}: expected >= 6 slots`)
    assertNoOverlap(res.slots, tc.gap, tc.gap)
    assertClusterConnected(res.slots, tc.gap, tc.gap)
    const aspect = res.clusterBounds.width / Math.max(1, res.clusterBounds.height)
    assert.ok(aspect >= 0.55 && aspect <= 1.95, `${tc.label}: collapsed aspect ${aspect.toFixed(2)}`)
    const rows = new Set(res.slots.map((s) => Math.round((s.y + s.height / 2) / 30)))
    assert.ok(rows.size >= 2, `${tc.label}: expected multi-row, got ${rows.size}`)
  }
  const fallback = buildTinyFallbackCluster(Array.from({ length: 16 }, () => ({ aspect: 0.65, weight: 1 })), { left: 36, top: 36, right: 1884, bottom: 804, width: 1848, height: 768 }, 10, 10)
  assert.ok(new Set(fallback.map((r) => r.y)).size >= 2, 'fallback must wrap into multiple rows')
})

test('mosaicShuffleController skips hovered slots, keeps timer running when all hovered, guards async preload, and resumes after unlock', async () => {
  const timers = makeFakeTimers()
  const layout = computeFreeRectPackLayout({ containerWidth: 1280, containerHeight: 720, itemCount: 25, seed: 23 })
  const items = Array.from({ length: 25 }, (_, i) => makeWork(i + 1))
  const resolvers = new Map<string, (ok: boolean) => void>()
  const controller = createMosaicShuffleController({
    timers: timers.api, now: timers.now, random: createSeededRng(29), minBatch: 3, maxBatch: 3,
    resolveThumbUrl: (w) => `/thumb/${w.source}/${w.id}`,
    preloadImage: (_u, _w, slotId) => new Promise<boolean>((resolve) => { resolvers.set(slotId, resolve) }),
  })
  controller.syncLayout(layout.slots, items)
  const initialSlots = controller.getSlots()
  const initialKeys = new Map(initialSlots.map((s) => [s.slotId, s.itemKey]))

  // 1) 悬停前两个槽位，轮播跳过它们
  const [lockedA, lockedB] = [initialSlots[0].slotId, initialSlots[1].slotId]
  controller.setSlotHovered(lockedA, true); controller.setSlotHovered(lockedB, true)
  assert.equal(controller.isSlotHovered(lockedA), true)
  assert.equal(controller.triggerNow(), 3)
  assert.equal(resolvers.has(lockedA), false); assert.equal(resolvers.has(lockedB), false)

  // 2) 异步预加载进行中突然悬停，随后 resolve(true) -> 回退 idle 且保留原图
  const inFlight = Array.from(resolvers.keys())
  const [hoveredMid, normalMid] = [inFlight[0], inFlight[1]]
  controller.setSlotHovered(hoveredMid, true)
  for (const id of inFlight) resolvers.get(id)?.(true)
  await flushMicrotasks(); timers.advanceBy(1200)
  const midSlots = controller.getSlots()
  assert.equal(midSlots.find((s) => s.slotId === hoveredMid)?.itemKey, initialKeys.get(hoveredMid))
  assert.equal(midSlots.find((s) => s.slotId === hoveredMid)?.phase, 'idle')
  assert.notEqual(midSlots.find((s) => s.slotId === normalMid)?.itemKey, initialKeys.get(normalMid))

  // 3) 全部悬停时跳过本轮且定时器继续正常运转
  for (const s of controller.getSlots()) controller.setSlotHovered(s.slotId, true)
  const beforeKeys = new Map(controller.getSlots().map((s) => [s.slotId, s.itemKey]))
  assert.equal(controller.triggerNow(), 0)
  const nextDelay = controller.getNextDelayMs()
  assert.ok(nextDelay !== null && nextDelay >= SHUFFLE_MIN_INTERVAL_MS && nextDelay <= SHUFFLE_MAX_INTERVAL_MS)
  assert.equal(timers.pendingCount(), 1)
  timers.advanceBy(nextDelay); await flushMicrotasks()
  assert.equal(timers.pendingCount(), 1)
  assert.ok(controller.getSlots().every((s) => s.phase === 'idle' && s.itemKey === beforeKeys.get(s.slotId)))

  // 4) 释放锁后恢复刷新
  resolvers.clear(); controller.clearHoveredSlots()
  assert.equal(controller.isSlotHovered(lockedA), false)
  assert.equal(controller.triggerNow(), 3)
  for (const resolve of resolvers.values()) resolve(true)
  await flushMicrotasks(); timers.advanceBy(1200)
  assert.equal(controller.getSlots().filter((s) => s.itemKey !== beforeKeys.get(s.slotId)).length, 3)

  // 5) 缩减布局自动清理被移除槽位的悬停锁
  const removedId = controller.getSlots()[controller.getSlots().length - 1].slotId
  controller.setSlotHovered(removedId, true)
  controller.syncLayout(layout.slots.slice(0, 2), items)
  assert.equal(controller.isSlotHovered(removedId), false)
  controller.dispose(); assert.equal(timers.pendingCount(), 0)
})
