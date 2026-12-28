<!-- @role: 沉浸空间图集与多话系列横向内容区与章节菜单宿主 -->
<script setup lang="ts">
import { computed, inject, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api } from '../../api'
import { SPATIAL_STAGE_STATE_KEY } from '../../composables/spatial/spatialStageState'
import { useWorkActionBus } from '../../composables/workActionBus'
import { useWorkFolderLoader, type WorkChapterGroup, type WorkFolderSortBy } from '../../composables/useWorkFolderLoader'
import type { FavoriteSyncEvent, SpatialRailPreferences, WorkItem } from '../../types'
import { getPluginManifest } from '../../utils/pluginRegistry'
import SeriesManageDrawer from '../artist/SeriesManageDrawer.vue'
import HorizontalTimelineRuler from './HorizontalTimelineRuler.vue'
import SpatialMasonryRail, { type SpatialLayoutMetrics } from './SpatialMasonryRail.vue'
import SpatialWorkFolderToolbar from './SpatialWorkFolderToolbar.vue'

const props = defineProps<{
  workId: number
  workSource: string
  seriesId?: number | null
  chapterKey?: string | null
  sortBy: WorkFolderSortBy
  targetRowHeight: number
  railPrefs?: Partial<SpatialRailPreferences>
  enableTooltips: boolean
  refreshTick: number
  initialScrollLeft?: number
  scrollKey?: string
  scrollPositions?: Record<string, number>
  paused?: boolean
  canGoBack?: boolean
  autoStrip?: boolean
  favoriteSync?: FavoriteSyncEvent | null
}>()

const emit = defineEmits<{
  (e: 'update:sortBy', val: WorkFolderSortBy): void
  (e: 'update:targetRowHeight', val: number): void
  (e: 'selectChapter', chapterKey: string | null, replaceHistory?: boolean): void
  (e: 'goBack'): void
  (e: 'notFound'): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'openWorkInList', payload: { listTitle: string; items: WorkItem[]; index: number; workFolderMode?: boolean; seriesChapters?: WorkChapterGroup[]; seriesTitle?: string }): void
  (e: 'scrollPositionChange', left: number, key?: string): void
}>()

const workActions = useWorkActionBus()
const stageState = inject(SPATIAL_STAGE_STATE_KEY, undefined)
const railPaused = computed(() => Boolean(props.paused || stageState?.detailOpen.value))
const railRef = ref<InstanceType<typeof SpatialMasonryRail> | null>(null)
const internalChapterKey = ref<string | null>(null)
const manageOpen = ref(false)
const chMenu = ref<{ x: number; y: number; chapter: WorkChapterGroup } | null>(null)
const metrics = ref<SpatialLayoutMetrics>({
  itemXByIndex: new Float64Array(0),
  itemWidthByIndex: new Float64Array(0),
  totalLayoutWidth: 0,
  maxScrollLeft: 0,
  currentScrollRatio: 0,
})

const resolvedChapterKey = computed<string | null>(() => (props.chapterKey !== undefined ? props.chapterKey : internalChapterKey.value))

watch(() => `${props.workSource}:${props.workId}`, () => { internalChapterKey.value = null })

function updateChapter(nextKey: string | null, replaceHistory = false) {
  internalChapterKey.value = nextKey
  emit('selectChapter', nextKey, replaceHistory)
}

const loaderProps = reactive({
  get workId() { return props.workId },
  get workSource() { return props.workSource },
  get seriesId() { return props.seriesId },
  get sortBy() { return props.sortBy },
  get refreshTick() { return props.refreshTick },
  get activeChapterKey() { return resolvedChapterKey.value },
  get favoriteSync() { return props.favoriteSync },
})

const {
  detail, series, isSeriesMode, chapters, isMultiChapter, isChapterListMode,
  activeChapter, prevChapter, nextChapter, items, timeline, displayBytes,
  totalPageCount, loading, loadError, effectiveSortBy, chapterForGridIndex, reload,
} = useWorkFolderLoader(loaderProps, () => emit('notFound'), () => updateChapter(null, true))

