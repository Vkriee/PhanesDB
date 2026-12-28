<script setup lang="ts">
// 主线 UI 为去容器化直接排布的深色无边界沉浸式画廊（SpatialAppHost）；下方 v-else 仅为 Classic 经典工作台（Fluent 风格）兼容分支
import { computed, defineAsyncComponent, ref, shallowRef, watch } from 'vue'
import { api, postHostMessage } from './api'
import AppModalsHost from './components/AppModalsHost.vue'
import SidebarNav from './components/SidebarNav.vue'
import TopBar from './components/TopBar.vue'
import WinTooltipHost from './components/WinTooltipHost.vue'
import SpatialAppHost from './components/spatial/SpatialAppHost.vue'
import { useAiTagSearch } from './composables/useAiTagSearch'
import type { SearchResultTab } from './composables/search/searchResultTabs'
import { useAppBootstrapAndNav } from './composables/useAppBootstrapAndNav'
import {
  createDefaultCacheStats,
  createDefaultSettings,
  createDefaultSummary,
  sortPluginsBySavedOrder,
  useAppShellState,
} from './composables/useAppShellState'
import { useHunterSessions } from './composables/useHunterSessions'
import { useNavHistory } from './composables/useNavHistory'
import { useRealtimeSync } from './composables/useRealtimeSync'
import { useThemeAppearance } from './composables/useThemeAppearance'
import { useWorkActions } from './composables/useWorkActions'
import { provideWorkActionBus } from './composables/workActionBus'
import type {
  ActiveViewType,
  AppSettings,
  CacheStats,
  CdpHubStatus,
  CreatorItem,
  DetailContext,
  GalleryViewCache,
  PluginItem,
  SummaryCounts,
  UpdateStatus,
  WorkItem,
} from './types'

// 非首屏重型视图与弹窗按需懒加载，显著缩减首屏 JS 包体积
const ArtistFolderView = defineAsyncComponent(() => import('./components/ArtistFolderView.vue'))
const DetailView = defineAsyncComponent(() => import('./components/DetailView.vue'))
const GalleryView = defineAsyncComponent(() => import('./components/GalleryView.vue'))
const TrashView = defineAsyncComponent(() => import('./components/TrashView.vue'))
const WorkFolderView = defineAsyncComponent(() => import('./components/WorkFolderView.vue'))
const AiFailedWorksView = defineAsyncComponent(() => import('./components/AiFailedWorksView.vue'))
const WorksStreamView = defineAsyncComponent(() => import('./components/WorksStreamView.vue'))
const CatsWorkspaceView = defineAsyncComponent(() => import('./components/CatsWorkspaceView.vue')); const CatsGlobalConfigView = defineAsyncComponent(() => import('./components/CatsGlobalConfigView.vue'))
const HunterSessionView = defineAsyncComponent(() => import('./components/HunterSessionView.vue'))
const SettingsView = defineAsyncComponent(() => import('./components/SettingsView.vue'))

const ready = ref(false)
const summary = ref<SummaryCounts>(createDefaultSummary())
const cacheStats = ref<CacheStats>(createDefaultCacheStats())
const creatorsTree = shallowRef<Record<string, CreatorItem[]>>({})
const plugins = ref<PluginItem[]>([])
const scanning = ref(false)
const refreshTick = ref(0)
const settings = ref<AppSettings>(createDefaultSettings())

const searchInput = ref(''); const committedSearch = ref(''); const committedSearchAuthor = ref('')
const activeSearchTab = ref<SearchResultTab>('works')
const previousNonSettingsView = ref<ActiveViewType>('gallery')
const activePluginPageId = ref<string>('logs')
const activeCatsGlobalPageId = ref<string>('plugins')
const activeWorkChapterKey = ref<string | null>(null)
const activeWorkSeriesId = ref<number | null>(null)
const detailContext = ref<DetailContext | null>(null)
const updateStatus = ref<UpdateStatus | null>(null)
const cdpHubStatus = ref<CdpHubStatus | null>(null)

const isSecondaryWindow = new URLSearchParams(window.location.search).get('secondary') === '1'
const detailZoom = ref(1)
const galleryCache = ref<GalleryViewCache | null>(null)

const orderedPlugins = computed<PluginItem[]>(() =>
  sortPluginsBySavedOrder(plugins.value, settings.value.preferences.cats_plugin_order),
)
const activePlugin = computed<PluginItem | undefined>(
  () =>
    orderedPlugins.value.find((p) => p.id === settings.value.ui_state.active_plugin_id) ||
    orderedPlugins.value[0],
)
const isSpatialLayout = computed(() => prefs.value.ui_layout !== 'classic')
const spatialHostRef = ref<InstanceType<typeof SpatialAppHost> | null>(null)

