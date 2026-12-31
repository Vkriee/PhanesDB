<!-- @role: 沉浸空间新版 UI 总装配壳层（壁纸、顶栏、舞台、导图与常驻底栏） -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, provide, ref, watch } from 'vue'
import { postHostMessage } from '../../api'
import { DOCK_BOTTOM_MARGIN_PX, DOCK_DETAIL_SAFE_BOTTOM_PX, DOCK_PEEK_VISIBLE_PX, DOCK_REVEAL_HOTZONE_PX,
  computeDockHiddenOffsetPx, createDockAutoHideController, isPointerInDockRevealHotzone,
  type DockInteractionSnapshot } from '../../composables/spatial/searchDockAutoHide'
import type { FolderExpandRect } from '../../composables/spatial/folderExpandTransition'
import { DOCKED_RAIL_STAGE_PAD_LEFT, normalizeMindMapPanelHeight, resolveLibraryScrimState } from '../../composables/spatial/mindMapTreeCore'
import { CLUSTER_FOLDER_PICKER_SOURCE, DEFAULT_FOLDER_PICKER_SOURCE } from '../../composables/spatial/spatialStageState'
import { DEFAULT_WALLPAPER_DIM } from '../../composables/spatial/topBarScrim'
import { DEFAULT_HOME_FAVORITES_EDGE_SPAN, DEFAULT_HOME_FAVORITES_OPACITY } from '../../composables/spatial/wallpaperPrefs'
import { resolveFolderSortFromGallerySort } from '../../composables/spatial/folderClusterGalleryHelpers'
import { resetFolderClusterGallerySession } from '../../composables/spatial/useFolderClusterGallery'
import { useSpatialStageState } from '../../composables/spatial/useSpatialStageState'
import { SPATIAL_RAIL_UPDATE_KEY } from '../../composables/spatial/spatialDensity'
import { normalizeSpatialRailPrefs, SPATIAL_RAIL_PREFS_KEY } from '../../composables/spatial/useSpatialRailLayout'
import type { SpatialSettingsSectionId } from '../../composables/spatial/settingsNavCore'
import { buildSearchScrollKey, type SearchResultTab } from '../../composables/search/searchResultTabs'
import type { AiSearchMeta } from '../../composables/useAiTagSearch'
import type { ToastAction } from '../../composables/useAppShellState'
import type { WorkChapterGroup, WorkFolderSortBy } from '../../composables/useWorkFolderLoader'
import type {
  AppSettings, ArtistMediaFilter, CreatorItem, DetailContext, FavoriteSyncEvent,
  NlTagGroup, PluginItem, SummaryCounts, UpdateStatus, WallpaperPreferences, WorkItem,
} from '../../types'
import SpatialFolderClusterStage from './SpatialFolderClusterStage.vue'
import SpatialFolderStage from './SpatialFolderStage.vue'
import SpatialHomeStage from './SpatialHomeStage.vue'
import SpatialMindMapTree from './SpatialMindMapTree.vue'
import SpatialSearchDock from './SpatialSearchDock.vue'
import SpatialTopBar from './SpatialTopBar.vue'
import SpatialWallpaperLayer from './SpatialWallpaperLayer.vue'

const DEFAULT_WALLPAPER: WallpaperPreferences = { enabled: true, mode: 'aurora', media_path: '', media_kind: 'image',
  dim_opacity: DEFAULT_WALLPAPER_DIM, blur_px: 0, playback_rate: 1.0, muted: true, pause_when_hidden: true,
  home_favorites_opacity: DEFAULT_HOME_FAVORITES_OPACITY, home_favorites_edges: [],
  home_favorites_edge_span: DEFAULT_HOME_FAVORITES_EDGE_SPAN }

const props = withDefaults(
  defineProps<{
    ready: boolean; settings: AppSettings; summary: SummaryCounts
    creatorsTree: Record<string, CreatorItem[]>; plugins: PluginItem[]; refreshTick: number
    updateStatus?: UpdateStatus | null; canGoBack: boolean; canGoForward?: boolean
    activeWorkChapterKey?: string | null; activeWorkSeriesId?: number | null; detailContext?: DetailContext | null
    searchInput: string; committedSearch: string; committedSearchAuthor: string; activeSearchTab?: SearchResultTab
    aiMode: boolean; aiLoading: boolean; aiGroups: NlTagGroup[]; aiRawQuery: string
    aiPendingQuery?: string; aiError?: string; aiMeta?: AiSearchMeta | null
    currentStreamSortBy: string; currentStreamMediaType: 'all' | 'image' | 'video'
    streamScrollKey?: string; scrollPositions: Record<string, number>; favoriteSync?: FavoriteSyncEvent | null
    wallpaperPaused?: boolean; wallpaperPopoverOpen?: boolean
    trashOpen?: boolean; settingsOpen?: boolean; overlayOpen?: boolean; anyHunterRunning?: boolean
  }>(),
  { updateStatus: null, canGoForward: false, activeWorkChapterKey: null, activeWorkSeriesId: null, detailContext: null,
    aiPendingQuery: '', aiError: '', aiMeta: null, streamScrollKey: '', favoriteSync: null, activeSearchTab: 'works',
    wallpaperPaused: false, wallpaperPopoverOpen: false, trashOpen: false, settingsOpen: false, overlayOpen: false,
    anyHunterRunning: false },
)

