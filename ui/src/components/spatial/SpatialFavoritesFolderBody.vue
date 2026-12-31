<!-- @role: 沉浸空间收藏夹横向滑动文件夹浏览视图（排序、筛选、密度、多选批量操作与时间轴） -->
<script setup lang="ts">
import { computed, inject, reactive, ref, watch } from 'vue'
import { formatNumber } from '../../api'
import { useSpatialDensity } from '../../composables/spatial/spatialDensity'
import { SPATIAL_STAGE_STATE_KEY } from '../../composables/spatial/spatialStageState'
import { SPATIAL_RAIL_PREFS_KEY } from '../../composables/spatial/useSpatialRailLayout'
import { useWorksStreamLoader, type WorksStreamLoaderProps } from '../../composables/useWorksStreamLoader'
import { useWorkActionBus } from '../../composables/workActionBus'
import { ICONS } from '../../icons'
import type { FavoriteSyncEvent, WorkItem, WorkRatingLevel } from '../../types'
import { normalizeWorkRatingFilter, WORK_RATING_FILTER_OPTIONS } from '../../utils/ratingOptions'
import FluentSelect from '../FluentSelect.vue'
import HorizontalTimelineRuler from './HorizontalTimelineRuler.vue'
import SpatialMasonryRail, { type SpatialLayoutMetrics } from './SpatialMasonryRail.vue'

const FAVORITES_SORT_OPTIONS = [
  { label: '最新发布', value: 'published_desc' },
  { label: '最早发布', value: 'published_asc' },
  { label: '收藏时间', value: 'favorited_desc' },
  { label: '最高点赞', value: 'likes_desc' },
  { label: '最近入库', value: 'crawled_desc' },
]

const MEDIA_FILTER_OPTIONS = [
  { label: '全部', value: 'all' },
  { label: '仅图片', value: 'image' },
  { label: '仅视频', value: 'video' },
]

const props = withDefaults(
  defineProps<{
    sortBy: string
    mediaType: 'all' | 'image' | 'video'
    targetRowHeight: number
    enableTooltips: boolean
    refreshTick: number
    initialScrollLeft?: number
    scrollKey?: string
    paused?: boolean
    favoriteSync?: FavoriteSyncEvent | null
  }>(),
  { initialScrollLeft: 0, scrollKey: 'favorites_folder', paused: false, favoriteSync: null },
)

const emit = defineEmits<{
  (e: 'goBack'): void
  (e: 'update:sortBy', val: string): void
  (e: 'update:mediaType', val: 'all' | 'image' | 'video'): void
  (e: 'openWorkInList', payload: { listTitle: string; items: WorkItem[]; index: number }): void
  (e: 'scrollPositionChange', left: number, key?: string): void
}>()

const stageState = inject(SPATIAL_STAGE_STATE_KEY, undefined)
const railPrefs = inject(SPATIAL_RAIL_PREFS_KEY, undefined)
const railPaused = computed(() => Boolean(props.paused || stageState?.detailOpen.value))
const { densityLabel, densityTitle, cycleDensity, onCtrlWheel } = useSpatialDensity()
const workActions = useWorkActionBus()

const ratingLevel = ref<WorkRatingLevel | ''>('')

const loaderProps = reactive<WorksStreamLoaderProps>({
  mode: 'favorites',
  searchQuery: '',
  sortBy: props.sortBy,
  mediaType: props.mediaType,
  ratingLevel: '',
  workKind: 'all',
  paused: false,
  refreshTick: props.refreshTick,
  favoriteSync: props.favoriteSync ?? null,
})

watch(
  [() => props.sortBy, () => props.mediaType, ratingLevel, () => props.refreshTick, () => props.favoriteSync],
  ([sortBy, mediaType, nextRating, refreshTick, favoriteSync]) => {
    loaderProps.sortBy = sortBy
    loaderProps.mediaType = mediaType
    loaderProps.ratingLevel = nextRating
    loaderProps.refreshTick = refreshTick
    loaderProps.favoriteSync = favoriteSync ?? null
  },
)

const { items, timeline, total, loading, loadingMore, boostToIndex } = useWorksStreamLoader(loaderProps)

const EMPTY_FLOAT64 = new Float64Array(0)
const railRef = ref<InstanceType<typeof SpatialMasonryRail> | null>(null)
const layoutMetrics = ref<SpatialLayoutMetrics | null>(null)
const selectMode = ref(false)
const selectedKeys = ref<Set<string>>(new Set())