const activeScrollKey = computed(() => {
  const base0 = props.scrollKey || `work_folder:${props.workSource}:${props.workId}`
  const base = props.seriesId && !base0.endsWith(`:s${props.seriesId}`) ? `${base0}:s${props.seriesId}` : base0
  return activeChapter.value ? `${base}:ch:${activeChapter.value.key}` : base
})

const activeInitialScrollLeft = computed(() => {
  const key = activeScrollKey.value
  if (props.scrollPositions && typeof props.scrollPositions[key] === 'number') return props.scrollPositions[key]
  return activeChapter.value ? 0 : props.initialScrollLeft || 0
})

const railViewKey = computed(() => (activeChapter.value ? `ch:${activeChapter.value.key}` : isChapterListMode.value ? 'chapters' : 'pages'))

const supportsMoveFavorite = computed(() =>
  Boolean((detail.value?.can_move_favorite ?? detail.value?.is_likes_folder) && (detail.value?.supports_move_favorite ?? getPluginManifest(props.workSource)?.supports_move_favorite)),
)

function onLayoutMetrics(next: SpatialLayoutMetrics) {
  metrics.value = next
}

function onRailCardClick(index: number) {
  if (isChapterListMode.value) {
    const ch = chapterForGridIndex(index)
    if (ch) updateChapter(ch.key, false)
    return
  }
  const workTitle = detail.value?.title || detail.value?.work_id || '图集'
  const listTitle = activeChapter.value ? `${workTitle} · ${activeChapter.value.title}` : workTitle
  emit('openWorkInList', {
    listTitle,
    items: items.value,
    index,
    workFolderMode: true,
    ...(isSeriesMode.value ? { seriesChapters: chapters.value, seriesTitle: workTitle } : {}),
  })
}

let handledKey = ''
watch(
  () => [props.autoStrip, props.paused, loading.value, items.value.length, isChapterListMode.value, railViewKey.value] as const,
  ([auto, paused, isLoading, count, chapterList, key]) => {
    if (paused) { handledKey = key; return }
    if (!auto || isLoading || count === 0 || chapterList || handledKey === key) return
    handledKey = key
    onRailCardClick(0)
  },
  { immediate: true },
)

function onHeaderBack() {
  if (activeChapter.value && props.chapterKey === undefined) { updateChapter(null, false); return }
  emit('goBack')
}

function onExitChapter() {
  if (props.chapterKey !== undefined) emit('goBack')
  else updateChapter(null, false)
}

function closeChapterMenu() { chMenu.value = null }

function onChapterContextMenu(ev: MouseEvent, gridIdx: number) {
  if (!isSeriesMode.value) return
  const ch = chapterForGridIndex(gridIdx)
  if (!ch || !ch.workRowId) return
  chMenu.value = {
    x: Math.min(ev.clientX, Math.max(8, window.innerWidth - 208)),
    y: Math.min(ev.clientY, Math.max(8, window.innerHeight - 198)),
    chapter: ch,
  }
}

function chapterAsWorkItem(ch: WorkChapterGroup): WorkItem {
  return {
    id: ch.workRowId ?? props.workId,
    source: props.workSource,
    work_id: ch.workExternalId || '',
    title: ch.workTitle || ch.title,
    creator_id: series.value?.creator_id || detail.value?.creator_id || 0,
  } as unknown as WorkItem
}

async function onRemoveChapterFromSeries(ch: WorkChapterGroup) {
  closeChapterMenu()
  const s = series.value
  if (!s || !ch.workRowId) return
  try {
    const res = await api.patchSeries(s.id, s.source, { remove_work_id: ch.workRowId })
    workActions.notify(res.dissolved ? '已移出，剩余成员不足 2 本，系列已自动解散' : '已移出系列')
    if (res.dissolved) emit('notFound')
    else reload()
  } catch (err: unknown) {
    workActions.notify(`操作失败: ${err instanceof Error ? err.message : String(err)}`)
  }
}