const emit = defineEmits<{
  (e: 'goBack'): void
  (e: 'goForward'): void
  (e: 'selectFavorites'): void
  (e: 'openFavoritesFolder'): void
  (e: 'toggleWallpaperPopover'): void
  (e: 'openTrash'): void
  (e: 'closeTrash'): void
  (e: 'closeDetailForLibrary'): void
  (e: 'newWindow'): void
  (e: 'openSettings', section?: SpatialSettingsSectionId): void
  (e: 'openModelSettings'): void
  (e: 'updateNlSearchConfig', patch: { model?: string; reasoning_effort?: string }): void
  (e: 'applyUpdate'): void
  (e: 'selectRunningPlugin', pluginId: string): void
  (e: 'update:searchInput', val: string): void
  (e: 'submitSearch', val: string, mediaType?: 'all' | 'image' | 'video', source?: string): void
  (e: 'searchAuthor', handle: string, displayLabel: string, source?: string): void
  (e: 'updateSearchTab', tab: SearchResultTab): void
  (e: 'clearSearch'): void
  (e: 'toggleAiMode'): void
  (e: 'removeAiGroup', index: number): void
  (e: 'update:streamSortBy', val: string): void
  (e: 'update:streamMediaType', val: 'all' | 'image' | 'video'): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'selectAuthorFolder', handle: string, label: string, source: string): void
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
  (e: 'scrollPositionChange', left: number, key?: string): void
  (e: 'update:artistSortBy', val: string): void
  (e: 'update:artistMediaType', val: ArtistMediaFilter): void
  (e: 'update:workFolderSortBy', val: WorkFolderSortBy): void
  (e: 'update:targetRowHeight', val: number): void
  (e: 'selectChapter', chapterKey: string | null, replaceHistory?: boolean): void
  (e: 'backFromWorkFolder'): void
  (e: 'leaveWorkFolder'): void
  (e: 'openPluginConfig', pluginId: string): void
  (e: 'searchTag', tag: string): void
  (e: 'updatePref', key: keyof AppSettings['preferences'], value: any): void
  (e: 'notify', msg: string, action?: ToastAction): void
}>()

const sourceFilter = ref('')
const dockWrapRef = ref<HTMLElement | null>(null)
const dockShellHeightPx = ref(84)
const dockAutoHidden = ref(false)
let dockResizeObserver: ResizeObserver | null = null
const dockAutoHideCtrl = createDockAutoHideController({
  onChange: (state) => { dockAutoHidden.value = state.autoHidden } })

const ui = computed(() => props.settings.ui_state)
const prefs = computed(() => props.settings.preferences)
const pluginsGlobal = computed(() => props.settings.plugins_global)
const railPrefs = computed(() => normalizeSpatialRailPrefs(prefs.value?.spatial_rail))
const mindMapPanelHeight = computed(() => normalizeMindMapPanelHeight(prefs.value?.mind_map_panel_height))
provide(SPATIAL_RAIL_PREFS_KEY, railPrefs)
provide(SPATIAL_RAIL_UPDATE_KEY, (next) => emit('updatePref', 'spatial_rail', next))

const resolvedWallpaper = computed<WallpaperPreferences>(() => {
  const raw = prefs.value?.wallpaper
  return raw ? { ...DEFAULT_WALLPAPER, ...raw } : DEFAULT_WALLPAPER
})

const homeMode = computed<'favorites' | 'search'>(() => ui.value.active_view === 'search' ? 'search' : 'favorites')
const isFavoritesFolder = computed(() => ui.value.active_view === 'favorites_folder')

const safeStreamMediaType = computed<'all' | 'image' | 'video'>(() =>
  props.currentStreamMediaType === 'image' || props.currentStreamMediaType === 'video'
    ? props.currentStreamMediaType
    : 'all',
)

const resolvedStreamScrollKey = computed(() => {
  if (props.streamScrollKey) return props.streamScrollKey
  if (homeMode.value === 'favorites') return 'favorites'
  return buildSearchScrollKey(props.activeSearchTab, props.committedSearchAuthor || props.committedSearch)
})

