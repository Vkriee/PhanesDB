<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { api, formatNumber } from '../api'
import {
  SEARCH_RESULT_TABS,
  getSearchTabEmptyText,
  getSearchTabHeading,
  getSearchTabListTitle,
  getSearchTabLoadingText,
  normalizeSearchResultTab,
  workKindForSearchTab,
  type SearchResultTab,
  type WorkKindFilter,
} from '../composables/search/searchResultTabs'
import type { AiSearchMeta } from '../composables/useAiTagSearch'
import { useWorksStreamLoader } from '../composables/useWorksStreamLoader'
import { useWorkActionBus } from '../composables/workActionBus'
import { ICONS } from '../icons'
import type { CreatorItem, FavoriteSyncEvent, NlTagGroup, WorkItem, WorkRatingLevel } from '../types'
import FluentSelect from './FluentSelect.vue'
import CreatorGalleryRow from './gallery/CreatorGalleryRow.vue'
import JustifiedGrid from './JustifiedGrid.vue'
import AiTagGroupsBar from './search/AiTagGroupsBar.vue'

const props = defineProps<{
  mode: 'favorites' | 'search'
  searchQuery: string
  authorHandle?: string
  activeSearchTab?: SearchResultTab
  sortBy: string
  mediaType: 'all' | 'image' | 'video'
  targetRowHeight: number
  enableTooltips: boolean
  refreshTick: number
  initialScrollTop?: number
  scrollKey?: string
  paused?: boolean
  favoriteSync?: FavoriteSyncEvent | null
  aiGroups?: NlTagGroup[]
  aiRawQuery?: string
  aiMeta?: AiSearchMeta | null
}>()

const emit = defineEmits<{
  (e: 'update:sortBy', val: string): void
  (e: 'update:mediaType', val: 'all' | 'image' | 'video'): void
  (e: 'update:targetRowHeight', val: number): void
  (e: 'openWorkInList', payload: { listTitle: string; items: WorkItem[]; index: number }): void
  (e: 'scrollPositionChange', top: number, key?: string): void
  (e: 'removeAiGroup', index: number): void
  (e: 'updateSearchTab', tab: SearchResultTab): void
  (e: 'selectCreator', creatorId: number, source: string): void
}>()

const workActions = useWorkActionBus()
const ratingLevel = ref<WorkRatingLevel | ''>('')

const sortOptions = computed(() => {
  const base = [
    { label: '发布时间 (最新优先)', value: 'published_desc' },
    { label: '发布时间 (最早优先)', value: 'published_asc' },
    { label: '原推点赞数最高', value: 'likes_desc' },
    { label: '入库时间最新', value: 'crawled_desc' },
  ]
  if (props.mode === 'favorites') {
    base.splice(2, 0, { label: '收藏时间 (最新优先)', value: 'favorited_desc' })
  }
  return base
})

const mediaTypeOptions = [
  { label: '全部媒体', value: 'all' },
  { label: '仅看插画/图片', value: 'image' },
  { label: '仅看视频', value: 'video' },
]

const ratingOptions = [
  { label: '全部分级', value: '' },
  { label: '全年龄', value: 'all_ages' },
  { label: 'R15', value: 'r15' },
  { label: 'R18', value: 'r18' },
  { label: 'R18G', value: 'r18g' },
  { label: '未分级', value: 'unrated' },
]

const currentTab = computed<SearchResultTab>(() =>
  props.mode === 'search' ? normalizeSearchResultTab(props.activeSearchTab) : 'works',
)
const isCreatorsTab = computed(() => props.mode === 'search' && currentTab.value === 'creators')
const lastWorkKind = ref<WorkKindFilter>(workKindForSearchTab(currentTab.value, props.mode === 'favorites'))
const effectiveWorkKind = computed<WorkKindFilter>(() =>
  props.mode === 'favorites'
    ? 'all'
    : (currentTab.value === 'creators' ? lastWorkKind.value : workKindForSearchTab(currentTab.value)),
)
watch(
  [() => props.mode, currentTab],
  ([mode, tab]) => {
    if (mode === 'favorites') lastWorkKind.value = 'all'
    else if (tab !== 'creators') lastWorkKind.value = workKindForSearchTab(tab)
  },
  { flush: 'sync' },
)

