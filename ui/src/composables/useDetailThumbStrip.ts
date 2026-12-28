import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch, type Ref } from 'vue'
import type { WorkItem } from '../types'

// 底部缩略图横向瀑布流配置（行高 200px，按原图真实比例计算宽度，零裁切完整展示）
const STRIP_ROW_HEIGHT = 200
const STRIP_GAP = 12
const STRIP_MIN_CARD_W = 72
const STRIP_MAX_CARD_W = 560
const STRIP_OVERSCAN_PX = 320

export function stripItemKey(it: WorkItem): string {
  return `${it.source}:${it.id}:${it.media_index ?? 0}`
}

export function useDetailThumbStrip(opts: {
  items: Ref<WorkItem[]>
  currentIndex: Ref<number>
}) {
  const stripScrollEl = ref<HTMLElement | null>(null)
  const stripScrollLeft = ref(0)
  const stripViewportW = ref(900)
  const stripScrolling = ref(false)
  const stripLoadedKeys = new Set<string>()
  const stripLiveAspectRatios = shallowRef<Record<string, number>>({})
  const pendingStripRatioPatches = new Map<string, number>()

  let stripScrollIdleTimer: ReturnType<typeof setTimeout> | null = null
  let stripRatioFlushTimer: ReturnType<typeof setTimeout> | null = null
  let stripScrollRafId: number | null = null
  let pendingStripScrollVal = 0
  let stripResizeObs: ResizeObserver | null = null

  function getStripAspectRatio(it: WorkItem): number {
    const live = stripLiveAspectRatios.value[stripItemKey(it)]
    if (live && Number.isFinite(live) && live > 0) return live
    const cw = Number(it.cover_width)
    const ch = Number(it.cover_height)
    if (Number.isFinite(cw) && cw > 0 && Number.isFinite(ch) && ch > 0) {
      return cw / ch
    }
    return 1
  }

  function calcStripCardWidth(ar: number): number {
    const safeAr = Number.isFinite(ar) && ar > 0 ? ar : 1
    return Math.min(STRIP_MAX_CARD_W, Math.max(STRIP_MIN_CARD_W, Math.round(safeAr * STRIP_ROW_HEIGHT)))
  }

  const stripLayout = computed(() => {
    const list = opts.items.value
    const positions: Array<{ left: number; width: number }> = new Array(list.length)
    let curLeft = 0
    for (let i = 0; i < list.length; i++) {
      const w = calcStripCardWidth(getStripAspectRatio(list[i]))
      positions[i] = { left: curLeft, width: w }
      curLeft += w + STRIP_GAP
    }
    return {
      positions,
      totalWidth: Math.max(0, curLeft - STRIP_GAP),
    }
  })

  const totalStripWidth = computed(() => stripLayout.value.totalWidth)

  const canScrollLeft = computed(() => stripScrollLeft.value > 2)
  const canScrollRight = computed(
    () =>
      totalStripWidth.value > stripViewportW.value + 2 &&
      stripScrollLeft.value < totalStripWidth.value - stripViewportW.value - 2,
  )

  function scrollStripBy(dir: -1 | 1) {
    const el = stripScrollEl.value
    if (!el) return
    if (dir < 0 && !canScrollLeft.value) return
    if (dir > 0 && !canScrollRight.value) return
    const step = Math.max(240, Math.round(stripViewportW.value * 0.78))
    el.scrollBy({ left: dir * step, behavior: 'smooth' })
  }

  const visibleStripEntries = computed(() => {
    const list = opts.items.value
    const positions = stripLayout.value.positions
    if (list.length === 0 || positions.length === 0) return []

    const minLeft = Math.max(0, stripScrollLeft.value - STRIP_OVERSCAN_PX)
    const maxRight = stripScrollLeft.value + stripViewportW.value + STRIP_OVERSCAN_PX

    let lo = 0
    let hi = list.length - 1
    let start = list.length
    while (lo <= hi) {
      const mid = (lo + hi) >> 1
      const pos = positions[mid]
      if (pos.left + pos.width >= minLeft) {
        start = mid
        hi = mid - 1
      } else {
        lo = mid + 1
      }
    }

    const out: Array<{ item: WorkItem; idx: number; left: number; width: number }> = []
    for (let i = start; i < list.length; i++) {
      const pos = positions[i]
      if (pos.left > maxRight) break
      out.push({ item: list[i], idx: i, left: pos.left, width: pos.width })
    }
    return out
  })

  function flushStripRatioPatches() {
    if (stripRatioFlushTimer) {
      clearTimeout(stripRatioFlushTimer)
      stripRatioFlushTimer = null
    }
    if (pendingStripRatioPatches.size === 0) return

    const layoutPositions = stripLayout.value.positions
    const items = opts.items.value
    const scrollCutoff = stripScrollLeft.value
    let deltaLeft = 0

    if (stripScrollEl.value && scrollCutoff > 0) {
      for (let i = 0; i < items.length; i++) {
        const pos = layoutPositions[i]
        if (!pos) break
        if (pos.left + pos.width > scrollCutoff) break
        const patchedAr = pendingStripRatioPatches.get(stripItemKey(items[i]))
        if (patchedAr !== undefined) {
          deltaLeft += calcStripCardWidth(patchedAr) - pos.width
        }
      }
    }

    const nextMap: Record<string, number> =
      Object.keys(stripLiveAspectRatios.value).length > 10000 ? {} : { ...stripLiveAspectRatios.value }
    for (const [k, v] of pendingStripRatioPatches.entries()) {
      nextMap[k] = v
    }
    pendingStripRatioPatches.clear()
    stripLiveAspectRatios.value = nextMap

    if (deltaLeft !== 0 && stripScrollEl.value) {
      nextTick(() => {
        if (stripScrollEl.value) {
          stripScrollEl.value.scrollLeft = Math.max(0, stripScrollEl.value.scrollLeft + deltaLeft)
          stripScrollLeft.value = stripScrollEl.value.scrollLeft
        }
      })
    }
  }

  function shouldLoadStripImg(item: WorkItem): boolean {
    return !stripScrolling.value || stripLoadedKeys.has(stripItemKey(item))
  }

  function onStripImgLoad(ev: Event, item: WorkItem) {
    const key = stripItemKey(item)
    if (stripLoadedKeys.size > 4000) stripLoadedKeys.clear()
    stripLoadedKeys.add(key)
    const img = ev.target as HTMLImageElement
    if (!img || !img.naturalWidth || !img.naturalHeight) return
    const naturalAr = img.naturalWidth / img.naturalHeight
    if (!Number.isFinite(naturalAr) || naturalAr <= 0) return
    if (Math.abs(naturalAr - getStripAspectRatio(item)) > 0.03) {
      pendingStripRatioPatches.set(key, naturalAr)
      if (!stripRatioFlushTimer) {
        stripRatioFlushTimer = setTimeout(flushStripRatioPatches, 160)
      }
    }
  }

  function scrollActiveThumbIntoStrip(smooth = true) {
    if (!stripScrollEl.value) return
    const el = stripScrollEl.value
    stripViewportW.value = Math.max(300, el.clientWidth)
    const pos = stripLayout.value.positions[opts.currentIndex.value]
    if (!pos) {
      stripScrollLeft.value = el.scrollLeft
      return
    }
    const targetLeft = Math.max(0, pos.left + pos.width / 2 - el.clientWidth / 2)
    el.scrollTo({ left: targetLeft, behavior: smooth ? 'smooth' : 'auto' })
    if (!smooth) {
      stripScrollLeft.value = el.scrollLeft
    }
  }

  function onStripScroll(ev: Event) {
    const el = ev.target as HTMLElement
    pendingStripScrollVal = el.scrollLeft
    if (!stripScrolling.value) stripScrolling.value = true
    if (stripScrollIdleTimer) clearTimeout(stripScrollIdleTimer)
    stripScrollIdleTimer = setTimeout(() => {
      stripScrollIdleTimer = null
      stripScrolling.value = false
    }, 120)
    if (stripScrollRafId !== null) return
    stripScrollRafId = requestAnimationFrame(() => {
      stripScrollRafId = null
      stripScrollLeft.value = pendingStripScrollVal
    })
  }

  function onStripWheel(ev: WheelEvent) {
    if (ev.ctrlKey || !stripScrollEl.value) return
    if (Math.abs(ev.deltaY) > Math.abs(ev.deltaX)) {
      ev.preventDefault()
      ev.stopPropagation()
      stripScrollEl.value.scrollLeft += ev.deltaY * 1.35
    }
  }

  watch(
    () => opts.items.value.length,
    async () => {
      await nextTick()
      scrollActiveThumbIntoStrip(false)
    },
  )

  onMounted(() => {
    if (stripScrollEl.value) {
      stripViewportW.value = Math.max(300, stripScrollEl.value.clientWidth)
      stripScrollLeft.value = stripScrollEl.value.scrollLeft
      stripResizeObs = new ResizeObserver(() => {
        if (stripScrollEl.value) {
          stripViewportW.value = Math.max(300, stripScrollEl.value.clientWidth)
          stripScrollLeft.value = stripScrollEl.value.scrollLeft
        }
      })
      stripResizeObs.observe(stripScrollEl.value)
    }
    scrollActiveThumbIntoStrip(false)
  })

  onBeforeUnmount(() => {
    stripResizeObs?.disconnect()
    if (stripRatioFlushTimer) clearTimeout(stripRatioFlushTimer)
    if (stripScrollIdleTimer) clearTimeout(stripScrollIdleTimer)
    if (stripScrollRafId !== null) cancelAnimationFrame(stripScrollRafId)
  })

  return {
    stripScrollEl,
    totalStripWidth,
    canScrollLeft,
    canScrollRight,
    visibleStripEntries,
    scrollStripBy,
    shouldLoadStripImg,
    onStripImgLoad,
    scrollActiveThumbIntoStrip,
    onStripScroll,
    onStripWheel,
  }
}
