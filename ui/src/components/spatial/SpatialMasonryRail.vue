<!-- @role: 全站统一横向多行不等高不等宽滑动图片网格 -->
<script setup lang="ts">
import { computed, inject, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { formatDuration, thumbUrl } from '../../api'
import { formatMultiPartVideoBadge } from '../../composables/detail/longVideoFormatters'
import { normalizeSpatialRailPrefs, resolveRailEdgeInsets, SPATIAL_RAIL_PREFS_KEY, useSpatialRailLayout,
  type SpatialRailCard, type SpatialRailDensity,
  type SpatialRailLayoutMode } from '../../composables/spatial/useSpatialRailLayout'
import { createSpatialCardCooldownRetry } from '../../composables/spatial/useSpatialThumbRetry'
import { useRailDragScroll } from '../../composables/spatial/useRailDragScroll'
import { useRailMarqueeSelect } from '../../composables/spatial/useRailMarqueeSelect'
import { useRailViewportProbe } from '../../composables/spatial/railViewportProbe'
import { useWorkActionBus, type FolderCapabilities } from '../../composables/workActionBus'
import { ICONS } from '../../icons'
import type { WorkItem } from '../../types'
import GridHoverPreview, { hasHoverPreviewContent, type HoverAnchorRect } from '../grid/GridHoverPreview.vue'
import WorkContextMenu from '../grid/WorkContextMenu.vue'

export interface SpatialLayoutMetrics {
  itemXByIndex: Float64Array
  itemWidthByIndex: Float64Array
  totalLayoutWidth: number
  maxScrollLeft: number
  currentScrollRatio: number
}

const EDGE_FADE_PX = 64
const HOVER_DELAY_MS = 340
const HEART_BOUNCE_MS = 360
const MAX_LOADED_KEYS = 6000
const WHEEL_LINE_PX = 32

const props = withDefaults(
  defineProps<{
    items: WorkItem[]
    density?: SpatialRailDensity
    ambientFade?: boolean
    targetRowHeight?: number
    rows?: number
    rowGap?: number
    colGap?: number
    paddingTop?: number
    paddingBottom?: number
    paddingLeft?: number
    paddingRight?: number
    layoutMode?: SpatialRailLayoutMode
    enableTooltips?: boolean
    selectMode?: boolean
    selectedIds?: Set<number>
    selectedKeys?: Set<string>
    initialScrollLeft?: number
    totalCount?: number
    loadingMore?: boolean
    paused?: boolean
    folderHints?: FolderCapabilities
    pageMode?: boolean
    chapterMode?: boolean
    showHeart?: boolean
    disableContextMenu?: boolean
    emptyText?: string
    enableBlankDragScroll?: boolean
    canToggleSelectMode?: boolean
    enableMarqueeSelect?: boolean
  }>(),
  { density: 'active', ambientFade: false, enableTooltips: true, selectMode: false,
    selectedIds: () => new Set<number>(), showHeart: true, enableBlankDragScroll: false,
    canToggleSelectMode: false, enableMarqueeSelect: false },
)

const emit = defineEmits<{
  (e: 'openWork', index: number): void
  (e: 'toggleSelect', id: number): void
  (e: 'toggleSelectItem', item: WorkItem): void
  (e: 'toggleSelectMode'): void
  (e: 'batchSelectIds', ids: Set<number>): void
  (e: 'batchSelectKeys', keys: Set<string>): void
  (e: 'scrollPositionChange', left: number): void
  (e: 'layoutMetricsChange', metrics: SpatialLayoutMetrics): void
  (e: 'needMoreForIndex', targetIndex: number): void
  (e: 'reachEnd'): void
  (e: 'chapterContextMenu', ev: MouseEvent, index: number): void
}>()

const workActions = useWorkActionBus()
const injectedRailPrefs = inject(SPATIAL_RAIL_PREFS_KEY, undefined)
const resolvedRailPrefs = computed(() => normalizeSpatialRailPrefs(injectedRailPrefs?.value))
const rootEl = ref<HTMLElement | null>(null)
const scrollEl = ref<HTMLElement | null>(null)
const canvasEl = ref<HTMLElement | null>(null)
const hostWidth = ref(0)
const bouncingIds = ref<Set<string>>(new Set())
const loadedKeys = shallowRef<Set<string>>(new Set())
const hoverItem = ref<WorkItem | null>(null)
const hoverAnchorRect = ref<HoverAnchorRect | null>(null)
const ctxMenuItem = ref<WorkItem | null>(null)
const ctxMenuPos = ref({ x: 0, y: 0 })

let hoverTimer: ReturnType<typeof setTimeout> | null = null
let rootResizeObserver: ResizeObserver | null = null
const bounceTimers = new Map<string, ReturnType<typeof setTimeout>>()
let resetCardRetry: () => void = () => {}

const thumbHeight = computed(() => (props.density === 'ambient' ? 360 : 420))
const rawPadLeft = computed(() => props.paddingLeft ?? resolvedRailPrefs.value.padding_left)
const rawPadRight = computed(() => props.paddingRight ?? resolvedRailPrefs.value.padding_right)
const railInsets = computed(() => resolveRailEdgeInsets(hostWidth.value, rawPadLeft.value, rawPadRight.value))
const railInsetStyle = computed(() => ({ paddingLeft: `${railInsets.value.left}px`, paddingRight: `${railInsets.value.right}px` }))
const zeroPad = computed<number | undefined>(() => 0)

function syncHostWidth(): void {
  const nextW = rootEl.value ? Math.round(rootEl.value.clientWidth) : 0
  if (nextW > 0 && nextW !== hostWidth.value) hostWidth.value = nextW
}

const rail = useSpatialRailLayout({
  scrollEl,
  items: computed(() => props.items),
  density: computed(() => props.density),
  targetRowHeight: computed(() => props.targetRowHeight),
  rows: computed(() => props.rows ?? resolvedRailPrefs.value.rows),
  rowGap: computed(() => props.rowGap ?? resolvedRailPrefs.value.row_gap),
  colGap: computed(() => props.colGap ?? resolvedRailPrefs.value.col_gap),
  paddingTop: computed(() => props.paddingTop ?? resolvedRailPrefs.value.padding_top),
  paddingBottom: computed(() => props.paddingBottom ?? resolvedRailPrefs.value.padding_bottom),
  paddingLeft: zeroPad,
  paddingRight: zeroPad,
  layoutMode: computed(() => props.layoutMode ?? resolvedRailPrefs.value.layout_mode),
  totalCount: computed(() => props.totalCount),
  loadingMore: computed(() => props.loadingMore),
  paused: computed(() => props.paused),
  initialScrollLeft: computed(() => props.initialScrollLeft),
  resolveThumbUrl: (item) => thumbUrl(item.id, item.media_index ?? 0, thumbHeight.value, item.source),
  onThumbEvict: (cacheKey) => {
    const baseKey = cacheKey.split('::')[0]
    if (loadedKeys.value.has(baseKey)) { const n = new Set(loadedKeys.value); n.delete(baseKey); loadedKeys.value = n }
  },
  onDatasetReset: () => { resetCardRetry(); loadedKeys.value = new Set() },
  onScrollPositionChange: (left) => emit('scrollPositionChange', left),
  onNeedMoreForIndex: (targetIndex) => emit('needMoreForIndex', targetIndex),
  onReachEnd: () => emit('reachEnd'),
})

const markLoadedKey = (key: string): void => {
  if (loadedKeys.value.has(key)) return
  const next = loadedKeys.value.size >= MAX_LOADED_KEYS ? new Set<string>() : new Set(loadedKeys.value)
  next.add(key); loadedKeys.value = next
}

const cardRetry = createSpatialCardCooldownRetry({ maxKeys: MAX_LOADED_KEYS,
  canRetryCard: (card) => rail.canRetryCard(card), retryBrokenCard: (card) => rail.retryBrokenCard(card),
  markCardFailed: rail.markCardImageError, getRetryDelayMs: rail.getCardRetryDelayMs,
  isCardVisible: (key) => rail.visibleCards.value.some((c) => c.key === key),
  shouldClearStaleFailed: (c) => rail.isCardInFlight(c) || rail.isCardQueued(c) || rail.hasCardCache(c) })
resetCardRetry = cardRetry.reset

function handleFileSavedDelta(source: string, workIds: number[]): number {
  const cleared = rail.clearFailedByWorkIds(source, workIds)
  const cardCleared = cardRetry.clearFailedByWorkIds(source, workIds)
  const prefetched = rail.prefetchByWorkIds(source, workIds)
  return cleared.length + cardCleared.length + prefetched
}

const viewportProbe = useRailViewportProbe({ scrollEl, visibleCards: rail.visibleCards,
  itemsLength: computed(() => props.items.length), paused: computed(() => props.paused),
  isInteractionActive: rail.isInteractionActive, isLoadedKey: (k) => loadedKeys.value.has(k), isCardFailed,
  hasCardCache: rail.hasCardCache, isCardInFlight: rail.isCardInFlight, isCardQueued: rail.isCardQueued,
  canRetryCard: rail.canRetryCard, onHydrateLoaded: markLoadedKey, onRetryBroken: (card) => cardRetry.onError(card),
  onFileSaved: handleFileSavedDelta,
  onHealIndices: (forceIndices, reason) => rail.probeViewport({ forceIndices, reason }) })

const marqueeEnabled = computed(() => Boolean(props.enableMarqueeSelect && props.selectMode && !props.paused))

const dragScroll = useRailDragScroll({
  rootEl,
  scrollEl,
  maxScrollLeft: rail.maxScrollLeft,
  enabled: computed(() => props.enableBlankDragScroll),
  paused: computed(() => props.paused),
  isExternalInertiaActive: () => rail.isFastScrolling.value,
  onPointerRelease: () => viewportProbe.scheduleProbe('pointerup', 30),
  onDragStart: () => {
    dismissHover()
    if (ctxMenuItem.value) ctxMenuItem.value = null
    rail.notifyDragStart()
  },
  onDragMove: rail.notifyDragMove,
  onDragEnd: rail.notifyDragEnd,
  onInertiaStart: rail.notifyInertiaStart,
  onInertiaEnd: (endLeft, reason) => { rail.notifyInertiaEnd(endLeft); viewportProbe.scheduleProbe('inertia-stop', reason === 'cancelled' ? 20 : 0) },
})

const marqueeSelect = useRailMarqueeSelect<WorkItem, string | number>({
  rootEl,
  scrollEl,
  canvasEl,
  cards: computed(() => rail.layout.value.cards),
  enabled: marqueeEnabled,
  paused: computed(() => props.paused),
  getItemKey: (item) => (props.selectedKeys ? (item.source ? `${item.source}:${item.id}` : null) : item.id),
  getSelectedSnapshot: () => (props.selectedKeys ?? props.selectedIds) as ReadonlySet<string | number>,
  applySelection: (next) => {
    if (props.selectedKeys) emit('batchSelectKeys', next as Set<string>)
    else emit('batchSelectIds', next as Set<number>)
  },
  onDragStart: () => {
    dismissHover()
    if (ctxMenuItem.value) ctxMenuItem.value = null
    dragScroll.stopInertia(true, 'cancelled')
  },
  onPointerRelease: () => viewportProbe.scheduleProbe('pointerup', 30),
})

function scrollToRatio(ratio: number, smooth = false): void {
  dragScroll.stopInertia(true, 'cancelled')
  rail.scrollToRatio(ratio, smooth)
}
function scrollToIndex(index: number, smooth = true, align: 'start' | 'center' = 'start'): void {
  dragScroll.stopInertia(true, 'cancelled')
  rail.scrollToIndex(index, smooth, align)
}
function scrollExtreme(where: 'start' | 'end', smooth = true): void {
  dragScroll.stopInertia(true, 'cancelled')
  rail.scrollExtreme(where, smooth)
}
function scrollByPage(direction: 'left' | 'right', stepRatio?: number): void {
  dragScroll.stopInertia(true, 'cancelled')
  rail.scrollByPage(direction, stepRatio)
}

const maskStyle = computed(() => {
  const fadeL = rail.canScrollLeft.value
  const fadeR = rail.canScrollRight.value
  if (!fadeL && !fadeR) return undefined
  const leftStop = fadeL ? `transparent 0px, var(--bg-window-solid) ${EDGE_FADE_PX}px` : 'var(--bg-window-solid) 0px'
  const rightStop = fadeR ? `var(--bg-window-solid) calc(100% - ${EDGE_FADE_PX}px), transparent 100%` : 'var(--bg-window-solid) 100%'
  const grad = `linear-gradient(to right, ${leftStop}, ${rightStop})`
  return { maskImage: grad, WebkitMaskImage: grad }
})

function isItemSelected(item: WorkItem): boolean {
  return props.selectedKeys ? props.selectedKeys.has(`${item.source}:${item.id}`) : props.selectedIds.has(item.id)
}

function dismissHover(): void {
  if (hoverTimer !== null) {
    clearTimeout(hoverTimer)
    hoverTimer = null
  }
  if (hoverItem.value) hoverItem.value = null
  if (hoverAnchorRect.value) hoverAnchorRect.value = null
}

function onRailScroll(): void {
  dismissHover()
  if (ctxMenuItem.value) ctxMenuItem.value = null
  rail.onScroll()
  viewportProbe.notifyScrollActivity()
}

function onWheel(ev: WheelEvent): void {
  dragScroll.stopInertia(true, 'cancelled')
  if (ev.ctrlKey || rail.maxScrollLeft.value <= 0) return
  if (Math.abs(ev.deltaY) > Math.abs(ev.deltaX) && ev.deltaY !== 0) {
    const el = scrollEl.value
    if (!el) return
    ev.preventDefault()
    const scale = ev.deltaMode === 1 ? WHEEL_LINE_PX : ev.deltaMode === 2 ? Math.max(240, el.clientWidth * 0.8) : 1
    const delta = ev.deltaY * scale
    rail.notifyWheelScroll(delta)
    el.scrollLeft += delta
  } else if (ev.deltaX !== 0) rail.notifyWheelScroll(ev.deltaX)
}

function isCardFailed(card: SpatialRailCard): boolean {
  return cardRetry.isFailed(card.key) || rail.isCardFailed(card)
}

function onCardImgLoad(card: SpatialRailCard, ev: Event): void {
  rail.onThumbLoad(card.item, ev)
  cardRetry.onLoad(card)
  markLoadedKey(card.key)
}

function onCardClick(card: SpatialRailCard): void {
  if (dragScroll.shouldSuppressClick() || marqueeSelect.shouldSuppressClick()) return
  if (props.selectMode) {
    if (props.selectedKeys) emit('toggleSelectItem', card.item)
    else emit('toggleSelect', card.item.id)
    return
  }
  dismissHover()
  emit('openWork', card.index)
}

function onHeartClick(item: WorkItem): void {
  if (dragScroll.shouldSuppressClick() || marqueeSelect.shouldSuppressClick()) return
  const key = `${item.source}:${item.id}`
  const prev = bounceTimers.get(key)
  if (prev !== undefined) clearTimeout(prev)
  const nextSet = new Set(bouncingIds.value)
  nextSet.add(key)
  bouncingIds.value = nextSet
  bounceTimers.set(
    key,
    setTimeout(() => {
      bounceTimers.delete(key)
      const updated = new Set(bouncingIds.value)
      updated.delete(key)
      bouncingIds.value = updated
    }, HEART_BOUNCE_MS),
  )
  void workActions.toggleFavorite(item)
}

function onCardMouseEnter(ev: MouseEvent, item: WorkItem): void {
  if (!props.enableTooltips || props.selectMode || rail.isFastScrolling.value) return
  if (ctxMenuItem.value || !hasHoverPreviewContent(item)) return
  dismissHover()
  const targetEl = ev.currentTarget as HTMLElement
  hoverTimer = setTimeout(() => {
    hoverTimer = null
    if (!targetEl.isConnected || rail.isFastScrolling.value) return
    const r = targetEl.getBoundingClientRect()
    hoverAnchorRect.value = { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height }
    hoverItem.value = item
  }, HOVER_DELAY_MS)
}

function onCardContextMenu(ev: MouseEvent, card: SpatialRailCard): void {
  dismissHover()
  if (props.chapterMode) {
    emit('chapterContextMenu', ev, card.index)
    return
  }
  if (props.disableContextMenu) return
  ctxMenuPos.value = { x: ev.clientX, y: ev.clientY }
  ctxMenuItem.value = card.item
}

watch(
  () => {
    const l = rail.layout.value
    return [l.totalWidth, l.itemXByIndex, l.itemWidthByIndex, rail.maxScrollLeft.value, rail.currentScrollRatio.value] as const
  },
  ([totalLayoutWidth, itemXByIndex, itemWidthByIndex, maxScrollLeft, currentScrollRatio]) => {
    emit('layoutMetricsChange', { itemXByIndex, itemWidthByIndex, totalLayoutWidth, maxScrollLeft, currentScrollRatio })
  },
  { immediate: true },
)

watch(rail.isFastScrolling, (fast) => {
  if (fast) dismissHover()
})

watch(rail.visibleCards, (cards) => cardRetry.sweepVisible(cards))

onMounted(() => {
  syncHostWidth()
  if (typeof ResizeObserver !== 'undefined' && rootEl.value) {
    rootResizeObserver = new ResizeObserver(syncHostWidth)
    rootResizeObserver.observe(rootEl.value)
  }
})

onBeforeUnmount(() => {
  rootResizeObserver?.disconnect()
  rootResizeObserver = null
  dismissHover()
  for (const timer of bounceTimers.values()) clearTimeout(timer)
  bounceTimers.clear()
  cardRetry.clearAll()
})

defineExpose({ scrollToRatio, scrollToIndex, scrollExtreme, scrollByPage, lruQueue: rail.lruQueue, flushLanding: rail.flushLanding, setFastScrolling: rail.setFastScrolling, setTimelineScrubbing: rail.setTimelineScrubbing, probeViewport: viewportProbe.probeNow })
</script>

<template>
  <div ref="rootEl" class="spatial-rail" :class="{ 'is-ambient': ambientFade, 'is-select-mode': selectMode, 'is-drag-scrollable': dragScroll.canDrag.value, 'is-dragging-scroll': dragScroll.isDragging.value, 'is-marquee-selecting': marqueeSelect.isDragging.value }" :style="railInsetStyle" @wheel="onWheel">
    <div class="rail-viewport">
      <div ref="scrollEl" class="rail-scroll" :style="maskStyle" @scroll.passive="onRailScroll">
      <div v-if="items.length === 0" class="rail-empty">
        <div class="rail-empty-pill">{{ emptyText || '暂无作品' }}</div>
      </div>

      <div v-else class="rail-canvas-stage"
        :style="{ width: `${rail.layout.value.totalWidth + (loadingMore ? 84 : 0)}px` }">
        <div ref="canvasEl" class="rail-canvas"
          :style="{ width: `${rail.layout.value.totalWidth}px`, height: `${rail.layout.value.contentHeight}px` }">
          <div v-for="card in rail.visibleCards.value" :key="card.key" :data-item-index="card.index" class="rail-card"
            :class="{ selected: isItemSelected(card.item) }"
            :style="{
              transform: `translate3d(${card.x}px, ${card.y}px, 0)`,
              width: `${card.width}px`,
              height: `${card.height}px`,
            }"
            @click="onCardClick(card)" @contextmenu.prevent="onCardContextMenu($event, card)" @dragstart.prevent
            @mouseenter="onCardMouseEnter($event, card.item)" @mouseleave="dismissHover">
            <div class="rail-card-inner">
              <div v-if="!loadedKeys.has(card.key) && !isCardFailed(card)" class="rail-skeleton"></div>

              <img v-if="rail.getCardSrc(card) && !isCardFailed(card)" class="rail-img"
                :class="{ 'is-loaded': loadedKeys.has(card.key) }" :src="rail.getCardSrc(card)!" decoding="async"
                draggable="false" :alt="card.item.title || card.item.work_id" @load="onCardImgLoad(card, $event)"
                @error="cardRetry.onError(card)" />

              <slot v-if="isCardFailed(card)" name="card-fallback" :item="card.item" :index="card.index" />

              <Transition name="spatial-check-pop">
              <div v-if="selectMode" class="select-check" :class="{ checked: isItemSelected(card.item) }">
                <span v-if="isItemSelected(card.item)">✓</span>
              </div>
              </Transition>

              <slot name="card-top-left" :item="card.item" :index="card.index" :select-mode="selectMode" />

              <template v-if="$slots['card-top-right']">
                <slot name="card-top-right" :item="card.item" :index="card.index" :select-mode="selectMode" />
              </template>
              <template v-else>
                <div v-if="chapterMode" class="media-badge">
                  <span>▣</span>
                  <span>{{ card.item.media_count }} 页</span>
                </div>
                <div v-else-if="card.item.series_id && !pageMode" class="media-badge series-badge"
                  :data-tip="card.item.series_title">
                  <span>系列 · {{ card.item.series_work_count ?? '' }}话</span>
                </div>
                <div v-else-if="card.item.has_video" class="media-badge">
                  <span class="badge-icon" v-html="ICONS.vidPlay"></span>
                  <span>{{ !pageMode && card.item.media_count > 1 ? formatMultiPartVideoBadge(card.item.media_count, card.item.cover_duration_ms) : formatDuration(card.item.cover_duration_ms) }}</span>
                </div>
                <div v-else-if="!pageMode && card.item.media_count > 1" class="media-badge">
                  <span>▣</span>
                  <span>{{ card.item.media_count }}</span>
                </div>
              </template>

              <div v-if="chapterMode" class="chapter-caption">
                <span class="chapter-caption-title">{{ card.item.title }}</span>
              </div>

              <slot name="card-bottom" :item="card.item" :index="card.index" :select-mode="selectMode" />

              <button v-if="showHeart && !pageMode && !chapterMode" type="button" class="heart-btn"
                :class="{ liked: card.item.is_favorite, bouncing: bouncingIds.has(`${card.item.source}:${card.item.id}`) }"
                :data-tip="card.item.is_favorite ? '取消整条作品收藏' : '收藏整条作品'" @click.stop="onHeartClick(card.item)"
                v-html="card.item.is_favorite ? ICONS.heartFill : ICONS.heartOutline"></button>
            </div>
          </div>
        </div>

        <div v-if="loadingMore" class="rail-loading-tail" aria-live="polite">
          <span class="rail-spinner"></span>
        </div>
      </div>
    </div>

    <button v-if="rail.canScrollLeft.value" type="button" class="wing-zone wing-left" aria-label="向左翻页"
      @click.stop="scrollByPage('left')">
      <span class="wing-pill" v-html="ICONS.chevLeft"></span>
    </button>

    <button v-if="rail.canScrollRight.value" type="button" class="wing-zone wing-right" aria-label="向右翻页"
      @click.stop="scrollByPage('right')">
      <span class="wing-pill" v-html="ICONS.chevRight"></span>
    </button>
    </div>

    <GridHoverPreview :item="hoverItem" :anchor-rect="hoverAnchorRect" />

    <WorkContextMenu v-if="!disableContextMenu" :item="ctxMenuItem" :x="ctxMenuPos.x" :y="ctxMenuPos.y"
      :folder-hints="folderHints" :hide-work-actions="Boolean(pageMode || chapterMode)"
      :is-page-item="Boolean(pageMode)" :can-toggle-select-mode="canToggleSelectMode" :select-mode="selectMode"
      @toggle-select-mode="emit('toggleSelectMode')" @close="ctxMenuItem = null" />
  </div>
