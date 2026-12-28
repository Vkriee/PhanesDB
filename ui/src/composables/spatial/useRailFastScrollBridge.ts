// @role: 横向画廊快拖方向跟踪、落点急载与多滚动源桥接 Composable
import { ref, type ComputedRef, type Ref } from 'vue'
import type { WorkItem } from '../../types/media.ts'
import {
  createFastScrollTracker,
  estimateLandingNeedMoreIndex,
  estimateTargetIndexForRatio,
  partitionDirectionalCards,
  type FastScrollConfig,
  type RankedBufferCard,
  type SpatialLandingReason,
  type SpatialScrollSource,
} from './spatialFastScrollCore.ts'
import type { SpatialRailCard, SpatialRailLayoutResult } from './spatialRailLayoutCore.ts'
import {
  buildSpatialLruKey,
  SPATIAL_PRIORITY,
  type SpatialLoadPriority,
  type SpatialLruQueueBinding,
  type SpatialScrollDirection,
} from './useSpatialLruQueue.ts'

export interface UseRailFastScrollBridgeOptions {
  scrollLeft: Ref<number>
  viewportWidth: Ref<number>
  maxScrollLeft: ComputedRef<number>
  layout: ComputedRef<SpatialRailLayoutResult>
  items: Ref<WorkItem[]>
  totalCount?: Ref<number | undefined>
  loadingMore?: Ref<boolean | undefined>
  paused?: Ref<boolean | undefined>
  resolveThumbUrl?: (item: WorkItem) => string
  lruQueue: SpatialLruQueueBinding
  fastScrollConfig?: Partial<FastScrollConfig>
  isThumbFailed?: (cacheKey: string) => boolean
  onThumbLoadFailed?: (cacheKey: string) => void
  onThumbLoadSuccess?: (cacheKey: string) => void
  onNeedMoreForIndex?: (targetIndex: number) => void
  onReachEnd?: () => void
  onFlushRatioPatches?: () => void
  hasPendingRatioPatches?: () => boolean
}