const folderScrollKey = computed(() => {
  if (ui.value.active_view === 'favorites_folder') return 'favorites_folder'
  if (ui.value.active_view === 'ai_failed') return 'ai_failed'
  if (ui.value.active_view === 'work_folder') {
    const base = `work_folder:${ui.value.active_work_source || ''}:${ui.value.active_work_id || 0}`
    return props.activeWorkSeriesId && props.activeWorkSeriesId > 0 ? `${base}:s${props.activeWorkSeriesId}` : base
  }
  if (ui.value.active_view === 'artist' && (!ui.value.active_creator_id || ui.value.active_creator_id <= 0) && ui.value.active_author_handle) {
    return `artist:${ui.value.active_creator_source || ''}:author:${ui.value.active_author_handle.toLowerCase()}`
  }
  return `artist:${ui.value.active_creator_source || ''}:${ui.value.active_creator_id || 0}`
})

const folderWorkSortBy = computed<WorkFolderSortBy>(() => ui.value.work_folder_sort_by || 'page_asc')

const activeArtistPlugin = computed<PluginItem | null>(() => {
  const src = ui.value.active_creator_source
  if (!src) return null
  return props.plugins.find((p) => p.source === src) ?? null
})

const isDetailOpen = computed(() => Boolean(props.detailContext))
const dockAutoHideActive = computed(() => dockAutoHidden.value)
const dockHiddenOffsetPx = computed(() => computeDockHiddenOffsetPx(
  dockShellHeightPx.value || dockWrapRef.value?.getBoundingClientRect().height || 0,
  { bottomOffsetPx: DOCK_BOTTOM_MARGIN_PX, peekPx: DOCK_PEEK_VISIBLE_PX }))
const shellStyle = computed(() => ({ '--spatial-dock-safe-bottom': `${DOCK_DETAIL_SAFE_BOTTOM_PX}px`,
  '--spatial-detail-safe-bottom': `${DOCK_DETAIL_SAFE_BOTTOM_PX}px`,
  '--spatial-dock-offset-y': `${dockAutoHideActive.value ? dockHiddenOffsetPx.value : 0}px`,
  '--spatial-library-scrim-opacity': String(libraryScrim.value.opacity),
  '--spatial-dock-scrim-width': `${DOCKED_RAIL_STAGE_PAD_LEFT.regular}px` }))

const wallpaperEffectivePaused = computed(() => Boolean(props.wallpaperPaused || isDetailOpen.value))

const {
  libraryOpen, isMindMapStage, isClusterStage, activePickerSource, folderReturnPickerSource, canGoBackToPicker,
  canForwardToPicker, pendingLibrarySource, pendingFolderExpand, stageView, homeStageVisible, homeStageActive,
  isFolderStage, folderPaused, clusterPaused, trashPaused, showOrbs, closeLibrary: onCloseLibrary,
  closeLibraryForBack, consumeForwardToPicker, syncNavCursor, onNavBranchTruncated, openFolderPicker,
  recordFolderPickerEntry, toggleLibrary: onToggleMindMap, resolveBack, consumeReturnToPicker, prepareForward,
  openPluginLibrary: onOpenPluginFromRail, triggerFolderExpand, consumeFolderExpand: onFolderExpandConsumed,
  captureSpatialSnapshot, applySpatialSnapshot, resetForNavigation, clearFolderExpand,
} = useSpatialStageState({ activeView: computed(() => ui.value.active_view),
  activeCreatorId: computed(() => ui.value.active_creator_id),
  activeCreatorSource: computed(() => ui.value.active_creator_source),
  activeAuthorHandle: computed(() => ui.value.active_author_handle),
  activeWorkId: computed(() => ui.value.active_work_id), activeWorkSource: computed(() => ui.value.active_work_source),
  activeWorkSeriesId: computed(() => props.activeWorkSeriesId),
  activeWorkChapterKey: computed(() => props.activeWorkChapterKey),
  committedSearch: computed(() => props.committedSearch),
  committedSearchAuthor: computed(() => props.committedSearchAuthor), detailOpen: isDetailOpen,
  trashOpen: computed(() => Boolean(props.trashOpen)), wallpaperPaused: computed(() => Boolean(props.wallpaperPaused)),
  onCloseTrash: () => emit('closeTrash'), onCloseDetail: () => emit('closeDetailForLibrary'),
  onGoHome: () => onGoHome() })

const libraryScrim = computed(() => resolveLibraryScrimState({
  ready: props.ready, isMindMapStage: isMindMapStage.value, isFolderStage: isFolderStage.value,
  isDetailOpen: isDetailOpen.value, trashOpen: isMindMapStage.value ? false : Boolean(props.trashOpen), scrimOpacity: prefs.value?.mind_map_scrim_opacity,
}))
const stageTransitionName = computed(() =>
  !prefs.value.enable_animations_and_tooltips || (stageView.value === 'folder' && Boolean(pendingFolderExpand.value))
    ? ''
    : 'spatial-stage-fade',
)