const itemKey = (it: WorkItem): string => (it.source ? `${it.source}:${it.id}` : '')
const isAllSelected = computed(() => items.value.length > 0 && selectedKeys.value.size >= items.value.length)

watch([() => props.sortBy, () => props.mediaType, ratingLevel, () => props.refreshTick], () => {
  if (selectedKeys.value.size > 0) selectedKeys.value = new Set()
  selectMode.value = false
})

function onOpenWork(index: number): void {
  if (index < 0 || index >= items.value.length) return
  emit('openWorkInList', { listTitle: '收藏夹', items: items.value, index })
}

function onReachEnd(): void {
  if (items.value.length < total.value && !loadingMore.value) {
    boostToIndex(items.value.length + 120)
  }
}

function onLayoutMetrics(next: SpatialLayoutMetrics): void {
  layoutMetrics.value = next
}

function onRulerScrubbingChange(active: boolean): void {
  railRef.value?.setTimelineScrubbing(active)
}

function onRulerScrubEnd(ratio: number): void {
  railRef.value?.setTimelineScrubbing(false, ratio)
}

function getSelectedItems(): WorkItem[] {
  return items.value.filter((it) => {
    const k = itemKey(it)
    return Boolean(k && selectedKeys.value.has(k))
  })
}

function onToggleSelectMode(): void {
  selectMode.value = !selectMode.value
  if (!selectMode.value && selectedKeys.value.size > 0) selectedKeys.value = new Set()
}

function onToggleSelectItem(item: WorkItem): void {
  const k = itemKey(item)
  if (!k) return
  const next = new Set(selectedKeys.value)
  if (next.has(k)) next.delete(k)
  else next.add(k)
  selectedKeys.value = next
}

function onBatchSelectKeys(nextKeys: Set<string>): void {
  selectedKeys.value = nextKeys
}

function onSelectAll(): void {
  const next = new Set<string>()
  for (const it of items.value) {
    const k = itemKey(it)
    if (k) next.add(k)
  }
  selectedKeys.value = next
}

function onClearSelection(): void {
  selectedKeys.value = new Set()
}

function onBatchDelete(): void {
  const targets = getSelectedItems().map((it) =>
    it.series_id ? { id: it.id, source: it.source, series_id: it.series_id } : { id: it.id, source: it.source },
  )
  if (!targets.length) return
  workActions.deleteWorks(targets)
  selectedKeys.value = new Set()
  selectMode.value = false
}

function onBatchBlacklist(): void {
  const groups = new Map<string, { ids: number[]; seriesIds: number[] }>()
  for (const it of getSelectedItems()) {
    const g = groups.get(it.source) ?? { ids: [], seriesIds: [] }
    if (it.series_id) g.seriesIds.push(it.series_id)
    else g.ids.push(it.id)
    groups.set(it.source, g)
  }
  if (!groups.size) return
  for (const [src, g] of groups) workActions.blacklistWorks(g.ids, src, g.seriesIds)
  selectedKeys.value = new Set()
  selectMode.value = false
}
</script>

