<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api, formatNumber } from '../api'
import { useWorkActionBus } from '../composables/workActionBus'
import { useWorkFolderLoader, type WorkFolderSortBy, type WorkChapterGroup } from '../composables/useWorkFolderLoader'
import type { FavoriteSyncEvent, WorkItem } from '../types'
import { getPluginManifest } from '../utils/pluginRegistry'
import SeriesManageDrawer from './artist/SeriesManageDrawer.vue'
import WorkFolderHeader from './artist/WorkFolderHeader.vue'
import JustifiedGrid from './JustifiedGrid.vue'

const props = defineProps<{
  workId: number
  workSource: string
  /** 系列展平模式：非空时将同系列多个图集展平为统一章节流 */
  seriesId?: number | null
  chapterKey?: string | null
  sortBy: WorkFolderSortBy
  targetRowHeight: number
  enableTooltips: boolean
  refreshTick: number
  initialScrollTop?: number
  scrollKey?: string
  scrollPositions?: Record<string, number>
  paused?: boolean
  canGoBack?: boolean
  favoriteSync?: FavoriteSyncEvent | null
  /** 已开启条漫偏好：进入图集（章节）后自动进入条漫阅读 */
  autoStrip?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:sortBy', val: WorkFolderSortBy): void
  (e: 'update:targetRowHeight', val: number): void
  (e: 'selectChapter', chapterKey: string | null, replaceHistory?: boolean): void
  (e: 'goBack'): void
  (e: 'notFound'): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (
    e: 'openWorkInList',
    payload: {
      listTitle: string
      items: WorkItem[]
      index: number
      workFolderMode?: boolean
      seriesChapters?: WorkChapterGroup[]
      seriesTitle?: string
    },
  ): void
  (e: 'searchTag', tag: string): void
  (e: 'scrollPositionChange', top: number, key?: string): void
}>()

const internalChapterKey = ref<string | null>(null)

const resolvedChapterKey = computed<string | null>(() =>
  props.chapterKey !== undefined ? props.chapterKey : internalChapterKey.value,
)

watch(
  () => `${props.workSource}:${props.workId}`,
  () => {
    internalChapterKey.value = null
  },
)

function updateChapter(nextKey: string | null, replaceHistory = false) {
  internalChapterKey.value = nextKey
  emit('selectChapter', nextKey, replaceHistory)
}

const loaderProps = reactive({
  get workId() {
    return props.workId
  },
  get workSource() {
    return props.workSource
  },
  get seriesId() {
    return props.seriesId
  },
  get sortBy() {
    return props.sortBy
  },
  get refreshTick() {
    return props.refreshTick
  },
  get activeChapterKey() {
    return resolvedChapterKey.value
  },
  get favoriteSync() {
    return props.favoriteSync
  },
})

const {
  detail,
  series,
  isSeriesMode,
  chapters,
  isMultiChapter,
  isChapterListMode,
  activeChapter,
  prevChapter,
  nextChapter,
  items,
  timeline,
  displayBytes,
  totalPageCount,
  loading,
  loadError,
  effectiveSortBy,
  chapterForGridIndex,
  reload,
} = useWorkFolderLoader(
  loaderProps,
  () => emit('notFound'),
  () => updateChapter(null, true),
)

const emptySelected = new Set<number>()

const activeScrollKey = computed(() => {
  const base0 = props.scrollKey || `work_folder:${props.workSource}:${props.workId}`
  const base = props.seriesId && !base0.endsWith(`:s${props.seriesId}`) ? `${base0}:s${props.seriesId}` : base0
  return activeChapter.value ? `${base}:ch:${activeChapter.value.key}` : base
})

const activeInitialScrollTop = computed(() => {
  const key = activeScrollKey.value
  if (props.scrollPositions && typeof props.scrollPositions[key] === 'number') {
    return props.scrollPositions[key]
  }
  return activeChapter.value ? 0 : props.initialScrollTop || 0
})

const gridViewKey = computed(() =>
  activeChapter.value ? `ch:${activeChapter.value.key}` : isChapterListMode.value ? 'chapters' : 'pages',
)

