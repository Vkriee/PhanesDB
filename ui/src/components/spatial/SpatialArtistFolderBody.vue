<!-- @role: 沉浸空间画师文件夹横向内容区与批操作宿主 -->
<script setup lang="ts">
import { computed, inject, ref, watch } from 'vue'
import { useAiTagging } from '../../composables/useAiTagging'
import { ARTIST_MAX_FOLDER_ITEMS, useArtistBatchedLoader } from '../../composables/useArtistBatchedLoader'
import { useSeriesAutoLink } from '../../composables/useSeriesAutoLink'
import { openSeriesDialog } from '../../composables/useSeriesDialogs'
import type { ToastAction } from '../../composables/useAppShellState'
import type { SpatialSettingsSectionId } from '../../composables/spatial/settingsNavCore'
import { SPATIAL_STAGE_STATE_KEY } from '../../composables/spatial/spatialStageState'
import { useWorkActionBus, type FolderCapabilities } from '../../composables/workActionBus'
import type { AiTaggingOptions, ArtistMediaFilter, FavoriteSyncEvent, PluginItem, SpatialRailPreferences, WorkItem } from '../../types'
import HorizontalTimelineRuler from './HorizontalTimelineRuler.vue'
import SpatialFolderToolbar from './SpatialFolderToolbar.vue'
import SpatialMasonryRail, { type SpatialLayoutMetrics } from './SpatialMasonryRail.vue'

const props = defineProps<{
  creatorId: number
  creatorSource: string
  plugin?: PluginItem | null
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
  (e: 'openPluginConfig', pluginId: string): void
  (e: 'openSettings', section?: SpatialSettingsSectionId): void
  (e: 'notify', msg: string, action?: ToastAction): void
  (e: 'scrollPositionChange', left: number, key?: string): void
}>()

const workActions = useWorkActionBus()
const stageState = inject(SPATIAL_STAGE_STATE_KEY, undefined)
const railPaused = computed(() => Boolean(props.paused || stageState?.detailOpen.value))
const railRef = ref<InstanceType<typeof SpatialMasonryRail> | null>(null)
const selectMode = ref(false)
const selectedIds = ref<Set<number>>(new Set())

const metrics = ref<SpatialLayoutMetrics>({
  itemXByIndex: new Float64Array(0),
  itemWidthByIndex: new Float64Array(0),
  totalLayoutWidth: 0,
  maxScrollLeft: 0,
  currentScrollRatio: 0,
})

const {
  creator,
  items,
  timeline,
  total,
  loading,
  loadingMore,
  loadError,
  effectiveSortBy,
  effectiveMediaType,
  ensureLoadedUpTo,
  reload,
} = useArtistBatchedLoader(props)

const resolvedSource = computed(() => props.creatorSource || creator.value?.source || '')
const seriesLink = useSeriesAutoLink(resolvedSource, () => props.creatorId)
const aiTagging = useAiTagging(resolvedSource, () => props.creatorId)

watch(
  [resolvedSource, () => props.creatorId],
  ([src, cid]) => {
    if (src && cid > 0) {
      void seriesLink.restore()
      void aiTagging.restore()
    }
  },
  { immediate: true },
)

watch(
  [() => props.sortBy, () => props.mediaType, effectiveSortBy, effectiveMediaType],
  () => {
    if (selectedIds.value.size > 0) selectedIds.value = new Set()
  },
)

watch(items, (list) => {
  if (selectedIds.value.size === 0) return
  const validIds = new Set<number>()
  for (const it of list) validIds.add(it.id)
  let changed = false
  const next = new Set<number>()
  for (const id of selectedIds.value) {
    if (validIds.has(id)) next.add(id)
    else changed = true
  }
  if (changed) selectedIds.value = next
})

const isAllSelected = computed(() => {
  const list = items.value
  const sel = selectedIds.value
  if (list.length === 0 || sel.size < list.length) return false
  for (const it of list) {
    if (!sel.has(it.id)) return false
  }
  return true
})

const folderHints = computed<FolderCapabilities | undefined>(() => {
  if (!creator.value) return undefined
  return {
    isLikesFolder: Boolean(creator.value.is_likes_folder),
    canMoveFavorite: Boolean(creator.value.can_move_favorite ?? creator.value.is_likes_folder),
    supportsOnlineUnfavorite: Boolean(creator.value.supports_online_unfavorite),
    supportsMoveFavorite: Boolean(creator.value.supports_move_favorite),
  }
})

