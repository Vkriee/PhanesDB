// @role: 横向画廊可视探测、快拖刹停恢复与退大图自愈补载单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import { computed, ref } from 'vue'
import {
  classifyMountedCardDomState,
  isRectIntersectingViewport,
  shouldTriggerWatchdogHeal,
} from '../railViewportProbe.ts'
import { createFastScrollTracker } from '../spatialFastScrollCore.ts'
import { computeSpatialRailLayout } from '../spatialRailLayoutCore.ts'
import { useRailFastScrollBridge } from '../useRailFastScrollBridge.ts'
import { useSpatialLruQueue } from '../useSpatialLruQueue.ts'
import { createSpatialThumbPool } from '../spatialThumbTransport.ts'
import type { WorkItem } from '../../../types/media.ts'

function makeWorkItem(index: number, source = 'danbooru'): WorkItem {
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
    cover_width: 800,
    cover_height: 1200,
    cover_duration_ms: 0,
    tags: [],
    author_handle: '@artist',
    author_name: 'Artist',
    like_count: 0,
    retweet_count: 0,
    view_count: 0,
  }
}

async function flushAsync(rounds = 6): Promise<void> {
  for (let i = 0; i < rounds; i++) {
    await Promise.resolve()
  }
}

test('isRectIntersectingViewport handles overlap, margins, and NaN fault injection', () => {
  const vp = { left: 100, top: 0, right: 1100, bottom: 600 }
  assert.equal(isRectIntersectingViewport({ left: 200, top: 50, right: 400, bottom: 300 }, vp), true)
  assert.equal(isRectIntersectingViewport({ left: 1090, top: 50, right: 1250, bottom: 300 }, vp), true)
  assert.equal(isRectIntersectingViewport({ left: 1180, top: 50, right: 1300, bottom: 300 }, vp, 0), false)
  assert.equal(isRectIntersectingViewport({ left: 1180, top: 50, right: 1300, bottom: 300 }, vp, 100), true)
  assert.equal(isRectIntersectingViewport({ left: 200, top: 650, right: 400, bottom: 900 }, vp), false)
  assert.equal(isRectIntersectingViewport({ left: Number.NaN, top: 0, right: 300, bottom: 300 }, vp), false)
})

test('classifyMountedCardDomState distinguishes loaded, opacity-0 hydrate, broken blob, active, and failed', () => {
  // 已完整解码且已标记 loaded
  assert.equal(
    classifyMountedCardDomState({
      isLoadedKey: true, imgPresent: true, imgComplete: true, imgNaturalWidth: 400,
      hasCache: true, inFlight: false, queued: false, failed: false, canRetryFailed: true,
    }),
    'ok',
  )
  // 已完整解码但漏触发 loadedKeys（卡在 opacity:0） -> 立即 hydrate
  assert.equal(
    classifyMountedCardDomState({
      isLoadedKey: false, imgPresent: true, imgComplete: true, imgNaturalWidth: 400,
      hasCache: true, inFlight: false, queued: false, failed: false, canRetryFailed: true,
    }),
    'hydrate-loaded',
  )
  // blob URL 被回收导致 complete && naturalWidth === 0 -> 可重试时 retry-broken
  assert.equal(
    classifyMountedCardDomState({
      isLoadedKey: false, imgPresent: true, imgComplete: true, imgNaturalWidth: 0,
      hasCache: true, inFlight: false, queued: false, failed: false, canRetryFailed: true,
    }),
    'retry-broken',
  )
  // 重试次数耗尽 -> skip-failed（防止死循环）
  assert.equal(
    classifyMountedCardDomState({
      isLoadedKey: false, imgPresent: true, imgComplete: true, imgNaturalWidth: 0,
      hasCache: true, inFlight: false, queued: false, failed: true, canRetryFailed: false,
    }),
    'skip-failed',
  )
  // 无缓存且无在途/排队 -> 强制 enqueue
  assert.equal(
    classifyMountedCardDomState({
      isLoadedKey: false, imgPresent: false, imgComplete: false, imgNaturalWidth: 0,
      hasCache: false, inFlight: false, queued: false, failed: false, canRetryFailed: true,
    }),
    'enqueue',
  )
  // 正在传输或排队 -> skip-active
  assert.equal(
    classifyMountedCardDomState({
      isLoadedKey: false, imgPresent: false, imgComplete: false, imgNaturalWidth: 0,
      hasCache: false, inFlight: true, queued: false, failed: false, canRetryFailed: true,
    }),
    'skip-active',
  )
  // 曾经短暂失败且允许重试 -> enqueue
  assert.equal(
    classifyMountedCardDomState({
      isLoadedKey: false, imgPresent: false, imgComplete: false, imgNaturalWidth: 0,
      hasCache: false, inFlight: false, queued: false, failed: true, canRetryFailed: true,
    }),
    'enqueue',
  )

  assert.equal(shouldTriggerWatchdogHeal({ paused: true, interactionActive: false, missingCount: 5, activeCount: 0 }), false)
  assert.equal(shouldTriggerWatchdogHeal({ paused: false, interactionActive: true, missingCount: 5, activeCount: 0 }), false)
  assert.equal(shouldTriggerWatchdogHeal({ paused: false, interactionActive: false, missingCount: 0, activeCount: 0 }), false)
  assert.equal(shouldTriggerWatchdogHeal({ paused: false, interactionActive: false, missingCount: 2, activeCount: 0 }), true)
  assert.equal(shouldTriggerWatchdogHeal({ paused: false, interactionActive: false, missingCount: 0, activeCount: 1 }), true)
})

