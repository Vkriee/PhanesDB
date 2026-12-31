<!-- @role: 主页默认收藏夹自由矩形装箱不规则拼图画布与平滑淡化切换视图 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { formatDuration } from '../../api'
import { isMediaClearInProgress, onMediaClear } from '../../composables/app/mediaClearSignal'
import { DEFAULT_MOSAIC_EDGE_PADDING, workIdentityKey } from '../../composables/spatial/freeRectPackCore'
import { buildSpatialLruKey, SPATIAL_PRIORITY, useSpatialLruQueue,
  type SpatialLruQueueController } from '../../composables/spatial/useSpatialLruQueue'
import { useSpatialMosaicShuffle, type MosaicSlotView } from '../../composables/spatial/useSpatialMosaicShuffle'
import { clampHomeFavoritesOpacity, DEFAULT_HOME_FAVORITES_EDGE_SPAN,
  DEFAULT_HOME_FAVORITES_OPACITY } from '../../composables/spatial/wallpaperPrefs'
import { useWorkActionBus } from '../../composables/workActionBus'
import { ICONS } from '../../icons'
import type { HomeFavoritesEdge, WorkItem } from '../../types'
import GridHoverPreview, { hasHoverPreviewContent, type HoverAnchorRect } from '../grid/GridHoverPreview.vue'
import WorkContextMenu from '../grid/WorkContextMenu.vue'

const HOVER_DELAY_MS = 340
const HEART_BOUNCE_MS = 360

const props = withDefaults(
  defineProps<{
    items: WorkItem[]
    gapX?: number
    gapY?: number
    edgePadding?: number
    paddingTop?: number
    paddingBottom?: number
    paddingLeft?: number
    paddingRight?: number
    layoutEdges?: ReadonlyArray<HomeFavoritesEdge>
    layoutEdgeSpan?: number
    imgOpacity?: number
    enableAnimations?: boolean
    enableTooltips?: boolean
    paused?: boolean
    lruQueue?: SpatialLruQueueController<string>
  }>(),
  { gapX: 10, gapY: 10, edgePadding: DEFAULT_MOSAIC_EDGE_PADDING, paddingTop: 0, paddingBottom: 0, paddingLeft: 0,
    paddingRight: 0, layoutEdges: () => [], layoutEdgeSpan: DEFAULT_HOME_FAVORITES_EDGE_SPAN,
    imgOpacity: DEFAULT_HOME_FAVORITES_OPACITY, enableAnimations: true, enableTooltips: true, paused: false },
)

const emit = defineEmits<{
  (e: 'openWork', index: number): void
  (e: 'needMore'): void
}>()

const workActions = useWorkActionBus()
const rootEl = ref<HTMLElement | null>(null)
const hoverItem = ref<WorkItem | null>(null)
const hoverAnchorRect = ref<HoverAnchorRect | null>(null)
const ctxMenuItem = ref<WorkItem | null>(null)
const ctxMenuPos = ref({ x: 0, y: 0 })
const bouncingKeys = ref<Set<string>>(new Set())

let hoverTimer: ReturnType<typeof setTimeout> | null = null
const bounceTimers = new Map<string, ReturnType<typeof setTimeout>>()

const itemsRef = computed(() => props.items)
const pausedRef = computed(() => props.paused)
const gapXRef = computed(() => props.gapX)
const gapYRef = computed(() => props.gapY)
const edgePaddingRef = computed(() => props.edgePadding)
const padTopRef = computed(() => props.paddingTop)
const padBottomRef = computed(() => props.paddingBottom)
const padLeftRef = computed(() => props.paddingLeft)
const padRightRef = computed(() => props.paddingRight)
const layoutEdgesRef = computed(() => props.layoutEdges)
const layoutEdgeSpanRef = computed(() => props.layoutEdgeSpan)

const indexByIdentity = computed(() => {
  const map = new Map<string, number>()
  for (let i = 0; i < props.items.length; i++) {
    const key = workIdentityKey(props.items[i])
    if (!map.has(key)) map.set(key, i)
  }
  return map
})

