<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { formatDuration, thumbUrl } from '../api'
import { useGridDragSelect } from '../composables/useGridDragSelect'
import { useJustifiedLayout, type LayoutCell } from '../composables/useJustifiedLayout'
import { useWorkActionBus, type FolderCapabilities } from '../composables/workActionBus'
import { ICONS } from '../icons'
import type { TimelineBucket, WorkItem } from '../types'
import GridHoverPreview, { hasHoverPreviewContent, type HoverAnchorRect } from './grid/GridHoverPreview.vue'
import TimelineRuler from './grid/TimelineRuler.vue'
import WorkContextMenu from './grid/WorkContextMenu.vue'

const props = withDefaults(
  defineProps<{
    items: WorkItem[]
    timeline: TimelineBucket[]
    targetRowHeight: number
    enableTooltips: boolean
    selectMode: boolean
    selectedIds: Set<number>
    selectedKeys?: Set<string>
    initialScrollTop?: number
    totalCount?: number
    loadingMore?: boolean
    paused?: boolean
    folderHints?: FolderCapabilities
    pageMode?: boolean
    chapterMode?: boolean
    showHeart?: boolean
    disableContextMenu?: boolean
    emptyText?: string
  }>(),
  {
    showHeart: true,
  },
)

const emit = defineEmits<{
  (e: 'openWork', index: number): void
  (e: 'toggleSelect', id: number): void
  (e: 'toggleSelectItem', item: WorkItem): void
  (e: 'scrollPositionChange', top: number): void
  (e: 'needMoreForIndex', targetIndex: number): void
  (e: 'reachBottom'): void
  (e: 'chapterContextMenu', ev: MouseEvent, index: number): void
}>()

const workActions = useWorkActionBus()

function itemSelKey(item: WorkItem): string {
  return `${item.source}:${item.id}`
}

function isItemSelected(item: WorkItem): boolean {
  if (props.selectedKeys) return props.selectedKeys.has(itemSelKey(item))
  return props.selectedIds.has(item.id)
}

const scrollEl = ref<HTMLElement | null>(null)
const bouncingIds = ref<Set<number>>(new Set())
const isRulerScrubbing = ref(false)
const hoverItem = ref<WorkItem | null>(null)
const hoverAnchorRect = ref<HoverAnchorRect | null>(null)
const ctxMenuItem = ref<WorkItem | null>(null)
const ctxMenuPos = ref({ x: 0, y: 0 })
let hoverTimer: ReturnType<typeof setTimeout> | null = null

function toggleSelectSingle(item: WorkItem) {
  if (props.selectedKeys) emit('toggleSelectItem', item)
  else emit('toggleSelect', item.id)
}

const {
  isDragSelecting,
  onCardPointerDown,
  onCardPointerEnter,
  endDragSelect,
  consumeSuppressedClick,
} = useGridDragSelect({
  scrollEl,
  items: computed(() => props.items),
  selectMode: computed(() => props.selectMode),
  itemKey: itemSelKey,
  isItemSelected,
  toggleItem: toggleSelectSingle,
  onDragActivate: () => onCardMouseLeave(),
})

const layout = useJustifiedLayout({
  scrollEl,
  items: computed(() => props.items),
  targetRowHeight: computed(() => props.targetRowHeight),
  initialScrollTop: computed(() => props.initialScrollTop),
  totalCount: computed(() => props.totalCount),
  loadingMore: computed(() => props.loadingMore),
  paused: computed(() => props.paused),
  isRulerScrubbing,
  onScrollPositionChange: (top) => emit('scrollPositionChange', top),
  onNeedMoreForIndex: (targetIndex) => emit('needMoreForIndex', targetIndex),
  onReachBottom: () => emit('reachBottom'),
  onScrollDismissHover: () => {
    if (hoverTimer) {
      clearTimeout(hoverTimer)
      hoverTimer = null
    }
    if (hoverItem.value) hoverItem.value = null
    if (hoverAnchorRect.value) hoverAnchorRect.value = null
    if (ctxMenuItem.value) ctxMenuItem.value = null
  },
})

function onCardClick(cell: LayoutCell) {
  if (props.selectMode) {
    if (consumeSuppressedClick()) return
    toggleSelectSingle(cell.item)
    return
  }
  if (hoverTimer) clearTimeout(hoverTimer)
  hoverItem.value = null
  hoverAnchorRect.value = null
  emit('openWork', cell.index)
}

function onHeartClick(item: WorkItem) {
  bouncingIds.value.add(item.id)
  setTimeout(() => bouncingIds.value.delete(item.id), 360)
  void workActions.toggleFavorite(item)
}

