<!-- @role: 无本地文件夹原作者的沉浸空间文件夹视图内容宿主 -->
<script setup lang="ts">
import { computed, inject, reactive, ref, watch } from 'vue'
import { thumbUrl } from '../../api'
import { ARTIST_MAX_FOLDER_ITEMS } from '../../composables/useArtistBatchedLoader'
import { useSpatialDensity } from '../../composables/spatial/spatialDensity'
import { SPATIAL_STAGE_STATE_KEY } from '../../composables/spatial/spatialStageState'
import { useVirtualAuthorLoader, type VirtualAuthorLoaderProps } from '../../composables/spatial/useVirtualAuthorLoader'
import { useWorkActionBus } from '../../composables/workActionBus'
import type { ArtistMediaFilter, FavoriteSyncEvent, SpatialRailPreferences, WorkItem, WorkRatingLevel } from '../../types'
import HorizontalTimelineRuler from './HorizontalTimelineRuler.vue'
import SpatialFolderToolbar from './SpatialFolderToolbar.vue'
import SpatialMasonryRail, { type SpatialLayoutMetrics } from './SpatialMasonryRail.vue'

const props = defineProps<{
  source: string
  authorHandle: string
  authorLabel?: string
  sortBy: string
  mediaType: ArtistMediaFilter
  targetRowHeight: number
  railPrefs?: Partial<SpatialRailPreferences>
  enableTooltips: boolean
  refreshTick: number
  initialScrollLeft?: number
  scrollKey?: string
  paused?: boolean
  favoriteSync?: FavoriteSyncEvent | null
}>()

const emit = defineEmits<{
  (e: 'update:sortBy', val: string): void
  (e: 'update:mediaType', val: ArtistMediaFilter): void
  (e: 'update:targetRowHeight', val: number): void
  (e: 'openWorkInList', payload: { listTitle: string; items: WorkItem[]; index: number }): void
  (e: 'scrollPositionChange', left: number, key?: string): void
}>()

const workActions = useWorkActionBus()
const stageState = inject(SPATIAL_STAGE_STATE_KEY, undefined)
const railPaused = computed(() => Boolean(props.paused || stageState?.detailOpen.value))
const railRef = ref<InstanceType<typeof SpatialMasonryRail> | null>(null)
const selectMode = ref(false)
const selectedIds = ref<Set<number>>(new Set())
const ratingLevel = ref<WorkRatingLevel | ''>('')

const loaderProps = reactive<VirtualAuthorLoaderProps>({
  get source() { return props.source },
  get authorHandle() { return props.authorHandle },
  get authorLabel() { return props.authorLabel },
  get sortBy() { return props.sortBy },
  get mediaType() { return props.mediaType },
  get ratingLevel() { return ratingLevel.value },
  get refreshTick() { return props.refreshTick },
  get favoriteSync() { return props.favoriteSync },
})

const metrics = ref<SpatialLayoutMetrics>({
  itemXByIndex: new Float64Array(0),
  itemWidthByIndex: new Float64Array(0),
  totalLayoutWidth: 0,
  maxScrollLeft: 0,
  currentScrollRatio: 0,
})

const {
  creator, items, timeline, total, loading, loadingMore, loadError,
  effectiveSortBy, effectiveMediaType, ensureLoadedUpTo, reload,
} = useVirtualAuthorLoader(loaderProps)

const { onCtrlWheel } = useSpatialDensity()

const avatarOverrideSrc = computed(() => {
  const first = items.value[0]
  return first ? thumbUrl(first.id, 0, 180, first.source) : ''
})

watch([() => props.sortBy, () => props.mediaType, ratingLevel], () => {
  if (selectedIds.value.size > 0) selectedIds.value = new Set()
})

const isAllSelected = computed(() => {
  const list = items.value
  return list.length > 0 && list.every((it) => selectedIds.value.has(it.id))
})

function onLayoutMetrics(next: SpatialLayoutMetrics) { metrics.value = next }
function toggleSelectMode() {
  selectMode.value = !selectMode.value
  if (!selectMode.value) selectedIds.value = new Set()
}
function toggleSelectAll() {
  if (!selectMode.value || items.value.length === 0) return
  selectedIds.value = isAllSelected.value ? new Set() : new Set(items.value.map((it) => it.id))
}
function onToggleSelect(id: number) {
  const next = new Set(selectedIds.value)
  if (next.has(id)) next.delete(id); else next.add(id)
  selectedIds.value = next
}
function onBatchSelectIds(nextIds: Set<number>) { selectedIds.value = nextIds }
function onOpenWork(index: number) {
  const label = creator.value.display_name || creator.value.handle || '作者作品'
  emit('openWorkInList', { listTitle: label, items: items.value, index })
}
function onNeedMoreForIndex(targetIndex: number) { void ensureLoadedUpTo(targetIndex) }
function onScrubbingChange(active: boolean) { railRef.value?.setTimelineScrubbing(active) }
function onScrubEnd(ratio: number) { railRef.value?.setTimelineScrubbing(false, ratio) }
function onReachEnd() {
  if (items.value.length < Math.min(total.value, ARTIST_MAX_FOLDER_ITEMS)) {
    void ensureLoadedUpTo(items.value.length + 120)
  }
}
function selectedTargets() {
  const ids: number[] = []
  const seriesIds: number[] = []
  const targets: Array<{ id: number; source: string; series_id?: number }> = []
  for (const it of items.value) {
    if (!selectedIds.value.has(it.id)) continue
    if (it.series_id) {
      seriesIds.push(it.series_id)
      targets.push({ id: it.id, source: it.source, series_id: it.series_id })
    } else {
      ids.push(it.id)
      targets.push({ id: it.id, source: it.source })
    }
  }
  return { ids, seriesIds, targets }
}
function resetSelect() { selectedIds.value = new Set(); selectMode.value = false }
function onBatchDelete() {
  if (selectedIds.value.size === 0 || !props.source) return
  workActions.deleteWorks(selectedTargets().targets, props.source)
  resetSelect()
}
function onBatchBlacklist() {
  if (selectedIds.value.size === 0 || !props.source) return
  const sel = selectedTargets()
  workActions.blacklistWorks(sel.ids, props.source, sel.seriesIds)
  resetSelect()
}
</script>