<template>
  <div class="sff-root" @wheel="onCtrlWheel">
    <header class="sff-bar" aria-label="收藏夹工具栏">
      <div class="sff-left">
        <button type="button" class="sff-icon-btn" data-tip="返回" aria-label="返回" @click="emit('goBack')"
          v-html="ICONS.arrowLeft"></button>

        <span class="sff-title-ico" aria-hidden="true" v-html="ICONS.heart"></span>
        <span class="sff-title">收藏夹</span>
        <span class="sff-count">{{ formatNumber(total) }} 个作品</span>
      </div>

      <div class="sff-right">
        <Transition name="spatial-toolbar-pop">
        <div v-if="selectMode" class="sff-batch-wrap">
          <div class="sff-batch-group">
            <span class="sff-selected-badge" aria-live="polite">已选 {{ selectedKeys.size }} 项</span>
            <button type="button" class="sff-pill" :disabled="items.length === 0 || isAllSelected"
              data-tip="全选已载入" @click="onSelectAll">
              <span class="sff-ico" v-html="ICONS.tbSelectAll"></span>
              <span>全选</span>
            </button>
            <button type="button" class="sff-pill" :disabled="selectedKeys.size === 0"
              data-tip="清空选择" @click="onClearSelection">
              <span class="sff-ico" v-html="ICONS.clear"></span>
              <span>清空</span>
            </button>
            <button type="button" class="sff-pill" :disabled="selectedKeys.size === 0"
              data-tip="加入黑名单" @click="onBatchBlacklist">
              <span class="sff-ico" v-html="ICONS.ban"></span>
              <span>拉黑</span>
            </button>
            <button type="button" class="sff-pill danger" :disabled="selectedKeys.size === 0"
              data-tip="移入回收站" @click="onBatchDelete">
              <span class="sff-ico" v-html="ICONS.trash"></span>
              <span>删除</span>
            </button>
            <button type="button" class="sff-pill" data-tip="退出多选" @click="onToggleSelectMode">
              <span>退出</span>
            </button>
          </div>
          <span class="sff-sep" aria-hidden="true"></span>
        </div>
        </Transition>

        <div class="sff-controls">
          <FluentSelect :model-value="sortBy" :options="FAVORITES_SORT_OPTIONS" :icon="ICONS.tbSort" icon-only
            tip="排序方式" @update:model-value="emit('update:sortBy', $event)" />

          <FluentSelect :model-value="mediaType" :options="MEDIA_FILTER_OPTIONS" :icon="ICONS.tbFilter" icon-only
            tip="媒体筛选" @update:model-value="(val) => emit('update:mediaType', val as 'all' | 'image' | 'video')" />

          <span class="sff-rating-wrap" :class="{ active: Boolean(ratingLevel) }">
            <FluentSelect :model-value="ratingLevel" :options="WORK_RATING_FILTER_OPTIONS" :icon="ICONS.shield"
              icon-only tip="分级筛选" @update:model-value="ratingLevel = normalizeWorkRatingFilter($event)" />
          </span>

          <button type="button" class="sff-density-btn" :data-tip="densityTitle" :aria-label="densityTitle"
            @click="cycleDensity">
            <span class="sff-ico" v-html="ICONS.tbGrid"></span>
            <span class="sff-density-label">{{ densityLabel }}</span>
          </button>
        </div>
      </div>
    </header>

    <div class="sff-rail-wrap">
      <div v-if="(loading || loadingMore) && items.length === 0" class="sff-status-pill" role="status" aria-live="polite">
        正在加载收藏夹...
      </div>
      <SpatialMasonryRail v-else ref="railRef" :items="items" density="active" :ambient-fade="false"
        :target-row-height="targetRowHeight" :rows="railPrefs?.rows" :row-gap="railPrefs?.row_gap"
        :col-gap="railPrefs?.col_gap" :padding-top="railPrefs?.padding_top" :padding-bottom="railPrefs?.padding_bottom"
        :padding-left="railPrefs?.padding_left" :padding-right="railPrefs?.padding_right"
        :layout-mode="railPrefs?.layout_mode" :enable-tooltips="enableTooltips" :select-mode="selectMode"
        :selected-keys="selectedKeys" :initial-scroll-left="initialScrollLeft || 0" :total-count="total"
        :loading-more="loadingMore" :paused="railPaused" empty-text="暂无收藏作品" enable-blank-drag-scroll
        can-toggle-select-mode enable-marquee-select
        @open-work="onOpenWork" @toggle-select-item="onToggleSelectItem" @toggle-select-mode="onToggleSelectMode"
        @batch-select-keys="onBatchSelectKeys"
        @scroll-position-change="(left) => emit('scrollPositionChange', left, scrollKey)"
        @layout-metrics-change="onLayoutMetrics" @need-more-for-index="boostToIndex" @reach-end="onReachEnd" />
    </div>

    <div v-if="timeline.length > 0" class="sff-ruler-wrap">
      <HorizontalTimelineRuler :timeline="timeline" :item-x-by-index="layoutMetrics?.itemXByIndex ?? EMPTY_FLOAT64"
        :item-width-by-index="layoutMetrics?.itemWidthByIndex ?? EMPTY_FLOAT64"
        :total-layout-width="layoutMetrics?.totalLayoutWidth ?? 0" :max-scroll-left="layoutMetrics?.maxScrollLeft ?? 0"
        :current-scroll-ratio="layoutMetrics?.currentScrollRatio ?? 0"
        @scrub="(ratio, smooth) => railRef?.scrollToRatio(ratio, smooth)" @scrub-end="onRulerScrubEnd"
        @scrubbing-change="onRulerScrubbingChange" @scroll-extreme="(where) => railRef?.scrollExtreme(where)" />
    </div>
  </div>
</template>

<style scoped>
.sff-root { display: flex; flex-direction: column; gap: 10px; width: 100%; height: 100%; min-width: 0; min-height: 0; }
.sff-bar { display: flex; align-items: center; justify-content: space-between; gap: 12px; min-height: 46px; padding: 6px 12px;
  border-radius: 12px; flex-shrink: 0; background: var(--surface-transparent); border: none; box-shadow: none; flex-wrap: nowrap;
  position: relative; z-index: 20; }