</template>

<style scoped>
.spatial-rail { position: relative; flex: 1; min-width: 0; min-height: 0; width: 100%; height: 100%; overflow: hidden; box-sizing: border-box; }
.spatial-rail.is-drag-scrollable { cursor: grab; }
.spatial-rail.is-dragging-scroll,
.spatial-rail.is-dragging-scroll * { cursor: grabbing !important; user-select: none !important; -webkit-user-select: none !important; }
.spatial-rail.is-marquee-selecting,
.spatial-rail.is-marquee-selecting * { cursor: crosshair !important; user-select: none !important; -webkit-user-select: none !important; }
.spatial-rail.is-dragging-scroll .rail-card,
.spatial-rail.is-dragging-scroll .wing-zone,
.spatial-rail.is-marquee-selecting .rail-card,
.spatial-rail.is-marquee-selecting .wing-zone { pointer-events: none; }
.rail-viewport { position: relative; width: 100%; height: 100%; min-width: 0; min-height: 0; }
.rail-scroll { width: 100%; height: 100%; overflow-x: auto; overflow-y: hidden; overflow-anchor: none; scrollbar-width: none; }
.rail-scroll::-webkit-scrollbar { display: none; }
.rail-canvas-stage { min-width: 100%; min-height: 100%; display: flex; align-items: center; position: relative; }
.rail-canvas { position: relative; flex-shrink: 0; }
.rail-card { position: absolute; left: 0; top: 0; cursor: pointer; contain: layout style; will-change: transform; }
.rail-card:hover { z-index: 8; }
.spatial-rail.is-select-mode .rail-card { user-select: none; }

