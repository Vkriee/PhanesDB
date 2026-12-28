<!-- @role: 沉浸空间“图库”主舞台（文件夹聚簇有机留白布局、视口虚拟化与点击进夹） -->
<script setup lang="ts">
import { computed, inject, nextTick, onBeforeUnmount, onMounted, ref, toRef, watch } from 'vue'
import { formatNumber, thumbUrl } from '../../api'
import { addLocalFolder, pickLocalFolder } from '../../api/localFolders'
import { captureElementRect, type FolderExpandRect } from '../../composables/spatial/folderExpandTransition'
import {
  computeNextClusterZoom,
  computeZoomAnchorScrollTop,
  DEFAULT_FOLDER_CLUSTER_ZOOM,
  normalizeFolderClusterZoom,
  type PlacedFolderCluster,
} from '../../composables/spatial/folderClusterLayoutCore'
import { CLUSTER_GALLERY_SORT_OPTIONS, GALLERY_PREFS_BRIDGE_KEY } from '../../composables/spatial/folderClusterGalleryHelpers'
import { useFolderClusterGallery, type ClusterGallerySortBy } from '../../composables/spatial/useFolderClusterGallery'
import { useVerticalDragScroll } from '../../composables/spatial/useVerticalDragScroll'
import { buildFolderClusterRulerMarkers } from '../../composables/spatial/verticalRulerCore'
import { ESCAPE_PRIORITY, useEscapeHandler } from '../../composables/useEscapeStack'
import { openFolderContextMenu } from '../../composables/useFolderDelete'
import { useThumbImgRetry } from '../../composables/useThumbImgRetry'
import { useWorkActionBus } from '../../composables/workActionBus'
import { ICONS } from '../../icons'
import type { CreatorItem, PluginItem } from '../../types'
import VerticalScrollRuler from './VerticalScrollRuler.vue'

const props = withDefaults(
  defineProps<{
    creatorsTree: Record<string, CreatorItem[]>
    plugins: PluginItem[]
    refreshTick: number
    enableAnimations?: boolean
    paused?: boolean
    zoom?: number
  }>(),
  { enableAnimations: true, paused: false, zoom: DEFAULT_FOLDER_CLUSTER_ZOOM },
)

const emit = defineEmits<{
  (e: 'selectCreator', creatorId: number, source: string, originRect?: FolderExpandRect | null): void
  (e: 'updateZoom', zoom: number): void
  (e: 'close'): void
}>()

const CLUSTER_BODY_PAD_RIGHT_PX = 78

const stageEl = ref<HTMLElement | null>(null)
const scrollEl = ref<HTMLElement | null>(null)
const containerWidth = ref(
  typeof window !== 'undefined' ? Math.max(320, window.innerWidth - CLUSTER_BODY_PAD_RIGHT_PX) : 1280,
)
const viewportHeight = ref(typeof window !== 'undefined' ? Math.max(480, window.innerHeight - 180) : 760)
const thumbRetry = useThumbImgRetry()
const liveZoom = ref(normalizeFolderClusterZoom(props.zoom))

let resizeObserver: ResizeObserver | null = null
let scrollRaf: number | null = null
let restoreVerifyRaf: number | null = null
let restoreVerifyGen = 0
let pendingRestoreScrollTop: number | null = null
let pendingZoomScrollTop: number | null = null
let zoomScrollGen = 0
let lastEmittedZoom = liveZoom.value

const galleryPrefsBridge = inject(GALLERY_PREFS_BRIDGE_KEY, null)
const {
  selectedSource, sortBy, items, total, loading, loadingMore, errorMessage,
  hasMore, scrollTop, isRestoringScroll, thumbBustVersion, getClusterThumbVersion, siteTabs, totalAcrossSites, layout, visibleClusters,
  ensureInitialLoaded, loadMoreIfNeeded, beginScrollRestore, finishScrollRestore,
  cancelScrollRestore, hasExhaustedRestorePages, requestRestoreMorePages,
  setSource, setSortBy, reload,
} = useFolderClusterGallery({
  plugins: toRef(props, 'plugins'),
  creatorsTree: toRef(props, 'creatorsTree'),
  refreshTick: toRef(props, 'refreshTick'),
  containerWidth,
  viewportHeight,
  zoom: liveZoom,
  paused: toRef(props, 'paused'),
  initialSource: galleryPrefsBridge?.source, initialSortBy: galleryPrefsBridge?.sortBy, onPersistPrefs: galleryPrefsBridge?.updatePrefs,
})