function onCardMouseEnter(ev: MouseEvent, item: WorkItem) {
  if (props.pageMode || props.chapterMode) return
  if (isDragSelecting.value || ctxMenuItem.value) return
  if (!props.enableTooltips) return
  if (!hasHoverPreviewContent(item)) return
  if (hoverTimer) clearTimeout(hoverTimer)
  const targetEl = ev.currentTarget as HTMLElement
  hoverTimer = setTimeout(() => {
    if (!targetEl.isConnected) return
    const rect = targetEl.getBoundingClientRect()
    hoverAnchorRect.value = {
      left: rect.left,
      top: rect.top,
      right: rect.right,
      bottom: rect.bottom,
      width: rect.width,
      height: rect.height,
    }
    hoverItem.value = item
  }, 340)
}

function onCardMouseLeave() {
  if (hoverTimer) clearTimeout(hoverTimer)
  hoverItem.value = null
  hoverAnchorRect.value = null
}

function onCardContextMenu(ev: MouseEvent, item: WorkItem, index: number) {
  if (props.disableContextMenu) return
  if (props.chapterMode) {
    onCardMouseLeave()
    emit('chapterContextMenu', ev, index)
    return
  }
  onCardMouseLeave()
  ctxMenuPos.value = { x: ev.clientX, y: ev.clientY }
  ctxMenuItem.value = item
}

function closeContextMenu() {
  ctxMenuItem.value = null
}

onBeforeUnmount(() => {
  endDragSelect(false)
  if (hoverTimer) clearTimeout(hoverTimer)
  if (scrollEl.value) {
    const imgs = scrollEl.value.querySelectorAll('img.j-img')
    for (let i = 0; i < imgs.length; i++) {
      const img = imgs[i] as HTMLImageElement
      if (!img.complete) {
        img.src = ''
      }
    }
  }
})
</script>

<template>
  <div class="justified-wrap" :class="{ 'is-select-mode': selectMode, 'is-drag-selecting': isDragSelecting }">
    <div ref="scrollEl" class="justified-scroll" @scroll.passive="layout.onScroll">
      <div v-if="items.length === 0" class="empty-placeholder">
        <div class="empty-title">{{ emptyText || '暂无匹配的作品' }}</div>
      </div>

      <div
        v-else
        class="virtual-canvas"
        :style="{ height: `${layout.effectiveTotalHeight.value}px` }"
      >
        <div
          v-for="row in layout.visibleRows.value"
          :key="row.rowIndex"
          class="j-row"
          :style="{ transform: `translateY(${row.top}px)`, height: `${row.height}px` }"
        >
          <div
            v-for="cell in row.cells"
            :key="`${cell.item.source}:${cell.item.id}:${cell.item.media_index ?? 0}`"
            :data-item-index="cell.index"
            class="j-item"
            :class="{ selected: isItemSelected(cell.item) }"
            :style="{ width: `${cell.width}px` }"
            @click="onCardClick(cell)"
            @contextmenu.prevent="onCardContextMenu($event, cell.item, cell.index)"
            @pointerdown="onCardPointerDown($event, cell.index, cell.item)"
            @pointerenter="onCardPointerEnter(cell.index)"
            @dragstart.prevent
            @mouseenter="onCardMouseEnter($event, cell.item)"
            @mouseleave="onCardMouseLeave"
          >
            <img
              v-if="layout.shouldLoadCell(row, cell)"
              class="j-img"
              :src="thumbUrl(cell.item.id, cell.item.media_index ?? 0, 420, cell.item.source)"
              :fetchpriority="layout.isRowInViewport(row) ? 'high' : 'low'"
              loading="lazy"
              decoding="async"
              draggable="false"
              :alt="cell.item.title || cell.item.work_id"
              @load="layout.onThumbLoad($event, cell.item, cell.index)"
            />

            <div
              v-if="selectMode"
              class="select-check"
              :class="{ checked: isItemSelected(cell.item) }"
            >
              <span v-if="isItemSelected(cell.item)">✓</span>
            </div>

            <slot name="cell-top-left" :item="cell.item" :select-mode="selectMode"></slot>

            <div v-if="chapterMode" class="media-badge">
              <span>▣</span>
              <span>{{ cell.item.media_count }} 页</span>
            </div>
            <div v-else-if="cell.item.series_id && !pageMode" class="media-badge series-badge" :data-tip="cell.item.series_title">
              <span>系列 · {{ cell.item.series_work_count || 0 }} 话</span>
              <span v-if="cell.item.media_count > 0">/ {{ cell.item.media_count }} 页</span>
            </div>
            <div v-else-if="cell.item.has_video" class="media-badge">
              <span>▶</span>
              <span>{{ formatDuration(cell.item.cover_duration_ms) }}</span>
            </div>
            <div v-else-if="!pageMode && cell.item.media_count > 1" class="media-badge">
              <span>▣</span>
              <span>{{ cell.item.media_count }}</span>
            </div>

            <slot name="cell-top-right" :item="cell.item" :select-mode="selectMode"></slot>
            <slot name="cell-bottom-left" :item="cell.item" :select-mode="selectMode"></slot>

            <div v-if="chapterMode" class="chapter-caption">
              <span class="chapter-caption-title">{{ cell.item.title }}</span>
            </div>

            <button
              v-if="showHeart && !pageMode && !chapterMode"
              type="button"
              class="heart-btn"
              :class="{
                liked: cell.item.is_favorite,
                bouncing: bouncingIds.has(cell.item.id),
              }"
              :data-tip="cell.item.is_favorite ? '取消整条作品收藏' : '收藏整条作品'"
              @click.stop="onHeartClick(cell.item)"
              v-html="cell.item.is_favorite ? ICONS.heartFill : ICONS.heartOutline"
            ></button>
          </div>
        </div>
      </div>

      <slot name="footer"></slot>
    </div>

    <TimelineRuler
      v-if="timeline.length > 0 && items.length > 0"
      :timeline="timeline"
      :rows="layout.layoutResult.value.rows"
      :item-index-to-row="layout.layoutResult.value.itemIndexToRow"
      :total-layout-height="layout.layoutResult.value.totalHeight"
      :max-scroll-top="layout.maxScrollTop.value"
      :current-scroll-ratio="layout.currentScrollRatio.value"
      @scrub="layout.scrubToRatio"
      @scroll-extreme="layout.scrollToExtreme"
      @scrubbing-change="isRulerScrubbing = $event"
    />

    <div v-if="layout.isViewportUnloaded.value" class="unloaded-jump-hint">
      正在定位该区域作品…
    </div>

    <GridHoverPreview :item="hoverItem" :anchor-rect="hoverAnchorRect" />

    <WorkContextMenu
      v-if="!disableContextMenu"
      :item="ctxMenuItem"
      :x="ctxMenuPos.x"
      :y="ctxMenuPos.y"
      :folder-hints="folderHints"
      :hide-work-actions="Boolean(pageMode || chapterMode)"
      :is-page-item="Boolean(pageMode)"
      @close="closeContextMenu"
    />
  </div>