const subBarTitle = computed(() => {
  if (isChapterListMode.value) {
    return effectiveSortBy.value === 'page_desc' ? '章节列表 · 倒序' : '章节列表'
  }
  if (activeChapter.value) {
    return effectiveSortBy.value === 'page_desc'
      ? `${activeChapter.value.title} · 页序倒序`
      : activeChapter.value.title
  }
  return effectiveSortBy.value === 'page_desc' ? '页序倒序' : '图集全页'
})

function onGridCardClick(index: number) {
  if (isChapterListMode.value) {
    const ch = chapterForGridIndex(index)
    if (ch) {
      updateChapter(ch.key, false)
    }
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

// 条漫偏好开启时，首次载入图集页列表后直接进入条漫；handledKey 防止关闭大图/切话后重复弹出
let handledKey = ''
watch(
  () =>
    [
      props.autoStrip,
      props.paused,
      loading.value,
      items.value.length,
      isChapterListMode.value,
      gridViewKey.value,
    ] as const,
  ([auto, paused, isLoading, count, chapterList, key]) => {
    if (paused) {
      handledKey = key
      return
    }
    if (!auto || isLoading || count === 0 || chapterList || handledKey === key) return
    handledKey = key
    onGridCardClick(0)
  },
  { immediate: true },
)

function onHeaderBack() {
  if (activeChapter.value) {
    if (props.chapterKey !== undefined) {
      emit('goBack')
    } else {
      updateChapter(null, false)
    }
    return
  }
  emit('goBack')
}

function onExitChapter() {
  if (props.chapterKey !== undefined) {
    emit('goBack')
  } else {
    updateChapter(null, false)
  }
}

function onSwitchChapter(nextKey: string) {
  updateChapter(nextKey, true)
}

const workActions = useWorkActionBus()
const manageOpen = ref(false)
const chMenu = ref<{ x: number; y: number; chapter: WorkChapterGroup } | null>(null)
const supportsMoveFavorite = computed(() =>
  Boolean(
    (detail.value?.can_move_favorite ?? detail.value?.is_likes_folder) &&
      (detail.value?.supports_move_favorite ?? getPluginManifest(props.workSource)?.supports_move_favorite),
  ),
)

function closeChapterMenu() {
  chMenu.value = null
}

function onChapterContextMenu(ev: MouseEvent, gridIdx: number) {
  if (!isSeriesMode.value) return
  const ch = chapterForGridIndex(gridIdx)
  if (!ch || !ch.workRowId) return
  const menuW = 200
  const menuH = 190
  const x = Math.min(ev.clientX, Math.max(8, window.innerWidth - menuW - 8))
  const y = Math.min(ev.clientY, Math.max(8, window.innerHeight - menuH - 8))
  chMenu.value = { x, y, chapter: ch }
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
    if (res.dissolved) {
      emit('notFound')
    } else {
      reload()
    }
  } catch (err: any) {
    workActions.notify(`操作失败: ${err?.message || err}`)
  }
}

function onChapterOpenFolder(ch: WorkChapterGroup) {
  closeChapterMenu()
  const target = ch.fullFolderPath || ''
  if (target) api.systemOpen('folder', target)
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

function onWinClickForMenu() {
  if (chMenu.value) closeChapterMenu()
}

function onWinKeyForMenu(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && chMenu.value) closeChapterMenu()
}

onMounted(() => {
  window.addEventListener('click', onWinClickForMenu)
  window.addEventListener('keydown', onWinKeyForMenu)
})

onBeforeUnmount(() => {
  window.removeEventListener('click', onWinClickForMenu)
  window.removeEventListener('keydown', onWinKeyForMenu)
})

async function onRenameSeries(title: string) {
  const s = series.value
  if (!s) return
  try {
    await api.patchSeries(s.id, s.source, { title })
    reload()
  } catch (err: any) {
    console.warn('[series] rename failed', err?.message || err)
    workActions.notify(`重命名失败：${err?.message || '请稍后重试'}`)
  }
}

function onSeriesDissolved() {
  manageOpen.value = false
  emit('notFound')
}
</script>

<template>
  <div class="pane-padded">
    <WorkFolderHeader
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
      @exit-chapter="onExitChapter"
      @select-chapter="onSwitchChapter"
      @select-creator="(cid, src) => emit('selectCreator', cid, src)"
      @search-tag="emit('searchTag', $event)"
      @update:sort-by="emit('update:sortBy', $event)"
      @update:target-row-height="emit('update:targetRowHeight', $event)"
    />

    <div class="sub-date">
      <span>{{ subBarTitle }}</span>
      <span class="sub-note">
        <template v-if="loading && items.length === 0">正在加载图集页面...</template>
        <template v-else-if="loadError && items.length === 0">
          加载失败
          <button type="button" class="sub-retry-btn" @click="reload">重试</button>
        </template>
        <template v-else-if="isChapterListMode">
          共 {{ formatNumber(chapters.length) }} 话 · {{ formatNumber(totalPageCount) }} 页
        </template>
        <template v-else>共 {{ formatNumber(items.length) }} 页</template>
      </span>
    </div>

    <Transition :name="enableTooltips ? 'pane-fade' : ''" mode="out-in">
      <JustifiedGrid
        :key="gridViewKey"
        :items="items"
        :timeline="timeline"
        :target-row-height="targetRowHeight"
        :enable-tooltips="enableTooltips"
        :select-mode="false"
        :selected-ids="emptySelected"
        :initial-scroll-top="activeInitialScrollTop"
        :total-count="items.length"
        :loading-more="loading"
        :paused="paused"
        :page-mode="!isChapterListMode"
        :chapter-mode="isChapterListMode"
        @open-work="onGridCardClick"
        @chapter-context-menu="onChapterContextMenu"
        @scroll-position-change="emit('scrollPositionChange', $event, activeScrollKey)"
      />
    </Transition>
    <SeriesManageDrawer
      :open="manageOpen"
      :series="series"
      @close="manageOpen = false"
      @changed="reload"
      @dissolved="onSeriesDissolved"
    />

    <Teleport to="body">
      <div
        v-if="chMenu"
        class="wf-ch-menu"
        :style="{ left: `${chMenu.x}px`, top: `${chMenu.y}px` }"
        @click.stop
        @contextmenu.prevent
      >
        <button
          v-if="chMenu.chapter.fullFolderPath"
          type="button"
          class="wf-ch-menu-item"
          @click="onChapterOpenFolder(chMenu.chapter)"
        >
          打开原图集本地目录
        </button>
        <button
          v-if="chMenu.chapter.sourceUrl"
          type="button"
          class="wf-ch-menu-item"
          @click="onChapterOpenWeb(chMenu.chapter)"
        >
          跳转原站链接
        </button>
        <button
          type="button"
          class="wf-ch-menu-item"
          @click="onRemoveChapterFromSeries(chMenu.chapter)"
        >
          单独移出系列
        </button>
        <button
          v-if="supportsMoveFavorite"
          type="button"
          class="wf-ch-menu-item"
          @click="onChapterMoveFavorite(chMenu.chapter)"
        >
          单独移至其他收藏夹…
        </button>
        <button
          type="button"
          class="wf-ch-menu-item danger"
          @click="onChapterDelete(chMenu.chapter)"
        >
          单独移入回收站
        </button>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.sub-date {
  flex-shrink: 0;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
  margin-bottom: 10px;
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.sub-note {
  font-size: 12px;
  color: var(--text-muted);
  font-weight: 400;
}
.sub-retry-btn {
  margin-left: 8px;
  padding: 2px 9px;
  font-size: 11.5px;
  border-radius: 5px;
  border: 1px solid var(--border-strong);
  background: var(--bg-elevated);
  color: var(--text-primary);
  cursor: pointer;
}
.sub-retry-btn:hover {
  background: var(--bg-hover);
}
.wf-ch-menu {
  position: fixed;
  z-index: 1250;
  min-width: 184px;
  padding: 5px;
  border-radius: 8px;
  border: 1px solid var(--border-strong);
  background: var(--bg-surface);
  box-shadow: var(--shadow-menu);
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.wf-ch-menu-item {
  width: 100%;
  text-align: left;
  padding: 6px 10px;
  border-radius: 5px;
  border: none;
  background: transparent;
  color: var(--text-primary);
  font-size: 12.5px;
  cursor: pointer;
}
.wf-ch-menu-item:hover {
  background: var(--bg-hover);
}
.wf-ch-menu-item.danger {
  color: var(--status-danger);
}
.wf-ch-menu-item.danger:hover {
  background: var(--status-danger-bg);
}
</style>