test('tracker clearInteractionFlags resets stale drag/inertia/scrubbing state', () => {
  const tracker = createFastScrollTracker()
  tracker.setPointerDragging(true, 100, 10)
  tracker.setInertiaCoasting(true, 300, 20)
  tracker.setTimelineScrubbing(true, 500, 30)
  const snap = tracker.getSnapshot()
  assert.equal(snap.pointerDragging, true)
  assert.equal(snap.inertiaCoasting, true)
  assert.equal(snap.timelineScrubbing, true)

  const cleared = tracker.clearInteractionFlags(520, 40)
  assert.equal(cleared.pointerDragging, false)
  assert.equal(cleared.inertiaCoasting, false)
  assert.equal(cleared.timelineScrubbing, false)
  assert.equal(cleared.scrollLeft, 520)
})

test('fast scroll -> pause (enter detail) -> resume (exit detail, same scrollLeft) heals and loads all visible cards', async () => {
  const items = ref(Array.from({ length: 60 }, (_, i) => makeWorkItem(i)))
  const scrollLeft = ref(800)
  const viewportWidth = ref(1000)
  const paused = ref(false)
  const layout = computed(() =>
    computeSpatialRailLayout(items.value, {}, {
      viewportWidth: viewportWidth.value,
      viewportHeight: 600,
      density: 'active',
    }),
  )
  const maxScrollLeft = computed(() => Math.max(0, layout.value.totalWidth - viewportWidth.value))

  const fetchedUrls: string[] = []
  let failUrlOnce = ''
  const pool = createSpatialThumbPool({ maxEntries: 120, maxConcurrency: 4, taskTimeoutMs: 0 })
  const lruQueue = useSpatialLruQueue({
    externalQueue: pool,
    paused,
    scopeId: 'artist-folder-test',
    fetchThumb: async (url, signal) => {
      if (signal.aborted) throw new Error('aborted')
      if (failUrlOnce && url === failUrlOnce) throw new Error('persistent 404')
      fetchedUrls.push(url)
      return { value: `blob:${url}`, byteSize: 64 }
    },
  })

  const failedKeys = new Set<string>()
  const retryCounts = new Map<string, number>()

  const bridge = useRailFastScrollBridge({
    scrollLeft,
    viewportWidth,
    maxScrollLeft,
    layout,
    items,
    paused,
    resolveThumbUrl: (it) => `/api/thumb/${it.id}/0?h=420&source=${it.source}`,
    lruQueue,
    isThumbFailed: (k) => failedKeys.has(k),
    onThumbLoadFailed: (k) => failedKeys.add(k),
    onThumbLoadSuccess: (k) => {
      failedKeys.delete(k)
      retryCounts.delete(k)
    },
  })

  // 模拟：快拖 -> 进入惯性滑行 -> 未触发 inertia-end 直接进入大图（paused=true）
  bridge.notifyDragStart()
  bridge.notifyDragMove(1800, 1000, 100)
  assert.equal(bridge.isFastScrolling.value, true)
  bridge.notifyInertiaStart(2.5, 1800)
  assert.equal(bridge.isInteractionActive(), true)

  // 进入大图页（暂停并取消本作用域）
  paused.value = true
  scrollLeft.value = 1800
  bridge.handlePause()
  assert.equal(bridge.isFastScrolling.value, false)
  assert.equal(bridge.isInteractionActive(), false)

  // 退出大图页（scrollLeft 完全不变！）
  paused.value = false
  bridge.handleResume(1800)
  await flushAsync(12)

  assert.equal(bridge.isFastScrolling.value, false)
  assert.equal(bridge.isInteractionActive(), false)
  assert.ok(fetchedUrls.length > 0, 'expected visible viewport thumbs to be loaded after resume')

  // 模拟 stale fastScrolling 卡住 + healViewportCards 主动探测自愈
  fetchedUrls.length = 0
  bridge.setFastScrolling(true)
  assert.equal(bridge.isFastScrolling.value, true)
  // 清掉部分缓存模拟共享池淘汰后回退
  const firstVisible = layout.value.cards.find((c) => c.x + c.width >= 1800 && c.x <= 2800)!
  const firstUrl = `/api/thumb/${firstVisible.item.id}/0?h=420&source=${firstVisible.item.source}`
  const firstKey = `${firstVisible.item.source}:${firstVisible.item.id}:0::${firstUrl}`
  pool.delete(firstKey)
  assert.equal(pool.has(firstKey), false)

  const healed = bridge.healViewportCards({
    forceIndices: [firstVisible.index],
    currentScrollLeft: 1800,
    reason: 'probe',
  })
  await flushAsync(12)
  assert.equal(bridge.isFastScrolling.value, false)
  assert.ok(healed >= 1, `expected probe to heal evicted card, got ${healed}`)
  assert.equal(pool.has(firstKey), true)

  // 模拟暂时性失败后的有界重试自愈（最多 2 次）
  pool.delete(firstKey)
  failedKeys.add(firstKey)
  const allowRetry = (key: string) => {
    const c = retryCounts.get(key) ?? 0
    if (c >= 2) return false
    retryCounts.set(key, c + 1)
    failedKeys.delete(key)
    return true
  }
  const retriedCount = bridge.healViewportCards({
    forceIndices: [firstVisible.index],
    currentScrollLeft: 1800,
    allowClearFailed: allowRetry,
    reason: 'probe',
  })
  await flushAsync(12)
  assert.ok(retriedCount >= 1)
  assert.equal(pool.has(firstKey), true)

  // 验证有界重试上限：持续失败耗尽 2 次后不再重试，避免死循环
  failUrlOnce = firstUrl
  pool.delete(firstKey)
  failedKeys.add(firstKey)
  assert.equal(bridge.healViewportCards({ forceIndices: [firstVisible.index], currentScrollLeft: 1800, allowClearFailed: allowRetry, reason: 'probe' }), 1)
  await flushAsync(12)
  assert.equal(bridge.healViewportCards({ forceIndices: [firstVisible.index], currentScrollLeft: 1800, allowClearFailed: allowRetry, reason: 'probe' }), 1)
  await flushAsync(12)
  assert.equal(pool.has(firstKey), false)
  assert.equal(failedKeys.has(firstKey), true)
  const blockedRetry = bridge.healViewportCards({ forceIndices: [firstVisible.index], currentScrollLeft: 1800, allowClearFailed: allowRetry, reason: 'probe' })
  await flushAsync(12)
  assert.equal(blockedRetry, 0)
  assert.equal(pool.has(firstKey), false)
})