const CLUSTER_DRAG_IGNORE_SELECTOR = [
  'button',
  'a',
  'input',
  'textarea',
  'select',
  'label',
  '[role="button"]:not(.cluster-card)',
  '[role="checkbox"]',
  '[role="slider"]',
  '[role="menu"]',
  '[role="menuitem"]',
  '[contenteditable="true"]',
  '[data-no-drag-scroll]',
].join(', ')

const workActions = useWorkActionBus()
const addingLocalFolder = ref(false)
const showSiteFilter = computed(() => siteTabs.value.length > 1)

async function onAddLocalFolder(): Promise<void> {
  if (addingLocalFolder.value) return
  addingLocalFolder.value = true
  try {
    const picked = await pickLocalFolder(undefined, '选择要添加到图库的本地文件夹')
    if (picked.cancelled || !picked.path) return
    await addLocalFolder(picked.path)
    reload()
    workActions.notify('已添加本地文件夹并完成扫描')
  } catch (err: unknown) {
    workActions.notify(`添加本地文件夹失败: ${err instanceof Error ? err.message : String(err)}`)
  } finally {
    addingLocalFolder.value = false
  }
}
const displayCount = computed(() => (total.value > 0 ? total.value : items.value.length))
const clusterMaxScrollTop = computed(() => Math.max(0, layout.value.canvasHeight - viewportHeight.value))
const clusterRulerMarkers = computed(() =>
  buildFolderClusterRulerMarkers(layout.value.clusters, clusterMaxScrollTop.value, sortBy.value),
)

const dragScroll = useVerticalDragScroll({
  rootEl: scrollEl,
  scrollEl,
  enabled: ref(true),
  maxScrollTop: clusterMaxScrollTop,
  paused: toRef(props, 'paused'),
  ignoreSelector: CLUSTER_DRAG_IGNORE_SELECTOR,
})

function thumbFailKey(source: string, id: number | string): string { return `${source}:${id}` }
function thumbTileSrc(source: string, id: number | string, clusterKey: string): string {
  const cb = getClusterThumbVersion(clusterKey)
  const base = thumbUrl(Number(id), 0, 360, source)
  return thumbRetry.appendRetryParam(cb > 0 ? `${base}&cb=${cb}` : base, thumbFailKey(source, id))
}
watch(thumbBustVersion, () => thumbRetry.clearAll())

function clusterTooltip(cluster: PlacedFolderCluster): string {
  const base = cluster.rawName || cluster.label
  return cluster.workCount > 0 ? `${base} · ${formatNumber(cluster.workCount)} 项` : base
}

function onSelectCluster(cluster: PlacedFolderCluster, ev: Event): void {
  if (ev.type === 'click' && dragScroll.shouldSuppressClick()) return
  const card = ev.currentTarget as HTMLElement | null
  const mediaEl = card?.querySelector<HTMLElement>('.cluster-media') ?? card
  emit('selectCreator', cluster.creatorId, cluster.source, captureElementRect(mediaEl))
}

function cancelPendingRestore(syncScrollTop?: number): void {
  restoreVerifyGen += 1
  if (restoreVerifyRaf !== null) {
    cancelAnimationFrame(restoreVerifyRaf)
    restoreVerifyRaf = null
  }
  pendingRestoreScrollTop = null
  cancelScrollRestore(syncScrollTop)
}

function onUserScrollIntent(): void {
  if (pendingRestoreScrollTop !== null || isRestoringScroll.value) {
    cancelPendingRestore(scrollEl.value?.scrollTop)
  }
}

const SCROLL_INTENT_KEYS = new Set(['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '])
function onUserScrollKeydown(ev: KeyboardEvent): void {
  if (SCROLL_INTENT_KEYS.has(ev.key)) onUserScrollIntent()
}

function onSwitchSource(source: string): void {
  dragScroll.cancelAll()
  if (scrollEl.value) scrollEl.value.scrollTop = 0
  cancelPendingRestore(0)
  pendingZoomScrollTop = null
  zoomScrollGen += 1
  setSource(source)
}