<template>
  <div class="svf-root" @wheel="onCtrlWheel">
    <SpatialFolderToolbar :creator="creator" :avatar-src="avatarOverrideSrc" :total="total"
      :effective-sort-by="effectiveSortBy" :media-type="effectiveMediaType" :rating-level="ratingLevel"
      :target-row-height="targetRowHeight" :select-mode="selectMode" :selected-count="selectedIds.size"
      :is-all-selected="isAllSelected" @toggle-select-mode="toggleSelectMode" @toggle-select-all="toggleSelectAll"
      @batch-delete="onBatchDelete" @batch-blacklist="onBatchBlacklist"
      @update:sort-by="emit('update:sortBy', $event)" @update:media-type="emit('update:mediaType', $event)"
      @update:rating-level="ratingLevel = $event"
      @update:target-row-height="emit('update:targetRowHeight', $event)" />

    <div class="svf-rail-wrap">
      <div v-if="loading && items.length === 0" class="svf-status-pill">正在加载作品...</div>
      <div v-else-if="loadError && items.length === 0" class="svf-status-pill error">
        <span>加载失败</span>
        <button type="button" class="svf-retry-btn" @click="reload">重试</button>
      </div>
      <SpatialMasonryRail v-else ref="railRef" :items="items" density="active" :ambient-fade="false"
        :target-row-height="targetRowHeight" :rows="railPrefs?.rows" :row-gap="railPrefs?.row_gap"
        :col-gap="railPrefs?.col_gap" :padding-top="railPrefs?.padding_top" :padding-bottom="railPrefs?.padding_bottom"
        :padding-left="railPrefs?.padding_left" :padding-right="railPrefs?.padding_right"
        :layout-mode="railPrefs?.layout_mode" :enable-tooltips="enableTooltips" :select-mode="selectMode"
        :selected-ids="selectedIds" :initial-scroll-left="initialScrollLeft || 0"
        :total-count="Math.min(total, ARTIST_MAX_FOLDER_ITEMS)" :loading-more="loadingMore" :paused="railPaused"
        enable-blank-drag-scroll can-toggle-select-mode enable-marquee-select @open-work="onOpenWork"
        @toggle-select="onToggleSelect" @toggle-select-mode="toggleSelectMode" @batch-select-ids="onBatchSelectIds"
        @scroll-position-change="emit('scrollPositionChange', $event, scrollKey)"
        @layout-metrics-change="onLayoutMetrics" @need-more-for-index="onNeedMoreForIndex" @reach-end="onReachEnd" />
    </div>

    <div v-if="timeline.length > 0" class="svf-ruler-wrap">
      <HorizontalTimelineRuler :timeline="timeline" :item-x-by-index="metrics.itemXByIndex"
        :item-width-by-index="metrics.itemWidthByIndex" :total-layout-width="metrics.totalLayoutWidth"
        :max-scroll-left="metrics.maxScrollLeft" :current-scroll-ratio="metrics.currentScrollRatio"
        @scrub="(ratio, smooth) => railRef?.scrollToRatio(ratio, smooth)" @scrub-end="onScrubEnd"
        @scrubbing-change="onScrubbingChange" @scroll-extreme="(where) => railRef?.scrollExtreme(where)" />
    </div>
  </div>
</template>

<style scoped>
.svf-root { display: flex; flex-direction: column; gap: 10px; width: 100%; height: 100%; min-width: 0; min-height: 0; }
.svf-rail-wrap { position: relative; flex: 1; min-width: 0; min-height: 0; display: flex; align-items: center; justify-content: center; }
.svf-ruler-wrap { flex-shrink: 0; width: 100%; max-width: 760px; align-self: center; }
.svf-status-pill { display: inline-flex; align-items: center; gap: 10px; padding: 8px 18px; border-radius: 999px;
  background: var(--surface-transparent); border: none; color: var(--text-muted); font-size: 13px; }
.svf-status-pill.error { border-color: var(--status-danger-border); color: var(--status-danger); }
.svf-retry-btn { padding: 2px 10px; border-radius: 999px; border: 1px solid var(--border-strong); background: var(--bg-elevated);
  color: var(--text-primary); font-size: 12px; cursor: pointer; }
.svf-retry-btn:hover { background: var(--bg-hover); border-color: var(--accent); }
</style>
