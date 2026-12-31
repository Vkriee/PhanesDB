<!-- @role: 沉浸空间主页收藏图鉴与搜索结果统一双态横向舞台 -->
<script setup lang="ts">
import { computed, inject, reactive, ref, watch } from 'vue'
import { formatNumber } from '../../api'
import { SEARCH_RESULT_TABS, formatSearchTabCount, getSearchTabEmptyText, getSearchTabHeading, getSearchTabListTitle, getSearchTabLoadingText, normalizeSearchResultTab, workKindForSearchTab, type SearchResultTab, type WorkKindFilter } from '../../composables/search/searchResultTabs'
import { SPATIAL_STAGE_STATE_KEY } from '../../composables/spatial/spatialStageState'
import { getSharedSpatialThumbPool } from '../../composables/spatial/spatialThumbTransport'
import { clampHomeFavoritesEdgeSpan, clampHomeFavoritesOpacity, DEFAULT_HOME_FAVORITES_EDGE_SPAN,
  DEFAULT_HOME_FAVORITES_OPACITY, getHomeFavoritesAlignment,
  normalizeHomeFavoritesEdges } from '../../composables/spatial/wallpaperPrefs'
import type { AiSearchMeta } from '../../composables/useAiTagSearch'
import { useWorksStreamLoader, type WorksStreamLoaderProps } from '../../composables/useWorksStreamLoader'
import { useWorkActionBus } from '../../composables/workActionBus'
import { ICONS } from '../../icons'
import type { FavoriteSyncEvent, HomeFavoritesEdge, NlTagGroup, PluginItem, SpatialRailPreferences, WorkItem } from '../../types'
import AiTagGroupsBar from '../search/AiTagGroupsBar.vue'
import HorizontalTimelineRuler from './HorizontalTimelineRuler.vue'
import SpatialMasonryRail, { type SpatialLayoutMetrics } from './SpatialMasonryRail.vue'
import SpatialMosaicWall from './SpatialMosaicWall.vue'
import SpatialSearchCreatorsStage from './SpatialSearchCreatorsStage.vue'
import SpatialSearchToolbar, { type SearchMediaFilter } from './SpatialSearchToolbar.vue'

const props = withDefaults(
  defineProps<{
    mode: 'favorites' | 'search'
    searchQuery: string
    authorHandle?: string
    activeSearchTab?: SearchResultTab
    sourceFilter?: string
    sortBy: string
    mediaType: 'all' | 'image' | 'video'
    targetRowHeight: number
    railPrefs?: Partial<SpatialRailPreferences>
    favoritesImgOpacity?: number
    favoritesEdges?: ReadonlyArray<HomeFavoritesEdge>
    favoritesEdgeSpan?: number
    enableAnimations?: boolean
    enableTooltips: boolean
    refreshTick: number
    initialScrollLeft?: number
    scrollKey?: string
    paused?: boolean
    favoriteSync?: FavoriteSyncEvent | null
    aiGroups?: NlTagGroup[]
    aiRawQuery?: string
    aiLoading?: boolean
    aiPendingQuery?: string
    aiError?: string
    aiMeta?: AiSearchMeta | null
    plugins?: PluginItem[]
  }>(),
  { authorHandle: '', activeSearchTab: 'works', sourceFilter: '', favoritesImgOpacity: DEFAULT_HOME_FAVORITES_OPACITY,
    favoritesEdges: () => [], favoritesEdgeSpan: DEFAULT_HOME_FAVORITES_EDGE_SPAN, enableAnimations: true,
    initialScrollLeft: 0, scrollKey: '', paused: false, favoriteSync: null, aiGroups: () => [], aiRawQuery: '',
    aiLoading: false, aiPendingQuery: '', aiError: '', aiMeta: null, plugins: () => [] },
)

const emit = defineEmits<{
  (e: 'openWorkInList', payload: { listTitle: string; items: WorkItem[]; index: number }): void
  (e: 'scrollPositionChange', left: number, key?: string): void
  (e: 'removeAiGroup', index: number): void
  (e: 'updateSearchTab', tab: SearchResultTab): void
  (e: 'update:sortBy', val: string): void
  (e: 'update:mediaType', val: SearchMediaFilter): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'selectAuthor', handle: string, label: string, source: string): void
  (e: 'openMindMap'): void
}>()