const shell = useAppShellState({
  settings,
  isSecondaryWindow,
  previousNonSettingsView,
  committedSearch,
  committedSearchAuthor,
})
const { ui, prefs, pluginsGlobal } = shell

// 延迟引用：打破 nav / hunter / actions / realtime / aiSearch 之间的环状回调绑定
let navApi!: ReturnType<typeof useAppBootstrapAndNav>; let realtimeApi!: ReturnType<typeof useRealtimeSync>; let navHist!: ReturnType<typeof useNavHistory>; let lastAiSearchSource = ''

const aiSearch = useAiTagSearch({
  searchInput, committedSearch, committedSearchAuthor,
  isSearchViewActive: () => ui.value.active_view === 'search',
  onStartAiSearch: (rawQuery) => {
    detailContext.value = null; committedSearch.value = ''; committedSearchAuthor.value = ''; searchInput.value = rawQuery
    activeSearchTab.value = navApi.resolveSearchTab(rawQuery, lastAiSearchSource)
    if (ui.value.active_view !== 'search') navApi.navigateTo('search')
    else navHist.replaceCurrentNavSnapshot()
  },
  onApplyAiBooleanSearch: (booleanQuery, rawQuery, replaceSnapshot) => {
    if (ui.value.active_view !== 'search') return
    detailContext.value = null; committedSearch.value = booleanQuery; committedSearchAuthor.value = ''; searchInput.value = rawQuery
    if (replaceSnapshot) navHist.replaceCurrentNavSnapshot()
    else navApi.navigateTo('search')
  },
  onClearAllSearch: () => navApi.onClearSearch(),
  onOpenNlSearchConfig: () => {
    if (isSpatialLayout.value) { spatialHostRef.value?.openSettings('nl_search'); return }
    activeCatsGlobalPageId.value = 'nl_search'
    navApi.onSelectCatsGlobal()
  },
  showToast: shell.showToast,
})

const searchPlaceholder = computed(() =>
  aiSearch.aiMode.value
    ? '描述画面内容，如：海边日落穿黑丝的长发女孩...'
    : '搜索推文、标签、作者或 ID...',
)

const themeApi = useThemeAppearance(settings)
void themeApi.loadThemeFromBackend()

navHist = useNavHistory({
  settings,
  activePluginPageId,
  activeCatsGlobalPageId,
  activeWorkChapterKey,
  activeWorkSeriesId,
  searchInput,
  committedSearch, committedSearchAuthor, activeSearchTab,
  aiSearchGroups: aiSearch.aiGroups,
  aiSearchRawQuery: aiSearch.aiRawQuery,
  aiSearchMeta: aiSearch.aiMeta,
  onRestoreAiSearch: aiSearch.restoreAiState,
  previousNonSettingsView,
  detailContext,
  schedulePersistUiState: shell.schedulePersistUiState,
  onBeforeBack: () => (isSpatialLayout.value ? Boolean(spatialHostRef.value?.handleBackAction()) : false),
  onBeforeForward: () => {
    if (isSpatialLayout.value) spatialHostRef.value?.handleBeforeForward()
  },
})

const usePaneTransition = computed(
  () => prefs.value.enable_animations_and_tooltips && !navHist.isHistoryNavigating.value,
)

const hunter = useHunterSessions({
  settings,
  navigateTo: (v) => { if (!isSpatialLayout.value) navApi.navigateTo(v) },
  showToast: shell.showToast,
})

const actions = useWorkActions({
  settings,
  plugins,
  summary,
  scanning,
  detailContext,
  galleryCache,
  updateStatus,
  navHistory: navHist.navHistory,
  navCursor: navHist.navCursor,
  pushNavSnapshot: navHist.pushNavSnapshot, replaceCurrentNavSnapshot: navHist.replaceCurrentNavSnapshot,
  onOpenWorkFolder: (wid, src, cid) => navApi.onOpenWorkFolder(wid, src, cid),
  onOpenWorkSeries: (sid, wid, src, cid) => navApi.onOpenWorkSeries(sid, wid, src, cid),
  onLeaveWorkFolder: () => navApi.onLeaveWorkFolder(),
  refreshOverview: () => navApi.refreshOverview(),
  showToast: shell.showToast,
})

provideWorkActionBus({
  toggleFavorite: actions.onToggleFavorite,
  deleteWorks: actions.onRequestDeleteWorks,
  deleteSingleWork: actions.onRequestDeleteSingleWork,
  blacklistWorks: actions.onRequestBlacklistWorks,
  blacklistSingleWork: actions.onRequestBlacklistSingleWork,
  batchOnlineUnfavorite: actions.onRequestBatchOnlineUnfavorite,
  onlineUnfavoriteSingle: actions.onRequestOnlineUnfavorite,
  restoreTrashItems: actions.onRestoreTrashItems,
  moveFavoriteWorks: actions.onRequestMoveFavoriteWorks,
  moveFavoriteSingle: actions.onRequestMoveFavoriteSingle,
  notify: shell.showToast,
})