function onSwitchSort(next: ClusterGallerySortBy): void {
  dragScroll.cancelAll()
  if (scrollEl.value) scrollEl.value.scrollTop = 0
  cancelPendingRestore(0)
  pendingZoomScrollTop = null
  zoomScrollGen += 1
  setSortBy(next)
}

function scheduleZoomAnchorScroll(targetScrollTop: number): void {
  cancelPendingRestore()
  pendingZoomScrollTop = targetScrollTop
  const gen = ++zoomScrollGen
  void nextTick(() => {
    if (gen !== zoomScrollGen) return
    const el = scrollEl.value
    const desired = pendingZoomScrollTop
    pendingZoomScrollTop = null
    if (!el || desired === null) return
    const maxScrollable = Math.max(0, el.scrollHeight - el.clientHeight)
    const clamped = Math.min(desired, maxScrollable)
    el.scrollTop = clamped
    loadMoreIfNeeded(clamped, el.clientHeight || viewportHeight.value)
  })
}

function applyZoomWithAnchor(
  nextRaw: number,
  anchorX: number,
  anchorY: number,
  emitPersist: boolean,
): void {
  const prevZoom = liveZoom.value
  if (Math.abs(nextRaw - prevZoom) < 0.0001) return
  dragScroll.stopInertia(true, 'cancelled')
  const el = scrollEl.value
  const prevLayout = layout.value
  const prevScrollTop = pendingZoomScrollTop ?? (el?.scrollTop ?? scrollTop.value)
  const vh = el?.clientHeight || viewportHeight.value

  liveZoom.value = nextRaw
  const nextLayout = layout.value
  if (el) {
    const targetScrollTop = computeZoomAnchorScrollTop({
      prevScrollTop,
      anchorX,
      anchorY,
      prevZoom,
      nextZoom: nextRaw,
      prevClusters: prevLayout.clusters,
      nextClusters: nextLayout.clusters,
      prevCanvasHeight: prevLayout.canvasHeight,
      nextCanvasHeight: nextLayout.canvasHeight,
      viewportHeight: vh,
    })
    scheduleZoomAnchorScroll(targetScrollTop)
  }

  if (emitPersist) {
    const persisted = normalizeFolderClusterZoom(nextRaw)
    if (persisted !== lastEmittedZoom) {
      lastEmittedZoom = persisted
      emit('updateZoom', persisted)
    }
  }
}

function onStageWheel(ev: WheelEvent): void {
  if (props.paused) return
  dragScroll.stopInertia(true, 'cancelled')
  if (!ev.ctrlKey && !ev.metaKey) return
  ev.preventDefault()
  ev.stopPropagation()
  if (ev.deltaY === 0) return

  const el = scrollEl.value
  const rect = el?.getBoundingClientRect()
  const anchorX = rect ? Math.min(rect.width, Math.max(0, ev.clientX - rect.left)) : containerWidth.value * 0.5
  const anchorY = rect ? Math.min(rect.height, Math.max(0, ev.clientY - rect.top)) : viewportHeight.value * 0.5
  const nextRaw = computeNextClusterZoom(liveZoom.value, ev.deltaY, ev.deltaMode)
  applyZoomWithAnchor(nextRaw, anchorX, anchorY, true)
}

function measureViewport(): void {
  const el = scrollEl.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  const baseWidth = el.clientWidth > 0 ? el.clientWidth : rect.width
  let padX = 0
  if (typeof window !== 'undefined' && typeof window.getComputedStyle === 'function') {
    const cs = window.getComputedStyle(el)
    padX = (Number.parseFloat(cs.paddingLeft) || 0) + (Number.parseFloat(cs.paddingRight) || 0)
  }
  const innerWidth = Math.round(baseWidth - padX)
  if (innerWidth > 0) containerWidth.value = innerWidth
  if (rect.height > 0) viewportHeight.value = Math.round(rect.height)
}

