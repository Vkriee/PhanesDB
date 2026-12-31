<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { formatNumber } from '../api'
import { ARTIST_MAX_FOLDER_ITEMS, useArtistBatchedLoader, type ArtistLoaderProps } from '../composables/useArtistBatchedLoader'
import { useWorkActionBus, type FolderCapabilities } from '../composables/workActionBus'
import { useSeriesAutoLink } from '../composables/useSeriesAutoLink'
import { useAiTagging } from '../composables/useAiTagging'
import { openSeriesDialog } from '../composables/useSeriesDialogs'
import type { ToastAction } from '../composables/useAppShellState'
import type {
  AiTaggingOptions,
  ArtistMediaFilter,
  FavoriteSyncEvent,
  PluginItem,
  WorkItem,
  WorkRatingLevel,
} from '../types'
import ArtistFolderHeader from './artist/ArtistFolderHeader.vue'
import JustifiedGrid from './JustifiedGrid.vue'

const props = defineProps<{
  creatorId: number
  creatorSource?: string
  plugin?: PluginItem | null
  sortBy: string
  mediaType: ArtistMediaFilter
  targetRowHeight: number
  enableTooltips: boolean
  refreshTick: number
  initialScrollTop?: number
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
  (e: 'openSettings'): void
  (e: 'notify', msg: string, action?: ToastAction): void
  (e: 'scrollPositionChange', top: number, key?: string): void
}>()

const workActions = useWorkActionBus()

const ratingLevel = ref<WorkRatingLevel | ''>('')

const loaderProps = reactive<ArtistLoaderProps>({
  get creatorId() { return props.creatorId },
  get creatorSource() { return props.creatorSource },
  get plugin() { return props.plugin },
  get sortBy() { return props.sortBy },
  get mediaType() { return props.mediaType },
  get ratingLevel() { return ratingLevel.value },
  get refreshTick() { return props.refreshTick },
  get favoriteSync() { return props.favoriteSync },
})

const {
  creator,
  items,
  timeline,
  total,
  dateRange,
  loading,
  loadingMore,
  loadError,
  effectiveSortBy,
  effectiveMediaType,
  boostToIndex,
  reload,
} = useArtistBatchedLoader(loaderProps)

const selectMode = ref(false)
const selectedIds = ref<Set<number>>(new Set())

watch([() => props.sortBy, () => props.mediaType, ratingLevel], () => {
  if (selectedIds.value.size > 0) selectedIds.value = new Set()
})

const isAllSelected = computed(() => items.value.length > 0 && selectedIds.value.size >= items.value.length)

function toggleSelectMode() {
  selectMode.value = !selectMode.value
  if (!selectMode.value) selectedIds.value.clear()
}

function toggleSelectAll() {
  if (!selectMode.value || items.value.length === 0) return
  if (isAllSelected.value) {
    selectedIds.value = new Set()
  } else {
    selectedIds.value = new Set(items.value.map((it) => it.id))
  }
}

