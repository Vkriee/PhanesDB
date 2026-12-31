// @role: 主页默认收藏夹自由矩形装箱布局与定时淡化轮播 Vue Composable
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch, type Ref } from 'vue'
import { thumbUrl } from '../../api'
import type { HomeFavoritesEdge, WorkItem } from '../../types'
import { computeFreeRectPackLayout, DEFAULT_MOSAIC_EDGE_PADDING, workIdentityKey,
  type PackedRectSlot } from './freeRectPackCore'
import { createMosaicShuffleController, DEFAULT_FADE_IN_MS, DEFAULT_FADE_OUT_MS, SHUFFLE_MAX_BATCH,
  SHUFFLE_MAX_INTERVAL_MS, SHUFFLE_MIN_BATCH, SHUFFLE_MIN_INTERVAL_MS, type MosaicShuffleController,
  type MosaicSlotPhase, type MosaicSlotState } from './mosaicShuffleCore'

export type { MosaicSlotPhase, MosaicSlotState, PackedRectSlot }

export interface MosaicSlotView extends MosaicSlotState {
  rect: PackedRectSlot
}

export interface UseSpatialMosaicShuffleOptions {
  containerEl: Ref<HTMLElement | null>
  items: Ref<WorkItem[]>
  paused?: Ref<boolean | undefined>
  enabled?: Ref<boolean | undefined>
  gapX?: Ref<number | undefined>
  gapY?: Ref<number | undefined>
  edgePadding?: Ref<number | undefined>
  paddingTop?: Ref<number | undefined>
  paddingBottom?: Ref<number | undefined>
  paddingLeft?: Ref<number | undefined>
  paddingRight?: Ref<number | undefined>
  edges?: Ref<ReadonlyArray<HomeFavoritesEdge> | undefined>
  edgeSpan?: Ref<number | undefined>
  thumbHeight?: number
  seed?: number
  minIntervalMs?: number
  maxIntervalMs?: number
  minBatch?: number
  maxBatch?: number
  fadeOutMs?: number
  fadeInMs?: number
  /** 预留给任务 5 接入统一 LRU 缓冲队列的取图/预加载钩子 */
  preloadImage?: (url: string, work: WorkItem, slotId: string) => Promise<boolean>
  resolveThumbUrl?: (work: WorkItem) => string
  onNeedMore?: () => void
}

const DEFAULT_THUMB_HEIGHT = 480
const RESIZE_THROTTLE_MS = 120
const DEFAULT_SEED = 20260417
const DEFAULT_GAP = 10
const LAYOUT_SNAPSHOT_THRESHOLD = 24

export function defaultMosaicPreloadImage(url: string): Promise<boolean> {
  if (!url || typeof Image === 'undefined') return Promise.resolve(true)
  return new Promise((resolve) => {
    const img = new Image()
    let settled = false
    const done = (ok: boolean) => {
      if (settled) return
      settled = true
      img.onload = null
      img.onerror = null
      resolve(ok)
    }
    img.decoding = 'async'
    img.onload = () => done(true)
    img.onerror = () => done(false)
    img.src = url
  })
}