function tryRestoreScroll(): void {
  const el = scrollEl.value
  const target = pendingRestoreScrollTop
  if (!el || target === null) return
  if (target <= 0) {
    cancelPendingRestore(0)
    return
  }
  const vh = el.clientHeight || viewportHeight.value
  const maxScrollable = Math.max(0, el.scrollHeight - vh)
  if (maxScrollable < target && hasMore.value && !hasExhaustedRestorePages()) {
    if (!loading.value && !loadingMore.value) {
      requestRestoreMorePages(vh)
    }
    return
  }
  if (maxScrollable < target && (loading.value || loadingMore.value)) {
    return
  }
  const clamped = Math.min(target, maxScrollable)
  el.scrollTop = clamped
  const gen = ++restoreVerifyGen
  if (restoreVerifyRaf !== null) cancelAnimationFrame(restoreVerifyRaf)
  restoreVerifyRaf = requestAnimationFrame(() => {
    restoreVerifyRaf = null
    if (gen !== restoreVerifyGen) return
    const curEl = scrollEl.value
    const pending = pendingRestoreScrollTop
    if (!curEl || pending === null) return
    const curVh = curEl.clientHeight || viewportHeight.value
    const curMax = Math.max(0, curEl.scrollHeight - curVh)
    if (curMax < pending && hasMore.value && !hasExhaustedRestorePages()) {
      if (!loading.value && !loadingMore.value) {
        requestRestoreMorePages(curVh)
      }
      return
    }
    const finalTarget = Math.min(pending, curMax)
    if (Math.abs(curEl.scrollTop - finalTarget) > 2) {
      curEl.scrollTop = finalTarget
    }
    pendingRestoreScrollTop = null
    finishScrollRestore(curEl.scrollTop)
    loadMoreIfNeeded(curEl.scrollTop, curVh)
  })
}

function onClusterRulerScrub(): void {
  cancelPendingRestore(scrollEl.value?.scrollTop)
  dragScroll.stopInertia(true, 'cancelled')
}

function onClusterRulerLoadMore(): void {
  const el = scrollEl.value
  if (el && hasMore.value) {
    loadMoreIfNeeded(el.scrollTop, el.clientHeight || viewportHeight.value)
  }
}

function onScroll(): void {
  if (pendingRestoreScrollTop !== null || isRestoringScroll.value) return
  if (scrollRaf !== null) return
  scrollRaf = requestAnimationFrame(() => {
    scrollRaf = null
    if (pendingRestoreScrollTop !== null || isRestoringScroll.value) return
    const el = scrollEl.value
    if (el) loadMoreIfNeeded(el.scrollTop, el.clientHeight || viewportHeight.value)
  })
}

useEscapeHandler({
  priority: ESCAPE_PRIORITY.MINDMAP,
  enabled: () => !props.paused,
  onEscape: () => emit('close'),
})

watch(
  () => props.zoom,
  (incoming) => {
    const normalized = normalizeFolderClusterZoom(incoming)
    if (normalized === normalizeFolderClusterZoom(liveZoom.value)) {
      lastEmittedZoom = normalized
      return
    }
    lastEmittedZoom = normalized
    const el = scrollEl.value
    const anchorX = (el?.clientWidth || containerWidth.value) * 0.5
    const anchorY = (el?.clientHeight || viewportHeight.value) * 0.5
    applyZoomWithAnchor(normalized, anchorX, anchorY, false)
  },
)

watch(
  [() => layout.value.canvasHeight, () => loading.value, () => loadingMore.value, () => hasMore.value],
  async () => {
    await nextTick()
    if (pendingZoomScrollTop === null && pendingRestoreScrollTop !== null) {
      tryRestoreScroll()
    }
    const el = scrollEl.value
    if (el && hasMore.value && !loading.value && !loadingMore.value && pendingRestoreScrollTop === null) {
      if (layout.value.canvasHeight < (el.clientHeight || viewportHeight.value) + 320) {
        loadMoreIfNeeded(el.scrollTop, el.clientHeight || viewportHeight.value)
      }
    }
  },
)

onMounted(async () => {
  const initialTarget = scrollTop.value > 0 ? scrollTop.value : null
  pendingRestoreScrollTop = initialTarget
  beginScrollRestore(initialTarget)
  await nextTick()
  measureViewport()
  await nextTick()
  stageEl.value?.addEventListener('wheel', onStageWheel, { passive: false })
  scrollEl.value?.addEventListener('wheel', onUserScrollIntent, { passive: true })
  scrollEl.value?.addEventListener('pointerdown', onUserScrollIntent, { passive: true })
  scrollEl.value?.addEventListener('touchstart', onUserScrollIntent, { passive: true })
  scrollEl.value?.addEventListener('keydown', onUserScrollKeydown, { passive: true })
  if (typeof ResizeObserver !== 'undefined' && scrollEl.value) {
    resizeObserver = new ResizeObserver(() => measureViewport())
    resizeObserver.observe(scrollEl.value)
  }
  ensureInitialLoaded()
  tryRestoreScroll()
})