function onToggleGroups(): void { onToggleMindMap(DEFAULT_FOLDER_PICKER_SOURCE) }
function onToggleCluster(): void { onToggleMindMap(CLUSTER_FOLDER_PICKER_SOURCE) }
function onToggleFavoritesFolder(): void {
  if (isFavoritesFolder.value && !props.trashOpen && !isClusterStage.value && !isMindMapStage.value) {
    onGoHome()
    return
  }
  resetForNavigation()
  if (props.trashOpen) emit('closeTrash')
  emit('openFavoritesFolder')
}
function onFolderStageBack(): void {
  if (isFavoritesFolder.value) {
    onGoBack()
    return
  }
  emit('backFromWorkFolder')
}

function onWallpaperMediaError(): void { emit('notify', '动态壁纸加载失败，已自动回退至内置极光') }

function onGoHome(): void {
  resetForNavigation()
  sourceFilter.value = ''
  if (props.trashOpen) emit('closeTrash')
  emit('selectFavorites')
}

function onGoBack(): void {
  const action = resolveBack()
  if (action === 'close_trash') { emit('goBack'); return }
  if (action === 'close_library') { closeLibraryForBack(); return }
  clearFolderExpand()
  emit('goBack')
}

function onGoForward(): void {
  if (!props.trashOpen && consumeForwardToPicker()) return
  prepareForward()
  emit('goForward')
}

function onMindMapSelectCreator(creatorId: number, source: string, originRect?: FolderExpandRect | null): void {
  triggerFolderExpand(originRect, creatorId, source)
  emit('selectCreator', creatorId, source)
}

function onClusterSelectCreator(creatorId: number, source: string, originRect?: FolderExpandRect | null): void {
  const mappedSort = resolveFolderSortFromGallerySort(ui.value.gallery_sort_by)
  if (mappedSort && ui.value.artist_sort_by !== mappedSort) {
    emit('update:artistSortBy', mappedSort)
  }
  triggerFolderExpand(originRect, creatorId, source, CLUSTER_FOLDER_PICKER_SOURCE)
  emit('selectCreator', creatorId, source)
}

function onDockSelectCreator(creatorId: number, source: string): void {
  resetForNavigation({ preserveFolderEntryStack: true })
  if (props.trashOpen) emit('closeTrash')
  emit('selectCreator', creatorId, source)
}

function onDockSelectAuthorFolder(handle: string, label: string, source: string): void {
  resetForNavigation({ preserveFolderEntryStack: true })
  if (props.trashOpen) emit('closeTrash')
  emit('selectAuthorFolder', handle, label, source)
}

function onDockSubmitSearch(val: string, mt?: 'all' | 'image' | 'video', src?: string): void {
  resetForNavigation({ preserveFolderEntryStack: true })
  if (props.trashOpen) emit('closeTrash')
  emit('submitSearch', val, mt, src)
}

function onDockSearchAuthor(handle: string, label: string): void {
  resetForNavigation({ preserveFolderEntryStack: true })
  if (props.trashOpen) emit('closeTrash')
  emit('searchAuthor', handle, label, sourceFilter.value)
}

function onDockInteractionChange(snapshot: DockInteractionSnapshot): void { dockAutoHideCtrl.setInteraction(snapshot) }
function onDockOutsideDismiss(): void { dockAutoHideCtrl.dismissOutside() }
function onGlobalPointerMove(ev: PointerEvent): void {
  dockAutoHideCtrl.setPointerInHotzone(isPointerInDockRevealHotzone(ev.clientY, window.innerHeight, DOCK_REVEAL_HOTZONE_PX))
}
function clearDockHotzone(): void { dockAutoHideCtrl.setPointerInHotzone(false) }

function updateDockShellHeight(): void {
  const shellH = dockWrapRef.value?.querySelector<HTMLElement>('.ssd-shell')?.getBoundingClientRect().height ?? 0
  if (shellH > 0) dockShellHeightPx.value = shellH
}

watch(() => props.aiLoading, (busy) => dockAutoHideCtrl.setAiBusy(busy))
watch(() => Boolean(props.overlayOpen), (open) => dockAutoHideCtrl.setOverlayOpen(open))

onMounted(() => {
  postHostMessage('lock_maximized:1')
  updateDockShellHeight()
  dockAutoHideCtrl.setAiBusy(props.aiLoading)
  dockAutoHideCtrl.setOverlayOpen(Boolean(props.overlayOpen))
  // 全视图默认下沉：状态机的 detailOpen 开关在此恒为 true（语义即“启用自动下沉”）
  dockAutoHideCtrl.setDetailOpen(true)
  window.addEventListener('pointermove', onGlobalPointerMove, { passive: true })
  window.addEventListener('blur', clearDockHotzone)
  document.documentElement.addEventListener('mouseleave', clearDockHotzone)
  if (typeof ResizeObserver !== 'undefined' && dockWrapRef.value) {
    dockResizeObserver = new ResizeObserver(() => { updateDockShellHeight() })
    dockResizeObserver.observe(dockWrapRef.value)
  }
})