</template>

<style scoped>
.justified-wrap {
  display: flex;
  gap: 6px;
  flex: 1;
  min-height: 0;
  overflow: hidden;
  position: relative;
}
.justified-scroll {
  flex: 1;
  min-width: 0;
  height: 100%;
  overflow-y: auto;
  overflow-x: hidden;
  overflow-anchor: none;
  padding-right: 4px;
}
.virtual-canvas { position: relative; width: 100%; }
.j-row {
  position: absolute;
  left: 0;
  right: 0;
  display: flex;
  gap: 8px;
  contain: layout style;
}
.j-item {
  position: relative;
  height: 100%;
  border-radius: 4px;
  overflow: hidden;
  background: var(--bg-card);
  cursor: pointer;
  flex-shrink: 0;
  transition: transform 0.18s cubic-bezier(0.16, 1, 0.3, 1), box-shadow 0.18s ease, outline-color 0.14s ease;
}
.j-item:hover {
  transform: translateY(-3px) scale(1.014);
  box-shadow: var(--shadow-card);
  outline: 1.5px solid var(--border-control);
  outline-offset: -1.5px;
  z-index: 6;
}
.j-item.selected { outline: 2.5px solid var(--accent); outline-offset: -2.5px; }
.justified-wrap.is-select-mode .j-item,
.justified-wrap.is-drag-selecting {
  user-select: none;
}
.j-img { width: 100%; height: 100%; object-fit: cover; display: block; -webkit-user-drag: none; }

.chapter-caption {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 22px 10px 8px;
  background: linear-gradient(
    to top,
    var(--media-scrim-strong) 0%,
    var(--media-scrim) 62%,
    transparent 100%
  );
  pointer-events: none;
  z-index: 3;
}
.chapter-caption-title {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.35;
  color: var(--media-fg);
  text-shadow: var(--shadow-media);
  word-break: break-word;
}

.select-check {
  position: absolute;
  left: 7px;
  top: 7px;
  width: 20px;
  height: 20px;
  border-radius: 4px;
  background: var(--media-scrim);
  border: 1.5px solid var(--media-fg);
  color: var(--text-on-accent);
  font-size: 12px;
  font-weight: 700;
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 5;
}
.select-check.checked { background: var(--accent); border-color: var(--accent); }

.empty-placeholder {
  height: 100%;
  min-height: 280px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  color: var(--text-muted);
}
.empty-title { font-size: 15px; font-weight: 600; color: var(--text-secondary); }
.unloaded-jump-hint {
  position: absolute;
  left: 50%;
  top: 50%;
  transform: translate(-50%, -50%);
  padding: 8px 16px;
  border-radius: 6px;
  background: var(--bg-surface);
  border: 1px solid var(--border-subtle);
  color: var(--text-muted);
  font-size: 12.5px;
  pointer-events: none;
  z-index: 8;
}
</style>