onBeforeUnmount(() => {
  dragScroll.cancelAll()
  stageEl.value?.removeEventListener('wheel', onStageWheel)
  scrollEl.value?.removeEventListener('wheel', onUserScrollIntent)
  scrollEl.value?.removeEventListener('pointerdown', onUserScrollIntent)
  scrollEl.value?.removeEventListener('touchstart', onUserScrollIntent)
  scrollEl.value?.removeEventListener('keydown', onUserScrollKeydown)
  resizeObserver?.disconnect()
  resizeObserver = null
  restoreVerifyGen += 1
  if (restoreVerifyRaf !== null) { cancelAnimationFrame(restoreVerifyRaf); restoreVerifyRaf = null }
  zoomScrollGen += 1
  pendingZoomScrollTop = null
  if (scrollRaf !== null) { cancelAnimationFrame(scrollRaf); scrollRaf = null }
})
</script>

<template>
  <section ref="stageEl" class="spatial-cluster-stage" :class="{ 'is-no-motion': !enableAnimations }" aria-label="文件夹聚簇图库">
    <header class="cluster-toolbar">
      <div class="cluster-toolbar-inner" :style="{ maxWidth: `${layout.contentWidth}px` }">
        <div class="cluster-toolbar-left">
          <div v-if="showSiteFilter" class="cluster-site-pills" role="tablist" aria-label="站点筛选">
            <button
              type="button" class="cluster-pill" :class="{ 'is-active': selectedSource === '' }"
              :aria-selected="selectedSource === ''" @click="onSwitchSource('')"
            >
              <span>全部</span>
              <span class="cluster-pill-cnt">{{ formatNumber(totalAcrossSites) }}</span>
            </button>
            <button
              v-for="tab in siteTabs" :key="tab.source" type="button" class="cluster-pill"
              :class="{ 'is-active': selectedSource === tab.source }" :aria-selected="selectedSource === tab.source"
              @click="onSwitchSource(tab.source)"
            >
              <span>{{ tab.label }}</span>
              <span class="cluster-pill-cnt">{{ formatNumber(tab.count) }}</span>
            </button>
          </div>
          <button
            type="button" class="cluster-add-folder-btn" :disabled="addingLocalFolder"
            title="添加本地文件夹到图库" @click="onAddLocalFolder"
          >
            <span class="cluster-add-ico" v-html="ICONS.plus" /><span>添加本地文件夹</span>
          </button>
        </div>

        <div class="cluster-toolbar-right">
          <span v-if="displayCount > 0" class="cluster-total-text">{{ formatNumber(displayCount) }} 个文件夹</span>
          <div class="cluster-sort-group" role="group" aria-label="排序方式">
            <button
              v-for="opt in CLUSTER_GALLERY_SORT_OPTIONS" :key="opt.id" type="button" class="cluster-sort-btn"
              :class="{ 'is-active': sortBy === opt.id }" :aria-pressed="sortBy === opt.id"
              @click="onSwitchSort(opt.id)"
            >{{ opt.label }}</button>
          </div>
        </div>
      </div>
    </header>

    <div class="cluster-body">
      <div
        ref="scrollEl"
        class="cluster-scroll"
        :class="{ 'is-drag-scrollable': dragScroll.canDrag.value, 'is-dragging-scroll': dragScroll.isDragging.value }"
        @scroll.passive="onScroll"
      >
      <div v-if="loading && items.length === 0" class="cluster-center-state" role="status" aria-live="polite">
        <div class="cluster-state-pill"><span class="cluster-spinner" /><span>加载图库聚簇中...</span></div>
      </div>

      <div v-else-if="errorMessage && items.length === 0" class="cluster-center-state" role="alert">
        <div class="cluster-state-card">
          <p class="cluster-state-title">{{ errorMessage }}</p>
          <button type="button" class="cluster-retry-btn" @click="reload">
            <span class="cluster-btn-ico" v-html="ICONS.refresh" /><span>重新加载</span>
          </button>
        </div>
      </div>

      <div v-else-if="!loading && items.length === 0" class="cluster-center-state">
        <div class="cluster-state-card">
          <span class="cluster-empty-ico" v-html="ICONS.gallery" />
          <p class="cluster-state-title">暂无文件夹</p>
        </div>
      </div>

      <div v-else class="cluster-canvas" :style="{ height: `${layout.canvasHeight}px`, '--cluster-title-font-size': `${layout.titleFontSize}px` }">
        <article
          v-for="cluster in visibleClusters" :key="cluster.key"
          class="cluster-card" role="button" tabindex="0"
          :title="clusterTooltip(cluster)" :aria-label="`打开文件夹 ${cluster.label}`"
          :style="{ width: `${cluster.width}px`, height: `${cluster.height}px`, transform: `translate3d(${cluster.x}px, ${cluster.y}px, 0)` }"
          @click="onSelectCluster(cluster, $event)"
          @contextmenu="openFolderContextMenu($event, { source: cluster.source, creatorId: cluster.creatorId, displayName: cluster.rawName || cluster.label, fullFolderPath: cluster.fullFolderPath })"
          @keydown.enter.prevent="onSelectCluster(cluster, $event)"
          @keydown.space.prevent="onSelectCluster(cluster, $event)"
        >
          <header class="cluster-title" :style="{ height: `${cluster.headerHeight}px`, lineHeight: `${cluster.headerHeight}px` }">
            <span class="cluster-title-text">{{ cluster.label }}</span>
          </header>

          <div
            class="cluster-media"
            :style="{ top: `${cluster.mediaOffsetY}px`, width: `${cluster.mediaWidth}px`, height: `${cluster.mediaHeight}px` }"
          >
            <template v-if="cluster.tiles.length > 0">
              <div
                v-for="tile in cluster.tiles" :key="`${tile.source}:${tile.id}`" class="cluster-tile"
                :style="{ left: `${tile.x}px`, top: `${tile.y}px`, width: `${tile.width}px`, height: `${tile.height}px` }"
              >
                <img
                  v-if="!thumbRetry.isFailed(thumbFailKey(tile.source, tile.id))"
                  class="cluster-tile-img" :src="thumbTileSrc(tile.source, tile.id, cluster.key)" :alt="cluster.label"
                  loading="lazy" decoding="async" draggable="false"
                  @load="thumbRetry.onLoad(thumbFailKey(tile.source, tile.id))"
                  @error="thumbRetry.onError(thumbFailKey(tile.source, tile.id))"
                />
                <span v-if="tile.isVideo" class="cluster-video-badge" aria-hidden="true">
                  <span class="cluster-video-ico" v-html="ICONS.vidPlay" />
                </span>
              </div>
            </template>
            <div v-else class="cluster-empty-tile" aria-hidden="true">
              <span class="cluster-empty-tile-ico" v-html="ICONS.folder" />
            </div>
          </div>
        </article>

        <div
          v-if="loadingMore" class="cluster-load-more"
          :style="{ top: `${Math.max(12, layout.canvasHeight - 44)}px` }" role="status" aria-live="polite"
        >
          <span class="cluster-spinner cluster-spinner--sm" /><span>加载更多文件夹...</span>
        </div>
      </div>
      </div>

      <VerticalScrollRuler
        :scroll-el="scrollEl"
        :markers="clusterRulerMarkers"
        aria-label="图库垂直时间轴标尺"
        @scrub="onClusterRulerScrub"
        @load-more="onClusterRulerLoadMore"
      />
    </div>
  </section>