export function useRailFastScrollBridge(options: UseRailFastScrollBridgeOptions) {
  const {
    scrollLeft,
    viewportWidth,
    maxScrollLeft,
    layout,
    items,
    totalCount,
    loadingMore,
    paused,
    resolveThumbUrl,
    lruQueue,
    fastScrollConfig,
    isThumbFailed,
    onThumbLoadFailed,
    onThumbLoadSuccess,
    onNeedMoreForIndex,
    onReachEnd,
    onFlushRatioPatches,
    hasPendingRatioPatches,
  } = options

  const scrollDirection = ref<SpatialScrollDirection>(0)
  const lastScrollDirection = ref<SpatialScrollDirection>(0)
  const isFastScrolling = ref(false)
  const tracker = createFastScrollTracker(fastScrollConfig)

  let settleTimer: ReturnType<typeof setTimeout> | null = null
  let activeScrollSource: SpatialScrollSource = 'scroll'

  function clearSettleTimer(): void {
    if (settleTimer !== null) {
      clearTimeout(settleTimer)
      settleTimer = null
    }
  }

  function effectiveDirection(): SpatialScrollDirection {
    return scrollDirection.value !== 0 ? scrollDirection.value : lastScrollDirection.value
  }

  function resolveCardKeyAndUrl(card: SpatialRailCard): { key: string; url: string } {
    if (!resolveThumbUrl) return { key: card.key, url: '' }
    const url = resolveThumbUrl(card.item)
    return { key: url ? buildSpatialLruKey(card.item, url) : card.key, url }
  }

  function setFastScrolling(active: boolean): void {
    const flag = Boolean(active)
    isFastScrolling.value = flag
    if (lruQueue.scopeId) {
      // 共享池模式下仅中止本作用域在途/排队任务，避免污染其他舞台的 fastScrolling 标志
      if (flag) lruQueue.cancelCurrentScope()
      else if (!paused?.value) syncViewportQueue()
      return
    }
    lruQueue.setFastScrolling(flag)
    if (!flag && !paused?.value) syncViewportQueue()
  }

  function enqueueCardThumb(
    key: string,
    url: string,
    priority: SpatialLoadPriority,
    directionRank: number,
  ): boolean {
    if (!url || lruQueue.has(key) || lruQueue.isInFlight(key)) return false
    if (isThumbFailed?.(key)) return false
    void lruQueue
      .enqueue({
        key,
        scopeId: lruQueue.scopeId,
        priority,
        directionRank,
        run: (signal) => lruQueue.fetchThumb(url, signal, priority),
      })
      .then((res) => {
        if (res.status === 'failed' || res.status === 'timeout') {
          onThumbLoadFailed?.(key)
        } else if (res.status === 'loaded' || res.status === 'hit') {
          onThumbLoadSuccess?.(key)
        }
      })
    return true
  }

  function enqueueViewportCards(
    viewportCards: ReadonlyArray<SpatialRailCard>,
    viewportLeft: number,
    viewportWidthVal: number,
  ): void {
    if (!resolveThumbUrl || paused?.value) return
    if (isFastScrolling.value || tracker.getSnapshot().timelineScrubbing) return
    const centerX = viewportLeft + viewportWidthVal * 0.5
    const ranked = viewportCards
      .map((card) => ({
        card,
        dist: Math.abs(card.x + card.width * 0.5 - centerX),
      }))
      .sort((a, b) => a.dist - b.dist || a.card.index - b.card.index)

    for (let i = 0; i < ranked.length; i++) {
      const { card, dist } = ranked[i]
      const { key, url } = resolveCardKeyAndUrl(card)
      enqueueCardThumb(key, url, SPATIAL_PRIORITY.VIEWPORT, dist)
    }
  }

  function enqueueDirectionalBufferCards(bufferCards: ReadonlyArray<RankedBufferCard>): void {
    if (!resolveThumbUrl || paused?.value) return
    if (isFastScrolling.value || tracker.getSnapshot().timelineScrubbing) return
    for (let i = 0; i < bufferCards.length; i++) {
      const { card, directionRank } = bufferCards[i]
      const { key, url } = resolveCardKeyAndUrl(card)
      enqueueCardThumb(key, url, SPATIAL_PRIORITY.NEAR, directionRank)
    }
  }

  function buildCacheKeyLists(
    viewportCards: ReadonlyArray<SpatialRailCard>,
    bufferCards: ReadonlyArray<RankedBufferCard>,
  ): { vpKeys: string[]; bufKeys: string[] } {
    const vpKeys = new Array<string>(viewportCards.length)
    for (let i = 0; i < viewportCards.length; i++) {
      vpKeys[i] = resolveCardKeyAndUrl(viewportCards[i]).key
    }
    const bufKeys = new Array<string>(bufferCards.length)
    for (let i = 0; i < bufferCards.length; i++) {
      bufKeys[i] = resolveCardKeyAndUrl(bufferCards[i].card).key
    }
    return { vpKeys, bufKeys }
  }

  function syncViewportQueue(): void {
    if (paused?.value) return
    const dir = effectiveDirection()
    const scrubbingOrFast = isFastScrolling.value || tracker.getSnapshot().timelineScrubbing
    const part = partitionDirectionalCards({
      layout: layout.value,
      scrollLeft: scrollLeft.value,
      viewportWidth: viewportWidth.value,
      direction: dir,
      isFastScrolling: scrubbingOrFast,
      config: fastScrollConfig,
    })
    const { vpKeys, bufKeys } = buildCacheKeyLists(part.viewportCards, part.bufferCards)
    if (scrubbingOrFast) {
      lruQueue.updateViewport(vpKeys, [], dir)
      if (lruQueue.scopeId) lruQueue.cancelCurrentScope()
      return
    }
    lruQueue.updateViewport(vpKeys, bufKeys, dir)
    enqueueViewportCards(part.viewportCards, scrollLeft.value, viewportWidth.value)
    enqueueDirectionalBufferCards(part.bufferCards)
  }

  function checkNeedMore(dir: SpatialScrollDirection = effectiveDirection(), isLanding = false): void {
    const total = totalCount?.value ?? 0
    if (total <= 0 || loadingMore?.value || items.value.length >= total) return
    if (!isLanding && (isFastScrolling.value || tracker.getSnapshot().timelineScrubbing)) return
    const targetIdx = estimateLandingNeedMoreIndex({
      scrollLeft: scrollLeft.value,
      viewportWidth: viewportWidth.value,
      maxScrollLeft: maxScrollLeft.value,
      loadedCount: items.value.length,
      totalCount: total,
      direction: dir,
      config: fastScrollConfig,
    })
    if (targetIdx !== null) {
      onReachEnd?.()
      onNeedMoreForIndex?.(targetIdx)
    }
  }

  function flushLanding(reason: SpatialLandingReason = 'manual'): number {
    clearSettleTimer()
    if (reason === 'resume' || reason === 'cancel' || reason === 'manual') {
      tracker.clearInteractionFlags(scrollLeft.value)
      activeScrollSource = 'scroll'
    }
    const landing = tracker.recordLanding(reason, scrollLeft.value)
    scrollDirection.value = 0
    lastScrollDirection.value = landing.direction
    isFastScrolling.value = false
    const part = partitionDirectionalCards({
      layout: layout.value,
      scrollLeft: landing.scrollLeft,
      viewportWidth: viewportWidth.value,
      direction: landing.direction,
      isFastScrolling: false,
      config: fastScrollConfig,
    })
    const { vpKeys, bufKeys } = buildCacheKeyLists(part.viewportCards, part.bufferCards)
    const cancelled = lruQueue.flushLanding(vpKeys, bufKeys, landing.direction)
    if (!paused?.value) {
      enqueueViewportCards(part.viewportCards, landing.scrollLeft, viewportWidth.value)
      enqueueDirectionalBufferCards(part.bufferCards)
      lruQueue.drain()
    }
    checkNeedMore(landing.direction, true)
    if (hasPendingRatioPatches?.()) onFlushRatioPatches?.()
    return cancelled
  }

  function handlePause(): void {
    clearSettleTimer()
    tracker.clearInteractionFlags(scrollLeft.value)
    scrollDirection.value = 0
    isFastScrolling.value = false
    activeScrollSource = 'scroll'
    if (lruQueue.scopeId) lruQueue.cancelCurrentScope()
  }

  function handleResume(currentScrollLeft?: number): number {
    if (typeof currentScrollLeft === 'number' && Number.isFinite(currentScrollLeft)) {
      scrollLeft.value = Math.max(0, currentScrollLeft)
    }
    tracker.clearInteractionFlags(scrollLeft.value)
    activeScrollSource = 'scroll'
    return flushLanding('resume')
  }

  function healViewportCards(opts?: {
    forceIndices?: Iterable<number>
    currentScrollLeft?: number
    allowClearFailed?: (key: string) => boolean
    reason?: SpatialLandingReason
  }): number {
    if (paused?.value || !resolveThumbUrl) return 0
    if (
      typeof opts?.currentScrollLeft === 'number' &&
      Number.isFinite(opts.currentScrollLeft) &&
      Math.abs(opts.currentScrollLeft - scrollLeft.value) > 0.5
    ) {
      scrollLeft.value = Math.max(0, opts.currentScrollLeft)
    }

    const snap = tracker.getSnapshot()
    const interactionActive = snap.pointerDragging || snap.inertiaCoasting || snap.timelineScrubbing
    if (interactionActive) return 0

    let healedCount = 0
    if (isFastScrolling.value) {
      // 提前记录缺失的视口卡，再通过 flushLanding 退出卡住的快滚态并立即补载
      const prePart = partitionDirectionalCards({
        layout: layout.value,
        scrollLeft: scrollLeft.value,
        viewportWidth: viewportWidth.value,
        direction: effectiveDirection(),
        isFastScrolling: false,
        config: fastScrollConfig,
      })
      const missingBeforeFlush = new Set<string>()
      for (let i = 0; i < prePart.viewportCards.length; i++) {
        const { key, url } = resolveCardKeyAndUrl(prePart.viewportCards[i])
        if (url && !lruQueue.has(key) && !lruQueue.isInFlight(key) && !isThumbFailed?.(key)) {
          missingBeforeFlush.add(key)
        }
      }
      flushLanding(opts?.reason ?? 'probe')
      for (const key of missingBeforeFlush) {
        if (lruQueue.has(key) || lruQueue.isInFlight(key) || lruQueue.isQueued(key)) {
          healedCount += 1
        }
      }
    }

    const dir = effectiveDirection()
    const currentLeft = scrollLeft.value
    const part = partitionDirectionalCards({
      layout: layout.value,
      scrollLeft: currentLeft,
      viewportWidth: viewportWidth.value,
      direction: dir,
      isFastScrolling: false,
      config: fastScrollConfig,
    })

    const extraCards: SpatialRailCard[] = []
    if (opts?.forceIndices) {
      const seen = new Set<string>(part.viewportCards.map((c) => c.key))
      const allCards = layout.value.cards
      for (const idx of opts.forceIndices) {
        if (!Number.isInteger(idx) || idx < 0 || idx >= allCards.length) continue
        const card = allCards[idx]
        if (card && !seen.has(card.key)) {
          seen.add(card.key)
          extraCards.push(card)
        }
      }
    }

    const mergedViewportCards = extraCards.length > 0 ? [...part.viewportCards, ...extraCards] : part.viewportCards
    const { vpKeys, bufKeys } = buildCacheKeyLists(mergedViewportCards, part.bufferCards)
    lruQueue.updateViewport(vpKeys, bufKeys, dir)

    const centerX = currentLeft + viewportWidth.value * 0.5
    const ranked = mergedViewportCards
      .map((card) => ({ card, dist: Math.abs(card.x + card.width * 0.5 - centerX) }))
      .sort((a, b) => a.dist - b.dist || a.card.index - b.card.index)

    for (let i = 0; i < ranked.length; i++) {
      const { card, dist } = ranked[i]
      const { key, url } = resolveCardKeyAndUrl(card)
      if (!url || lruQueue.has(key) || lruQueue.isInFlight(key)) continue
      if (isThumbFailed?.(key) && !opts?.allowClearFailed?.(key)) continue
      if (enqueueCardThumb(key, url, SPATIAL_PRIORITY.VIEWPORT, dist)) {
        healedCount += 1
      }
    }

    enqueueDirectionalBufferCards(part.bufferCards)
    lruQueue.drain()
    return healedCount
  }

  function scheduleSettleLanding(): void {
    clearSettleTimer()
    settleTimer = setTimeout(() => {
      settleTimer = null
      const snap = tracker.getSnapshot()
      if (snap.timelineScrubbing || snap.pointerDragging || snap.inertiaCoasting) return
      flushLanding('settle')
    }, tracker.config.settleDelayMs)
  }

  function recordScrollEvent(nextLeft: number, nowMs: number) {
    const res = tracker.recordScroll(nextLeft, nowMs, {
      viewportWidth: viewportWidth.value,
      source: activeScrollSource,
    })
    scrollDirection.value = res.snapshot.direction
    lastScrollDirection.value = res.snapshot.lastDirection
    if (res.enteredFast) setFastScrolling(true)
    if (!res.snapshot.timelineScrubbing) scheduleSettleLanding()
    checkNeedMore(res.snapshot.lastDirection, false)
    return res
  }

  function recordProgrammaticJump(prevLeft: number, nextLeft: number, smooth: boolean): void {
    const snap = tracker.setDirectionHint(nextLeft - prevLeft)
    scrollDirection.value = snap.direction
    lastScrollDirection.value = snap.lastDirection
    if (!smooth && !snap.timelineScrubbing) flushLanding('jump')
    else if (!snap.timelineScrubbing) scheduleSettleLanding()
    checkNeedMore(snap.lastDirection, !smooth)
  }

  function checkRatioPrefetch(ratio: number, force = false): void {
    if (!force && tracker.getSnapshot().timelineScrubbing) return
    const targetIdx = estimateTargetIndexForRatio({
      ratio,
      totalCount: totalCount?.value ?? 0,
      loadedCount: items.value.length,
      prefetchAheadCards: tracker.config.prefetchAheadCards,
    })
    if (targetIdx !== null) onNeedMoreForIndex?.(targetIdx)
  }

  function setTimelineScrubbing(
    active: boolean,
    ratio?: number,
    jumpToRatio?: (r: number) => void,
  ): void {
    if (active) {
      clearSettleTimer()
      tracker.setTimelineScrubbing(true, scrollLeft.value)
      activeScrollSource = 'timeline'
      setFastScrolling(true)
      return
    }
    if (typeof ratio === 'number' && Number.isFinite(ratio)) {
      jumpToRatio?.(ratio)
      checkRatioPrefetch(ratio, true)
    }
    const { landing } = tracker.setTimelineScrubbing(false, scrollLeft.value)
    activeScrollSource = 'scroll'
    if (landing) {
      lastScrollDirection.value = landing.direction
      flushLanding('timeline-release')
    } else {
      setFastScrolling(false)
    }
  }

  function notifyDragStart(): void {
    activeScrollSource = 'drag'
    tracker.setPointerDragging(true, scrollLeft.value)
  }

  function notifyDragMove(nextLeft: number, _delta: number, timeMs: number): void {
    activeScrollSource = 'drag'
    const res = tracker.recordScroll(nextLeft, timeMs, {
      viewportWidth: viewportWidth.value,
      source: 'drag',
    })
    scrollDirection.value = res.snapshot.direction
    lastScrollDirection.value = res.snapshot.lastDirection
    if (res.enteredFast) setFastScrolling(true)
  }

  function notifyDragEnd(_vel: number, willCoast: boolean, endLeft: number): void {
    tracker.setPointerDragging(false, endLeft)
    if (!willCoast) {
      activeScrollSource = 'scroll'
      flushLanding('drag-end')
    }
  }

  function notifyInertiaStart(_vel: number, startLeft: number): void {
    activeScrollSource = 'inertia'
    tracker.setInertiaCoasting(true, startLeft)
  }

  function notifyInertiaEnd(endLeft: number): void {
    const { landing } = tracker.setInertiaCoasting(false, endLeft)
    activeScrollSource = 'scroll'
    if (landing) flushLanding('inertia-stop')
  }

  function notifyWheelScroll(deltaX: number): void {
    activeScrollSource = 'wheel'
    if (Math.abs(deltaX) > 0.5) {
      const snap = tracker.setDirectionHint(deltaX, 'wheel')
      scrollDirection.value = snap.direction
      lastScrollDirection.value = snap.lastDirection
    }
  }

  function reset(initialLeft = 0): void {
    clearSettleTimer()
    scrollDirection.value = 0
    lastScrollDirection.value = 0
    isFastScrolling.value = false
    activeScrollSource = 'scroll'
    tracker.reset(initialLeft)
  }

  return {
    scrollDirection,
    lastScrollDirection,
    isFastScrolling,
    syncViewportQueue,
    flushLanding,
    handlePause,
    handleResume,
    healViewportCards,
    setFastScrolling,
    setTimelineScrubbing,
    recordScrollEvent,
    recordProgrammaticJump,
    checkRatioPrefetch,
    notifyDragStart,
    notifyDragMove,
    notifyDragEnd,
    notifyInertiaStart,
    notifyInertiaEnd,
    notifyWheelScroll,
    clearSettleTimer,
    reset,
    isInteractionActive: () => {
      const snap = tracker.getSnapshot()
      return snap.pointerDragging || snap.inertiaCoasting || snap.timelineScrubbing
    },
    getGeneration: () => tracker.getSnapshot().generation,
  }
}