function onLayoutMetrics(next: SpatialLayoutMetrics) {
  metrics.value = next
}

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
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selectedIds.value = next
}

function onOpenWork(index: number) {
  const label = creator.value ? `${creator.value.display_name || creator.value.handle}` : '画师文件夹'
  emit('openWorkInList', { listTitle: label, items: items.value, index })
}

function onNeedMoreForIndex(targetIndex: number) {
  ensureLoadedUpTo(targetIndex, { urgent: true })
}

function onScrubbingChange(active: boolean) {
  railRef.value?.setTimelineScrubbing(active)
}

function onScrubEnd(ratio: number) {
  railRef.value?.setTimelineScrubbing(false, ratio)
}

function onReachEnd() {
  if (items.value.length < Math.min(total.value, ARTIST_MAX_FOLDER_ITEMS)) {
    ensureLoadedUpTo(items.value.length + 120, { urgent: false })
  }
}

function onStartAiTag(payload: { options: AiTaggingOptions; scope: 'selected' | 'folder' }) {
  if (payload.scope === 'selected') {
    const workIds = items.value.filter((it) => selectedIds.value.has(it.id)).map((it) => it.id)
    if (workIds.length === 0) {
      workActions.notify('请先选择当前列表中的作品')
      return
    }
    void aiTagging.start({ ...payload.options, work_ids: workIds }, workActions.notify)
    return
  }
  void aiTagging.start({ ...payload.options }, workActions.notify)
}

function selectedStandaloneWorkIds(): number[] {
  const out: number[] = []
  for (const it of items.value) {
    if (selectedIds.value.has(it.id) && !it.series_id) out.push(it.id)
  }
  return out
}

