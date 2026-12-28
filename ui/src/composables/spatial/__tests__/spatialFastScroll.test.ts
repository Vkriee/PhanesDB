// @role: 快速拖动方向预测、方向性前瞻缓冲与落点急载状态机单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import { computed, ref } from 'vue'
import {
  BACKWARD_DIRECTION_RANK_OFFSET,
  computeCardDirectionRank,
  computeDirectionalBufferWindow,
  createFastScrollTracker,
  DEFAULT_FAST_SCROLL_CONFIG,
  estimateLandingNeedMoreIndex,
  estimateTargetIndexForRatio,
  partitionDirectionalCards,
  sliceDirectionalRailCards,
} from '../spatialFastScrollCore.ts'
import { createSpatialLruQueue, SPATIAL_PRIORITY } from '../spatialLruQueueCore.ts'
import { createSpatialThumbPool } from '../spatialThumbTransport.ts'
import { useRailFastScrollBridge } from '../useRailFastScrollBridge.ts'
import { useSpatialLruQueue } from '../useSpatialLruQueue.ts'
import { computeSpatialRailLayout } from '../spatialRailLayoutCore.ts'
import type { WorkItem } from '../../../types/media.ts'

function makeWorkItem(index: number, source = 'twitter'): WorkItem {
  return {
    id: index + 1,
    source,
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
    cover_width: 1200,
    cover_height: 900,
    cover_duration_ms: 0,
    tags: [],
    author_handle: '@tester',
    author_name: 'Tester',
    like_count: 0,
    retweet_count: 0,
    view_count: 0,
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

test('tracker preserves lastDirection across swipe right, swipe left, jitter, and landing', () => {
  const tracker = createFastScrollTracker({ directionEpsilonPx: 1, fastVelocityPxPerSec: 1600 })
  assert.equal(tracker.getSnapshot().direction, 0)
  assert.equal(tracker.getSnapshot().lastDirection, 0)

  // Swipe right
  const r1 = tracker.recordScroll(40, 100, { viewportWidth: 1200, source: 'wheel' })
  assert.equal(r1.snapshot.direction, 1)
  assert.equal(r1.snapshot.lastDirection, 1)

  // Sub-epsilon jitter does not alter direction
  const jitter = tracker.recordScroll(39.4, 120, { viewportWidth: 1200, source: 'wheel' })
  assert.equal(jitter.snapshot.direction, 1)
  assert.equal(jitter.snapshot.lastDirection, 1)

  // Landing resets instant direction/velocity but retains lastDirection = 1
  const landRight = tracker.recordLanding('settle', 40, 250)
  assert.equal(landRight.direction, 1)
  assert.equal(landRight.snapshot.direction, 0)
  assert.equal(landRight.snapshot.lastDirection, 1)
  assert.equal(landRight.snapshot.velocityPxPerSec, 0)
  assert.equal(landRight.snapshot.fastScrolling, false)

  // Swipe left
  const l1 = tracker.recordScroll(10, 300, { viewportWidth: 1200, source: 'drag' })
  assert.equal(l1.snapshot.direction, -1)
  assert.equal(l1.snapshot.lastDirection, -1)

  const landLeft = tracker.recordLanding('drag-end', 10, 420)
  assert.equal(landLeft.direction, -1)
  assert.equal(landLeft.snapshot.direction, 0)
  assert.equal(landLeft.snapshot.lastDirection, -1)
  assert.ok(landLeft.generation > landRight.generation)

  // Dataset reset clears lastDirection
  const reset = tracker.reset(0)
  assert.equal(reset.direction, 0)
  assert.equal(reset.lastDirection, 0)
  assert.ok(reset.generation > landLeft.generation)
})

test('high-speed scroll and timeline scrubbing enter fastScrolling and suppress NEAR/BACKGROUND', async () => {
  const tracker = createFastScrollTracker({ fastVelocityPxPerSec: 1800, jumpDeltaMinPx: 240 })
  const queue = createSpatialLruQueue<string>({ maxConcurrency: 2 })

  // Slow scroll stays normal
  const slow = tracker.recordScroll(16, 16, { viewportWidth: 1200, source: 'wheel' })
  assert.equal(slow.snapshot.fastScrolling, false)

  // Fast burst enters fastScrolling
  const fast = tracker.recordScroll(320, 40, { viewportWidth: 1200, source: 'drag' })
  assert.equal(fast.snapshot.fastScrolling, true)
  assert.equal(fast.enteredFast, true)
  queue.setFastScrolling(true)

  const started: string[] = []
  const bg = deferred<string>()
  const nearP = queue.enqueue({
    key: 'near:1',
    priority: SPATIAL_PRIORITY.NEAR,
    run: () => {
      started.push('near:1')
      return Promise.resolve('ok')
    },
  })
  const bgP = queue.enqueue({
    key: 'bg:1',
    priority: SPATIAL_PRIORITY.BACKGROUND,
    run: () => {
      started.push('bg:1')
      return bg.promise
    },
  })
  const vpP = queue.enqueue({
    key: 'vp:1',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: () => {
      started.push('vp:1')
      return Promise.resolve('vp-ok')
    },
  })

  await Promise.resolve()
  assert.deepEqual(started, ['vp:1'])
  assert.equal(queue.isQueued('near:1'), true)
  assert.equal(queue.isQueued('bg:1'), true)

  // Timeline scrub forces fastScrolling immediately regardless of delta
  const scrubStart = tracker.setTimelineScrubbing(true, 320, 50)
  assert.equal(scrubStart.snapshot.timelineScrubbing, true)
  assert.equal(scrubStart.snapshot.fastScrolling, true)

  const scrubEnd = tracker.setTimelineScrubbing(false, 900, 120)
  assert.ok(scrubEnd.landing)
  assert.equal(scrubEnd.landing.reason, 'timeline-release')
  assert.equal(scrubEnd.landing.direction, 1)
  assert.equal(scrubEnd.snapshot.fastScrolling, false)

  // flushLanding releases fastScrolling, cancels stale queued tasks, finishes viewport
  const cancelledCount = queue.flushLanding(['vp:1'], [], scrubEnd.landing.direction)
  assert.equal(cancelledCount, 2)
  assert.equal((await vpP).status, 'loaded')
  assert.equal((await nearP).status, 'cancelled')
  assert.equal((await bgP).status, 'cancelled')
  bg.resolve('late')
})

test('directional buffer window is wider forward and directionRank strictly increases along swipe direction', () => {
  const winRight = computeDirectionalBufferWindow({
    scrollLeft: 2000,
    viewportWidth: 1200,
    direction: 1,
  })
  assert.ok(winRight.rightPx > winRight.leftPx)

  const winLeft = computeDirectionalBufferWindow({
    scrollLeft: 2000,
    viewportWidth: 1200,
    direction: -1,
  })
  assert.ok(winLeft.leftPx > winLeft.rightPx)
  assert.equal(winLeft.leftPx, winRight.rightPx)
  assert.equal(winLeft.rightPx, winRight.leftPx)

  const winNeutral = computeDirectionalBufferWindow({
    scrollLeft: 2000,
    viewportWidth: 1200,
    direction: 0,
  })
  assert.equal(winNeutral.leftPx, winNeutral.rightPx)

  // Fast scrolling further expands forward lookahead
  const winFastRight = computeDirectionalBufferWindow({
    scrollLeft: 2000,
    viewportWidth: 1200,
    direction: 1,
    isFastScrolling: true,
  })
  assert.ok(winFastRight.rightPx > winRight.rightPx)

  // Rank checks when moving right
  const fwdNear = computeCardDirectionRank({
    card: { x: 3250, width: 100 },
    viewportLeft: 2000,
    viewportWidth: 1200,
    direction: 1,
  })
  const fwdFar = computeCardDirectionRank({
    card: { x: 3600, width: 100 },
    viewportLeft: 2000,
    viewportWidth: 1200,
    direction: 1,
  })
  const bwdNear = computeCardDirectionRank({
    card: { x: 1850, width: 100 },
    viewportLeft: 2000,
    viewportWidth: 1200,
    direction: 1,
  })
  const bwdFar = computeCardDirectionRank({
    card: { x: 1600, width: 100 },
    viewportLeft: 2000,
    viewportWidth: 1200,
    direction: 1,
  })

  assert.ok(fwdNear < fwdFar)
  assert.ok(fwdFar < bwdNear)
  assert.ok(bwdNear >= BACKWARD_DIRECTION_RANK_OFFSET)
  assert.ok(bwdNear < bwdFar)

  // Rank checks reversed when moving left
  const leftFwdNear = computeCardDirectionRank({
    card: { x: 1850, width: 100 },
    viewportLeft: 2000,
    viewportWidth: 1200,
    direction: -1,
  })
  const leftBwdNear = computeCardDirectionRank({
    card: { x: 3250, width: 100 },
    viewportLeft: 2000,
    viewportWidth: 1200,
    direction: -1,
  })
  assert.ok(leftFwdNear < leftBwdNear)
})

test('flushLanding dispatches viewport first, then directional buffer in strict rank order', async () => {
  const items = Array.from({ length: 180 }, (_, i) => makeWorkItem(i))
  const layout = computeSpatialRailLayout(items, {}, {
    viewportWidth: 1200,
    viewportHeight: 600,
    density: 'active',
  })
  const scrollLeft = Math.round(layout.totalWidth * 0.45)
  const part = partitionDirectionalCards({
    layout,
    scrollLeft,
    viewportWidth: 1200,
    direction: 1,
  })

  assert.ok(part.viewportKeys.length > 0)
  assert.ok(part.bufferCards.length > 0)
  for (let i = 1; i < part.bufferCards.length; i++) {
    assert.ok(part.bufferCards[i].directionRank >= part.bufferCards[i - 1].directionRank)
  }

  // Brute force slice match verification
  const brute = new Set(
    layout.cards
      .filter((c) => c.x + c.width >= part.window.minX && c.x <= part.window.maxX)
      .map((c) => c.key),
  )
  const sliced = new Set(sliceDirectionalRailCards(layout, part.window).map((c) => c.key))
  assert.deepEqual(sliced, brute)

  const dispatchOrder: string[] = []
  const queue = createSpatialLruQueue<string>({ maxConcurrency: 1, paused: false })
  queue.setPaused(true)

  // Enqueue backward/far buffer BEFORE viewport to verify priority + directionRank preemption
  for (let i = part.bufferCards.length - 1; i >= 0; i--) {
    const entry = part.bufferCards[i]
    void queue.enqueue({
      key: entry.card.key,
      priority: SPATIAL_PRIORITY.NEAR,
      directionRank: entry.directionRank,
      run: () => {
        dispatchOrder.push(entry.card.key)
        return Promise.resolve('ok')
      },
    })
  }
  const firstVpKey = part.viewportKeys[0]
  void queue.enqueue({
    key: firstVpKey,
    priority: SPATIAL_PRIORITY.VIEWPORT,
    directionRank: 0,
    run: () => {
      dispatchOrder.push(firstVpKey)
      return Promise.resolve('ok')
    },
  })

  queue.setPaused(false)
  queue.flushLanding(part.viewportKeys, part.directionalBufferKeys, 1)
  await new Promise((r) => setTimeout(r, 30))

  assert.equal(dispatchOrder[0], firstVpKey)
  assert.equal(dispatchOrder[1], part.directionalBufferKeys[0])
})

test('consecutive rapid jumps A -> B -> C isolate generations and drop late A/B responses', async () => {
  const queue = createSpatialLruQueue<string>({ maxConcurrency: 2 })
  const dA = deferred<string>()
  const dB = deferred<string>()
  let abortedA = false
  let abortedB = false

  // Jump A
  const pA = queue.enqueue({
    key: 'a:1',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: (signal) => {
      signal.addEventListener('abort', () => { abortedA = true })
      return dA.promise
    },
  })

  // Jump B cancels A
  const cB = queue.flushLanding(['b:1'], ['b:buf1'], 1)
  assert.equal(cB, 1)
  assert.equal(abortedA, true)
  const pB = queue.enqueue({
    key: 'b:1',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: (signal) => {
      signal.addEventListener('abort', () => { abortedB = true })
      return dB.promise
    },
  })

  // Jump C cancels B
  const cC = queue.flushLanding(['c:1'], ['c:buf1'], -1)
  assert.equal(cC, 1)
  assert.equal(abortedB, true)
  const pC = queue.enqueue({
    key: 'c:1',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: () => Promise.resolve('landed-C'),
  })

  // Late A & B resolve after C landed — must not enter cache
  dA.resolve('stale-A')
  dB.resolve('stale-B')

  const [rA, rB, rC] = await Promise.all([pA, pB, pC])
  assert.equal(rA.status, 'cancelled')
  assert.equal(rA.stale, true)
  assert.equal(rB.status, 'cancelled')
  assert.equal(rB.stale, true)
  assert.equal(rC.status, 'loaded')
  assert.equal(queue.get('a:1'), undefined)
  assert.equal(queue.get('b:1'), undefined)
  assert.equal(queue.get('c:1'), 'landed-C')
})

test('pagination helpers trigger urgent load for target index and handle fault inputs', () => {
  // Timeline scrub to 80% with only 240/1200 loaded
  assert.equal(
    estimateTargetIndexForRatio({ ratio: 0.8, totalCount: 1200, loadedCount: 240, prefetchAheadCards: 120 }),
    1080,
  )
  // Already loaded past target -> null
  assert.equal(
    estimateTargetIndexForRatio({ ratio: 0.1, totalCount: 1200, loadedCount: 240, prefetchAheadCards: 120 }),
    null,
  )
  // Complete dataset -> null
  assert.equal(
    estimateTargetIndexForRatio({ ratio: 1, totalCount: 1200, loadedCount: 1200 }),
    null,
  )
  // Fault inputs
  assert.equal(
    estimateTargetIndexForRatio({ ratio: Number.NaN, totalCount: 1200, loadedCount: 240 }),
    null,
  )
  assert.equal(
    estimateTargetIndexForRatio({ ratio: 5, totalCount: 1200, loadedCount: 240, prefetchAheadCards: 100 }),
    1200,
  )

  // Landing near end moving right triggers need-more
  assert.equal(
    estimateLandingNeedMoreIndex({
      scrollLeft: 4500,
      viewportWidth: 1200,
      maxScrollLeft: 5000,
      loadedCount: 240,
      totalCount: 1200,
      direction: 1,
    }),
    360,
  )
  // Moving left away from end does not trigger
  assert.equal(
    estimateLandingNeedMoreIndex({
      scrollLeft: 4500,
      viewportWidth: 1200,
      maxScrollLeft: 5000,
      loadedCount: 240,
      totalCount: 1200,
      direction: -1,
    }),
    null,
  )
  // Fault NaN / negative scroll safety
  const tracker = createFastScrollTracker()
  const bad = tracker.recordScroll(Number.NaN, Number.POSITIVE_INFINITY, { viewportWidth: -100 })
  assert.ok(Number.isFinite(bad.snapshot.scrollLeft))
  assert.ok(Number.isFinite(bad.snapshot.velocityPxPerSec))
})

test('rapid 5-step jump A -> B -> C -> D -> E synchronously aborts stale in-flight tasks and lets E fill all slots first', async () => {
  const maxConcurrency = 4
  const queue = createSpatialLruQueue<string>({ maxConcurrency, taskTimeoutMs: 0 })
  const abortedSteps: string[] = []
  const startedE: string[] = []
  const pendingPromises: Array<Promise<{ status: string }>> = []
  const lateResolvers: Array<() => void> = []

  const labels = ['A', 'B', 'C', 'D']
  for (let i = 0; i < labels.length; i++) {
    const label = labels[i]
    const vpKeys = Array.from({ length: 4 }, (_, k) => `${label}:vp:${k}`)
    queue.updateViewport(vpKeys, [`${label}:buf:0`], 1)
    for (let k = 0; k < vpKeys.length; k++) {
      const key = vpKeys[k]
      const gate = deferred<string>()
      lateResolvers.push(() => gate.resolve(`stale-${key}`))
      pendingPromises.push(
        queue.enqueue({
          key,
          priority: SPATIAL_PRIORITY.VIEWPORT,
          run: (signal) => {
            signal.addEventListener('abort', () => {
              abortedSteps.push(key)
            })
            return gate.promise
          },
        }),
      )
    }
    assert.equal(queue.getStats().inFlight, maxConcurrency)
  }

  // 跳到最终落点 E（前 4 个是 E 视口，后面跟 2 个 NEAR），updateViewport 必须瞬间同步中止 D 的全部 4 个在途任务并归还全部 4 个槽位
  const eVpKeys = ['E:vp:0', 'E:vp:1', 'E:vp:2', 'E:vp:3']
  const eBufKeys = ['E:buf:0', 'E:buf:1']
  queue.updateViewport(eVpKeys, eBufKeys, 1)
  assert.equal(queue.getStats().inFlight, 0)
  assert.equal(abortedSteps.length, 16)

  const ePromises = eVpKeys.map((key) =>
    queue.enqueue({
      key,
      priority: SPATIAL_PRIORITY.VIEWPORT,
      run: async () => {
        startedE.push(key)
        return `landed-${key}`
      },
    }),
  )
  const eBufPromises = eBufKeys.map((key) =>
    queue.enqueue({
      key,
      priority: SPATIAL_PRIORITY.NEAR,
      run: async () => {
        startedE.push(key)
        return `buf-${key}`
      },
    }),
  )

  // E 的 4 个视口任务 100% 瞬间占满 4 个并发槽最先启动
  assert.deepEqual(startedE, eVpKeys)

  for (const resolveLate of lateResolvers) resolveLate()
  const staleResults = await Promise.all(pendingPromises)
  assert.equal(staleResults.every((r) => r.status === 'cancelled'), true)

  const eResults = await Promise.all([...ePromises, ...eBufPromises])
  assert.equal(eResults.every((r) => r.status === 'loaded'), true)
  assert.deepEqual(startedE.slice(0, 4), eVpKeys)
})

test('cold-start wheel notch and moderate browsing never trigger fastScrolling; hysteresis exits on deceleration', () => {
  const tracker = createFastScrollTracker()
  // 冷启动首下滚轮不得按 16ms 假算出高速尖峰
  const first = tracker.recordScroll(100, 1000, { viewportWidth: 1920, source: 'wheel' })
  assert.equal(first.snapshot.fastScrolling, false)
  assert.equal(first.snapshot.velocityPxPerSec, 0)

  // 正常浏览速度（100px/50ms = 2000px/s < 2600）连续滚轮不误触发快滚
  for (let i = 1; i <= 5; i++) {
    const r = tracker.recordScroll(100 + i * 100, 1000 + i * 50, {
      viewportWidth: 1920,
      source: 'wheel',
    })
    assert.equal(r.snapshot.fastScrolling, false)
  }

  // 真正高速甩动进入快滚
  const fast1 = tracker.recordScroll(900, 1270, { viewportWidth: 1920, source: 'drag' })
  const fast2 = tracker.recordScroll(1200, 1290, { viewportWidth: 1920, source: 'drag' })
  assert.equal(fast1.snapshot.fastScrolling || fast2.snapshot.fastScrolling, true)
  const velBeforeDup = tracker.getSnapshot().velocityPxPerSec

  // 紧邻的零位移重复 scroll 事件不得削减速度或误退快滚
  const dup = tracker.recordScroll(1200, 1292, { viewportWidth: 1920, source: 'scroll' })
  assert.equal(dup.snapshot.fastScrolling, true)
  assert.equal(dup.snapshot.velocityPxPerSec, velBeforeDup)

  // 减速至低速区后需持续超过 fastExitHoldMs 才平滑退出（保留方向）
  const calm1 = tracker.recordScroll(1210, 1320, { viewportWidth: 1920, source: 'inertia' })
  assert.equal(calm1.exitedFast, false)
  let exited = false
  let t = 1320
  let left = 1210
  for (let i = 0; i < 12; i++) {
    t += 20
    left += 8
    const step = tracker.recordScroll(left, t, { viewportWidth: 1920, source: 'inertia' })
    if (step.exitedFast) {
      exited = true
      break
    }
  }
  assert.equal(exited, true)
  assert.equal(tracker.getSnapshot().fastScrolling, false)
  assert.equal(tracker.getSnapshot().lastDirection, 1)

  // timelineScrubbing 期间 tryExitFastScrolling 必须保持静默；普通快滚停手后允许自动退出
  tracker.setTimelineScrubbing(true, left, t + 10)
  assert.equal(tracker.tryExitFastScrolling(t + 500).exitedFast, false)
  tracker.setTimelineScrubbing(false, left, t + 510)
  tracker.recordScroll(left + 1200, t + 530, { viewportWidth: 1920, source: 'drag' })
  assert.equal(tracker.getSnapshot().fastScrolling, true)
  assert.equal(tracker.tryExitFastScrolling(t + 560).exitedFast, false)
  assert.equal(tracker.tryExitFastScrolling(t + 530 + DEFAULT_FAST_SCROLL_CONFIG.fastExitHoldMs).exitedFast, true)

  // 初始方向为 0 时提供更宽的对称预加载窗口
  const neutral = computeDirectionalBufferWindow({ scrollLeft: 1000, viewportWidth: 1920, direction: 0 })
  assert.equal(neutral.leftPx, neutral.rightPx)
  assert.ok(neutral.rightPx >= 960)
})

test('rail bridge preserves viewport fetches on fast scroll, cancels all on ruler scrub, and resumes during coasting', async () => {
  const items = ref(Array.from({ length: 120 }, (_, i) => makeWorkItem(i)))
  const viewportWidth = ref(1200)
  const scrollLeft = ref(0)
  const layout = computed(() =>
    computeSpatialRailLayout(items.value, {}, { viewportWidth: viewportWidth.value, viewportHeight: 600, density: 'active' }),
  )
  const maxScrollLeft = computed(() => Math.max(0, layout.value.totalWidth - viewportWidth.value))
  const pool = createSpatialThumbPool({ maxEntries: 128, maxConcurrency: 4, taskTimeoutMs: 0 })
  const startedUrls: string[] = []
  const abortedUrls: string[] = []
  const gates = new Map<string, ReturnType<typeof deferred<{ value: string; byteSize: number }>>>()
  const lruQueue = useSpatialLruQueue({
    externalQueue: pool,
    scopeId: 'folder-bridge-test',
    fetchThumb: (url, signal) => {
      startedUrls.push(url)
      const g = deferred<{ value: string; byteSize: number }>()
      gates.set(url, g)
      signal.addEventListener('abort', () => abortedUrls.push(url))
      return g.promise
    },
  })
  const bridge = useRailFastScrollBridge({
    scrollLeft, viewportWidth, maxScrollLeft, layout, items,
    resolveThumbUrl: (item) => `/api/thumb/${item.id}/0?h=420&source=${item.source}`,
    lruQueue,
    fastScrollConfig: { fastVelocityPxPerSec: 2000, slowExitVelocityPxPerSec: 900, fastExitHoldMs: 40 },
  })
  bridge.syncViewportQueue()
  const firstVp = partitionDirectionalCards({ layout: layout.value, scrollLeft: 0, viewportWidth: 1200, direction: 0 })
  const initialStarted = [...startedUrls]
  assert.equal(initialStarted.length, 4)

  // 非标尺快滚：保留仍在当前视口内的在途请求，仅拒绝新增路过任务
  const countBeforeJump = startedUrls.length
  bridge.recordScrollEvent(0, 1000)
  bridge.recordScrollEvent(30, 1016)
  bridge.recordScrollEvent(120, 1032)
  assert.equal(bridge.isFastScrolling.value, true)
  const vpUrlSet = new Set(firstVp.viewportCards.map((c) => `/api/thumb/${c.item.id}/0?h=420&source=${c.item.source}`))
  assert.equal(abortedUrls.every((u) => !vpUrlSet.has(u)), true)
  assert.equal(startedUrls.length, countBeforeJump)

  // 滑行中减速（仍处于 inertiaCoasting）无需等 notifyInertiaEnd 即可恢复加载
  bridge.notifyInertiaStart(0.5, 120)
  scrollLeft.value = 120
  bridge.recordScrollEvent(125, 1090)
  bridge.recordScrollEvent(130, 1140)
  assert.equal(bridge.isFastScrolling.value, false)

  // 拖时间轴标尺：立即清空本作用域全部在途任务；松手后优先加载落点视口
  bridge.setTimelineScrubbing(true)
  assert.ok(abortedUrls.length > 0)
  const targetLeft = Math.round(maxScrollLeft.value * 0.65)
  startedUrls.length = 0
  bridge.setTimelineScrubbing(false, 0.65, () => { scrollLeft.value = targetLeft })
  const landedPart = partitionDirectionalCards({ layout: layout.value, scrollLeft: targetLeft, viewportWidth: 1200, direction: 1 })
  const landedVpSet = new Set(landedPart.viewportCards.map((c) => `/api/thumb/${c.item.id}/0?h=420&source=${c.item.source}`))
  assert.equal(startedUrls.slice(0, 4).every((u) => landedVpSet.has(u)), true)
  bridge.clearSettleTimer()
  pool.dispose()
})