const lruQueue = useSpatialLruQueue({
  externalQueue: props.lruQueue,
  useSharedPool: !props.lruQueue,
  paused: pausedRef,
  maxEntries: 96,
  maxConcurrency: 4,
  onEvict: (evictedKey) => {
    if (pausedRef.value || isMediaClearInProgress()) return
    const slot = mosaic.slots.value.find((s) => buildSpatialLruKey(s.work, s.thumbUrl) === evictedKey)
    if (slot && !mosaic.failedUrls.value.has(slot.thumbUrl)) {
      ensureSlotQueued(slot)
    }
  },
})

function slotCacheKey(slot: MosaicSlotView): string {
  return buildSpatialLruKey(slot.work, slot.thumbUrl)
}

function getSlotSrc(slot: MosaicSlotView): string | null {
  void lruQueue.cacheVersion.value
  return lruQueue.peek(slotCacheKey(slot)) ?? null
}

function ensureSlotQueued(slot: MosaicSlotView): void {
  if (pausedRef.value || !slot.thumbUrl || mosaic.failedUrls.value.has(slot.thumbUrl)) return
  const key = slotCacheKey(slot)
  if (lruQueue.has(key) || lruQueue.isInFlight(key)) return
  void lruQueue.enqueueWorkThumb(slot.work, slot.thumbUrl, SPATIAL_PRIORITY.VIEWPORT).then((res) => {
    if (res.status === 'failed' || res.status === 'timeout') {
      mosaic.reportSlotImageError(slot)
    }
  })
}

const mosaic = useSpatialMosaicShuffle({
  containerEl: rootEl,
  items: itemsRef,
  paused: pausedRef,
  gapX: gapXRef,
  gapY: gapYRef,
  edgePadding: edgePaddingRef,
  paddingTop: padTopRef,
  paddingBottom: padBottomRef,
  paddingLeft: padLeftRef,
  paddingRight: padRightRef,
  edges: layoutEdgesRef,
  edgeSpan: layoutEdgeSpanRef,
  preloadImage: (url, work, slotId) =>
    lruQueue.preloadImage(url, work, slotId, SPATIAL_PRIORITY.NEAR),
  onNeedMore: () => emit('needMore'),
})

watch(
  [mosaic.slots, pausedRef],
  ([slots, isPaused]) => {
    if (isPaused) return
    const visibleKeys: string[] = []
    const bufferKeys: string[] = []
    for (let i = 0; i < slots.length; i++) {
      const slot = slots[i]
      visibleKeys.push(slotCacheKey(slot))
      if (slot.pendingWork && slot.pendingThumbUrl) {
        bufferKeys.push(buildSpatialLruKey(slot.pendingWork, slot.pendingThumbUrl))
      }
    }
    lruQueue.updateViewport(visibleKeys, bufferKeys, 0)
    for (let i = 0; i < slots.length; i++) {
      ensureSlotQueued(slots[i])
    }
  },
  { immediate: true },
)

function onSlotImgLoad(slot: MosaicSlotView, ev: Event): void {
  mosaic.reportSlotImageLoad(slot, ev)
}

function dismissHover(): void {
  if (hoverTimer !== null) {
    clearTimeout(hoverTimer)
    hoverTimer = null
  }
  if (hoverItem.value) hoverItem.value = null
  if (hoverAnchorRect.value) hoverAnchorRect.value = null
}

function onSlotClick(slot: MosaicSlotView): void {
  mosaic.setSlotHovered(slot.slotId, false)
  dismissHover()
  const idx = indexByIdentity.value.get(slot.itemKey)
  if (idx !== undefined) {
    emit('openWork', idx)
  }
}

function onSlotContextMenu(ev: MouseEvent, slot: MosaicSlotView): void {
  dismissHover()
  ctxMenuPos.value = { x: ev.clientX, y: ev.clientY }
  ctxMenuItem.value = slot.work
}