function onToggleSelect(id: number) {
  const next = new Set(selectedIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selectedIds.value = next
}

function onOpenWork(index: number) {
  const label = creator.value
    ? `${creator.value.display_name || creator.value.handle}`
    : '画师文件夹'
  emit('openWorkInList', { listTitle: label, items: items.value, index })
}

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

function onStartAiTag(payload: { options: AiTaggingOptions; scope: 'selected' | 'folder' }) {
  const workIds =
    payload.scope === 'selected' && selectedIds.value.size > 0
      ? Array.from(selectedIds.value)
      : undefined
  void aiTagging.start({ ...payload.options, ...(workIds ? { work_ids: workIds } : {}) }, workActions.notify)
}

function onAutoLinkSeries(mode: 'incremental' | 'full') {
  void seriesLink.start(mode, workActions.notify)
}

function selectedStandaloneWorkIds(): number[] {
  // 仅未归属系列的图集可参与手动建组/加入已有系列
  const out: number[] = []
  for (const it of items.value) {
    if (selectedIds.value.has(it.id) && !it.series_id) out.push(it.id)
  }
  return out
}

function onBatchMergeSeries() {
  const ids = selectedStandaloneWorkIds()
  if (ids.length < 2 || !resolvedSource.value) {
    workActions.notify('请至少选择 2 本未归属系列的图集')
    return
  }
  openSeriesDialog({ kind: 'merge', source: resolvedSource.value, creatorId: props.creatorId, workIds: ids })
  selectedIds.value.clear()
  selectMode.value = false
}

function onBatchAddToSeries() {
  const ids = selectedStandaloneWorkIds()
  if (ids.length < 1 || !resolvedSource.value) {
    workActions.notify('请选择未归属系列的图集')
    return
  }
  openSeriesDialog({ kind: 'add', source: resolvedSource.value, creatorId: props.creatorId, workIds: ids })
  selectedIds.value.clear()
  selectMode.value = false
}

/** 将所选项拆为「普通图集 id」与「系列卡 series_id」，系列卡整组联动 */
function splitSelection(): { ids: number[]; seriesIds: number[]; targets: Array<{ id: number; source: string; series_id?: number }> } {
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

const folderHints = computed<FolderCapabilities | undefined>(() => {
  if (!creator.value) return undefined
  return { isLikesFolder: Boolean(creator.value.is_likes_folder),
    canMoveFavorite: Boolean(creator.value.can_move_favorite ?? creator.value.is_likes_folder),
    supportsOnlineUnfavorite: Boolean(creator.value.supports_online_unfavorite),
    supportsMoveFavorite: Boolean(creator.value.supports_move_favorite) }
})

function onBatchDelete() {
  if (selectedIds.value.size === 0 || !resolvedSource.value) return
  workActions.deleteWorks(splitSelection().targets, resolvedSource.value)
  selectedIds.value.clear()
  selectMode.value = false
}

function onBatchUnfavorite() {
  if (selectedIds.value.size === 0 || !resolvedSource.value) return
  const sel = splitSelection()
  workActions.batchOnlineUnfavorite(sel.ids, resolvedSource.value, sel.seriesIds)
  selectedIds.value.clear()
  selectMode.value = false
}

function onBatchMoveFavorite() {
  if (selectedIds.value.size === 0 || !resolvedSource.value) return
  const sel = splitSelection()
  void workActions.moveFavoriteWorks(sel.ids, resolvedSource.value, props.creatorId, sel.seriesIds)
  selectedIds.value.clear()
  selectMode.value = false
}

function onBatchBlacklist() {
  if (selectedIds.value.size === 0 || !resolvedSource.value) return
  const sel = splitSelection()
  workActions.blacklistWorks(sel.ids, resolvedSource.value, sel.seriesIds)
  selectedIds.value.clear()
  selectMode.value = false
}
</script>

<template>
  <div class="pane-padded">
    <ArtistFolderHeader v-if="creator" :creator="creator" :plugin="plugin" :total="total" :item-count="items.length"
      :effective-sort-by="effectiveSortBy" :media-type="effectiveMediaType" :rating-level="ratingLevel"
      :target-row-height="targetRowHeight"
      :select-mode="selectMode" :selected-count="selectedIds.size" :is-all-selected="isAllSelected"
      :series-running="seriesLink.running.value" :series-progress="seriesLink.progressText.value"
      :ai-tag-running="aiTagging.running.value" :ai-tag-progress="aiTagging.progressText.value"
      :ai-folder-stats="aiTagging.folderStats.value" :ai-stats-loading="aiTagging.loadingStats.value"
      @start-ai-tag="onStartAiTag" @cancel-ai-tag="aiTagging.cancel(workActions.notify)"
      @request-ai-stats="aiTagging.refreshStats()" @open-ai-settings="emit('openSettings')"
      @auto-link-series="onAutoLinkSeries" @cancel-auto-link="seriesLink.cancel(workActions.notify)"
      @batch-merge-series="onBatchMergeSeries" @batch-add-to-series="onBatchAddToSeries"
      @toggle-select-mode="toggleSelectMode" @toggle-select-all="toggleSelectAll" @batch-delete="onBatchDelete"
      @batch-unfavorite="onBatchUnfavorite" @batch-move-favorite="onBatchMoveFavorite"
      @batch-blacklist="onBatchBlacklist" @update:sort-by="emit('update:sortBy', $event)"
      @update:media-type="emit('update:mediaType', $event)"
      @update:rating-level="ratingLevel = $event"
      @update:target-row-height="emit('update:targetRowHeight', $event)"
      @open-plugin-config="emit('openPluginConfig', $event)" @notify="(msg, action) => emit('notify', msg, action)" />

    <div class="sub-date">
      <span>{{ dateRange || '全部收录作品' }}</span>
      <span class="sub-note">
        <template v-if="loading && items.length === 0">正在加载作品...</template>
        <template v-else-if="loadError && items.length === 0">
          加载失败
          <button type="button" class="sub-retry-btn" @click="reload">重试</button>
        </template>
        <template v-else-if="loadingMore">
          共 {{ formatNumber(total) }} 条作品（已载入 {{ formatNumber(items.length) }} 条）
        </template>
        <template v-else>共 {{ formatNumber(total) }} 条作品</template>
      </span>
    </div>

    <!-- 下方独立滚动原图宽高比不规则排列图片流 -->
    <JustifiedGrid :items="items" :timeline="timeline" :target-row-height="targetRowHeight"
      :enable-tooltips="enableTooltips" :select-mode="selectMode" :selected-ids="selectedIds"
      :initial-scroll-top="initialScrollTop || 0" :total-count="Math.min(total, ARTIST_MAX_FOLDER_ITEMS)"
      :loading-more="loadingMore" :paused="paused" :folder-hints="folderHints" can-toggle-select-mode
      @open-work="onOpenWork" @toggle-select="onToggleSelect" @toggle-select-mode="toggleSelectMode" @scroll-position-change="emit('scrollPositionChange', $event, scrollKey)"
      @need-more-for-index="boostToIndex" />
  </div>
</template>

<style scoped>
.sub-date { font-size: 12.5px; font-weight: 600; color: var(--text-primary); margin-bottom: 10px; flex-shrink: 0; display: flex;
  align-items: center; gap: 10px; }
.sub-note { font-size: 11.5px; font-weight: 400; color: var(--text-muted); display: inline-flex; align-items: center; gap: 8px; }
.sub-retry-btn { padding: 2px 9px; border-radius: 5px; border: 1px solid var(--border-subtle); background: var(--bg-surface);
  color: var(--text-primary); font-size: 11.5px; cursor: pointer; transition: background 0.15s ease, border-color 0.15s ease; }
.sub-retry-btn:hover { border-color: var(--accent); background: var(--bg-hover); }
</style>