const loaderProps = reactive({
  get mode() {
    return props.mode
  },
  get searchQuery() {
    return props.searchQuery
  },
  get authorHandle() {
    return props.authorHandle
  },
  get sortBy() {
    return props.sortBy
  },
  get mediaType() {
    return props.mediaType
  },
  get ratingLevel() {
    return ratingLevel.value
  },
  get workKind() {
    return effectiveWorkKind.value
  },
  get paused() {
    return isCreatorsTab.value
  },
  get refreshTick() {
    return props.refreshTick
  },
  get favoriteSync() {
    return props.favoriteSync
  },
})

const {
  items,
  timeline,
  total,
  dateRange,
  elapsedMs,
  loading,
  loadingMore,
  photoCountInList,
  videoCountInList,
  boostToIndex,
} = useWorksStreamLoader(loaderProps)

const showInitialLoading = computed(() => loading.value && items.value.length === 0)

const selectMode = ref(false)
const selectedIds = ref<Set<number>>(new Set())

const isAiSearchActive = computed(
  () => props.mode === 'search' && Array.isArray(props.aiGroups) && props.aiGroups.length > 0,
)

const rawCreatorQuery = computed(() =>
  String(props.aiRawQuery || props.authorHandle || props.searchQuery || '').trim().replace(/^@+/, '').trim(),
)
const creators = ref<CreatorItem[]>([])
const creatorsTotal = ref(0)
const creatorsLoading = ref(false)
const creatorsError = ref('')
const bouncingIds = ref<Set<number>>(new Set())
let creatorAbort: AbortController | null = null
let creatorReqGen = 0

function cancelCreatorFetch(): void {
  creatorReqGen++
  if (creatorAbort) {
    creatorAbort.abort()
    creatorAbort = null
  }
}

async function loadMatchedCreators(): Promise<void> {
  cancelCreatorFetch()
  if (!isCreatorsTab.value) return
  const q = rawCreatorQuery.value
  if (!q) {
    creators.value = []
    creatorsTotal.value = 0
    creatorsError.value = ''
    creatorsLoading.value = false
    return
  }
  const gen = creatorReqGen
  const ac = new AbortController()
  creatorAbort = ac
  creatorsLoading.value = true
  creatorsError.value = ''
  try {
    const res = await api.gallery(
      { search: q, sort_by: 'works_desc', offset: 0, limit: 80, preview_limit: 4 },
      ac.signal,
    )
    if (gen !== creatorReqGen || ac.signal.aborted) return
    const list = Array.isArray(res?.items) ? res.items : []
    creators.value = list
    creatorsTotal.value = typeof res?.total === 'number' ? res.total : list.length
  } catch (err: unknown) {
    if (gen !== creatorReqGen || ac.signal.aborted || (err as { name?: string })?.name === 'AbortError') return
    creators.value = []
    creatorsTotal.value = 0
    creatorsError.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (gen === creatorReqGen) {
      creatorsLoading.value = false
      if (creatorAbort === ac) creatorAbort = null
    }
  }
}

watch(
  () => [props.mode, currentTab.value, props.searchQuery, props.authorHandle],
  () => {
    selectedIds.value.clear()
    selectMode.value = false
  },
)

watch([isCreatorsTab, rawCreatorQuery], ([active]) => {
  if (active) void loadMatchedCreators()
  else cancelCreatorFetch()
}, { immediate: true })

function onSelectTab(tab: SearchResultTab): void {
  if (currentTab.value === tab) return
  selectedIds.value.clear()
  selectMode.value = false
  emit('updateSearchTab', tab)
}