function onChapterOpenFolder(ch: WorkChapterGroup) {
  closeChapterMenu()
  if (ch.fullFolderPath) api.systemOpen('folder', ch.fullFolderPath)
}

function onChapterOpenWeb(ch: WorkChapterGroup) {
  closeChapterMenu()
  if (ch.sourceUrl) api.systemOpen('url', ch.sourceUrl)
}

function onChapterMoveFavorite(ch: WorkChapterGroup) {
  closeChapterMenu()
  workActions.moveFavoriteSingle(chapterAsWorkItem(ch), series.value?.creator_id || detail.value?.creator_id)
}

function onChapterDelete(ch: WorkChapterGroup) {
  closeChapterMenu()
  workActions.deleteSingleWork(chapterAsWorkItem(ch))
}

async function onRenameSeries(title: string) {
  const s = series.value
  if (!s) return
  try {
    await api.patchSeries(s.id, s.source, { title })
    reload()
  } catch (err: unknown) {
    workActions.notify(`重命名失败：${err instanceof Error ? err.message : '请稍后重试'}`)
  }
}

function onSeriesDissolved() {
  manageOpen.value = false
  emit('notFound')
}

function onWinClick() { if (chMenu.value) closeChapterMenu() }
function onWinKey(ev: KeyboardEvent) { if (ev.key === 'Escape' && chMenu.value) closeChapterMenu() }

onMounted(() => {
  window.addEventListener('click', onWinClick)
  window.addEventListener('keydown', onWinKey)
})
onBeforeUnmount(() => {
  window.removeEventListener('click', onWinClick)
  window.removeEventListener('keydown', onWinKey)
})
</script>

