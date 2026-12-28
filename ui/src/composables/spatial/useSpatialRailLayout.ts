// @role: 横向多行网格响应式排版、虚拟切片与按需取图 Composable
import {
  computed,
  nextTick,
  onBeforeUnmount,
  ref,
  shallowRef,
  watch,
  type InjectionKey,
  type Ref,
} from 'vue'
import type { WorkItem } from '../../types/media.ts'
import {
  computeIndexScrollLeft,
  computePageScrollTarget,
  computeSpatialRailLayout,
  DEFAULT_SPATIAL_RAIL_PREFS,
  estimateCurrentFirstIndex,
  MIN_RAIL_VIEWPORT_WIDTH,
  normalizeSpatialRailPrefs,
  resolveRailEdgeInsets,
  sliceVisibleRailCards,
  SPATIAL_RAIL_LIMITS,
  spatialItemKey,
  type SpatialRailCard,
  type SpatialRailDensity,
  type SpatialRailLayoutConfig,
  type SpatialRailLayoutMode,
  type SpatialRailLayoutResult,
  type SpatialRailPreferences,
} from './spatialRailLayoutCore.ts'

import type { FastScrollConfig } from './spatialFastScrollCore.ts'
import { useRailFastScrollBridge } from './useRailFastScrollBridge.ts'
import {
  buildSpatialLruKey,
  SPATIAL_PRIORITY,
  useSpatialLruQueue,
  type SpatialLoadPriority,
  type SpatialLruQueueBinding,
  type SpatialLruQueueController,
  type SpatialScrollDirection,
} from './useSpatialLruQueue.ts'
import {
  AUTO_THUMB_RETRY_COOLDOWN_MS,
  createSpatialThumbFailureTracker,
  MAX_DELTA_PREFETCH_COUNT,
  selectDeltaPrefetchCards,
  selectNewlyAddedCards,
} from './useSpatialThumbRetry.ts'

export {
  AUTO_THUMB_RETRY_COOLDOWN_MS,
  DEFAULT_SPATIAL_RAIL_PREFS,
  MIN_RAIL_VIEWPORT_WIDTH,
  normalizeSpatialRailPrefs,
  resolveRailEdgeInsets,
  SPATIAL_PRIORITY,
  SPATIAL_RAIL_LIMITS,
  spatialItemKey,
  type SpatialLoadPriority,
  type SpatialLruQueueBinding,
  type SpatialRailCard,
  type SpatialRailDensity,
  type SpatialRailLayoutConfig,
  type SpatialRailLayoutMode,
  type SpatialRailLayoutResult,
  type SpatialRailPreferences,
  type SpatialScrollDirection,
}

export const SPATIAL_RAIL_PREFS_KEY: InjectionKey<Ref<SpatialRailPreferences>> = Symbol(
  'phanesdb.spatialRailPrefs',
)

const DEFAULT_VIEWPORT_WIDTH = 1200
const DEFAULT_VIEWPORT_HEIGHT = 600
const OVERSCAN_PX = 480
const RATIO_DRIFT_THRESHOLD = 0.04
const RATIO_FLUSH_DELAY_MS = 280
const EDGE_TOLERANCE_PX = 2
const DEFAULT_RAIL_LRU_MAX_ENTRIES = 320
const DEFAULT_RAIL_LRU_CONCURRENCY = 4
const DATASET_ANCHOR_SAMPLE_SIZE = 16

function collectDatasetAnchorSample(list: WorkItem[]): Set<string> {
  const sample = new Set<string>()
  const limit = Math.min(list.length, DATASET_ANCHOR_SAMPLE_SIZE)
  for (let i = 0; i < limit; i++) sample.add(spatialItemKey(list[i]))
  return sample
}

function hasDatasetOverlap(prevSample: ReadonlySet<string>, list: WorkItem[]): boolean {
  if (prevSample.size === 0 || list.length === 0) return false
  for (let i = 0; i < list.length; i++) {
    if (prevSample.has(spatialItemKey(list[i]))) return true
  }
  return false
}