onBeforeUnmount(() => {
  postHostMessage('lock_maximized:0')
  dockAutoHideCtrl.dispose()
  window.removeEventListener('pointermove', onGlobalPointerMove)
  window.removeEventListener('blur', clearDockHotzone)
  document.documentElement.removeEventListener('mouseleave', clearDockHotzone)
  dockResizeObserver?.disconnect()
  dockResizeObserver = null
})

function resetToHome(): void {
  resetForNavigation()
  sourceFilter.value = ''
  resetFolderClusterGallerySession()
}

defineExpose({ stageView, homeStageVisible, homeStageActive, activePickerSource, folderReturnPickerSource,
  canGoBackToPicker, resolveBack, consumeReturnToPicker, prepareForward, openFolderPicker, recordFolderPickerEntry,
  captureSpatialSnapshot, applySpatialSnapshot, closeLibrary: onCloseLibrary, closeLibraryForBack,
  consumeForwardToPicker, syncNavCursor, onNavBranchTruncated, resetToHome })
</script>

<template>
  <div class="spatial-shell" :class="{ 'is-detail-open': isDetailOpen }" :style="shellStyle">
    <!-- L0：沉浸动态壁纸与极光背景层 -->
    <SpatialWallpaperLayer :wallpaper="resolvedWallpaper" :enable-animations="prefs.enable_animations_and_tooltips"
      :paused="wallpaperEffectivePaused" :suppress-scrim="isDetailOpen" @media-error="onWallpaperMediaError" />

    <!-- L0.5：左侧分组纯暗度蒙版（无模糊；分组展开态与文件夹停靠态共用，随设置项调节） -->
    <Transition :name="prefs.enable_animations_and_tooltips ? 'spatial-detail-fade' : ''">
      <div v-if="libraryScrim.visible" class="spatial-library-scrim" :class="{ 'is-docked': libraryScrim.variant === 'docked', 'is-transparent': libraryScrim.opacity <= 0 }" aria-hidden="true" />
    </Transition>
    <div v-if="libraryScrim.blankDismissVisible" class="spatial-library-blank-hit" aria-hidden="true" @click="onCloseLibrary" />

    <!-- L3：极简顶栏 -->
    <div class="spatial-topbar-wrap" :class="{ 'is-detail-open': isDetailOpen, 'is-no-motion': !prefs.enable_animations_and_tooltips }">
      <SpatialTopBar :can-go-back="canGoBack || Boolean(trashOpen) || libraryOpen || canGoBackToPicker"
        :can-go-forward="Boolean(canGoForward) || (!trashOpen && canForwardToPicker)" :mind-map-open="isMindMapStage"
        :cluster-open="isClusterStage" :favorites-folder-open="isFavoritesFolder"
        :in-folder-mode="stageView === 'folder'"
        :active-folder-origin="folderReturnPickerSource" :detail-open="isDetailOpen"
        :wallpaper-popover-open="Boolean(wallpaperPopoverOpen)" :trash-open="Boolean(trashOpen)"
        :trash-count="summary.trash_count || 0" :settings-open="Boolean(settingsOpen)" :update-status="updateStatus"
        :plugins="plugins" :any-hunter-running="anyHunterRunning"
        :enable-animations="prefs.enable_animations_and_tooltips" @go-home="onGoHome" @go-back="onGoBack"
        @go-forward="onGoForward" @toggle-mind-map="onToggleGroups" @toggle-cluster="onToggleCluster"
        @toggle-favorites-folder="onToggleFavoritesFolder"
        @toggle-wallpaper-popover="emit('toggleWallpaperPopover')" @open-trash="emit('openTrash')"
        @new-window="emit('newWindow')" @open-settings="emit('openSettings')" @apply-update="emit('applyUpdate')"
        @select-running-plugin="emit('selectRunningPlugin', $event)" />
    </div>

    <!-- L1：中央主舞台（主页 / 分组 / 图库聚簇 / 文件夹直接切换，无浮层遮罩） -->
    <main class="spatial-stage"
      :class="{ 'is-folder': isFolderStage || Boolean(trashOpen), 'is-library': isMindMapStage, 'is-cluster': isClusterStage, 'is-detail-open': isDetailOpen, 'is-no-motion': !prefs.enable_animations_and_tooltips }"
      :inert="isDetailOpen" :aria-hidden="isDetailOpen || undefined">
      <Transition :name="stageTransitionName" :mode="stageTransitionName ? 'out-in' : undefined">
      <div v-if="ready && trashOpen" key="stage-trash" class="spatial-stage-pane">
        <slot name="trash" :stage-paused="trashPaused" />
      </div>

      <div v-else-if="ready && stageView === 'home'" key="stage-home" class="spatial-stage-pane">
        <SpatialHomeStage :mode="homeMode" :search-query="homeMode === 'search' ? committedSearch : ''"
          :author-handle="homeMode === 'search' ? committedSearchAuthor : ''" :active-search-tab="activeSearchTab"
          :source-filter="sourceFilter" :sort-by="currentStreamSortBy" :media-type="safeStreamMediaType"
          :target-row-height="prefs.justified_target_row_height" :rail-prefs="railPrefs"
          :favorites-img-opacity="resolvedWallpaper.home_favorites_opacity"
          :favorites-edges="resolvedWallpaper.home_favorites_edges"
          :favorites-edge-span="resolvedWallpaper.home_favorites_edge_span"
          :enable-animations="prefs.enable_animations_and_tooltips"
          :enable-tooltips="prefs.enable_animations_and_tooltips" :refresh-tick="refreshTick"
          :initial-scroll-left="scrollPositions[resolvedStreamScrollKey] || 0" :scroll-key="resolvedStreamScrollKey"
          :paused="!homeStageActive" :favorite-sync="favoriteSync" :ai-groups="homeMode === 'search' ? aiGroups : []"
          :ai-raw-query="homeMode === 'search' ? aiRawQuery : ''" :ai-loading="homeMode === 'search' && aiLoading"
          :ai-pending-query="homeMode === 'search' ? aiPendingQuery : ''"
          :ai-error="homeMode === 'search' ? aiError : ''" :ai-meta="homeMode === 'search' ? aiMeta : null"
          :plugins="plugins" @select-creator="onDockSelectCreator"
          @select-author="onDockSelectAuthorFolder" @update-search-tab="emit('updateSearchTab', $event)"
          @update:sort-by="emit('update:streamSortBy', $event)"
          @update:media-type="emit('update:streamMediaType', $event)"
          @open-work-in-list="emit('openWorkInList', $event)"
          @scroll-position-change="(left, key) => emit('scrollPositionChange', left, key)"
          @remove-ai-group="emit('removeAiGroup', $event)" @open-mind-map="onToggleGroups" />
      </div>

      <div v-else-if="ready && stageView === 'library'" key="stage-library" class="spatial-stage-pane">
        <SpatialFolderClusterStage :creators-tree="creatorsTree" :plugins="plugins" :refresh-tick="refreshTick"
          :enable-animations="prefs.enable_animations_and_tooltips" :paused="clusterPaused"
          :zoom="prefs.folder_cluster_zoom" :wide-canvas="Boolean(prefs.folder_cluster_wide_canvas)"
          @update-zoom="(val) => emit('updatePref', 'folder_cluster_zoom', val)"
          @select-creator="onClusterSelectCreator" @close="onCloseLibrary" />
      </div>

      <div v-else-if="ready && stageView === 'folder'" key="stage-folder" class="spatial-stage-pane">
        <SpatialMindMapTree v-if="!isMindMapStage" mode="docked" :creators-tree="creatorsTree" :plugins="plugins"
          :active-creator-id="ui.active_creator_id" :active-creator-source="ui.active_creator_source" :summary="summary"
          :panel-height="mindMapPanelHeight" @open-plugin="onOpenPluginFromRail"
          @select-creator="onMindMapSelectCreator" @close="onCloseLibrary" />

        <SpatialFolderStage
          :kind="ui.active_view === 'work_folder' ? 'work_folder' : ui.active_view === 'ai_failed' ? 'ai_failed' : ui.active_view === 'favorites_folder' ? 'favorites' : 'artist'"
          :creator-id="ui.active_creator_id" :creator-source="ui.active_creator_source"
          :author-handle="ui.active_author_handle" :author-label="ui.active_author_label" :plugin="activeArtistPlugin"
          :work-id="ui.active_work_id ?? null" :work-source="ui.active_work_source" :series-id="activeWorkSeriesId"
          :chapter-key="activeWorkChapterKey" :artist-sort-by="ui.artist_sort_by" :media-type="ui.artist_media_type"
          :favorites-sort-by="currentStreamSortBy" :favorites-media-type="safeStreamMediaType"
          :work-folder-sort-by="folderWorkSortBy" :target-row-height="prefs.justified_target_row_height"
          :enable-tooltips="prefs.enable_animations_and_tooltips"
          :enable-animations="prefs.enable_animations_and_tooltips" :expand-transition="pendingFolderExpand"
          :refresh-tick="refreshTick" :initial-scroll-left="scrollPositions[folderScrollKey] || 0"
          :scroll-key="folderScrollKey" :scroll-positions="scrollPositions" :paused="folderPaused"
          :can-go-back="canGoBack || canGoBackToPicker" :auto-strip="prefs.detail_strip_mode"
          :favorite-sync="favoriteSync" @expand-transition-consumed="onFolderExpandConsumed"
          @update:artist-sort-by="emit('update:artistSortBy', $event)"
          @update:media-type="emit('update:artistMediaType', $event)"
          @update:favorites-sort-by="emit('update:streamSortBy', $event)"
          @update:favorites-media-type="emit('update:streamMediaType', $event)"
          @update:work-folder-sort-by="emit('update:workFolderSortBy', $event)"
          @update:target-row-height="emit('update:targetRowHeight', $event)"
          @select-chapter="(key, replace) => emit('selectChapter', key, replace)" @go-back="onFolderStageBack"
          @not-found="emit('leaveWorkFolder')" @select-creator="onMindMapSelectCreator"
          @open-work-in-list="emit('openWorkInList', $event)" @open-plugin-config="emit('openPluginConfig', $event)"
          @open-settings="(sec) => emit('openSettings', sec)" @search-tag="emit('searchTag', $event)"
          @notify="(msg, action) => emit('notify', msg, action)"
          @scroll-position-change="(left, key) => emit('scrollPositionChange', left, key)" />
      </div>
      </Transition>
    </main>

    <!-- L2.2：分组导图浮层（叠在当前舞台上方，保留底层 DOM 与滚动位置） -->
    <Transition :name="prefs.enable_animations_and_tooltips ? 'spatial-slide-left' : ''">
      <div v-if="ready && isMindMapStage && !isDetailOpen" class="spatial-mindmap-overlay">
        <SpatialMindMapTree mode="expanded" :creators-tree="creatorsTree" :plugins="plugins" :active-creator-id="ui.active_creator_id" :active-creator-source="ui.active_creator_source" :preferred-source="pendingLibrarySource" :summary="summary" :panel-height="mindMapPanelHeight" @select-creator="onMindMapSelectCreator" @close="onCloseLibrary" />
      </div>
    </Transition>

    <!-- L2：插件悬浮球挂载槽位 -->
    <div class="spatial-orbs-slot" :class="{ 'is-detail-open': isDetailOpen, 'is-no-motion': !prefs.enable_animations_and_tooltips }" :inert="isDetailOpen" :aria-hidden="isDetailOpen || undefined">
      <slot name="plugin-orbs" :visible="showOrbs" />
    </div>

    <!-- L3.5：大图详情与条漫视图共用单层半透明遮罩与 2px 背景模糊层（直透壁纸背景，无子节点） -->
    <Transition :name="prefs.enable_animations_and_tooltips ? 'spatial-detail-fade' : ''">
      <div v-if="isDetailOpen" class="spatial-detail-backdrop" aria-hidden="true" />
    </Transition>

    <!-- L4：大图详情挂载槽位（严格介于顶栏与底栏之间） -->
    <div class="spatial-detail-slot" :class="{ 'is-open': isDetailOpen }">
      <slot name="detail" :mind-map-open="libraryOpen" :stage-view="stageView" :home-stage-visible="homeStageVisible"
        :home-stage-active="homeStageActive" />
    </div>

    <!-- L3：全场景常驻底部检索输入坞 -->
    <div ref="dockWrapRef" class="spatial-dock-wrap" :class="{ 'is-detail-open': isDetailOpen, 'is-auto-hidden': dockAutoHideActive, 'is-no-motion': !prefs.enable_animations_and_tooltips }">
      <SpatialSearchDock :search-query="searchInput" :ai-mode="aiMode" :ai-loading="aiLoading" :plugins="plugins"
        :plugins-global="pluginsGlobal" :source-filter="sourceFilter" :media-type="safeStreamMediaType"
        :compact="isFolderStage || Boolean(trashOpen) || isDetailOpen" :detail-open="isDetailOpen"
        :auto-hidden="dockAutoHideActive" :enable-animations="prefs.enable_animations_and_tooltips"
        :shortcut-disabled="Boolean(overlayOpen)" :hide-model-switcher="Boolean(prefs.hide_search_dock_model_switcher)"
        @update:search-query="emit('update:searchInput', $event)" @submit-search="onDockSubmitSearch"
        @search-author="onDockSearchAuthor" @select-creator="onDockSelectCreator" @clear-search="emit('clearSearch')"
        @toggle-ai-mode="emit('toggleAiMode')" @open-model-settings="emit('openModelSettings')"
        @update-nl-search-config="emit('updateNlSearchConfig', $event)" @update:source-filter="sourceFilter = $event"
        @update:media-type="emit('update:streamMediaType', $event)" @interaction-change="onDockInteractionChange"
        @outside-dismiss="onDockOutsideDismiss" />
    </div>

    <!-- L4：模态与浮层统一挂载槽位 -->
    <div class="spatial-overlays-slot">
      <slot name="overlays" />
    </div>
  </div>