function onSlotMouseEnter(ev: MouseEvent, slot: MosaicSlotView): void {
  mosaic.setSlotHovered(slot.slotId, true)
  const item = slot.work
  if (!props.enableTooltips || ctxMenuItem.value) return
  if (!hasHoverPreviewContent(item)) return
  dismissHover()
  const targetEl = ev.currentTarget as HTMLElement
  hoverTimer = setTimeout(() => {
    hoverTimer = null
    if (!targetEl.isConnected) return
    const r = targetEl.getBoundingClientRect()
    hoverAnchorRect.value = { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width,
      height: r.height }
    hoverItem.value = item
  }, HOVER_DELAY_MS)
}

function onSlotMouseLeave(slot: MosaicSlotView): void {
  mosaic.setSlotHovered(slot.slotId, false)
  dismissHover()
}

function onWallMouseLeave(): void {
  mosaic.clearHoveredSlots()
  dismissHover()
}

function onHeartClick(item: WorkItem): void {
  const key = `${item.source}:${item.id}`
  const prev = bounceTimers.get(key)
  if (prev !== undefined) clearTimeout(prev)
  const nextSet = new Set(bouncingKeys.value)
  nextSet.add(key)
  bouncingKeys.value = nextSet
  bounceTimers.set(
    key,
    setTimeout(() => {
      bounceTimers.delete(key)
      const updated = new Set(bouncingKeys.value)
      updated.delete(key)
      bouncingKeys.value = updated
    }, HEART_BOUNCE_MS),
  )
  void workActions.toggleFavorite(item)
}

const mosaicWallStyle = computed<Record<string, string>>(() => ({
  '--mosaic-slot-opacity': String(clampHomeFavoritesOpacity(props.imgOpacity)),
}))

function slotStyle(slot: MosaicSlotView): Record<string, string> {
  return { transform: `translate3d(${slot.rect.x}px, ${slot.rect.y}px, 0)`, width: `${slot.rect.width}px`,
    height: `${slot.rect.height}px` }
}

const offMediaClear = onMediaClear(() => {
  dismissHover()
  ctxMenuItem.value = null
  mosaic.resetAndRandomize()
})

onBeforeUnmount(() => {
  offMediaClear()
  mosaic.clearHoveredSlots()
  dismissHover()
  for (const timer of bounceTimers.values()) clearTimeout(timer)
  bounceTimers.clear()
})

defineExpose({ slots: mosaic.slots, triggerShuffleNow: mosaic.triggerShuffleNow, lruQueue })
</script>

<template>
  <div ref="rootEl" class="mosaic-wall" :class="{ 'is-no-motion': !enableAnimations }" :style="mosaicWallStyle" aria-label="收藏夹自由拼图墙" @mouseleave="onWallMouseLeave">
    <div v-for="slot in mosaic.slots.value" :key="slot.slotId" class="mosaic-slot" :class="`phase-${slot.phase}`"
      :style="slotStyle(slot)" :data-slot-id="slot.slotId" :data-item-key="slot.itemKey" @click="onSlotClick(slot)"
      @contextmenu.prevent="onSlotContextMenu($event, slot)" @dragstart.prevent
      @mouseenter="onSlotMouseEnter($event, slot)" @mouseleave="onSlotMouseLeave(slot)">
      <div class="mosaic-slot-inner">
        <img v-if="getSlotSrc(slot) && !mosaic.failedUrls.value.has(slot.thumbUrl)" :key="slot.thumbUrl"
          class="mosaic-img"
          :class="{
            'is-fading-out': slot.phase === 'fading-out',
            'is-fading-in': slot.phase === 'fading-in',
          }"
          :src="getSlotSrc(slot)!" decoding="async" draggable="false" :alt="slot.work.title || slot.work.work_id"
          @load="onSlotImgLoad(slot, $event)" @error="mosaic.reportSlotImageError(slot)" />

        <div v-if="slot.work.series_id" class="media-badge series-badge" :data-tip="slot.work.series_title">
          <span>系列 · {{ slot.work.series_work_count ?? '' }}话</span>
        </div>
        <div v-else-if="slot.work.has_video" class="media-badge">
          <span class="badge-icon" v-html="ICONS.vidPlay"></span>
          <span>{{ formatDuration(slot.work.cover_duration_ms) }}</span>
        </div>
        <div v-else-if="slot.work.media_count > 1" class="media-badge">
          <span>▣</span>
          <span>{{ slot.work.media_count }}</span>
        </div>

        <button type="button" class="heart-btn"
          :class="{
            liked: slot.work.is_favorite,
            bouncing: bouncingKeys.has(`${slot.work.source}:${slot.work.id}`),
          }"
          :data-tip="slot.work.is_favorite ? '取消整条作品收藏' : '收藏整条作品'" @click.stop="onHeartClick(slot.work)"
          v-html="slot.work.is_favorite ? ICONS.heartFill : ICONS.heartOutline"></button>
      </div>
    </div>

    <GridHoverPreview :item="hoverItem" :anchor-rect="hoverAnchorRect" />

    <WorkContextMenu :item="ctxMenuItem" :x="ctxMenuPos.x" :y="ctxMenuPos.y" @close="ctxMenuItem = null" />
  </div>