export interface UseSpatialRailLayoutOptions {
  scrollEl: Ref<HTMLElement | null>
  items: Ref<WorkItem[]>
  density: Ref<SpatialRailDensity>
  targetRowHeight?: Ref<number | undefined>
  rows?: Ref<number | undefined>
  rowGap?: Ref<number | undefined>
  colGap?: Ref<number | undefined>
  paddingTop?: Ref<number | undefined>
  paddingBottom?: Ref<number | undefined>
  paddingLeft?: Ref<number | undefined>
  paddingRight?: Ref<number | undefined>
  layoutMode?: Ref<SpatialRailLayoutMode | undefined>
  totalCount?: Ref<number | undefined>
  loadingMore?: Ref<boolean | undefined>
  paused?: Ref<boolean | undefined>
  scrollKey?: Ref<string | undefined>
  initialScrollLeft?: Ref<number | undefined>
  resolveThumbUrl?: (item: WorkItem) => string
  lruQueue?: SpatialLruQueueController<string>
  lruMaxEntries?: number
  lruMaxConcurrency?: number
  fastScrollConfig?: Partial<FastScrollConfig>
  onThumbEvict?: (key: string) => void
  onDatasetReset?: () => void
  onScrollPositionChange?: (left: number) => void
  onNeedMoreForIndex?: (targetIndex: number) => void
  onReachEnd?: () => void
}