function forceReturnHomeForTeenMode(homeView: ActiveViewType) {
  detailContext.value = null; activeWorkChapterKey.value = null; activeWorkSeriesId.value = null
  searchInput.value = ''; committedSearch.value = ''; committedSearchAuthor.value = ''; activeSearchTab.value = 'works'
  aiSearch.clearAiState(); previousNonSettingsView.value = homeView; ui.value.active_view = homeView
  navHist.resetToHomeSnapshot(homeView); spatialHostRef.value?.resetToHome({ keepSettingsOpen: true })
}

navApi = useAppBootstrapAndNav({
  ready,
  settings,
  summary,
  cacheStats,
  creatorsTree,
  plugins,
  scanning,
  refreshTick,
  searchInput,
  committedSearch, committedSearchAuthor, activeSearchTab,
  previousNonSettingsView,
  activePluginPageId,
  activeCatsGlobalPageId,
  activeWorkChapterKey,
  activeWorkSeriesId,
  detailContext,
  updateStatus,
  galleryCache,
  scrollPositions: shell.scrollPositions,
  hunterSessions: hunter.hunterSessions,
  isSecondaryWindow,
  schedulePersistUiState: shell.schedulePersistUiState,
  seedHomeNavSnapshot: navHist.seedHomeNavSnapshot,
  forceReturnHomeForTeenMode,
  pushNavSnapshot: navHist.pushNavSnapshot,
  replaceCurrentNavSnapshot: navHist.replaceCurrentNavSnapshot,
  peekPreviousNavEntry: navHist.peekPreviousNavEntry,
  navigateHistoryBack: navHist.navigateHistoryBack,
  canNavigateBack: () => navHist.navCursor.value > 0,
  onGlobalMouseDown: navHist.onGlobalMouseDown,
  onGlobalMouseUp: navHist.onGlobalMouseUp,
  onHostWebMessage: navHist.onHostWebMessage,
  loadHunterSessions: hunter.loadHunterSessions,
  connectWebSocket: (url) => realtimeApi.connectWebSocket(url),
  disconnectWebSocket: () => realtimeApi.disconnectWebSocket(),
  cleanupShellTimers: () => {
    shell.cleanupShellTimers()
    themeApi.cleanupThemeTimers()
  },
})

realtimeApi = useRealtimeSync({
  plugins,
  scanning,
  summary,
  creatorsTree,
  cacheStats,
  settings,
  detailContext,
  galleryCache,
  updateStatus,
  cdpHubStatus,
  refreshTick,
  refreshOverview: navApi.refreshOverview,
  scheduleRefreshOverview: navApi.scheduleRefreshOverview,
  syncFavoriteAcrossMemory: actions.syncFavoriteAcrossMemory,
  onPluginUpdated: navApi.onPluginUpdated,
  onPluginsGlobalUpdated: () => {
    void navApi.refreshPluginsList().catch(() => {})
  },
  onThemeChanged: themeApi.onThemeChangedFromWs,
  onLeaveWorkFolder: navApi.onLeaveWorkFolder,
  onHuntSessionUpdated: hunter.onHuntSessionUpdated,
  onHuntMascotState: hunter.onHuntMascotState,
  onHuntChatDelta: hunter.onHuntChatDelta,
  onHuntCandidateAdded: hunter.onHuntCandidateAdded,
  showToast: shell.showToast,
})

// 大图条漫阅读：偏好乐观切换，写入失败由 onUpdatePref 回滚并在此提示
async function onToggleDetailStrip(next: boolean) {
  await shell.onUpdatePref('detail_strip_mode', next)
  if (Boolean(prefs.value.detail_strip_mode) !== next) shell.showToast('保存条漫阅读模式失败')
}

// 大图内切话：重建大图上下文后原地替换历史栈顶，并同步底层图集页的章节键（侧键回退仍回到列表）
function onDetailSwitchChapter(p: { chapterKey: string; listTitle: string; items: WorkItem[] }) {
  actions.onSwitchDetailChapter(p)
  navApi.onSelectWorkChapter(p.chapterKey, true)
}

async function onResetAllSettings() {
  await Promise.all([shell.onResetSettings(), themeApi.resetTheme()])
}

function onTopbarSubmitSearch(val: string, mediaType?: 'all' | 'image' | 'video', source?: string) {
  if (aiSearch.aiMode.value) {
    if (mediaType) ui.value.search_media_type = mediaType
    lastAiSearchSource = source || ''; void aiSearch.runAiSearch(val, source)
    return
  }
  aiSearch.clearAiState()
  navApi.onSubmitSearch(val, mediaType, source)
}