const normalizedSource = computed(() => (props.sourceFilter || '').trim().toLowerCase())
const resolvedFavoritesOpacity = computed(() => clampHomeFavoritesOpacity(props.favoritesImgOpacity))
const resolvedFavoritesEdges = computed(() => normalizeHomeFavoritesEdges(props.favoritesEdges))
const resolvedFavoritesEdgeSpan = computed(() => clampHomeFavoritesEdgeSpan(props.favoritesEdgeSpan))
const favoritesAlign = computed(() => getHomeFavoritesAlignment(resolvedFavoritesEdges.value))
const favoritesStageClasses = computed(() => {
  if (props.mode !== 'favorites') return ['is-search']
  const a = favoritesAlign.value
  return ['is-favorites', `fav-h-${a.horizontal}`, `fav-v-${a.vertical}`,
    ...(a.dockRibbonBottom ? ['fav-dock-bottom'] : [])]
})
const homeStageStyle = computed<Record<string, string> | undefined>(() =>
  props.mode === 'favorites'
    ? { '--home-favorites-opacity': String(resolvedFavoritesOpacity.value) }
    : undefined,
)
const stageState = inject(SPATIAL_STAGE_STATE_KEY, undefined)
const effectivePaused = computed(() => Boolean(props.paused || (stageState && !stageState.homeStageActive.value)))
const sharedThumbPool = getSharedSpatialThumbPool()