</template>

<style scoped>
.spatial-cluster-stage { position: relative; display: flex; flex-direction: column; width: 100%; height: 100%; min-width: 0; min-height: 0; overflow: hidden; background: var(--surface-transparent); }
.cluster-toolbar { flex-shrink: 0; padding: 10px 28px 4px; display: flex; justify-content: center; z-index: 4; }
.cluster-toolbar-inner { width: 100%; display: flex; align-items: center; justify-content: space-between; gap: 12px; min-height: 28px; }
.cluster-toolbar-left { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; min-width: 0; }
.cluster-site-pills { display: flex; align-items: center; flex-wrap: wrap; gap: 4px; min-width: 0; }
.cluster-add-folder-btn {
  height: 26px; padding: 0 10px; border-radius: 999px; border: 1px dashed var(--border-strong);
  background: var(--surface-transparent); color: var(--text-secondary);
  font-size: calc(12px * var(--font-scale)); font-weight: 500;
  display: inline-flex; align-items: center; gap: 5px; cursor: pointer;
  transition: background-color 0.16s ease, color 0.16s ease, border-color 0.16s ease;
}
.cluster-add-folder-btn:hover:not(:disabled) { background: var(--accent-soft); border-color: var(--accent-border); color: var(--accent); }
.cluster-add-folder-btn:disabled { opacity: 0.55; cursor: default; }
.cluster-add-ico { display: inline-flex; align-items: center; justify-content: center; }
.cluster-pill {
  height: 26px; padding: 0 10px; border-radius: 999px; border: 1px solid var(--border-transparent);
  background: var(--surface-transparent); color: var(--text-secondary);
  font-size: calc(12px * var(--font-scale)); font-weight: 500;
  display: inline-flex; align-items: center; gap: 5px; cursor: pointer;
  transition: background-color 0.16s ease, color 0.16s ease, border-color 0.16s ease;
}
.cluster-pill:hover { background: var(--bg-hover); color: var(--text-primary); }
.cluster-pill.is-active { background: var(--accent-soft); border-color: var(--accent-border); color: var(--accent); }
.cluster-pill-cnt { font-size: calc(11px * var(--font-scale)); color: var(--text-muted); font-variant-numeric: tabular-nums; }
.cluster-pill.is-active .cluster-pill-cnt { color: color-mix(in srgb, var(--accent) 82%, var(--text-primary)); }
.cluster-toolbar-right { display: inline-flex; align-items: center; gap: 10px; flex-shrink: 0; }
.cluster-total-text { font-size: calc(11.5px * var(--font-scale)); color: var(--text-muted); font-variant-numeric: tabular-nums; white-space: nowrap; }
.cluster-sort-group { display: inline-flex; align-items: center; gap: 2px; }
.cluster-sort-btn {
  height: 24px; padding: 0 8px; border: none; border-radius: 999px;
  background: var(--surface-transparent); color: var(--text-muted); font-size: calc(11.5px * var(--font-scale));
  cursor: pointer; transition: background-color 0.15s ease, color 0.15s ease;
}
.cluster-sort-btn:hover { background: var(--bg-hover); color: var(--text-primary); }
.cluster-sort-btn.is-active { background: var(--bg-active); color: var(--text-primary); }