function onTopbarSearchAuthor(handle: string, displayLabel: string, source?: string) {
  aiSearch.clearAiState()
  navApi.onSearchAuthor(handle, displayLabel, source)
}

function onTopbarClearSearch() {
  if (aiSearch.aiLoading.value) {
    aiSearch.cancelAiRequest()
    if (ui.value.active_view === 'search' && !committedSearch.value && !committedSearchAuthor.value) {
      aiSearch.clearAiState()
      navApi.onClearSearch()
    }
    return
  }
  aiSearch.clearAiState()
  navApi.onClearSearch()
}

function onDirectSearchTag(tagOrAuthor: string) {
  aiSearch.clearAiState()
  navApi.onSearchTag(tagOrAuthor)
}

watch(
  () => ui.value.active_view,
  (view) => {
    if (view !== 'search' && !navHist.isHistoryNavigating.value) {
      aiSearch.clearAiState()
    }
  },
)

function refreshSettingsOnDemand() {
  api.overviewCacheStats().then((ov) => { if (ov?.cache_stats) cacheStats.value = ov.cache_stats }).catch(() => {})
  api.getSettings().then((latest) => {
    if (!latest?.preferences) return
    const localLayout = ready.value ? settings.value.preferences.ui_layout : undefined
    settings.value.preferences = { ...settings.value.preferences, ...latest.preferences, ...(localLayout ? { ui_layout: localLayout } : {}) }
  }).catch(() => {})
}

watch([ready, isSpatialLayout], ([isReady, spatial]) => {
  if (!isReady) return
  postHostMessage(spatial ? 'lock_maximized:1' : 'lock_maximized:0')
  if (spatial) {
    aiSearch.aiMode.value = true
    if (!['favorites', 'search', 'artist', 'work_folder', 'ai_failed'].includes(ui.value.active_view)) {
      ui.value.active_view = 'favorites'
      navHist.replaceCurrentNavSnapshot()
    }
  }
}, { immediate: true })
</script>