function escapeRegExp(raw: string): string {
  return raw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

const effectiveSearchQuery = computed(() => {
  const base = (props.searchQuery || '').trim()
  const src = normalizedSource.value
  if (props.mode === 'favorites') return src ? `source:${src}` : ''
  if (!base) return ''
  if (!src) return base
  const hasSourceToken = new RegExp(`(?:^|[\\s(])source:${escapeRegExp(src)}(?=$|[\\s)])`, 'i').test(base)
  if (hasSourceToken) return base
  return /\bOR\b/i.test(base) ? `source:${src} (${base})` : `source:${src} ${base}`
})

const currentTab = computed<SearchResultTab>(
  () => props.mode === 'search' ? normalizeSearchResultTab(props.activeSearchTab) : 'works')
const isCreatorsTab = computed(() => props.mode === 'search' && currentTab.value === 'creators')
const lastWorkKind = ref<WorkKindFilter>(workKindForSearchTab(currentTab.value, props.mode === 'favorites'))
const effectiveWorkKind = computed<WorkKindFilter>(() =>
  props.mode === 'favorites' ? 'all' : (currentTab.value === 'creators' ? lastWorkKind.value : workKindForSearchTab(currentTab.value)),
)
watch([() => props.mode, currentTab], ([mode, tab]) => {
  if (mode === 'favorites') lastWorkKind.value = 'all'
  else if (tab !== 'creators') lastWorkKind.value = workKindForSearchTab(tab)
}, { flush: 'sync' })

const excludeAuthorInWorks = computed(
  () => props.mode === 'search' && currentTab.value === 'works' && !String(props.authorHandle || '').trim())

const loaderProps = reactive<WorksStreamLoaderProps>({ mode: props.mode, searchQuery: effectiveSearchQuery.value,
  authorHandle: props.authorHandle || undefined, excludeAuthor: excludeAuthorInWorks.value,
  aiLoading: Boolean(props.aiLoading), sortBy: props.sortBy,
  mediaType: props.mediaType, workKind: effectiveWorkKind.value, paused: isCreatorsTab.value,
  refreshTick: props.refreshTick, favoriteSync: props.favoriteSync ?? null })

watch(
  [() => props.mode, effectiveSearchQuery, () => props.authorHandle, excludeAuthorInWorks, () => props.aiLoading, () => props.sortBy, () => props.mediaType, effectiveWorkKind, isCreatorsTab, () => props.refreshTick, () => props.favoriteSync],
  ([mode, query, authorHandle, excludeAuthor, aiLoading, sortBy, mediaType, workKind, paused, refreshTick, favoriteSync]) => {
    loaderProps.mode = mode; loaderProps.searchQuery = query; loaderProps.authorHandle = authorHandle || undefined
    loaderProps.excludeAuthor = excludeAuthor
    loaderProps.aiLoading = Boolean(aiLoading); loaderProps.sortBy = sortBy; loaderProps.mediaType = mediaType
    loaderProps.workKind = workKind; loaderProps.paused = paused; loaderProps.refreshTick = refreshTick; loaderProps.favoriteSync = favoriteSync ?? null
  },
)

const { items, timeline, total, loading, loadingMore, elapsedMs, boostToIndex } = useWorksStreamLoader(loaderProps)
const EMPTY_FLOAT64 = new Float64Array(0)
const railRef = ref<InstanceType<typeof SpatialMasonryRail> | null>(null)
const layoutMetrics = ref<SpatialLayoutMetrics | null>(null)
watch(() => props.scrollKey, () => { layoutMetrics.value = null })

const needsClientSourceFilter = computed(
  () => props.mode === 'search' && Boolean((props.authorHandle || '').trim()) && Boolean(normalizedSource.value))

const displayItems = computed<WorkItem[]>(() => {
  if (!needsClientSourceFilter.value) return items.value
  const src = normalizedSource.value
  return items.value.filter((it) => (it.source || '').toLowerCase() === src)
})

const displayTotal = computed(() => needsClientSourceFilter.value ? displayItems.value.length : total.value)

const emptyText = computed(() => getSearchTabEmptyText(currentTab.value, props.mode === 'favorites'))
const hasAiGroups = computed(() => props.mode === 'search' && Array.isArray(props.aiGroups) && props.aiGroups.length > 0)
const showAuthorBadge = computed(() => props.mode === 'search' && Boolean((props.authorHandle || '').trim()))
const creatorsTotal = ref(0)
const creatorsLoading = ref(false)
const rawCreatorQuery = computed(() => (props.aiRawQuery || props.aiPendingQuery || props.authorHandle || props.searchQuery || '').trim())

const activeAiQueryLabel = computed(() => (props.aiPendingQuery || props.aiRawQuery || '').trim())
const showAiQueryPill = computed(() => props.mode === 'search' && Boolean(activeAiQueryLabel.value))
const showLlmElapsed = computed(() => props.mode === 'search' && !props.aiLoading && props.aiMeta?.elapsedMs != null)
const showVocabElapsed = computed(() => props.mode === 'search' && !props.aiLoading && (props.aiMeta?.vocabMs ?? 0) > 50)
const showLocalElapsed = computed(() => props.mode === 'search' && !props.aiLoading && (!loading.value || displayItems.value.length > 0) && Boolean(props.searchQuery.trim() || (props.authorHandle || '').trim()) && elapsedMs.value != null)
const showTimingBar = computed(() => !isCreatorsTab.value && (showLlmElapsed.value || showVocabElapsed.value || showLocalElapsed.value))
const showTimelineRuler = computed(() => props.mode === 'search' && !isCreatorsTab.value && !props.aiLoading && displayItems.value.length > 0 && timeline.value.length > 0)
const isStageLoading = computed(() => (props.mode === 'search' && props.aiLoading) || ((loading.value || loadingMore.value) && displayItems.value.length === 0))
const stageLoadingText = computed(() => getSearchTabLoadingText(currentTab.value, { isFavorites: props.mode === 'favorites', aiLoading: props.aiLoading }))

function onOpenWork(index: number): void {
  const listTitle = getSearchTabListTitle(currentTab.value, { isFavorites: props.mode === 'favorites', aiRawQuery: props.aiRawQuery, authorHandle: props.authorHandle, searchQuery: props.searchQuery })
  emit('openWorkInList', { listTitle, items: displayItems.value, index })
}

function onSelectTab(tab: SearchResultTab): void {
  if (currentTab.value === tab) return
  if (selectedKeys.value.size > 0) selectedKeys.value = new Set()
  selectMode.value = false
  emit('updateSearchTab', tab)
}

function onScrollPositionChange(left: number): void {
  emit('scrollPositionChange', left, props.scrollKey)
}

function onReachEnd(): void {
  if (items.value.length < total.value && !loadingMore.value) {
    boostToIndex(items.value.length + 120)
  }
}

function onLayoutMetrics(next: SpatialLayoutMetrics): void { layoutMetrics.value = next }
function onRulerScrubbingChange(active: boolean): void { railRef.value?.setTimelineScrubbing(active) }
function onRulerScrubEnd(ratio: number): void { railRef.value?.setTimelineScrubbing(false, ratio) }

const workActions = useWorkActionBus()
const selectMode = ref(false)
const selectedKeys = ref<Set<string>>(new Set())
const itemKey = (it: WorkItem): string => (it.source ? `${it.source}:${it.id}` : '')
watch([() => props.mode, currentTab, () => props.searchQuery, () => props.authorHandle, () => props.sortBy, () => props.mediaType, () => props.aiLoading], ([m, , , , , , busy]) => {
  if (selectedKeys.value.size > 0) selectedKeys.value = new Set()
  if (m !== 'search' || busy) selectMode.value = false
})
const getSelectedItems = (): WorkItem[] => displayItems.value.filter((it) => { const k = itemKey(it); return Boolean(k && selectedKeys.value.has(k)) })
function onToggleSelectMode(): void {
  selectMode.value = !selectMode.value
  if (!selectMode.value && selectedKeys.value.size > 0) selectedKeys.value = new Set()
}
function onToggleSelectItem(item: WorkItem): void {
  const k = itemKey(item); if (!k) return
  const next = new Set(selectedKeys.value)
  if (next.has(k)) next.delete(k); else next.add(k)
  selectedKeys.value = next
}
function onSelectAll(): void {
  const next = new Set<string>()
  for (const it of displayItems.value) { const k = itemKey(it); if (k) next.add(k) }
  selectedKeys.value = next
}
function onClearSelection(): void { selectedKeys.value = new Set() }
function onBatchDelete(): void {
  const targets = getSelectedItems().map((it) => (it.series_id ? { id: it.id, source: it.source, series_id: it.series_id } : { id: it.id, source: it.source }))
  if (!targets.length) return
  workActions.deleteWorks(targets)
  selectedKeys.value = new Set(); selectMode.value = false
}
function onBatchBlacklist(): void {
  const groups = new Map<string, { ids: number[]; seriesIds: number[] }>()
  for (const it of getSelectedItems()) {
    const g = groups.get(it.source) ?? { ids: [], seriesIds: [] }
    if (it.series_id) g.seriesIds.push(it.series_id); else g.ids.push(it.id)
    groups.set(it.source, g)
  }
  if (!groups.size) return
  for (const [src, g] of groups) workActions.blacklistWorks(g.ids, src, g.seriesIds)
  selectedKeys.value = new Set(); selectMode.value = false
}
</script>

<template>
  <section class="spatial-home-stage" :class="favoritesStageClasses"
    :style="homeStageStyle" :aria-label="mode === 'favorites' ? '收藏图鉴舞台' : '搜索结果舞台'">
    <header class="stage-ribbon">
      <Transition name="spatial-fade">
      <div v-if="mode === 'search'" class="ribbon-tab-slot" role="tablist" aria-label="搜索结果切换">
        <button v-for="tab in SEARCH_RESULT_TABS" :key="tab.id" type="button" role="tab" class="ribbon-tab-btn" :class="{ active: currentTab === tab.id }" :aria-selected="currentTab === tab.id" @click="onSelectTab(tab.id)">{{ tab.label }}</button>
      </div>
      </Transition>

      <div v-if="mode === 'favorites'" class="ribbon-line ribbon-favorites">
        <span class="ribbon-icon" v-html="ICONS.heart"></span>
        <span class="ribbon-title">收藏图鉴</span>
        <span class="ribbon-dot" aria-hidden="true">·</span>
        <span class="ribbon-count">{{ formatNumber(displayTotal) }}</span>
      </div>

      <div v-else class="ribbon-search-stack">
        <div class="ribbon-line ribbon-search">
          <span class="ribbon-icon" v-html="ICONS.search"></span>
          <span class="ribbon-title">{{ getSearchTabHeading(currentTab, { isAiSearch: hasAiGroups }) }}</span>
          <span class="ribbon-dot" aria-hidden="true">·</span>
          <span class="ribbon-count">{{ formatSearchTabCount(currentTab, isCreatorsTab ? creatorsTotal : displayTotal, isCreatorsTab && creatorsLoading) }}</span>
          <span v-if="showAuthorBadge && !isCreatorsTab" class="ribbon-pill author-pill">
            @{{ authorHandle }}
          </span>
          <span v-if="showAiQueryPill" class="ribbon-pill ai-query-pill">
            <span class="pill-icon" v-html="ICONS.sparkle"></span>
            <span class="pill-text">{{ activeAiQueryLabel }}</span>
          </span>
          <span v-if="showTimingBar" class="ribbon-timings">
            <span v-if="showLlmElapsed" class="ribbon-timing">LLM:{{ Math.round(aiMeta!.elapsedMs) }}ms</span>
            <span v-if="showVocabElapsed" class="ribbon-timing">词库:{{ Math.round(aiMeta!.vocabMs!) }}ms</span>
            <span v-if="showLocalElapsed" class="ribbon-timing">本地标签检索:{{ Math.round(elapsedMs) }}ms</span>
          </span>
        </div>

        <Transition name="spatial-fade">
        <div v-if="hasAiGroups && !isCreatorsTab" class="ribbon-ai-groups">
          <AiTagGroupsBar :groups="aiGroups" :meta="aiMeta" @remove-group="emit('removeAiGroup', $event)" />
        </div>
        </Transition>
      </div>

      <Transition name="spatial-fade">
      <div v-if="mode === 'search' && !isCreatorsTab" class="ribbon-toolbar-slot">
        <SpatialSearchToolbar :sort-by="sortBy" :media-type="mediaType" :select-mode="selectMode"
          :selected-count="selectedKeys.size" :total-loaded-count="displayItems.length" :disabled="Boolean(aiLoading)"
          @update:sort-by="emit('update:sortBy', $event)" @update:media-type="emit('update:mediaType', $event)"
          @toggle-select-mode="onToggleSelectMode" @select-all="onSelectAll" @clear-selection="onClearSelection"
          @batch-blacklist="onBatchBlacklist" @batch-delete="onBatchDelete" />
      </div>
      </Transition>
    </header>

    <div class="stage-body">
      <Transition name="spatial-stage-fade" mode="out-in">
      <SpatialSearchCreatorsStage v-if="isCreatorsTab" key="creators" :query="rawCreatorQuery"
        :source-filter="sourceFilter" :plugins="plugins" :active="isCreatorsTab"
        @select-creator="(id, src) => emit('selectCreator', id, src)"
        @select-author="(handle, label, src) => emit('selectAuthor', handle, label, src)"
        @count-change="(t, busy) => { creatorsTotal = t; creatorsLoading = busy }" />

      <div v-else-if="isStageLoading" key="loading" class="stage-center-overlay" role="status" aria-live="polite">
        <div class="stage-glass-pill">
          <span class="stage-spinner"></span>
          <span>{{ stageLoadingText }}</span>
        </div>
      </div>

      <div v-else-if="mode === 'search' && !aiLoading && aiError && displayItems.length === 0" key="error" class="stage-center-overlay" role="alert">
        <div class="stage-glass-pill stage-error-pill">
          <span class="error-pill-icon" v-html="ICONS.clear"></span>
          <span>{{ aiError }}</span>
        </div>
      </div>

      <div v-else-if="!loading && !loadingMore && displayItems.length === 0" :key="`empty-${mode}`"
        class="stage-center-overlay">
        <div v-if="mode === 'favorites'" class="stage-empty-card">
          <span class="empty-icon" v-html="ICONS.gallery"></span>
          <p class="empty-title">收藏图鉴为空</p>
          <button type="button" class="empty-action-btn" @click="emit('openMindMap')">
            <span class="btn-icon" v-html="ICONS.groups"></span>
            <span>打开分组</span>
          </button>
        </div>

        <div v-else class="stage-glass-pill stage-empty-pill">
          <span class="empty-pill-icon" v-html="ICONS.search"></span>
          <span>{{ emptyText }}</span>
        </div>
      </div>

      <SpatialMosaicWall v-else-if="mode === 'favorites'" :key="scrollKey || 'favorites-mosaic'" :items="displayItems"
        :gap-x="railPrefs?.col_gap" :gap-y="railPrefs?.row_gap" :edge-padding="railPrefs?.mosaic_edge_padding"
        :layout-edges="resolvedFavoritesEdges" :layout-edge-span="resolvedFavoritesEdgeSpan"
        :img-opacity="resolvedFavoritesOpacity" :enable-animations="enableAnimations" :enable-tooltips="enableTooltips"
        :paused="effectivePaused" :lru-queue="sharedThumbPool" @open-work="onOpenWork" @need-more="onReachEnd" />

      <SpatialMasonryRail v-else ref="railRef" :key="scrollKey" :items="displayItems" density="active"
        :ambient-fade="false" :target-row-height="targetRowHeight" :rows="railPrefs?.rows" :row-gap="railPrefs?.row_gap"
        :col-gap="railPrefs?.col_gap" :padding-top="railPrefs?.padding_top" :padding-bottom="railPrefs?.padding_bottom"
        :padding-left="railPrefs?.padding_left" :padding-right="railPrefs?.padding_right"
        :layout-mode="railPrefs?.layout_mode" :enable-tooltips="enableTooltips"
        :initial-scroll-left="initialScrollLeft || 0" :total-count="displayTotal" :loading-more="loadingMore"
        :paused="effectivePaused" :select-mode="selectMode" :selected-keys="selectedKeys" :empty-text="emptyText"
        enable-blank-drag-scroll @open-work="onOpenWork" @toggle-select-item="onToggleSelectItem"
        @scroll-position-change="onScrollPositionChange" @layout-metrics-change="onLayoutMetrics"
        @need-more-for-index="boostToIndex" @reach-end="onReachEnd" />
      </Transition>
    </div>

    <Transition name="spatial-fade">
    <div v-if="showTimelineRuler" class="shs-ruler-wrap">
      <HorizontalTimelineRuler :timeline="timeline" :item-x-by-index="layoutMetrics?.itemXByIndex ?? EMPTY_FLOAT64"
        :item-width-by-index="layoutMetrics?.itemWidthByIndex ?? EMPTY_FLOAT64"
        :total-layout-width="layoutMetrics?.totalLayoutWidth ?? 0" :max-scroll-left="layoutMetrics?.maxScrollLeft ?? 0"
        :current-scroll-ratio="layoutMetrics?.currentScrollRatio ?? 0"
        @scrub="(ratio, smooth) => railRef?.scrollToRatio(ratio, smooth)" @scrub-end="onRulerScrubEnd"
        @scrubbing-change="onRulerScrubbingChange" @scroll-extreme="(where) => railRef?.scrollExtreme(where)" />
    </div>
    </Transition>
  </section>
</template>

<style scoped>
.spatial-home-stage { position: relative; display: flex; flex-direction: column; width: 100%; height: 100%; min-width: 0; min-height: 0;
  overflow: hidden; background: transparent; }

.stage-ribbon { position: relative; z-index: 6; display: flex; flex-direction: column; align-items: center; justify-content: center;
  flex-shrink: 0; padding: 14px 28px 8px; pointer-events: none; }

.spatial-home-stage.is-favorites { --home-favorites-opacity: 0.88; }

.spatial-home-stage.is-favorites .stage-ribbon { padding-top: 18px; padding-bottom: 6px; }
.spatial-home-stage.is-favorites.fav-h-start .stage-ribbon { align-items: flex-start; padding-left: 36px; }
.spatial-home-stage.is-favorites.fav-h-end .stage-ribbon { align-items: flex-end; padding-right: 36px; }
.spatial-home-stage.is-favorites.fav-dock-bottom { flex-direction: column-reverse; }
.spatial-home-stage.is-favorites.fav-dock-bottom .stage-ribbon { padding-top: 6px; padding-bottom: 12px; }
.spatial-home-stage.is-favorites.fav-h-start .stage-center-overlay { justify-content: flex-start; padding-left: 48px; }
.spatial-home-stage.is-favorites.fav-h-end .stage-center-overlay { justify-content: flex-end; padding-right: 48px; }
.spatial-home-stage.is-favorites.fav-v-top .stage-center-overlay { align-items: flex-start; padding-top: 48px; }
.spatial-home-stage.is-favorites.fav-v-bottom .stage-center-overlay { align-items: flex-end; padding-bottom: 48px; }

.spatial-home-stage.is-search .stage-ribbon { display: grid; grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr); align-items: start;
  column-gap: 12px; row-gap: 6px; }