</template>

<style scoped>
.spatial-shell { --spatial-topbar-height: 44px; --spatial-dock-safe-bottom: 140px; --spatial-detail-safe-bottom: 56px; --spatial-library-scrim-width: min(620px, 100vw); --spatial-dock-scrim-width: 220px; --spatial-library-scrim-opacity: 0.72; position: relative; width: 100%; height: 100%; overflow: hidden; background: transparent; }
.spatial-topbar-wrap { position: fixed; top: 0; left: 0; right: 0; height: var(--spatial-topbar-height); z-index: 60; }
.spatial-library-scrim { position: fixed; top: 0; left: 0; bottom: 0; width: var(--spatial-library-scrim-width); z-index: 30; pointer-events: none; border-right: 1px solid var(--spatial-library-divider); }
.spatial-library-scrim::before { content: ''; position: absolute; inset: 0; background: var(--pal-canvas); opacity: var(--spatial-library-scrim-opacity, 0.72); pointer-events: none; }
.spatial-library-scrim.is-docked { width: var(--spatial-dock-scrim-width); z-index: 5; }
.spatial-library-scrim.is-transparent { border-right-color: transparent; }
.spatial-library-blank-hit { position: fixed; top: var(--spatial-topbar-height); left: var(--spatial-library-scrim-width); right: 0; bottom: 0; z-index: 32; pointer-events: auto; }
.spatial-mindmap-overlay { position: fixed; top: var(--spatial-topbar-height); left: 0; bottom: var(--spatial-dock-safe-bottom); width: var(--spatial-library-scrim-width); z-index: 35; pointer-events: none; }
@media (max-width: 1100px) { .spatial-shell { --spatial-library-scrim-width: min(554px, 100vw); --spatial-dock-scrim-width: 176px; } }