export function useSpatialMosaicShuffle(options: UseSpatialMosaicShuffleOptions) {
  const containerWidth = ref(0)
  const containerHeight = ref(0)
  const slotStates = shallowRef<ReadonlyArray<MosaicSlotState>>([])
  const failedUrls = shallowRef<Set<string>>(new Set())
  const layoutSeedItems = shallowRef<WorkItem[]>([])
  const activeSeed = ref(options.seed ?? DEFAULT_SEED)
  const ratios: Record<string, number> = {}
  const prefersReducedMotion = ref(false)

  let resizeObserver: ResizeObserver | null = null
  let resizeTimer: ReturnType<typeof setTimeout> | null = null
  let resizeRaf: number | null = null
  let motionQuery: MediaQueryList | null = null
  let lastPoolSize = 0

  const thumbHeight = options.thumbHeight ?? DEFAULT_THUMB_HEIGHT
  const resolveThumb =
    options.resolveThumbUrl ??
    ((work: WorkItem) => thumbUrl(work.id, work.media_index ?? 0, thumbHeight, work.source))

  const layout = computed(() =>
    computeFreeRectPackLayout({ containerWidth: containerWidth.value, containerHeight: containerHeight.value,
      itemCount: layoutSeedItems.value.length, items: layoutSeedItems.value, ratios,
      gapX: options.gapX?.value ?? DEFAULT_GAP, gapY: options.gapY?.value ?? DEFAULT_GAP,
      edgePadding: options.edgePadding?.value ?? DEFAULT_MOSAIC_EDGE_PADDING,
      paddingTop: options.paddingTop?.value ?? 0, paddingBottom: options.paddingBottom?.value ?? 0,
      paddingLeft: options.paddingLeft?.value ?? 0, paddingRight: options.paddingRight?.value ?? 0,
      edges: options.edges?.value, edgeSpan: options.edgeSpan?.value,
      seed: activeSeed.value }),
  )

  const rectById = computed(() => {
    const map = new Map<string, PackedRectSlot>()
    for (const s of layout.value.slots) {
      map.set(s.slotId, s)
    }
    return map
  })

  const slotViews = computed<MosaicSlotView[]>(() => {
    const rects = rectById.value
    const out: MosaicSlotView[] = []
    for (const state of slotStates.value) {
      const rect = rects.get(state.slotId)
      if (!rect) continue
      out.push({ ...state, rect })
    }
    return out
  })

  const controller: MosaicShuffleController = createMosaicShuffleController({
    minIntervalMs: options.minIntervalMs ?? SHUFFLE_MIN_INTERVAL_MS,
    maxIntervalMs: options.maxIntervalMs ?? SHUFFLE_MAX_INTERVAL_MS,
    minBatch: options.minBatch ?? SHUFFLE_MIN_BATCH,
    maxBatch: options.maxBatch ?? SHUFFLE_MAX_BATCH,
    fadeOutMs: options.fadeOutMs ?? DEFAULT_FADE_OUT_MS,
    fadeInMs: options.fadeInMs ?? DEFAULT_FADE_IN_MS,
    reducedMotion: () => prefersReducedMotion.value,
    resolveThumbUrl: resolveThumb,
    preloadImage: options.preloadImage ?? ((url) => defaultMosaicPreloadImage(url)),
    onChange: (nextSlots) => {
      slotStates.value = nextSlots
    },
  })

  function measureContainer(): void {
    const el = options.containerEl.value
    if (!el) return
    const w = Math.round(el.clientWidth)
    const h = Math.round(el.clientHeight)
    if (w > 0 && h > 0 && (w !== containerWidth.value || h !== containerHeight.value)) {
      containerWidth.value = w
      containerHeight.value = h
    }
  }

  function scheduleMeasure(): void {
    if (resizeTimer !== null) return
    resizeTimer = setTimeout(() => {
      resizeTimer = null
      if (typeof requestAnimationFrame === 'function') {
        if (resizeRaf !== null) cancelAnimationFrame(resizeRaf)
        resizeRaf = requestAnimationFrame(() => {
          resizeRaf = null
          measureContainer()
        })
      } else {
        measureContainer()
      }
    }, RESIZE_THROTTLE_MS)
  }

  function onVisibilityChange(): void {
    if (typeof document !== 'undefined') {
      const isHidden = Boolean(document.hidden)
      if (isHidden) controller.clearHoveredSlots()
      controller.setHidden(isHidden)
    }
  }

  function onWindowBlur(): void {
    controller.clearHoveredSlots()
  }

  function onMotionChange(ev: MediaQueryListEvent): void {
    prefersReducedMotion.value = ev.matches
  }

  function reportSlotImageLoad(slot: MosaicSlotView, ev: Event): void {
    const img = ev.target as HTMLImageElement | null
    if (img && img.naturalWidth > 0 && img.naturalHeight > 0) {
      ratios[workIdentityKey(slot.work)] = img.naturalWidth / img.naturalHeight
    }
    if (failedUrls.value.has(slot.thumbUrl)) {
      const next = new Set(failedUrls.value)
      next.delete(slot.thumbUrl)
      failedUrls.value = next
    }
  }

  function reportSlotImageError(slot: MosaicSlotView): void {
    if (!failedUrls.value.has(slot.thumbUrl)) {
      const next = new Set(failedUrls.value)
      next.add(slot.thumbUrl)
      failedUrls.value = next
    }
    controller.replaceSlotOnError(slot.slotId)
  }

  watch(
    layout,
    (nextLayout) => {
      controller.syncLayout(nextLayout.slots, options.items.value, ratios)
    },
    { immediate: true },
  )

  watch(
    () => options.items.value,
    (nextItems) => {
      const prevLen = lastPoolSize
      lastPoolSize = nextItems.length
      const prevSeed = layoutSeedItems.value
      const prevFirstKey = prevSeed.length > 0 ? workIdentityKey(prevSeed[0]) : ''
      const nextFirstKey = nextItems.length > 0 ? workIdentityKey(nextItems[0]) : ''
      const shouldRefreshLayoutSeed =
        nextItems.length === 0 ||
        prevSeed.length === 0 ||
        (nextItems.length <= LAYOUT_SNAPSHOT_THRESHOLD && nextItems.length !== prevSeed.length) ||
        (prevSeed.length < LAYOUT_SNAPSHOT_THRESHOLD && nextItems.length >= LAYOUT_SNAPSHOT_THRESHOLD) ||
        (prevFirstKey !== nextFirstKey && nextItems.length < prevSeed.length)
      if (shouldRefreshLayoutSeed) {
        layoutSeedItems.value = nextItems.slice(0, 60)
      } else if (slotStates.value.length === 0 || (prevLen < 30 && nextItems.length >= 30)) {
        controller.syncLayout(layout.value.slots, nextItems, ratios)
      } else {
        const { needsRelayout } = controller.syncCandidates(nextItems, ratios)
        if (needsRelayout) {
          layoutSeedItems.value = nextItems.slice(0, 60)
        }
      }
      // 候选池明显偏小且仍有未加载余量时，提示上层补拉更多收藏作品供随机轮播
      if (nextItems.length > 0 && nextItems.length <= layout.value.slots.length * 3) {
        options.onNeedMore?.()
      }
    },
    { immediate: true },
  )

  watch(() => Boolean(options.paused?.value), (isPaused) => controller.setPaused(isPaused), { immediate: true })

  watch(() => (options.enabled ? Boolean(options.enabled.value) : true),
    (isEnabled) => controller.setEnabled(isEnabled), { immediate: true })

  onMounted(() => {
    measureContainer()
    if (typeof ResizeObserver !== 'undefined' && options.containerEl.value) {
      resizeObserver = new ResizeObserver(scheduleMeasure)
      resizeObserver.observe(options.containerEl.value)
    }
    if (typeof document !== 'undefined') {
      controller.setHidden(Boolean(document.hidden))
      document.addEventListener('visibilitychange', onVisibilityChange)
    }
    if (typeof window !== 'undefined') {
      window.addEventListener('blur', onWindowBlur)
      if (typeof window.matchMedia === 'function') {
        motionQuery = window.matchMedia('(prefers-reduced-motion: reduce)')
        prefersReducedMotion.value = motionQuery.matches
        motionQuery.addEventListener?.('change', onMotionChange)
      }
    }
  })

  onBeforeUnmount(() => {
    if (resizeTimer !== null) {
      clearTimeout(resizeTimer)
      resizeTimer = null
    }
    if (resizeRaf !== null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(resizeRaf)
      resizeRaf = null
    }
    resizeObserver?.disconnect()
    resizeObserver = null
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
    if (typeof window !== 'undefined') {
      window.removeEventListener('blur', onWindowBlur)
    }
    motionQuery?.removeEventListener?.('change', onMotionChange)
    motionQuery = null
    controller.dispose()
  })

  function resetAndRandomize(): void {
    lastPoolSize = 0
    layoutSeedItems.value = []
    if (failedUrls.value.size > 0) failedUrls.value = new Set()
    controller.clearHoveredSlots()
    controller.syncLayout([], [], ratios)
    slotStates.value = []
    activeSeed.value = Math.floor(Math.random() * 1_000_000_000) + 1
  }

  return { layout, slots: slotViews, failedUrls, prefersReducedMotion, reportSlotImageLoad, reportSlotImageError,
    setSlotHovered: (slotId: string, hovered: boolean) => controller.setSlotHovered(slotId, hovered),
    clearHoveredSlots: () => controller.clearHoveredSlots(), triggerShuffleNow: () => controller.triggerNow(),
    resetAndRandomize }
}