<template>
  <div class="swb-root">
    <SpatialWorkFolderToolbar
      v-if="detail"
      :detail="detail"
      :page-count="items.length"
      :total-page-count="totalPageCount"
      :total-bytes="displayBytes"
      :sort-by="effectiveSortBy"
      :target-row-height="targetRowHeight"
      :can-go-back="canGoBack"
      :is-multi-chapter="isMultiChapter"
      :chapter-count="chapters.length"
      :first-chapter="chapters[0] || null"
      :active-chapter="activeChapter"
      :prev-chapter="prevChapter"
      :next-chapter="nextChapter"
      :series="series"
      @go-back="onHeaderBack"
      @rename-series="onRenameSeries"
      @manage-series="manageOpen = true"
      @series-favorite-changed="reload"
      @exit-chapter="onExitChapter"
      @select-chapter="(key) => updateChapter(key, true)"
      @select-creator="(cid, src) => emit('selectCreator', cid, src)"
      @update:sort-by="emit('update:sortBy', $event)"
      @update:target-row-height="emit('update:targetRowHeight', $event)"
    />

    <div class="swb-rail-wrap">
      <div v-if="loading && items.length === 0" class="swb-status-pill">正在加载图集页面...</div>
      <div v-else-if="loadError && items.length === 0" class="swb-status-pill error">
        <span>加载失败</span>
        <button type="button" class="swb-retry-btn" @click="reload">重试</button>
      </div>
      <SpatialMasonryRail
        v-else
        ref="railRef"
        :key="railViewKey"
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
        :select-mode="false"
        :initial-scroll-left="activeInitialScrollLeft"
        :total-count="items.length"
        :loading-more="loading"
        :paused="railPaused"
        :page-mode="!isChapterListMode"
        :chapter-mode="isChapterListMode"
        :show-heart="false"
        enable-blank-drag-scroll
        @open-work="onRailCardClick"
        @chapter-context-menu="onChapterContextMenu"
        @scroll-position-change="emit('scrollPositionChange', $event, activeScrollKey)"
        @layout-metrics-change="onLayoutMetrics"
      />
    </div>

    <div v-if="timeline.length > 0" class="swb-ruler-wrap">
      <HorizontalTimelineRuler
        :timeline="timeline"
        :item-x-by-index="metrics.itemXByIndex"
        :item-width-by-index="metrics.itemWidthByIndex"
        :total-layout-width="metrics.totalLayoutWidth"
        :max-scroll-left="metrics.maxScrollLeft"
        :current-scroll-ratio="metrics.currentScrollRatio"
        @scrub="(ratio, smooth) => railRef?.scrollToRatio(ratio, smooth)"
        @scrub-end="(ratio) => railRef?.setTimelineScrubbing(false, ratio)"
        @scrubbing-change="(active) => railRef?.setTimelineScrubbing(active)"
        @scroll-extreme="(where) => railRef?.scrollExtreme(where)"
      />
    </div>

    <SeriesManageDrawer :open="manageOpen" :series="series" @close="manageOpen = false" @changed="reload" @dissolved="onSeriesDissolved" />

    <Teleport to="body">
      <div v-if="chMenu" class="swb-ch-menu" :style="{ left: `${chMenu.x}px`, top: `${chMenu.y}px` }" @click.stop @contextmenu.prevent>
        <button v-if="chMenu.chapter.fullFolderPath" type="button" class="swb-ch-item" @click="onChapterOpenFolder(chMenu.chapter)">打开原图集本地目录</button>
        <button v-if="chMenu.chapter.sourceUrl" type="button" class="swb-ch-item" @click="onChapterOpenWeb(chMenu.chapter)">跳转原站链接</button>
        <button type="button" class="swb-ch-item" @click="onRemoveChapterFromSeries(chMenu.chapter)">单独移出系列</button>
        <button v-if="supportsMoveFavorite" type="button" class="swb-ch-item" @click="onChapterMoveFavorite(chMenu.chapter)">单独移至其他收藏夹…</button>
        <button type="button" class="swb-ch-item danger" @click="onChapterDelete(chMenu.chapter)">单独移入回收站</button>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.swb-root {
  display: flex; flex-direction: column; gap: 10px;
  width: 100%; height: 100%; min-width: 0; min-height: 0;
}
.swb-rail-wrap {
  position: relative; flex: 1; min-width: 0; min-height: 0;
  display: flex; align-items: center; justify-content: center;
}
.swb-ruler-wrap { flex-shrink: 0; width: 100%; max-width: 760px; align-self: center; }
.swb-status-pill {
  display: inline-flex; align-items: center; gap: 10px; padding: 8px 18px; border-radius: 999px;
  background: var(--surface-transparent); border: none;
  color: var(--text-muted); font-size: 13px;
}
.swb-status-pill.error { border-color: var(--status-danger-border); color: var(--status-danger); }
.swb-retry-btn {
  padding: 2px 10px; border-radius: 999px; border: 1px solid var(--border-strong);
  background: var(--bg-elevated); color: var(--text-primary); font-size: 12px; cursor: pointer;
}
.swb-retry-btn:hover { background: var(--bg-hover); border-color: var(--accent); }
.swb-ch-menu {
  position: fixed; z-index: 1250; min-width: 184px; padding: 5px; border-radius: 10px;
  border: 1px solid var(--border-menu); background: var(--bg-menu); box-shadow: var(--shadow-menu);
  display: flex; flex-direction: column; gap: 2px;
}
.swb-ch-item {
  width: 100%; text-align: left; padding: 6px 10px; border-radius: 6px; border: none;
  background: transparent; color: var(--text-primary); font-size: 12.5px; cursor: pointer;
}
.swb-ch-item:hover { background: var(--bg-hover); }
.swb-ch-item.danger { color: var(--status-danger); }
.swb-ch-item.danger:hover { background: var(--status-danger-bg); }
</style>