.cluster-body {
  position: relative; display: flex; flex-direction: column; flex: 1;
  min-width: 0; min-height: 0; overflow: hidden; padding-right: 78px;
}
.cluster-scroll {
  position: relative; flex: 1; min-width: 0; min-height: 0; overflow-y: auto; overflow-x: hidden;
  scrollbar-width: none;
}
.cluster-scroll::-webkit-scrollbar { display: none; }
.cluster-scroll.is-drag-scrollable { cursor: grab; }
.cluster-scroll.is-dragging-scroll,
.cluster-scroll.is-dragging-scroll * { cursor: grabbing !important; user-select: none !important; -webkit-user-select: none !important; }
.cluster-scroll.is-dragging-scroll .cluster-card { pointer-events: none; }
.cluster-canvas { position: relative; width: 100%; min-height: 100%; }

.cluster-card { position: absolute; top: 0; left: 0; cursor: pointer; user-select: none; outline: none; will-change: transform; }
.cluster-card:focus-visible .cluster-title { color: var(--accent); }
.cluster-card:focus-visible .cluster-tile { border-color: var(--accent-border); }
.cluster-title {
  position: absolute; top: 0; left: 0; width: 100%; padding-right: 4px;
  display: flex; align-items: center; gap: 4px;
  font-size: calc(var(--cluster-title-font-size, 12px) * var(--font-scale)); font-weight: 500; letter-spacing: 0.015em;
  color: var(--text-secondary); white-space: nowrap; overflow: hidden;
  transition: color 0.18s ease;
}
.cluster-title-text { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.cluster-card:hover .cluster-title { color: var(--text-primary); }
.cluster-media { position: absolute; left: 0; transition: transform 0.2s cubic-bezier(0.22, 1, 0.36, 1); }
.cluster-card:hover .cluster-media { transform: translateY(-2px); }
.cluster-card:active .cluster-media { transform: translateY(0); }

.cluster-tile {
  position: absolute; border-radius: 5px; overflow: hidden;
  background: var(--skeleton-base); border: 1px solid var(--border-subtle); box-shadow: var(--shadow-sm);
  transition: border-color 0.18s ease, box-shadow 0.2s ease;
}
.cluster-card:hover .cluster-tile { border-color: color-mix(in srgb, var(--accent) 34%, var(--border-strong)); box-shadow: var(--shadow-card); }
.cluster-tile-img { width: 100%; height: 100%; object-fit: cover; display: block; pointer-events: none; }
.cluster-video-badge {
  position: absolute; right: 5px; bottom: 5px; width: 18px; height: 18px; border-radius: 999px;
  background: var(--media-scrim); color: var(--media-fg);
  display: inline-flex; align-items: center; justify-content: center; pointer-events: none;
}
.cluster-video-ico { display: inline-flex; align-items: center; justify-content: center; transform: translateX(0.5px); }
.cluster-video-ico :deep(svg) { width: 9px; height: 9px; }

.cluster-empty-tile {
  width: 100%; height: 100%; border-radius: 8px; border: 1px dashed var(--border-strong);
  background: var(--bg-surface-subtle); display: flex; align-items: center; justify-content: center;
  color: var(--text-muted); transition: border-color 0.18s ease, color 0.18s ease;
}
.cluster-card:hover .cluster-empty-tile { border-color: var(--accent-border); color: var(--text-secondary); }
.cluster-empty-tile-ico :deep(svg) { width: 24px; height: 24px; }

.cluster-center-state { min-height: 100%; display: flex; align-items: center; justify-content: center; padding: 32px; }
.cluster-state-pill { display: inline-flex; align-items: center; gap: 10px; padding: 10px 18px; border-radius: 999px; color: var(--text-secondary); font-size: calc(13px * var(--font-scale)); }
.cluster-state-card { display: flex; flex-direction: column; align-items: center; gap: 12px; padding: 28px 36px; }
.cluster-empty-ico {
  width: 42px; height: 42px; border-radius: 12px; display: inline-flex; align-items: center; justify-content: center;
  background: color-mix(in srgb, var(--accent-soft) 72%, transparent); border: 1px solid var(--accent-border); color: var(--accent);
}
.cluster-empty-ico :deep(svg) { width: 20px; height: 20px; }
.cluster-state-title { font-size: calc(13.5px * var(--font-scale)); color: var(--text-secondary); margin: 0; }
.cluster-retry-btn {
  display: inline-flex; align-items: center; gap: 6px; padding: 7px 16px; border-radius: 999px;
  border: 1px solid var(--accent-border); background: var(--accent-soft); color: var(--text-primary);
  font-size: calc(12.5px * var(--font-scale)); cursor: pointer; transition: background-color 0.16s ease, border-color 0.16s ease;
}
.cluster-retry-btn:hover { background: var(--accent-hover); border-color: var(--accent); }
.cluster-btn-ico { display: inline-flex; align-items: center; justify-content: center; }
.cluster-load-more {
  position: absolute; left: 50%; transform: translateX(-50%); display: inline-flex; align-items: center; gap: 8px;
  color: var(--text-muted); font-size: calc(12px * var(--font-scale)); pointer-events: none;
}

@keyframes clusterSpin { to { transform: rotate(360deg); } }
.cluster-spinner {
  width: 15px; height: 15px; border-radius: 50%; border: 2px solid var(--border-strong);
  border-top-color: var(--accent); animation: clusterSpin 0.8s linear infinite; flex-shrink: 0;
}
.cluster-spinner--sm { width: 13px; height: 13px; }
.spatial-cluster-stage.is-no-motion .cluster-media,
.spatial-cluster-stage.is-no-motion .cluster-tile,
.spatial-cluster-stage.is-no-motion .cluster-title { transition: none; }
@media (prefers-reduced-motion: reduce) {
  .cluster-media, .cluster-tile, .cluster-title { transition: none; }
}
</style>
