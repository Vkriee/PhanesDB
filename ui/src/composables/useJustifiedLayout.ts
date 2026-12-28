import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch, type ComputedRef, type Ref } from 'vue'
import type { WorkItem } from '../types'
import {
  computeJustifiedLayout,
  LAYOUT_GAP,
  layoutItemKey,
  type IncrementalLayoutCache,
  type LayoutCell,
  type LayoutRow,
} from './justifiedLayoutCore'

export type { LayoutCell, LayoutRow }

const OVERSCAN_PX = 260
const SINGLE_JUMP_SETTLE_MS = 55
const CONTINUOUS_SETTLE_MS = 120
const OVERSCAN_DELAY_MS = 95

interface UseJustifiedLayoutDeps {
  scrollEl: Ref<HTMLElement | null>
  items: ComputedRef<WorkItem[]>
  targetRowHeight: ComputedRef<number>
  initialScrollTop: ComputedRef<number | undefined>
  totalCount: ComputedRef<number | undefined>
  loadingMore: ComputedRef<boolean | undefined>
  paused: ComputedRef<boolean | undefined>
  isRulerScrubbing: Ref<boolean>
  onScrollPositionChange: (top: number) => void
  onScrollDismissHover: () => void
  onNeedMoreForIndex?: (targetIndex: number) => void
  onReachBottom?: () => void
}