.rail-card-inner { position: relative; width: 100%; height: 100%; border-radius: 6px; overflow: hidden; background: var(--bg-card);
  border: 1px solid var(--border-subtle); opacity: 0.94;
  transition: opacity 0.2s ease, transform 0.2s cubic-bezier(0.16, 1, 0.3, 1), border-color 0.18s ease, box-shadow 0.2s ease; }
.spatial-rail.is-ambient .rail-card-inner { opacity: 0.62; }
.rail-card:hover .rail-card-inner { opacity: 1; transform: translateY(-2px) scale(1.015); border-color: var(--accent-border);
  box-shadow: var(--shadow-card); }
.rail-card.selected .rail-card-inner { opacity: 1; border-color: var(--accent); box-shadow: 0 0 0 1.5px var(--accent), var(--shadow-sm); }

@keyframes railShimmer {
  0% { background-position: 100% 0; }
  100% { background-position: -100% 0; }
}
.rail-skeleton { position: absolute; inset: 0;
  background: linear-gradient(90deg, var(--skeleton-base) 25%, var(--skeleton-highlight) 50%, var(--skeleton-base) 75%);
  background-size: 200% 100%; animation: railShimmer 1.4s ease-in-out infinite; pointer-events: none; }

.rail-img { position: relative; width: 100%; height: 100%; object-fit: cover; display: block; opacity: 0; transition: opacity 0.2s ease;
  -webkit-user-drag: none; }