onBeforeUnmount(() => {
  cancelCreatorFetch()
})

function onCreatorHeartClick(work: WorkItem): void {
  bouncingIds.value.add(work.id)
  setTimeout(() => bouncingIds.value.delete(work.id), 350)
  void workActions.toggleFavorite(work)
}

function onOpenCreatorPreview(creator: CreatorItem, work: WorkItem, fallbackIdx: number): void {
  const list = creator.preview_works && creator.preview_works.length > 0 ? creator.preview_works : [work]
  const idx = list.findIndex((w) => w.id === work.id && w.source === work.source)
  emit('openWorkInList', {
    listTitle: creator.display_name || creator.handle,
    items: list,
    index: idx >= 0 ? idx : fallbackIdx,
  })
}

function toggleSelectMode() {
  selectMode.value = !selectMode.value
  if (!selectMode.value) selectedIds.value.clear()
}

function onToggleSelect(id: number) {
  const next = new Set(selectedIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selectedIds.value = next
}

function cycleRowHeight() {
  const sizes = [170, 247, 344]
  let curIdx = sizes.indexOf(props.targetRowHeight)
  if (curIdx < 0) {
    curIdx = sizes.reduce(
      (best, val, i) => (Math.abs(val - props.targetRowHeight) < Math.abs(sizes[best] - props.targetRowHeight) ? i : best),
      0,
    )
  }
  const next = sizes[(curIdx + 1) % sizes.length]
  emit('update:targetRowHeight', next)
}

function onOpenWork(index: number) {
  const title = props.mode === 'favorites'
    ? '收藏夹'
    : getSearchTabListTitle(currentTab.value, {
        aiRawQuery: props.aiRawQuery,
        authorHandle: props.authorHandle,
        searchQuery: props.searchQuery,
      })
  emit('openWorkInList', {
    listTitle: title,
    items: items.value,
    index,
  })
}

function onRatingChange(val: string) {
  ratingLevel.value = (val || '') as WorkRatingLevel | ''
}

function onBatchDelete() {
  if (selectedIds.value.size === 0) return
  const targets: Array<{ id: number; source: string; series_id?: number }> = []
  for (const w of items.value) {
    if (selectedIds.value.has(w.id)) {
      targets.push(w.series_id ? { id: w.id, source: w.source, series_id: w.series_id } : { id: w.id, source: w.source })
    }
  }
  if (targets.length > 0) {
    workActions.deleteWorks(targets)
  }
  selectedIds.value.clear()
  selectMode.value = false
}
</script>

<template>
  <div class="pane-padded">
    <div class="pane-header">
      <div class="pane-header-left">
        <div v-if="mode === 'search'" class="stream-tab-switch" role="tablist" aria-label="搜索结果切换">
          <button
            v-for="tab in SEARCH_RESULT_TABS"
            :key="tab.id"
            type="button"
            role="tab"
            class="stream-tab-btn"
            :class="{ active: currentTab === tab.id }"
            :aria-selected="currentTab === tab.id"
            @click="onSelectTab(tab.id)"
          >{{ tab.label }}</button>
        </div>

        <div>
          <div class="pane-title-row">
            <span v-html="mode === 'favorites' ? ICONS.heartFill : isCreatorsTab ? ICONS.search : isAiSearchActive ? ICONS.sparkle : ICONS.search"></span>
            <span class="pane-title">
              {{ mode === 'favorites' ? '收藏夹' : getSearchTabHeading(currentTab, { isAiSearch: isAiSearchActive }) }}
            </span>
          </div>
          <div class="pane-sub">
            <template v-if="isCreatorsTab">
              <template v-if="creatorsLoading">正在检索作者...</template>
              <template v-else>{{ formatNumber(creatorsTotal) }} 位匹配作者</template>
            </template>
            <template v-else-if="showInitialLoading">
              {{ mode === 'favorites' ? '正在加载收藏夹...' : getSearchTabLoadingText(currentTab) }}
            </template>
            <template v-else>
              {{ formatNumber(total) }} 条{{ mode === 'favorites' ? '收藏' : currentTab === 'galleries' ? '图集' : '结果' }}
              <template v-if="loadingMore">
                （已载入 {{ formatNumber(items.length) }} 条，后台续载中...）
              </template>
              <template v-else>
                ({{ formatNumber(photoCountInList) }} 图, {{ formatNumber(videoCountInList) }} 视频)
              </template>
            </template>
          </div>
        </div>
      </div>

      <!-- Windows 10 照片同款工具栏 -->
      <div v-if="!isCreatorsTab" class="toolbar">
        <button
          class="tb-pill"
          :class="{ active: selectMode }"
          @click="toggleSelectMode"
        >
          <span v-html="ICONS.tbSelect"></span>
          <span>{{ selectMode ? `已选 ${selectedIds.size}` : '选择' }}</span>
        </button>

        <button
          v-if="selectMode && selectedIds.size > 0"
          class="tb-danger"
          @click="onBatchDelete"
        >
          <span v-html="ICONS.trash"></span>
          <span>删除选中</span>
        </button>

        <button
          v-if="items.length > 0"
          class="tb-icon"
          data-tip="从第 1 张开始进入大图浏览"
          @click="onOpenWork(0)"
          v-html="ICONS.tbSlide"
        ></button>

        <FluentSelect
          :model-value="sortBy"
          :options="sortOptions"
          min-width="158px"
          tip="排序方式"
          @update:model-value="emit('update:sortBy', $event)"
        />

        <FluentSelect
          :model-value="mediaType"
          :options="mediaTypeOptions"
          min-width="126px"
          tip="媒体类型筛选"
          @update:model-value="emit('update:mediaType', $event)"
        />

        <FluentSelect
          :model-value="ratingLevel"
          :options="ratingOptions"
          min-width="112px"
          tip="按内容分级筛选"
          @update:model-value="onRatingChange"
        />

        <button
          class="tb-icon"
          data-tip="切换行高尺寸"
          @click="cycleRowHeight"
        >
          <span v-html="ICONS.tbGrid"></span>
        </button>
      </div>
    </div>

    <AiTagGroupsBar
      v-if="isAiSearchActive && !isCreatorsTab && aiGroups"
      :groups="aiGroups"
      :meta="aiMeta ?? null"
      @remove-group="emit('removeAiGroup', $event)"
    />

    <div v-if="!isCreatorsTab && (dateRange || searchQuery.trim() || authorHandle)" class="date-range-row">
      <span v-if="dateRange && !showInitialLoading">{{ dateRange }}</span>
      <span v-if="authorHandle" class="fts-pill">
        作者 @{{ authorHandle }} · {{ showInitialLoading ? '检索中...' : `${elapsedMs} ms` }}
      </span>
      <span v-else-if="isAiSearchActive && aiRawQuery" class="fts-pill">
        "{{ aiRawQuery }}" · {{ showInitialLoading ? '检索中...' : `${elapsedMs} ms` }}
      </span>
      <span v-else-if="searchQuery.trim()" class="fts-pill">
        "{{ searchQuery.trim() }}" · {{ showInitialLoading ? '检索中...' : `${elapsedMs} ms` }}
      </span>
    </div>

    <template v-if="isCreatorsTab">
      <div v-if="creatorsLoading" class="stream-loading">
        <div class="stream-spinner"></div>
        <div class="stream-loading-title">正在检索作者...</div>
        <div v-if="rawCreatorQuery" class="stream-loading-sub">关键词：{{ rawCreatorQuery }}</div>
      </div>
      <div v-else-if="creatorsError" class="stream-loading" role="alert">
        <div class="stream-loading-title">作者检索失败：{{ creatorsError }}</div>
        <button type="button" class="tb-pill" @click="loadMatchedCreators">重试</button>
      </div>
      <div v-else-if="creators.length === 0" class="stream-loading">
        <div class="stream-loading-title">{{ rawCreatorQuery ? getSearchTabEmptyText('creators') : '请输入关键词检索作者' }}</div>
      </div>
      <div v-else class="creators-scroll">
        <CreatorGalleryRow
          v-for="c in creators"
          :key="`${c.source}:${c.id}`"
          :creator="c"
          :bouncing-ids="bouncingIds"
          @open-creator="emit('selectCreator', c.id, c.source)"
          @open-preview="(w, idx) => onOpenCreatorPreview(c, w, idx)"
          @heart-click="onCreatorHeartClick"
        />
      </div>
    </template>

    <div v-else-if="showInitialLoading" class="stream-loading">
      <div class="stream-spinner"></div>
      <div class="stream-loading-title">
        {{ mode === 'favorites' ? '正在加载收藏夹...' : getSearchTabLoadingText(currentTab) }}
      </div>
      <div v-if="searchQuery.trim()" class="stream-loading-sub">
        关键词：{{ searchQuery.trim() }}
      </div>
    </div>

    <div v-else-if="mode === 'search' && !loading && !loadingMore && items.length === 0" class="stream-loading">
      <div class="stream-loading-title">{{ getSearchTabEmptyText(currentTab) }}</div>
    </div>

    <JustifiedGrid
      v-else
      :key="scrollKey || `grid-${mode}-${currentTab}`"
      :items="items"
      :timeline="timeline"
      :target-row-height="targetRowHeight"
      :enable-tooltips="enableTooltips"
      :select-mode="selectMode"
      :selected-ids="selectedIds"
      :initial-scroll-top="initialScrollTop || 0"
      :total-count="total"
      :loading-more="loadingMore"
      :paused="paused"
      @open-work="onOpenWork"
      @toggle-select="onToggleSelect"
      @scroll-position-change="emit('scrollPositionChange', $event, scrollKey)"
      @need-more-for-index="boostToIndex"
    />
  </div>
</template>

<style scoped>
.pane-header-left {
  display: flex;
  align-items: center;
  gap: 16px;
  min-width: 0;
}
.stream-tab-switch {
  display: inline-flex;
  align-items: center;
  padding: 2px;
  border-radius: 8px;
  background: var(--bg-input);
  border: 1px solid var(--border-subtle);
  flex-shrink: 0;
}
.stream-tab-btn {
  padding: 5px 12px;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: var(--text-secondary);
  font-size: 13px;
  font-weight: 500;
  font-family: inherit;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 0.14s ease, color 0.14s ease;
}
.stream-tab-btn:hover {
  color: var(--text-primary);
}
.stream-tab-btn.active {
  background: var(--dialog-seg-active-bg);
  color: var(--text-primary);
  font-weight: 600;
}
.creators-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  padding: 0 10px 24px;
}
.stream-loading {
  flex: 1;
  min-height: 240px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  color: var(--text-secondary);
  user-select: none;
}
.stream-spinner {
  width: 28px;
  height: 28px;
  border-radius: 50%;
  border: 2.5px solid var(--border-strong);
  border-top-color: var(--accent);
  animation: stream-spin 0.75s linear infinite;
}
@keyframes stream-spin {
  to {
    transform: rotate(360deg);
  }
}
.stream-loading-title {
  font-size: 14px;
  font-weight: 500;
  color: var(--text-primary);
}
.stream-loading-sub {
  font-size: 12px;
  color: var(--text-muted);
}
.date-range-row {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  margin: 0 0 11px 0;
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  flex-shrink: 0;
}
.fts-pill {
  font-size: 11px;
  font-weight: 400;
  color: var(--status-success);
  background: var(--status-success-bg);
  border: 1px solid var(--status-success-border);
  padding: 1px 9px;
  border-radius: 10px;
}
.fts-pill.subtle {
  color: var(--text-secondary);
  background: var(--bg-hover);
  border-color: var(--border-subtle);
}
</style>