.ribbon-tab-slot { grid-column: 1; justify-self: start; align-self: start; display: inline-flex; align-items: center; gap: 4px; pointer-events: auto; }
.ribbon-tab-btn { position: relative; padding: 5px 10px 7px; border: none; background: var(--surface-transparent); color: var(--text-muted); font-size: 13px; font-weight: 500; font-family: inherit; cursor: pointer; white-space: nowrap; text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo); transition: color 140ms ease; }
.ribbon-tab-btn:hover { color: var(--text-primary); }
.ribbon-tab-btn.active { color: var(--text-primary); font-weight: 600; }
.ribbon-tab-btn.active::after { content: ''; position: absolute; left: 10px; right: 10px; bottom: 1px; height: 2px; border-radius: 999px; background: var(--accent); }
.spatial-home-stage.is-search .ribbon-search-stack { grid-column: 2; justify-self: center; }
.ribbon-toolbar-slot { grid-column: 3; justify-self: end; align-self: start; pointer-events: auto; }
@media (max-width: 1280px) {
  .spatial-home-stage.is-search .stage-ribbon { display: flex; flex-direction: column; align-items: stretch; gap: 6px; }
  .ribbon-tab-slot { order: -2; align-self: flex-start; }
  .ribbon-toolbar-slot { order: -1; align-self: flex-end; }
  .spatial-home-stage.is-search .ribbon-search-stack { align-self: center; }
}
.ribbon-search-stack { display: flex; flex-direction: column; align-items: center; gap: 8px; max-width: min(920px, 100%); width: 100%; }