.rail-img.is-loaded { opacity: 1; }

.badge-icon { display: inline-flex; align-items: center; justify-content: center; width: 11px; height: 11px; }
.badge-icon :deep(svg) { width: 11px; height: 11px; }

.select-check { position: absolute; left: 7px; top: 7px; width: 20px; height: 20px; border-radius: 4px; background: var(--media-scrim);
  border: 1.5px solid var(--media-fg); color: var(--text-on-accent); font-size: 12px; font-weight: 700; display: flex; align-items: center;
  justify-content: center; z-index: 5; }
.select-check.checked { background: var(--accent); border-color: var(--accent); }

.chapter-caption { position: absolute; left: 0; right: 0; bottom: 0; padding: 20px 10px 8px;
  background: linear-gradient(to top, var(--media-scrim-strong) 0%, var(--media-scrim) 62%, transparent 100%); pointer-events: none;
  z-index: 3; }
.chapter-caption-title { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; font-size: 12px;
  font-weight: 600; line-height: 1.35; color: var(--media-fg); text-shadow: var(--shadow-media); word-break: break-word; }

.wing-zone { position: absolute; top: 0; bottom: 0; width: 68px; display: flex; align-items: center; justify-content: center; border: none;
  background: transparent; cursor: pointer; z-index: 12; outline: none; }