.spatial-stage { position: fixed; top: var(--spatial-topbar-height); left: 0; right: 0; bottom: var(--spatial-dock-safe-bottom);
  z-index: 10; min-width: 0; min-height: 0; overflow: hidden; transition: opacity 0.18s ease, visibility 0s linear 0s; }
.spatial-stage.is-detail-open { opacity: 0; visibility: hidden; pointer-events: none; transition: opacity 0.18s ease, visibility 0s linear 0.18s; }
.spatial-stage-pane { position: relative; width: 100%; height: 100%; min-width: 0; min-height: 0; }
.spatial-stage.is-no-motion,
.spatial-stage.is-detail-open.is-no-motion { transition: none; }

.spatial-stage :deep(.spatial-folder-stage) { padding-bottom: 12px; }

.spatial-orbs-slot { position: fixed; top: var(--spatial-topbar-height); left: 0; right: 0; bottom: var(--spatial-dock-safe-bottom);
  z-index: 25; pointer-events: none; transition: opacity 0.18s ease, visibility 0s linear 0s; }
.spatial-orbs-slot.is-detail-open { opacity: 0; visibility: hidden; transition: opacity 0.18s ease, visibility 0s linear 0.18s; }
.spatial-orbs-slot.is-no-motion,
.spatial-orbs-slot.is-detail-open.is-no-motion { transition: none; }