.ribbon-line { display: inline-flex; align-items: center; flex-wrap: wrap; justify-content: center; gap: 7px; padding: 5px 14px;
  border-radius: 999px; background: var(--surface-transparent); border: none; box-shadow: none;
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo); pointer-events: auto; }

.ribbon-favorites { background: var(--surface-transparent); border: none; box-shadow: none; opacity: var(--home-favorites-opacity); transition: opacity 0.2s ease; }

.ribbon-favorites:hover { opacity: 1; }

.theme-light .ribbon-title,
.theme-light .ribbon-icon,
.theme-light .empty-title { color: var(--text-primary); }
.theme-light .ribbon-title { font-weight: 600; }
.theme-light .ribbon-dot,
.theme-light .ribbon-count { color: var(--text-secondary); }

.ribbon-icon { display: inline-flex; align-items: center; justify-content: center; color: var(--text-muted); }

.ribbon-icon :deep(svg) { width: 13px; height: 13px; filter: drop-shadow(0 1px 3px var(--spatial-legibility-halo)); }

.ribbon-title { font-size: 13px; font-weight: 500; letter-spacing: 0.04em; color: var(--text-secondary); }

.ribbon-dot { color: var(--text-muted); font-size: 12px; }

.ribbon-count { font-size: 12px; color: var(--text-muted); font-variant-numeric: tabular-nums; }