.wing-left { left: 0; }
.wing-right { right: 0; }

.wing-pill { width: 36px; height: 52px; border-radius: 18px; display: inline-flex; align-items: center; justify-content: center;
  background: var(--surface-transparent); border: none; color: var(--text-primary); box-shadow: none; opacity: 0; transform: scale(0.9);
  transition: opacity 0.18s ease, transform 0.18s cubic-bezier(0.16, 1, 0.3, 1), background 0.16s ease; }
.wing-zone:hover .wing-pill,
.wing-zone:focus-visible .wing-pill { opacity: 1; transform: scale(1); background: var(--bg-hover); }

.rail-empty { width: 100%; height: 100%; min-height: 180px; display: flex; align-items: center; justify-content: center; }
.rail-empty-pill { padding: 8px 18px; border-radius: 999px; background: var(--surface-transparent); border: none; color: var(--text-muted);
  font-size: 13px; }

@keyframes railSpin { to { transform: rotate(360deg); } }
.rail-loading-tail { width: 72px; display: flex; align-items: center; justify-content: center; flex-shrink: 0; }
.rail-spinner { width: 22px; height: 22px; border-radius: 50%; border: 2px solid var(--border-strong); border-top-color: var(--accent);
  animation: railSpin 0.8s linear infinite; }
</style>