export function useSpatialRailLayout(options: UseSpatialRailLayoutOptions) {
  const {
    scrollEl,
    items,
    density,
    targetRowHeight,
    rows,
    rowGap,
    colGap,
    paddingTop,
    paddingBottom,
    paddingLeft,
    paddingRight,
    layoutMode,
    totalCount,
    loadingMore,
    paused,
    scrollKey,
    initialScrollLeft,
    resolveThumbUrl,
    lruQueue: externalLruQueue,
    lruMaxEntries,
    lruMaxConcurrency,
    fastScrollConfig,
    onThumbEvict,
    onDatasetReset,
    onScrollPositionChange,
    onNeedMoreForIndex,
    onReachEnd,
  } = options

  const viewportWidth = ref(DEFAULT_VIEWPORT_WIDTH)
  const viewportHeight = ref(DEFAULT_VIEWPORT_HEIGHT)
  const scrollLeft = ref(0)
  const ratios = shallowRef<Record<string, number>>({})
  const pendingRatioPatches = new Map<string, number>()

  let ratioFlushTimer: ReturnType<typeof setTimeout> | null = null
  let resizeObserver: ResizeObserver | null = null
  let datasetAnchorSample = new Set<string>()
  let knownCardKeys = new Set<string>()
  let clearingLru = false
  let unmounted = false

  const thumbFailures = createSpatialThumbFailureTracker(() => unmounted)

  function resolveCardCacheKey(card: Pick<SpatialRailCard, 'key' | 'item'>): string {
    if (!resolveThumbUrl) return card.key
    const url = resolveThumbUrl(card.item)
    return url ? buildSpatialLruKey(card.item, url) : card.key
  }

  function handleThumbEvict(cacheKey: string): void {
    if (unmounted || clearingLru || !cacheKey) return
    onThumbEvict?.(cacheKey)
  }

  const lruQueue = useSpatialLruQueue({
    externalQueue: externalLruQueue,
    useSharedPool: !externalLruQueue,
    maxEntries: lruMaxEntries ?? DEFAULT_RAIL_LRU_MAX_ENTRIES,
    maxConcurrency: lruMaxConcurrency ?? DEFAULT_RAIL_LRU_CONCURRENCY,
    paused,
    onEvict: (key) => handleThumbEvict(key),
  })
  let pendingRestoreLeft: number | null =
    typeof initialScrollLeft?.value === 'number' &&
    Number.isFinite(initialScrollLeft.value) &&
    initialScrollLeft.value > 0
      ? initialScrollLeft.value
      : null
  let hasRestoredInitialScroll = pendingRestoreLeft === null

  function clearRatioFlushTimer(): void {
    if (ratioFlushTimer !== null) {
      clearTimeout(ratioFlushTimer)
      ratioFlushTimer = null
    }
  }

  function disconnectResizeObserver(): void {
    if (resizeObserver) {
      resizeObserver.disconnect()
      resizeObserver = null
    }
  }

  function flushRatioPatches(): void {
    clearRatioFlushTimer()
    if (pendingRatioPatches.size === 0) return
    if (fastBridge.isFastScrolling.value) {
      ratioFlushTimer = setTimeout(flushRatioPatches, 180)
      return
    }
    const nextRatios = { ...ratios.value }
    let changed = false
    for (const [key, ratio] of pendingRatioPatches.entries()) {
      if (nextRatios[key] !== ratio) {
        nextRatios[key] = ratio
        changed = true
      }
    }
    pendingRatioPatches.clear()
    if (changed) {
      ratios.value = nextRatios
    }
  }

  function resetDatasetCaches(): void {
    clearRatioFlushTimer()
    pendingRatioPatches.clear()
    clearingLru = true
    try {
      // 共享池仅取消本作用域排队/在途任务，保留跨文件夹已缓存 blob: URL
      if (lruQueue.scopeId) {
        lruQueue.cancelCurrentScope()
      } else {
        lruQueue.setGeneration(lruQueue.getGeneration() + 1)
        lruQueue.clear()
      }
    } finally {
      clearingLru = false
    }
    thumbFailures.reset()
    knownCardKeys.clear()
    if (Object.keys(ratios.value).length > 0) {
      ratios.value = {}
    }
    scrollLeft.value = 0
    fastBridge.reset(0)
    if (hasRestoredInitialScroll && scrollEl.value) {
      scrollEl.value.scrollLeft = 0
    }
    onDatasetReset?.()
  }

  function syncViewportSize(el: HTMLElement): void {
    const nextW = Math.round(el.clientWidth)
    const nextH = Math.round(el.clientHeight)
    if (nextW > 0 && nextW !== viewportWidth.value) {
      viewportWidth.value = nextW
    }
    if (nextH > 0 && nextH !== viewportHeight.value) {
      viewportHeight.value = nextH
    }
  }

  function syncViewportMetrics(): number {
    const el = scrollEl.value
    if (!el) return scrollLeft.value
    syncViewportSize(el)
    const nextLeft = Math.max(0, el.scrollLeft)
    if (Math.abs(nextLeft - scrollLeft.value) > 0.5) {
      scrollLeft.value = nextLeft
    }
    return scrollLeft.value
  }

  const layout = computed<SpatialRailLayoutResult>(() =>
    computeSpatialRailLayout(items.value, ratios.value, {
      viewportWidth: viewportWidth.value,
      viewportHeight: viewportHeight.value,
      density: density.value,
      targetRowHeight: targetRowHeight?.value,
      rows: rows?.value,
      gapY: rowGap?.value,
      gapX: colGap?.value,
      paddingTop: paddingTop?.value,
      paddingBottom: paddingBottom?.value,
      paddingLeft: paddingLeft?.value,
      paddingRight: paddingRight?.value,
      layoutMode: layoutMode?.value,
    }),
  )

  const visibleCards = computed<SpatialRailCard[]>(() =>
    sliceVisibleRailCards(layout.value, scrollLeft.value, viewportWidth.value, OVERSCAN_PX),
  )

  const maxScrollLeft = computed(() =>
    Math.max(0, layout.value.totalWidth - viewportWidth.value),
  )

  const fastBridge = useRailFastScrollBridge({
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
    isThumbFailed: thumbFailures.isFailed,
    getThumbRetryToken: thumbFailures.getRetryToken,
    onThumbRetryCooldown: thumbFailures.tryConsumeCooldownRetry,
    onThumbLoadFailed: thumbFailures.markFailed,
    onThumbLoadSuccess: thumbFailures.clearFailedFlag,
    onNeedMoreForIndex,
    onReachEnd,
    onFlushRatioPatches: flushRatioPatches,
    hasPendingRatioPatches: () => pendingRatioPatches.size > 0,
  })

  const currentScrollRatio = computed(() => {
    const max = maxScrollLeft.value
    if (max <= 0) return 0
    return Math.min(1, Math.max(0, scrollLeft.value / max))
  })

  const canScrollLeft = computed(() => scrollLeft.value > EDGE_TOLERANCE_PX)
  const canScrollRight = computed(
    () => maxScrollLeft.value - scrollLeft.value > EDGE_TOLERANCE_PX,
  )

  const currentFirstIndex = computed(() =>
    estimateCurrentFirstIndex(layout.value, scrollLeft.value),
  )

  function tryRestoreInitialScroll(): void {
    if (hasRestoredInitialScroll || pendingRestoreLeft === null) return
    const el = scrollEl.value
    if (!el || layout.value.totalWidth <= 0) return

    const clamped = Math.min(maxScrollLeft.value, Math.max(0, pendingRestoreLeft))
    el.scrollLeft = clamped
    scrollLeft.value = clamped
    fastBridge.reset(clamped)
    hasRestoredInitialScroll = true
    pendingRestoreLeft = null
  }

  function isCardInViewport(card: SpatialRailCard): boolean {
    const left = scrollLeft.value
    const right = left + viewportWidth.value
    return card.x + card.width >= left && card.x <= right
  }

  function getCardPriority(card: SpatialRailCard): SpatialLoadPriority {
    return isCardInViewport(card) ? SPATIAL_PRIORITY.VIEWPORT : SPATIAL_PRIORITY.NEAR
  }

  function getCardSrc(card: SpatialRailCard): string | null {
    // 依赖 cacheVersion 实现淘汰/写入时的零漂移响应式更新
    void lruQueue.cacheVersion.value
    const cacheKey = resolveCardCacheKey(card)
    return lruQueue.peek(cacheKey) ?? null
  }

  function isCardFailed(card: SpatialRailCard): boolean {
    return thumbFailures.isFailed(resolveCardCacheKey(card))
  }

  function hasCardCache(card: SpatialRailCard): boolean {
    return lruQueue.has(resolveCardCacheKey(card))
  }

  function isCardInFlight(card: SpatialRailCard): boolean {
    return lruQueue.isInFlight(resolveCardCacheKey(card))
  }

  function isCardQueued(card: SpatialRailCard): boolean {
    return lruQueue.isQueued(resolveCardCacheKey(card))
  }

  function canRetryCard(card: SpatialRailCard): boolean {
    return thumbFailures.canRetry(resolveCardCacheKey(card))
  }

  const getCardRetryDelayMs = (card: SpatialRailCard): number | null => thumbFailures.getNextRetryDelayMs(resolveCardCacheKey(card))
  const markCardImageError = (card: SpatialRailCard): void => {
    const cacheKey = resolveCardCacheKey(card)
    if (!cacheKey) return
    thumbFailures.markFailed(cacheKey)
    if (lruQueue.has(cacheKey)) lruQueue.delete(cacheKey)
  }

  function retryBrokenCard(card: SpatialRailCard): boolean {
    if (paused?.value) return false
    const cacheKey = resolveCardCacheKey(card)
    if (!cacheKey || !thumbFailures.consumeRetry(cacheKey)) return false
    if (lruQueue.has(cacheKey)) {
      lruQueue.delete(cacheKey)
    }
    fastBridge.healViewportCards({
      forceIndices: [card.index],
      currentScrollLeft: scrollEl.value ? Math.max(0, scrollEl.value.scrollLeft) : scrollLeft.value,
      reason: 'probe',
    })
    return true
  }

  function clearFailedByWorkIds(source: string, workIds: readonly number[]): string[] {
    const cleared = thumbFailures.clearFailedByWorkIds(source, workIds)
    for (let i = 0; i < cleared.length; i++) {
      if (lruQueue.has(cleared[i])) lruQueue.delete(cleared[i])
    }
    return cleared
  }

  function prefetchByWorkIds(source: string, workIds: readonly number[]): number {
    const matched = selectDeltaPrefetchCards(layout.value.cards, source, workIds, MAX_DELTA_PREFETCH_COUNT)
    return matched.length > 0 ? fastBridge.prefetchNewCards(matched, MAX_DELTA_PREFETCH_COUNT) : 0
  }

  function probeViewport(opts?: {
    forceIndices?: Iterable<number>
    syncDom?: boolean
    reason?: 'resume' | 'probe' | 'settle' | 'inertia-stop' | 'manual'
  }): number {
    const domLeft = opts?.syncDom === false ? scrollLeft.value : syncViewportMetrics()
    return fastBridge.healViewportCards({
      forceIndices: opts?.forceIndices,
      currentScrollLeft: domLeft,
      allowClearFailed: thumbFailures.consumeRetry,
      reason: opts?.reason ?? 'probe',
    })
  }

  function shouldLoadCard(card: SpatialRailCard): boolean {
    const cacheKey = resolveCardCacheKey(card)
    if (lruQueue.has(cacheKey)) return true
    if (paused?.value) return false
    if (isCardInViewport(card)) return true
    if (fastBridge.isFastScrolling.value) return false
    return !resolveThumbUrl
  }

  function onThumbLoad(item: WorkItem, ev: Event): void {
    const key = spatialItemKey(item)
    thumbFailures.clearFailed(resolveCardCacheKey({ key, item }))
    const img = ev.target as HTMLImageElement | null
    if (!img || !img.naturalWidth || !img.naturalHeight) return
    const naturalAr = img.naturalWidth / img.naturalHeight
    if (!Number.isFinite(naturalAr) || naturalAr <= 0) return

    const dbWidth = Number(item.cover_width)
    const dbHeight = Number(item.cover_height)
    const hasDbDims =
      Number.isFinite(dbWidth) && Number.isFinite(dbHeight) && dbWidth > 0 && dbHeight > 0
    const dbAr = hasDbDims ? dbWidth / dbHeight : 1.0

    if (Math.abs(naturalAr - dbAr) > RATIO_DRIFT_THRESHOLD) {
      pendingRatioPatches.set(key, naturalAr)
      if (!ratioFlushTimer) {
        ratioFlushTimer = setTimeout(flushRatioPatches, RATIO_FLUSH_DELAY_MS)
      }
    }
  }

  function onScroll(): void {
    const el = scrollEl.value
    if (!el) return
    const nextLeft = Math.max(0, el.scrollLeft)
    const now = typeof performance !== 'undefined' ? performance.now() : Date.now()
    scrollLeft.value = nextLeft
    fastBridge.recordScrollEvent(nextLeft, now)
    onScrollPositionChange?.(nextLeft)
  }

  function scrollToLeft(left: number, smooth = true): void {
    const clamped = Math.min(maxScrollLeft.value, Math.max(0, Number.isFinite(left) ? left : 0))
    const prevLeft = scrollLeft.value
    const el = scrollEl.value
    if (el) el.scrollTo({ left: clamped, behavior: smooth ? 'smooth' : 'auto' })
    scrollLeft.value = clamped
    fastBridge.recordProgrammaticJump(prevLeft, clamped, smooth)
    onScrollPositionChange?.(clamped)
  }

  function scrollByPage(direction: 'left' | 'right', stepRatio?: number): void {
    const target = computePageScrollTarget({
      scrollLeft: scrollLeft.value,
      viewportWidth: viewportWidth.value,
      totalWidth: layout.value.totalWidth,
      direction,
      stepRatio,
    })
    scrollToLeft(target, true)
  }

  function scrollToRatio(ratio: number, smooth = false): void {
    const safeRatio = Number.isFinite(ratio) ? Math.min(1, Math.max(0, ratio)) : 0
    fastBridge.checkRatioPrefetch(safeRatio, false)
    scrollToLeft(maxScrollLeft.value * safeRatio, smooth)
  }

  function setTimelineScrubbing(active: boolean, ratio?: number): void {
    fastBridge.setTimelineScrubbing(active, ratio, (r) => scrollToRatio(r, false))
  }

  function scrollToIndex(
    index: number,
    smooth = true,
    align: 'start' | 'center' = 'start',
  ): void {
    const total = totalCount?.value ?? items.value.length
    if (index >= items.value.length && index < total) {
      onNeedMoreForIndex?.(index)
    }
    const target = computeIndexScrollLeft(layout.value, index, viewportWidth.value, align)
    scrollToLeft(target, smooth)
  }

  function scrollExtreme(where: 'start' | 'end', smooth = true): void {
    scrollToLeft(where === 'start' ? 0 : maxScrollLeft.value, smooth)
  }

  if (scrollKey) {
    watch(scrollKey, (nextKey, prevKey) => {
      if (nextKey === prevKey) return
      const raw = initialScrollLeft?.value
      pendingRestoreLeft =
        typeof raw === 'number' && Number.isFinite(raw) ? Math.max(0, raw) : 0
      hasRestoredInitialScroll = false
      resetDatasetCaches()
      datasetAnchorSample = new Set()
      nextTick(tryRestoreInitialScroll)
    })
  }

  watch(
    [
      items,
      () => items.value.length,
      () => (items.value.length > 0 ? spatialItemKey(items.value[0]) : ''),
    ],
    ([list, len]) => {
      if (len === 0) return
      let didReset = false
      if (datasetAnchorSample.size > 0 && !hasDatasetOverlap(datasetAnchorSample, list)) {
        resetDatasetCaches()
        didReset = true
      }
      datasetAnchorSample = collectDatasetAnchorSample(list)
      const prevKeys = knownCardKeys
      const shouldScanNew = !didReset && prevKeys.size > 0 && !loadingMore?.value && !paused?.value
      const nextKeys = new Set<string>()
      for (let i = 0; i < list.length; i++) nextKeys.add(spatialItemKey(list[i]))
      knownCardKeys = nextKeys
      nextTick(() => {
        tryRestoreInitialScroll()
        if (shouldScanNew) {
          const added = selectNewlyAddedCards(layout.value.cards, prevKeys, MAX_DELTA_PREFETCH_COUNT)
          if (added.length > 0) fastBridge.prefetchNewCards(added, MAX_DELTA_PREFETCH_COUNT)
        }
      })
    },
    { immediate: true },
  )

  watch(
    scrollEl,
    (el) => {
      disconnectResizeObserver()
      if (!el) return
      syncViewportSize(el)
      if (typeof ResizeObserver !== 'undefined') {
        resizeObserver = new ResizeObserver(() => {
          syncViewportSize(el)
        })
        resizeObserver.observe(el)
      }
      nextTick(tryRestoreInitialScroll)
    },
    { immediate: true },
  )

  watch(maxScrollLeft, (max) => {
    if (!hasRestoredInitialScroll && max > 0) {
      nextTick(tryRestoreInitialScroll)
      return
    }
    if (scrollLeft.value > max) {
      scrollLeft.value = max
    }
  })

  watch(
    () => Boolean(paused?.value),
    (isPaused, wasPaused) => {
      if (isPaused) {
        fastBridge.handlePause()
      } else if (wasPaused) {
        const domLeft = syncViewportMetrics()
        fastBridge.handleResume(domLeft)
      }
    },
  )

  watch(
    [visibleCards, scrollLeft, viewportWidth, () => Boolean(paused?.value)],
    () => {
      fastBridge.syncViewportQueue()
    },
    { immediate: true },
  )

  onBeforeUnmount(() => {
    unmounted = true
    disconnectResizeObserver()
    clearRatioFlushTimer()
    fastBridge.clearSettleTimer()
  })

  return {
    viewportWidth,
    viewportHeight,
    scrollLeft,
    scrollDirection: fastBridge.scrollDirection,
    lastScrollDirection: fastBridge.lastScrollDirection,
    maxScrollLeft,
    currentScrollRatio,
    currentFirstIndex,
    canScrollLeft,
    canScrollRight,
    isFastScrolling: fastBridge.isFastScrolling,
    ratios,
    layout,
    visibleCards,
    lruQueue,
    getCardPriority,
    flushLanding: fastBridge.flushLanding,
    setFastScrolling: fastBridge.setFastScrolling,
    setTimelineScrubbing,
    notifyDragStart: fastBridge.notifyDragStart,
    notifyDragMove: fastBridge.notifyDragMove,
    notifyDragEnd: fastBridge.notifyDragEnd,
    notifyInertiaStart: fastBridge.notifyInertiaStart,
    notifyInertiaEnd: fastBridge.notifyInertiaEnd,
    notifyWheelScroll: fastBridge.notifyWheelScroll,
    onThumbLoad,
    getCardSrc,
    isCardFailed,
    hasCardCache,
    isCardInFlight,
    isCardQueued,
    canRetryCard, getCardRetryDelayMs, markCardImageError,
    retryBrokenCard,
    clearFailedByWorkIds,
    prefetchByWorkIds,
    deltaRecoveryVersion: thumbFailures.recoveryVersion,
    probeViewport,
    isInteractionActive: fastBridge.isInteractionActive,
    shouldLoadCard,
    onScroll,
    scrollToLeft,
    scrollByPage,
    scrollToRatio,
    scrollToIndex,
    scrollExtreme,
  }
}