export function useJustifiedLayout(deps: UseJustifiedLayoutDeps) {
  const {
    scrollEl,
    items,
    targetRowHeight,
    initialScrollTop,
    totalCount,
    loadingMore,
    paused,
    isRulerScrubbing,
    onScrollPositionChange,
    onScrollDismissHover,
    onNeedMoreForIndex,
    onReachBottom,
  } = deps

  const containerWidth = ref(1080)
  const viewportHeight = ref(720)
  const scrollTop = ref(0)

  // 实时修正缩略图自然比例（批量防抖 + 仅从受影响行局部重排）
  const liveAspectRatios = shallowRef<Record<string, number>>({})
  const pendingRatioPatches = new Map<string, number>()
  let pendingMinRatioIdx = Number.POSITIVE_INFINITY
  let activeRatioReflowStartIdx: number | null = null
  let ratioFlushTimer: ReturnType<typeof setTimeout> | null = null
  let layoutCache: IncrementalLayoutCache | null = null

  // 视口优先 + 滚动停顿延迟加载（区分单次跳滚与连续拖拽滚动）
  const isFastScrolling = ref(false)
  const overscanReady = ref(true)
  const loadedThumbKeys = new Set<string>()
  let consecutiveFastJumps = 0
  let lastScrollTopSeen = 0
  let scrollRafId: number | null = null
  let pendingScrollVal = 0
  let settleTimer: ReturnType<typeof setTimeout> | null = null
  let overscanTimer: ReturnType<typeof setTimeout> | null = null
  let resizeObs: ResizeObserver | null = null
  let pendingRestoreScrollTop: number | null =
    initialScrollTop.value && initialScrollTop.value > 0 ? initialScrollTop.value : null
  let lastProgrammaticScrollTop = -1

  function flushRatioPatches() {
    if (ratioFlushTimer) {
      clearTimeout(ratioFlushTimer)
      ratioFlushTimer = null
    }
    if (pendingRatioPatches.size === 0) return
    if (isFastScrolling.value) {
      ratioFlushTimer = setTimeout(flushRatioPatches, 200)
      return
    }
    const nextMap = { ...liveAspectRatios.value }
    for (const [k, v] of pendingRatioPatches.entries()) {
      nextMap[k] = v
    }
    activeRatioReflowStartIdx = Number.isFinite(pendingMinRatioIdx) ? pendingMinRatioIdx : null
    pendingRatioPatches.clear()
    pendingMinRatioIdx = Number.POSITIVE_INFINITY
    liveAspectRatios.value = nextMap
  }

  function onThumbLoad(ev: Event, item: WorkItem, itemIndex?: number) {
    const key = layoutItemKey(item)
    if (loadedThumbKeys.size > 6000) loadedThumbKeys.clear()
    loadedThumbKeys.add(key)

    const img = ev.target as HTMLImageElement
    if (!img || !img.naturalWidth || !img.naturalHeight) return
    const naturalAr = img.naturalWidth / img.naturalHeight
    const dbAr = (Number(item.cover_width) || 1000) / Math.max(1, Number(item.cover_height) || 1000)
    if (Math.abs(naturalAr - dbAr) > 0.04) {
      pendingRatioPatches.set(key, naturalAr)
      if (typeof itemIndex === 'number' && itemIndex >= 0 && itemIndex < pendingMinRatioIdx) {
        pendingMinRatioIdx = itemIndex
      }
      if (!ratioFlushTimer) {
        ratioFlushTimer = setTimeout(flushRatioPatches, 360)
      }
    }
  }

  function isRowInViewport(row: LayoutRow): boolean {
    return row.top + row.height >= scrollTop.value && row.top <= scrollTop.value + viewportHeight.value
  }

  function shouldLoadCell(row: LayoutRow, cell: LayoutCell): boolean {
    if (loadedThumbKeys.has(layoutItemKey(cell.item))) return true
    if (isFastScrolling.value) return false
    if (isRowInViewport(row)) return true
    return overscanReady.value
  }

  // 同一行严格等高、不同图严格遵循原图真实比例不等宽（增量追加 + 局部比例重排）
  const layoutResult = computed(() => {
    const W = Math.max(320, containerWidth.value)
    const targetH = Math.max(130, targetRowHeight.value || 247)
    const list = items.value
    const ratios = liveAspectRatios.value
    const reflowStart = activeRatioReflowStartIdx
    activeRatioReflowStartIdx = null

    const res = computeJustifiedLayout({
      W,
      targetH,
      list,
      ratios,
      reflowStart,
      prev: layoutCache,
    })
    layoutCache = res.cache
    return { rows: res.rows, totalHeight: res.totalHeight, itemIndexToRow: res.itemIndexToRow }
  })

  const effectiveTotalHeight = computed(() => {
    const loadedH = layoutResult.value.totalHeight
    const loadedCount = items.value.length
    const targetTotal = Math.max(loadedCount, Number(totalCount.value || 0))
    if (targetTotal <= loadedCount || targetTotal === 0) return loadedH
    const W = Math.max(320, containerWidth.value)
    const targetH = Math.max(130, targetRowHeight.value || 247)
    const avgHeightPerItem =
      loadedCount > 0 && loadedH > 0
        ? loadedH / loadedCount
        : (targetH + LAYOUT_GAP) / Math.max(1, W / (targetH * 0.85 + LAYOUT_GAP))
    return Math.round(loadedH + (targetTotal - loadedCount) * avgHeightPerItem)
  })

  const maxScrollTop = computed(() => Math.max(0, effectiveTotalHeight.value - viewportHeight.value))

  const currentScrollRatio = computed(() => {
    if (maxScrollTop.value <= 0) return 0
    return Math.min(1, Math.max(0, scrollTop.value / maxScrollTop.value))
  })

  // 二分查找当前视口可见行区间，保证 8.5 万+ 图库 120fps 丝滑虚拟滚动
  const visibleRows = computed(() => {
    const rows = layoutResult.value.rows
    if (rows.length === 0) return []
    const minTop = Math.max(0, scrollTop.value - OVERSCAN_PX)
    const maxBottom = scrollTop.value + viewportHeight.value + OVERSCAN_PX

    let lo = 0
    let hi = rows.length - 1
    let startIdx = 0
    while (lo <= hi) {
      const mid = (lo + hi) >> 1
      if (rows[mid].top + rows[mid].height >= minTop) {
        startIdx = mid
        hi = mid - 1
      } else {
        lo = mid + 1
      }
    }

    const out: LayoutRow[] = []
    for (let r = startIdx; r < rows.length; r++) {
      if (rows[r].top > maxBottom) break
      out.push(rows[r])
    }
    return out
  })

  const isViewportUnloaded = computed(() => {
    const hasMore = loadingMore.value || Number(totalCount.value || 0) > items.value.length
    if (!hasMore || items.value.length === 0) return false
    return visibleRows.value.length === 0 && scrollTop.value > layoutResult.value.totalHeight - 80
  })

  function notifyNeedMoreForScroll(targetTop: number) {
    if (!onNeedMoreForIndex) return
    const loadedCount = items.value.length
    const targetTotal = Math.max(loadedCount, Number(totalCount.value || 0))
    const totalH = effectiveTotalHeight.value
    if (loadedCount <= 0 || targetTotal <= loadedCount || totalH <= 0) return
    if (targetTop + viewportHeight.value <= layoutResult.value.totalHeight - 300) return
    const bottomRatio = Math.min(1, (targetTop + viewportHeight.value) / totalH)
    const estimatedIdx = Math.min(targetTotal, Math.ceil(bottomRatio * targetTotal) + 120)
    if (estimatedIdx > loadedCount) {
      onNeedMoreForIndex(estimatedIdx)
    }
  }

  function notifyReachBottomIfNeeded(targetTop: number) {
    if (!onReachBottom || items.value.length === 0) return
    const loadedH = layoutResult.value.totalHeight
    if (loadedH <= 0) return
    if (targetTop + viewportHeight.value >= loadedH - 520) {
      onReachBottom()
    }
  }

  function measureContainer() {
    if (!scrollEl.value) return
    containerWidth.value = Math.max(320, scrollEl.value.clientWidth - 6)
    viewportHeight.value = Math.max(300, scrollEl.value.clientHeight)
  }

  function applyPendingScrollRestore() {
    if (paused.value || pendingRestoreScrollTop === null || !scrollEl.value || items.value.length === 0) return
    const target = pendingRestoreScrollTop
    const loadedMaxSc = Math.max(0, layoutResult.value.totalHeight - viewportHeight.value)
    if (loadedMaxSc >= target - 80 || !loadingMore.value) {
      pendingRestoreScrollTop = null
    }
    nextTick(() => {
      if (paused.value || !scrollEl.value) return
      measureContainer()
      requestAnimationFrame(() => {
        if (paused.value || !scrollEl.value) return
        const curMax = Math.max(0, effectiveTotalHeight.value - viewportHeight.value)
        const clamped = Math.min(Math.max(0, target), curMax)
        lastProgrammaticScrollTop = clamped
        scrollEl.value.scrollTop = clamped
        scrollTop.value = clamped
        lastScrollTopSeen = clamped
      })
    })
  }

  function scheduleScrollSettle(delayMs: number) {
    if (settleTimer) clearTimeout(settleTimer)
    if (overscanTimer) clearTimeout(overscanTimer)
    settleTimer = setTimeout(() => {
      isFastScrolling.value = false
      consecutiveFastJumps = 0
      overscanTimer = setTimeout(() => {
        overscanReady.value = true
      }, OVERSCAN_DELAY_MS)
    }, delayMs)
  }

  function markFastScrollJump(forceContinuous = false) {
    isFastScrolling.value = true
    overscanReady.value = false
    consecutiveFastJumps = forceContinuous ? Math.max(2, consecutiveFastJumps + 1) : consecutiveFastJumps + 1
    const settleMs =
      forceContinuous || consecutiveFastJumps > 1 ? CONTINUOUS_SETTLE_MS : SINGLE_JUMP_SETTLE_MS
    scheduleScrollSettle(settleMs)
  }

  function onScroll(ev: Event) {
    if (paused.value) return
    const el = ev.target as HTMLElement
    pendingScrollVal = el.scrollTop
    onScrollDismissHover()
    if (scrollRafId !== null) return
    scrollRafId = requestAnimationFrame(() => {
      scrollRafId = null
      if (paused.value) return
      const nextTop = pendingScrollVal
      const delta = Math.abs(nextTop - lastScrollTopSeen)
      lastScrollTopSeen = nextTop
      scrollTop.value = nextTop
      if (pendingRestoreScrollTop !== null) {
        if (lastProgrammaticScrollTop >= 0 && Math.abs(nextTop - lastProgrammaticScrollTop) > 80) {
          pendingRestoreScrollTop = null
          onScrollPositionChange(nextTop)
        }
      } else {
        onScrollPositionChange(nextTop)
      }
      notifyNeedMoreForScroll(nextTop)
      notifyReachBottomIfNeeded(nextTop)
      if (isRulerScrubbing.value) {
        markFastScrollJump(true)
      } else if (delta > 420) {
        markFastScrollJump(false)
      } else if (isFastScrolling.value) {
        consecutiveFastJumps++
        scheduleScrollSettle(CONTINUOUS_SETTLE_MS)
      }
    })
  }

  function scrubToRatio(ratio: number, smooth = false) {
    if (!scrollEl.value) return
    const targetTop = ratio * maxScrollTop.value
    notifyNeedMoreForScroll(targetTop)
    scrollEl.value.scrollTo({ top: targetTop, behavior: smooth ? 'smooth' : 'auto' })
  }

  function scrollToExtreme(where: 'top' | 'bottom') {
    if (!scrollEl.value) return
    markFastScrollJump(false)
    const targetTop = where === 'top' ? 0 : effectiveTotalHeight.value + 200
    if (where === 'bottom') notifyNeedMoreForScroll(targetTop)
    scrollEl.value.scrollTo({
      top: targetTop,
      behavior: 'smooth',
    })
  }

  watch(items, () => {
    measureContainer()
    applyPendingScrollRestore()
    nextTick(() => {
      if (!paused.value && scrollEl.value) {
        notifyReachBottomIfNeeded(scrollEl.value.scrollTop)
      }
    })
  })

  watch(loadingMore, (isMore) => {
    if (!isMore && pendingRestoreScrollTop !== null) applyPendingScrollRestore()
  })

  watch(paused, (isPaused) => {
    if (!isPaused && scrollEl.value) {
      nextTick(() => {
        measureContainer()
        if (!scrollEl.value) return
        const target = scrollTop.value
        if (Math.abs(scrollEl.value.scrollTop - target) > 2) {
          lastProgrammaticScrollTop = target
          scrollEl.value.scrollTop = target
        }
      })
    }
  })

  onMounted(() => {
    measureContainer()
    if (scrollEl.value) {
      resizeObs = new ResizeObserver(() => measureContainer())
      resizeObs.observe(scrollEl.value)
      if (pendingRestoreScrollTop !== null) {
        applyPendingScrollRestore()
      } else {
        scrollEl.value.scrollTop = 0
        scrollTop.value = 0
        lastScrollTopSeen = 0
      }
    }
  })

  onBeforeUnmount(() => {
    resizeObs?.disconnect()
    if (ratioFlushTimer) clearTimeout(ratioFlushTimer)
    if (settleTimer) clearTimeout(settleTimer)
    if (overscanTimer) clearTimeout(overscanTimer)
    if (scrollRafId !== null) cancelAnimationFrame(scrollRafId)
  })

  return {
    layoutResult,
    effectiveTotalHeight,
    maxScrollTop,
    currentScrollRatio,
    visibleRows,
    isViewportUnloaded,
    isRowInViewport,
    shouldLoadCell,
    onThumbLoad,
    onScroll,
    scrubToRatio,
    scrollToExtreme,
  }
}