.spatial-detail-backdrop { position: fixed; inset: 0; z-index: 40; pointer-events: none; background: var(--detail-backdrop-scrim);
  backdrop-filter: blur(2px); }

.spatial-detail-fade-enter-active,
.spatial-detail-fade-leave-active { transition: opacity 0.18s ease; }

.spatial-detail-fade-enter-from,
.spatial-detail-fade-leave-to { opacity: 0; }

.spatial-detail-slot { position: fixed; top: var(--spatial-topbar-height); left: 0; right: 0; bottom: var(--spatial-dock-safe-bottom);
  z-index: 45; pointer-events: none; overflow: hidden; }

.spatial-detail-slot.is-open { bottom: var(--spatial-detail-safe-bottom); pointer-events: auto; }

.spatial-dock-wrap { position: fixed; left: 0; right: 0; bottom: 16px; display: flex; justify-content: center; padding: 0 24px; z-index: 80;
  pointer-events: none; transform: translate3d(0, var(--spatial-dock-offset-y, 0px), 0); }

.spatial-dock-wrap { will-change: transform; }
.spatial-dock-wrap:not(.is-no-motion) { transition: transform 0.24s cubic-bezier(0.22, 1, 0.36, 1); }
@media (prefers-reduced-motion: reduce) {
  .spatial-stage,
  .spatial-stage.is-detail-open,
  .spatial-orbs-slot,
  .spatial-orbs-slot.is-detail-open,
  .spatial-dock-wrap { transition: none; }
}

.spatial-overlays-slot { position: fixed; inset: 0; z-index: 100; pointer-events: none; }
</style>