</template>

<style scoped>
.mosaic-wall { --mosaic-slot-opacity: 0.88; position: relative; flex: 1; width: 100%; height: 100%; min-width: 0; min-height: 0;
  overflow: hidden; background: var(--surface-transparent); border: none; }

.mosaic-slot {
  position: absolute;
  left: 0;
  top: 0;
  cursor: pointer;
  contain: layout style;
  will-change: transform;
  background: var(--surface-transparent);
  border: none;
  transition:
    transform 0.28s cubic-bezier(0.22, 1, 0.36, 1),
    width 0.28s cubic-bezier(0.22, 1, 0.36, 1),
    height 0.28s cubic-bezier(0.22, 1, 0.36, 1);
}

.mosaic-slot:hover { z-index: 8; }

.mosaic-slot-inner { position: relative; width: 100%; height: 100%; border-radius: 8px; overflow: hidden;
  background: var(--surface-transparent); border: none; opacity: var(--mosaic-slot-opacity);
  transition: transform 0.22s cubic-bezier(0.16, 1, 0.3, 1), opacity 0.24s ease; }

.mosaic-slot:hover .mosaic-slot-inner { transform: scale(1.015); opacity: 1;
  transition: transform 0.22s cubic-bezier(0.16, 1, 0.3, 1), opacity 0.2s ease; }

.mosaic-img { position: relative; width: 100%; height: 100%; object-fit: cover; display: block; opacity: 1;
  transition: opacity 0.24s ease; -webkit-user-drag: none; }

.mosaic-slot:hover .mosaic-img { opacity: 1; transition: opacity 0.2s ease; }

.mosaic-slot .mosaic-img.is-fading-out { opacity: 0; transition: opacity 0.48s ease; }

.mosaic-slot .mosaic-img.is-fading-in { animation: mosaicFadeIn 0.56s ease both; }

.mosaic-slot:hover .mosaic-img.is-fading-in { animation: none; opacity: 1; }

@keyframes mosaicFadeIn {
  from { opacity: 0; }
  to { opacity: 1; }
}

.badge-icon { display: inline-flex; align-items: center; justify-content: center; width: 11px; height: 11px; }

.badge-icon :deep(svg) { width: 11px; height: 11px; }

@media (prefers-reduced-motion: reduce) {
  .mosaic-slot,
  .mosaic-slot-inner,
  .mosaic-img { transition: none; }

  .mosaic-img.is-fading-in { animation: none; opacity: 1; }
}

.mosaic-wall.is-no-motion .mosaic-slot,
.mosaic-wall.is-no-motion .mosaic-slot-inner,
.mosaic-wall.is-no-motion .mosaic-img { transition: none; }
.mosaic-wall.is-no-motion .mosaic-img.is-fading-in { animation: none; opacity: 1; }
</style>