.ribbon-timings { display: inline-flex; align-items: center; gap: 8px; margin-left: 2px; font-size: 11.5px; color: var(--text-muted);
  font-variant-numeric: tabular-nums; }

.ribbon-timing { white-space: nowrap; }

.ribbon-pill { display: inline-flex; align-items: center; gap: 4px; max-width: 280px; padding: 1px 9px; border-radius: 999px;
  font-size: 11.5px; line-height: 1.5; text-shadow: none; overflow: hidden; }

.author-pill { background: color-mix(in srgb, var(--accent-soft) 90%, transparent); border: 1px solid var(--accent-border);
  color: var(--text-primary); font-weight: 500; }

.ai-query-pill { background: color-mix(in srgb, var(--bg-elevated) 72%, transparent); border: 1px solid var(--border-subtle);
  color: var(--text-secondary); }

.pill-icon { display: inline-flex; align-items: center; justify-content: center; color: var(--accent); flex-shrink: 0; }

.pill-icon :deep(svg) { width: 11px; height: 11px; }

.pill-text { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.ribbon-ai-groups { width: 100%; max-width: 860px; pointer-events: auto; }

.ribbon-ai-groups :deep(.ai-groups-bar) { margin: 0; justify-content: center; background: var(--surface-transparent); border: none;
  border-radius: 10px; }

.stage-body { position: relative; flex: 1; min-width: 0; min-height: 0; width: 100%; display: flex; flex-direction: column; }

.shs-ruler-wrap { flex-shrink: 0; width: 100%; max-width: 760px; align-self: center; padding: 6px 16px 12px; }

.stage-center-overlay { flex: 1; display: flex; align-items: center; justify-content: center; padding: 24px; }

.stage-glass-pill { display: inline-flex; align-items: center; gap: 10px; padding: 10px 20px; border-radius: 999px;
  background: var(--surface-transparent); border: none; box-shadow: none; color: var(--text-secondary);
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo); font-size: 13px; }