function splitSelection() {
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

function resetSelect() {
  selectedIds.value = new Set()
  selectMode.value = false
}

function onBatchMergeSeries() {
  const ids = selectedStandaloneWorkIds()
  if (ids.length < 2 || !resolvedSource.value) {
    workActions.notify('请至少选择 2 本未归属系列的图集')
    return
  }
  openSeriesDialog({ kind: 'merge', source: resolvedSource.value, creatorId: props.creatorId, workIds: ids })
  resetSelect()
}

function onBatchAddToSeries() {
  const ids = selectedStandaloneWorkIds()
  if (ids.length < 1 || !resolvedSource.value) {
    workActions.notify('请选择未归属系列的图集')
    return
  }
  openSeriesDialog({ kind: 'add', source: resolvedSource.value, creatorId: props.creatorId, workIds: ids })
  resetSelect()
}

function onBatchDelete() {
  if (selectedIds.value.size === 0 || !resolvedSource.value) return
  workActions.deleteWorks(splitSelection().targets, resolvedSource.value)
  resetSelect()
}

function onBatchUnfavorite() {
  if (selectedIds.value.size === 0 || !resolvedSource.value) return
  const sel = splitSelection()
  workActions.batchOnlineUnfavorite(sel.ids, resolvedSource.value, sel.seriesIds)
  resetSelect()
}

function onBatchMoveFavorite() {
  if (selectedIds.value.size === 0 || !resolvedSource.value) return
  const sel = splitSelection()
  void workActions.moveFavoriteWorks(sel.ids, resolvedSource.value, props.creatorId, sel.seriesIds)
  resetSelect()
}

function onBatchBlacklist() {
  if (selectedIds.value.size === 0 || !resolvedSource.value) return
  const sel = splitSelection()
  workActions.blacklistWorks(sel.ids, resolvedSource.value, sel.seriesIds)
  resetSelect()
}
</script>

<template>
  <div class="sfb-root">
    <SpatialFolderToolbar
      v-if="creator"
      :creator="creator"
      :plugin="plugin"
      :total="total"
      :effective-sort-by="effectiveSortBy"
      :media-type="effectiveMediaType"
      :target-row-height="targetRowHeight"
      :select-mode="selectMode"
      :selected-count="selectedIds.size"
      :is-all-selected="isAllSelected"
      :series-running="seriesLink.running.value"
      :series-progress="seriesLink.progressText.value"
      :ai-tag-running="aiTagging.running.value"
      :ai-tag-progress="aiTagging.progressText.value"
      :ai-folder-stats="aiTagging.folderStats.value"
      :ai-stats-loading="aiTagging.loadingStats.value"
      @start-ai-tag="onStartAiTag"
      @cancel-ai-tag="aiTagging.cancel(workActions.notify)"
      @request-ai-stats="aiTagging.refreshStats()"
      @open-ai-settings="emit('openSettings', 'ai_tagging')"
      @auto-link-series="(mode) => seriesLink.start(mode, workActions.notify)"
      @cancel-auto-link="seriesLink.cancel(workActions.notify)"
      @batch-merge-series="onBatchMergeSeries"
      @batch-add-to-series="onBatchAddToSeries"
      @toggle-select-mode="toggleSelectMode"
      @toggle-select-all="toggleSelectAll"
      @batch-delete="onBatchDelete"
      @batch-unfavorite="onBatchUnfavorite"
      @batch-move-favorite="onBatchMoveFavorite"
      @batch-blacklist="onBatchBlacklist"
      @update:sort-by="emit('update:sortBy', $event)"
      @update:media-type="emit('update:mediaType', $event)"
      @update:target-row-height="emit('update:targetRowHeight', $event)"
      @open-plugin-config="emit('openPluginConfig', $event)"
      @notify="(msg, action) => emit('notify', msg, action)"
    />

    <div class="sfb-rail-wrap">
      <div v-if="loading && items.length === 0" class="sfb-status-pill">正在加载作品...</div>
      <div v-else-if="loadError && items.length === 0" class="sfb-status-pill error">
        <span>加载失败</span>
        <button type="button" class="sfb-retry-btn" @click="reload">重试</button>
      </div>
      <SpatialMasonryRail
        v-else
        ref="railRef"
        :items="items"
        density="active"
        :ambient-fade="false"
        :target-row-height="targetRowHeight"
        :rows="railPrefs?.rows"
        :row-gap="railPrefs?.row_gap"
        :col-gap="railPrefs?.col_gap"
        :padding-top="railPrefs?.padding_top"
        :padding-bottom="railPrefs?.padding_bottom"
        :padding-left="railPrefs?.padding_left"
        :padding-right="railPrefs?.padding_right"
        :layout-mode="railPrefs?.layout_mode"
        :enable-tooltips="enableTooltips"
        :select-mode="selectMode"
        :selected-ids="selectedIds"
        :initial-scroll-left="initialScrollLeft || 0"
        :total-count="Math.min(total, ARTIST_MAX_FOLDER_ITEMS)"
        :loading-more="loadingMore"
        :paused="railPaused"
        :folder-hints="folderHints"
        enable-blank-drag-scroll
        @open-work="onOpenWork"
        @toggle-select="onToggleSelect"
        @scroll-position-change="emit('scrollPositionChange', $event, scrollKey)"
        @layout-metrics-change="onLayoutMetrics"
        @need-more-for-index="onNeedMoreForIndex"
        @reach-end="onReachEnd"
      />
    </div>

    <div v-if="timeline.length > 0" class="sfb-ruler-wrap">
      <HorizontalTimelineRuler
        :timeline="timeline"
        :item-x-by-index="metrics.itemXByIndex"
        :item-width-by-index="metrics.itemWidthByIndex"
        :total-layout-width="metrics.totalLayoutWidth"
        :max-scroll-left="metrics.maxScrollLeft"
        :current-scroll-ratio="metrics.currentScrollRatio"
        @scrub="(ratio, smooth) => railRef?.scrollToRatio(ratio, smooth)"
        @scrub-end="onScrubEnd"
        @scrubbing-change="onScrubbingChange"
        @scroll-extreme="(where) => railRef?.scrollExtreme(where)"
      />
    </div>
  </div>
</template>

<style scoped>
.sfb-root {
  display: flex; flex-direction: column; gap: 10px;
  width: 100%; height: 100%; min-width: 0; min-height: 0;
}
.sfb-rail-wrap {
  position: relative; flex: 1; min-width: 0; min-height: 0;
  display: flex; align-items: center; justify-content: center;
}
.sfb-ruler-wrap { flex-shrink: 0; width: 100%; max-width: 760px; align-self: center; }
.sfb-status-pill {
  display: inline-flex; align-items: center; gap: 10px; padding: 8px 18px; border-radius: 999px;
  background: var(--surface-transparent); border: none;
  color: var(--text-muted); font-size: 13px;
}
.sfb-status-pill.error { border-color: var(--status-danger-border); color: var(--status-danger); }
.sfb-retry-btn {
  padding: 2px 10px; border-radius: 999px; border: 1px solid var(--border-strong);
  background: var(--bg-elevated); color: var(--text-primary); font-size: 12px; cursor: pointer;
}
.sfb-retry-btn:hover { background: var(--bg-hover); border-color: var(--accent); }
</style>