<template>
  <div
    class="app-shell"
    :class="{
      'theme-light': themeApi.computedTheme.value.effectiveMode === 'light',
    }"
  >
    <SpatialAppHost
      v-if="isSpatialLayout" ref="spatialHostRef"
      :ready="ready" :settings="settings" :theme-api="themeApi" :summary="summary" :cache-stats="cacheStats" :creators-tree="creatorsTree"
      :plugins="orderedPlugins" :cdp-hub-status="cdpHubStatus" :scanning="scanning" :refresh-tick="refreshTick" :update-status="updateStatus"
      :checking-update="actions.checkingUpdate.value" :applying-update="actions.applyingUpdate.value" :trash-action-busy="actions.trashActionBusy.value"
      :can-go-back="navHist.navCursor.value > 0" :can-go-forward="navHist.navCursor.value < navHist.navHistory.value.length - 1"
      :active-work-chapter-key="activeWorkChapterKey" :active-work-series-id="activeWorkSeriesId" :detail-context="detailContext" :detail-zoom="detailZoom"
      v-model:search-input="searchInput" :committed-search="committedSearch" :committed-search-author="committedSearchAuthor" :active-search-tab="activeSearchTab"
      :ai-mode="aiSearch.aiMode.value" :ai-loading="aiSearch.aiLoading.value" :ai-groups="aiSearch.aiGroups.value" :ai-raw-query="aiSearch.aiRawQuery.value" :ai-pending-query="aiSearch.aiPendingQuery.value" :ai-error="aiSearch.aiError.value" :ai-meta="aiSearch.aiMeta.value"
      :current-stream-sort-by="shell.currentStreamSortBy.value" :current-stream-media-type="shell.currentStreamMediaType.value"
      :stream-scroll-key="shell.streamScrollKey(activeSearchTab)" :scroll-positions="shell.scrollPositions.value" :favorite-sync="actions.favoriteSync.value"
      :hunter-sessions="hunter.hunterSessions.value" :active-hunter-session-id="ui.active_hunter_session_id ?? null"
      :latest-hunt-chat-delta="hunter.latestHuntChatDelta.value" :latest-hunt-candidate="hunter.latestHuntCandidate.value" :auto-focus-hunter-session-id="hunter.autoFocusHunterSessionId.value"
      @go-back="navHist.navigateHistoryBack" @go-forward="navHist.navigateHistoryForward" @select-favorites="navApi.onSelectFavorites" @select-creator="navApi.onSelectCreator" @open-failed-works-folder="navApi.onOpenAiFailedFolder"
      @select-chapter="navApi.onSelectWorkChapter" @back-from-work-folder="navApi.onBackFromWorkFolder" @leave-work-folder="navApi.onLeaveWorkFolder" @new-window="navApi.onOpenNewWindow"
      @submit-search="onTopbarSubmitSearch" @search-author="onTopbarSearchAuthor" @clear-search="onTopbarClearSearch" @toggle-ai-mode="aiSearch.toggleAiMode" @update-search-tab="navApi.onUpdateSearchTab"
      @remove-ai-group="aiSearch.removeAiGroup" @search-tag="onDirectSearchTag" @update:stream-sort-by="shell.onUpdateStreamSortBy" @update:stream-media-type="shell.onUpdateStreamMediaType" @open-work-in-list="actions.onOpenWorkInList"
      @scroll-position-change="(left, key) => shell.saveScrollPos(key || shell.streamScrollKey(activeSearchTab), left)"
      @update:artist-sort-by="ui.artist_sort_by = $event; shell.schedulePersistUiState()" @update:artist-media-type="ui.artist_media_type = $event; shell.schedulePersistUiState()"
      @update:work-folder-sort-by="ui.work_folder_sort_by = $event; shell.schedulePersistUiState()" @update:target-row-height="shell.onUpdateRowHeight"
      @update:detail-zoom="detailZoom = $event" @toggle-strip="onToggleDetailStrip" @switch-chapter="onDetailSwitchChapter"
      @close-detail="actions.onCloseDetail" @suspend-detail-silent="actions.suspendDetailSilent" @restore-detail-silent="actions.restoreDetailSilent" @change-detail-index="actions.onChangeDetailIndex" @change-detail-media-index="actions.onChangeDetailMediaIndex"
      @restore-trash-items="actions.onRestoreTrashItems" @request-purge-trash-items="actions.onRequestPurgeTrashItems" @request-empty-trash="actions.onRequestEmptyTrash"
      @plugin-updated="navApi.onPluginUpdated" @refresh-plugins="navApi.refreshPluginsList" @reorder-plugins="shell.onReorderCatsPlugins" @update:cdp-hub-status="cdpHubStatus = $event"
      @select-hunter-session="hunter.onSelectHunterSession" @create-hunter-session="hunter.onCreateHunterSession" @delete-hunter-session="hunter.onDeleteHunterSession"
      @hunter-session-updated="hunter.onHuntSessionUpdated($event)" @hunter-input-focused="hunter.autoFocusHunterSessionId.value = null" @load-hunter-sessions="hunter.loadHunterSessions"
      @update-pref="shell.onUpdatePref" @update-gallery-prefs="shell.onUpdateGalleryPrefs" @update-wallpaper="shell.onUpdateWallpaper" @update-plugins-global="shell.onUpdatePluginsGlobal" @refresh-settings-data="refreshSettingsOnDemand"
      @trigger-scan="actions.onTriggerScan" @check-update="actions.onCheckUpdate" @apply-update="actions.onRequestApplyUpdate"
      @reset-settings="onResetAllSettings" @notify="(msg, action) => shell.showToast(msg, action)"
    />
    <!-- 兼容分支：Classic 经典工作台（Fluent 风格，非当前主线 UI） -->
    <template v-else>
    <TopBar
      v-model:search-query="searchInput"
      :placeholder="searchPlaceholder"
      :settings-active="ui.active_view === 'settings' && !detailContext"
      :update-status="updateStatus"
      :ai-search-mode="aiSearch.aiMode.value"
      :ai-search-loading="aiSearch.aiLoading.value"
      @submit-search="onTopbarSubmitSearch"
      @search-author="onTopbarSearchAuthor"
      @clear-search="onTopbarClearSearch"
      @toggle-ai-search-mode="aiSearch.toggleAiMode"
      @toggle-settings="navApi.onToggleSettings"
      @new-window="navApi.onOpenNewWindow"
      @select-creator="navApi.onSelectCreator"
      @apply-update="actions.onRequestApplyUpdate"
    />

    <div class="body-wrap">
      <SidebarNav
        :active-view="ui.active_view"
        :active-plugin-id="ui.active_plugin_id"
        :active-creator-id="ui.active_creator_id"
        :active-creator-source="ui.active_creator_source"
        :active-hunter-session-id="ui.active_hunter_session_id"
        :collapsed="ui.sidebar_collapsed"
        :width="ui.sidebar_width"
        :cats-expanded="ui.cats_expanded"
        :hunter-expanded="ui.hunter_expanded"
        :artists-expanded="ui.artists_expanded"
        :expanded-sources="ui.expanded_artist_sources"
        :creator-count="summary.creator_count"
        :favorite-count="summary.favorite_count"
        :trash-count="summary.trash_count || 0"
        :plugins="orderedPlugins"
        :hidden-plugins="pluginsGlobal.hidden_plugins"
        :hunter-sessions="hunter.hunterSessions.value"
        :creators-tree="creatorsTree"
        @toggle-collapse="shell.onToggleSidebarCollapse"
        @update:width="shell.onUpdateSidebarWidth"
        @select-gallery="navApi.onSelectGallery"
        @select-favorites="navApi.onSelectFavorites"
        @select-trash="navApi.onSelectTrash"
        @select-cats-global="navApi.onSelectCatsGlobal"
        @toggle-cats="shell.onToggleCats"
        @toggle-hunter="shell.onToggleHunter"
        @select-hunter-session="hunter.onSelectHunterSession"
        @create-hunter-session="hunter.onCreateHunterSession"
        @delete-hunter-session="hunter.onDeleteHunterSession"
        @select-plugin="navApi.onSelectPlugin"
        @reorder-plugins="shell.onReorderCatsPlugins"
        @toggle-artists="shell.onToggleArtists"
        @toggle-source="shell.onToggleSource"
        @select-creator="navApi.onSelectCreator"
      />

      <main class="main-pane" style="position: relative">
        <div
          v-if="ready"
          :style="
            detailContext
              ? 'display:flex;flex-direction:column;flex:1;min-width:0;min-height:0;width:100%;height:100%;visibility:hidden;pointer-events:none'
              : 'display:flex;flex-direction:column;flex:1;min-width:0;min-height:0;width:100%;height:100%'
          "
        >
          <Transition
            :name="usePaneTransition ? 'pane-fade' : ''"
            :mode="usePaneTransition ? 'out-in' : undefined"
          >
            <GalleryView
              v-if="ui.active_view === 'gallery'"
              key="view-gallery"
              :summary="summary"
              :sort-by="ui.gallery_sort_by || 'works_desc'"
              :enable-tooltips="prefs.enable_animations_and_tooltips"
              :refresh-tick="refreshTick"
              :cached-state="galleryCache"
              :favorite-sync="actions.favoriteSync.value"
              @update:sort-by="
                ui.gallery_sort_by = $event;
                shell.schedulePersistUiState();
              "
              @update:cached-state="galleryCache = $event"
              @select-creator="navApi.onSelectCreator"
              @open-work-in-list="actions.onOpenWorkInList"
              @search-tag="onDirectSearchTag"
            />

            <WorksStreamView
              v-else-if="ui.active_view === 'favorites' || ui.active_view === 'search'"
              :key="`view-stream-${ui.active_view}`"
              :mode="ui.active_view === 'favorites' ? 'favorites' : 'search'"
              :search-query="ui.active_view === 'search' ? committedSearch : ''"
              :author-handle="ui.active_view === 'search' ? committedSearchAuthor : ''"
              :active-search-tab="activeSearchTab" :ai-groups="ui.active_view === 'search' ? aiSearch.aiGroups.value : []"
              :ai-raw-query="ui.active_view === 'search' ? aiSearch.aiRawQuery.value : ''"
              :ai-meta="ui.active_view === 'search' ? aiSearch.aiMeta.value : null"
              :sort-by="shell.currentStreamSortBy.value"
              :media-type="shell.currentStreamMediaType.value"
              :target-row-height="prefs.justified_target_row_height"
              :enable-tooltips="prefs.enable_animations_and_tooltips"
              :refresh-tick="refreshTick"
              :initial-scroll-top="shell.scrollPositions.value[shell.streamScrollKey(activeSearchTab)] || 0"
              :scroll-key="shell.streamScrollKey(activeSearchTab)"
              :paused="Boolean(detailContext)"
              :favorite-sync="actions.favoriteSync.value"
              @update:sort-by="shell.onUpdateStreamSortBy"
              @update:media-type="shell.onUpdateStreamMediaType"
              @update:target-row-height="shell.onUpdateRowHeight"
              @open-work-in-list="actions.onOpenWorkInList"
              @update-search-tab="navApi.onUpdateSearchTab" @remove-ai-group="aiSearch.removeAiGroup"
              @select-creator="navApi.onSelectCreator"
              @scroll-position-change="(top, key) => shell.saveScrollPos(key || shell.streamScrollKey(activeSearchTab), top)"
            />

            <TrashView
              v-else-if="ui.active_view === 'trash'"
              key="view-trash"
              :target-row-height="prefs.justified_target_row_height"
              :enable-tooltips="prefs.enable_animations_and_tooltips"
              :refresh-tick="refreshTick"
              :busy="actions.trashActionBusy.value"
              :initial-scroll-top="shell.scrollPositions.value['trash'] || 0"
              :paused="Boolean(detailContext)"
              @update:target-row-height="shell.onUpdateRowHeight"
              @open-work-in-list="actions.onOpenWorkInList"
              @restore-items="actions.onRestoreTrashItems"
              @request-purge-items="actions.onRequestPurgeTrashItems"
              @request-empty-trash="actions.onRequestEmptyTrash"
              @scroll-position-change="(top) => shell.saveScrollPos('trash', top)"
            />

            <ArtistFolderView
              v-else-if="ui.active_view === 'artist' && ui.active_creator_id && ui.active_creator_source"
              :key="`view-artist-${ui.active_creator_source}-${ui.active_creator_id}`"
              :creator-id="ui.active_creator_id"
              :creator-source="ui.active_creator_source"
              :plugin="plugins.find((p) => p.source === ui.active_creator_source) || null"
              :sort-by="ui.artist_sort_by || 'published_desc'"
              :media-type="ui.artist_media_type || 'all'"
              :target-row-height="prefs.justified_target_row_height"
              :enable-tooltips="prefs.enable_animations_and_tooltips"
              :refresh-tick="refreshTick"
              :initial-scroll-top="shell.scrollPositions.value[shell.artistScrollKey()] || 0"
              :scroll-key="shell.artistScrollKey()"
              :paused="Boolean(detailContext)"
              :favorite-sync="actions.favoriteSync.value"
              @update:sort-by="ui.artist_sort_by = $event; shell.schedulePersistUiState()"
              @update:media-type="ui.artist_media_type = $event; shell.schedulePersistUiState()"
              @update:target-row-height="shell.onUpdateRowHeight"
              @open-work-in-list="actions.onOpenWorkInList"
              @open-plugin-config="navApi.openPluginConfig"
              @open-settings="navApi.navigateTo('settings')"
              @notify="(msg, action) => shell.showToast(msg, action)"
              @scroll-position-change="(top, key) => shell.saveScrollPos(key || shell.artistScrollKey(), top)"
            />

            <WorkFolderView
              v-else-if="ui.active_view === 'work_folder' && ui.active_work_id && ui.active_work_source"
              :key="`view-work-folder-${ui.active_work_source}-${ui.active_work_id}-${activeWorkSeriesId || 0}`"
              :work-id="ui.active_work_id"
              :work-source="ui.active_work_source"
              :series-id="activeWorkSeriesId"
              :chapter-key="activeWorkChapterKey"
              :sort-by="ui.work_folder_sort_by || 'page_asc'"
              :target-row-height="prefs.justified_target_row_height"
              :enable-tooltips="prefs.enable_animations_and_tooltips"
              :refresh-tick="refreshTick"
              :initial-scroll-top="shell.scrollPositions.value[shell.workFolderScrollKey(activeWorkSeriesId)] || 0"
              :scroll-key="shell.workFolderScrollKey(activeWorkSeriesId)"
              :scroll-positions="shell.scrollPositions.value"
              :paused="Boolean(detailContext)"
              :auto-strip="Boolean(prefs.detail_strip_mode)"
              :can-go-back="navHist.navCursor.value > 0"
              :favorite-sync="actions.favoriteSync.value"
              @update:sort-by="ui.work_folder_sort_by = $event; shell.schedulePersistUiState()"
              @update:target-row-height="shell.onUpdateRowHeight"
              @select-chapter="navApi.onSelectWorkChapter"
              @go-back="navApi.onBackFromWorkFolder"
              @not-found="navApi.onLeaveWorkFolder"
              @select-creator="navApi.onSelectCreator" @open-work-in-list="actions.onOpenWorkInList" @search-tag="onDirectSearchTag" @scroll-position-change="(top, key) => shell.saveScrollPos(key || shell.workFolderScrollKey(activeWorkSeriesId), top)"
            />
            <AiFailedWorksView v-else-if="ui.active_view === 'ai_failed'" key="view-ai-failed" :target-row-height="prefs.justified_target_row_height" :enable-tooltips="prefs.enable_animations_and_tooltips" :refresh-tick="refreshTick" :initial-scroll-top="shell.scrollPositions.value['ai_failed'] || 0" :paused="Boolean(detailContext)" :favorite-sync="actions.favoriteSync.value" @go-back="navApi.onBackFromWorkFolder" @open-work-in-list="actions.onOpenWorkInList" @scroll-position-change="(top, key) => shell.saveScrollPos(key || 'ai_failed', top)" />

            <CatsGlobalConfigView
              v-else-if="ui.active_view === 'cats_global'"
              key="view-cats-global"
              :plugins="orderedPlugins"
              :plugins-global="pluginsGlobal"
              :active-page-id="activeCatsGlobalPageId"
              :cdp-hub-status="cdpHubStatus"
              @update:active-page-id="navApi.onSelectCatsGlobalPage"
              @update:cdp-hub-status="cdpHubStatus = $event"
              @update-plugins-global="shell.onUpdatePluginsGlobal"
              @select-plugin="navApi.onSelectPlugin"
              @notify="shell.showToast"
            />

            <CatsWorkspaceView
              v-else-if="ui.active_view === 'cat' && activePlugin"
              :key="`view-cat-${activePlugin.id}`"
              :plugin="activePlugin"
              :plugins-global="pluginsGlobal"
              :active-page-id="activePluginPageId"
              :scroll-positions="shell.scrollPositions.value"
              :refresh-tick="refreshTick"
              @update:active-page-id="navApi.onSelectPluginPage"
              @scroll-position-change="(top, key) => shell.saveScrollPos(key, top)"
              @plugin-updated="navApi.onPluginUpdated"
              @refresh-plugins="navApi.refreshPluginsList"
              @select-creator="navApi.onSelectCreator"
              @notify="shell.showToast"
            />

            <HunterSessionView
              v-else-if="ui.active_view === 'hunter_session' && hunter.activeHunterSession.value"
              :key="`view-hunter-${hunter.activeHunterSession.value.id}`"
              :session="hunter.activeHunterSession.value"
              :latest-chat-delta="hunter.latestHuntChatDelta.value"
              :latest-candidate="hunter.latestHuntCandidate.value"
              :auto-focus-input="hunter.autoFocusHunterSessionId.value === hunter.activeHunterSession.value.id"
              @input-focused="hunter.autoFocusHunterSessionId.value = null"
              @session-updated="hunter.onHuntSessionUpdated($event)"
              @delete-session="hunter.onDeleteHunterSession"
              @notify="shell.showToast"
            />

            <SettingsView
              v-else-if="ui.active_view === 'settings'"
              key="view-settings"
              :settings="settings"
              :theme-api="themeApi"
              :summary="summary"
              :cache-stats="cacheStats"
              :plugins="plugins"
              :scanning="scanning"
              :update-status="updateStatus"
              :checking-update="actions.checkingUpdate.value"
              :applying-update="actions.applyingUpdate.value"
              @update-pref="shell.onUpdatePref"
              @trigger-scan="actions.onTriggerScan"
              @check-update="actions.onCheckUpdate"
              @apply-update="actions.onRequestApplyUpdate"
              @select-creator="navApi.onSelectCreator"
              @open-failed-works-folder="navApi.onOpenAiFailedFolder"
              @reset-settings="onResetAllSettings"
              @notify="shell.showToast"
            />
          </Transition>
        </div>

        <Transition v-if="ready" :name="prefs.enable_animations_and_tooltips ? 'pane-fade' : ''">
          <div v-if="detailContext" key="inpane-detail" class="inpane-detail-layer">
            <DetailView
              :context="detailContext"
              :zoom="detailZoom"
              :strip-pref="Boolean(prefs.detail_strip_mode)"
              @update:zoom="detailZoom = $event"
              @toggle-strip="onToggleDetailStrip"
              @switch-chapter="onDetailSwitchChapter"
              @notify="shell.showToast"
              @close-detail="actions.onCloseDetail"
              @change-index="actions.onChangeDetailIndex"
              @change-media-index="actions.onChangeDetailMediaIndex"
              @search-tag="onDirectSearchTag"
              @select-creator="navApi.onSelectCreator"
            />
          </div>
        </Transition>
      </main>
    </div>
    </template>

    <AppModalsHost
      :pending-trash-empty="actions.pendingTrashEmpty.value"
      :pending-move-favorite="actions.pendingMoveFavorite.value"
      :move-favorite-folders="actions.moveFavoriteFolders.value"
      :move-favorite-loading="actions.moveFavoriteLoading.value"
      :move-favorite-busy="actions.moveFavoriteBusy.value"
      :pending-update-confirm="actions.pendingUpdateConfirm.value"
      :update-status="updateStatus"
      @cancel-trash-empty="actions.pendingTrashEmpty.value = false"
      @confirm-trash-empty="actions.executeEmptyTrash(false)"
      @cancel-move-favorite="actions.cancelMoveFavorite"
      @select-move-favorite="actions.executeMoveFavorite"
      @cancel-update="actions.pendingUpdateConfirm.value = false"
      @confirm-update="actions.executeApplyUpdate"
    />

    <Transition name="pane-fade">
      <div v-if="shell.toastMessage.value" class="toast-pill" :class="{ 'has-action': Boolean(shell.toastAction.value) }">
        <span>{{ shell.toastMessage.value }}</span>
        <button
          v-if="shell.toastAction.value"
          type="button"
          class="toast-action-btn"
          @click="shell.toastAction.value.onClick(); shell.clearToast()"
        >
          {{ shell.toastAction.value.label }}
        </button>
      </div>
    </Transition>
    <WinTooltipHost />
  </div>
</template>