.sff-left { display: flex; align-items: center; gap: 8px; min-width: 0; flex: 1 1 auto; overflow: hidden; white-space: nowrap; }
.sff-right { display: flex; align-items: center; gap: 6px; flex: 0 0 auto; flex-wrap: nowrap; }
.sff-batch-wrap { display: inline-flex; align-items: center; gap: 6px; flex-shrink: 0; }
.sff-batch-group,
.sff-controls { display: inline-flex; align-items: center; gap: 4px; flex-shrink: 0; flex-wrap: nowrap; }
.sff-sep { width: 1px; height: 18px; background: var(--border-strong); margin: 0 2px; flex-shrink: 0; }
.sff-rating-wrap { display: inline-flex; align-items: center; flex-shrink: 0; }
.sff-rating-wrap :deep(.fselect-ico svg) { width: 15px; height: 15px; }
.sff-rating-wrap.active :deep(.fselect-trigger.icon-only) { color: var(--accent); background: var(--accent-soft); border-color: var(--accent-border); }
.sff-title-ico { display: inline-flex; align-items: center; color: var(--status-favorite); flex-shrink: 0; }
.sff-title-ico :deep(svg) { width: 15px; height: 15px; }
.sff-title { font-size: 13.5px; font-weight: 600; color: var(--text-primary); flex-shrink: 0; }
.sff-count { display: inline-flex; align-items: center; padding: 1px 8px; border-radius: 999px; font-size: 11px; font-weight: 600;
  color: var(--text-secondary); background: var(--bg-surface-subtle); border: 1px solid var(--border-subtle); flex-shrink: 0;
  font-variant-numeric: tabular-nums; }
.sff-selected-badge { height: 26px; padding: 0 8px; border-radius: 999px; background: var(--accent-soft);
  border: 1px solid var(--accent-border); color: var(--accent); font-size: 11.5px; font-weight: 600;
  font-variant-numeric: tabular-nums; display: inline-flex; align-items: center; white-space: nowrap; flex-shrink: 0; }
.sff-density-btn { height: 30px; padding: 0 8px; border-radius: 8px; border: 1px solid transparent; background: transparent;
  color: var(--text-secondary); font-size: 11.5px; font-weight: 500; font-family: inherit; cursor: pointer; flex-shrink: 0;
  display: inline-flex; align-items: center; gap: 4px; white-space: nowrap;
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease; }
.sff-density-btn:hover { background: var(--bg-hover); color: var(--text-primary); }
.sff-density-label { line-height: 1; }
.sff-icon-btn { width: 30px; height: 30px; padding: 0; border-radius: 8px; border: 1px solid transparent; background: transparent;
  color: var(--text-secondary); cursor: pointer; flex-shrink: 0; display: inline-flex; align-items: center; justify-content: center;
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease; }
.sff-icon-btn:hover:not(:disabled) { background: var(--bg-hover); color: var(--text-primary); }
.sff-icon-btn.active { background: var(--accent-soft); color: var(--accent); border-color: var(--accent-border); }
.sff-icon-btn :deep(svg),
.sff-ico :deep(svg) { width: 15px; height: 15px; }
.sff-ico { display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; }
.sff-pill { height: 28px; padding: 0 9px; border-radius: 999px; border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle); color: var(--text-primary); font-size: 11.5px; font-weight: 500; font-family: inherit;
  display: inline-flex; align-items: center; gap: 4px; cursor: pointer; white-space: nowrap; flex-shrink: 0;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease; }
.sff-pill:hover:not(:disabled) { background: var(--bg-hover); border-color: var(--border-strong); }
.sff-pill.danger { color: var(--status-danger); border-color: var(--status-danger-border); background: var(--status-danger-bg); }
.sff-pill.danger:hover:not(:disabled) { background: var(--status-danger-hover); }
.sff-pill:disabled { opacity: 0.45; cursor: not-allowed; }
.sff-rail-wrap { position: relative; flex: 1; min-width: 0; min-height: 0; display: flex; align-items: center; justify-content: center; }
.sff-ruler-wrap { flex-shrink: 0; width: 100%; max-width: 760px; align-self: center; }
.sff-status-pill { display: inline-flex; align-items: center; gap: 10px; padding: 8px 18px; border-radius: 999px;
  background: var(--surface-transparent); color: var(--text-muted); font-size: 13px; }
</style>