.stage-empty-pill { color: var(--text-muted); }
.stage-error-pill { color: var(--text-primary); background: var(--status-danger-bg); border: 1px solid var(--status-danger-border); text-shadow: none; max-width: min(560px, 90%); }
.error-pill-icon { display: inline-flex; align-items: center; justify-content: center; color: var(--status-danger); flex-shrink: 0; }
.error-pill-icon :deep(svg) { width: 14px; height: 14px; }

.empty-pill-icon { display: inline-flex; align-items: center; justify-content: center; color: var(--text-muted); }
.empty-pill-icon :deep(svg) { width: 14px; height: 14px; filter: drop-shadow(0 1px 3px var(--spatial-legibility-halo)); }
.stage-empty-card { display: flex; flex-direction: column; align-items: center; gap: 14px; padding: 32px 42px; border-radius: 18px; background: var(--surface-transparent); border: none; box-shadow: none; }
.empty-icon { display: inline-flex; align-items: center; justify-content: center; width: 44px; height: 44px; border-radius: 12px; background: color-mix(in srgb, var(--accent-soft) 75%, transparent); border: 1px solid var(--accent-border); color: var(--accent); }
.empty-icon :deep(svg) { width: 22px; height: 22px; filter: drop-shadow(0 1px 3px var(--spatial-legibility-halo)); }
.empty-title { font-size: 14px; font-weight: 500; color: var(--text-secondary); letter-spacing: 0.02em; text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo); }
.empty-action-btn { display: inline-flex; align-items: center; gap: 7px; padding: 8px 20px; border-radius: 999px; border: 1px solid var(--accent-border); background: var(--accent-soft); color: var(--text-primary); font-size: 13px; font-weight: 500; cursor: pointer; transition: background 0.16s ease, border-color 0.16s ease, transform 0.16s ease; }
.empty-action-btn:hover { background: var(--accent-hover); border-color: var(--accent); transform: translateY(-1px); }
.empty-action-btn:active { transform: translateY(0); }
.btn-icon { display: inline-flex; align-items: center; justify-content: center; color: var(--accent); }
.btn-icon :deep(svg) { width: 14px; height: 14px; }
@keyframes stageSpin { to { transform: rotate(360deg); } }

.spatial-home-stage.is-favorites .stage-glass-pill,
.spatial-home-stage.is-favorites .stage-empty-card { opacity: var(--home-favorites-opacity); transition: opacity 0.2s ease; }

.spatial-home-stage.is-favorites .stage-glass-pill:hover,
.spatial-home-stage.is-favorites .stage-empty-card:hover { opacity: 1; }

@media (prefers-reduced-motion: reduce) {
  .ribbon-favorites,
  .spatial-home-stage.is-favorites .stage-glass-pill,
  .spatial-home-stage.is-favorites .stage-empty-card { transition: none; }
}

.stage-spinner { width: 15px; height: 15px; border-radius: 50%; border: 2px solid var(--border-strong); border-top-color: var(--accent);
  animation: stageSpin 0.8s linear infinite; flex-shrink: 0; }
</style>
