<!-- @role: 沉浸空间宿主层（装配 Shell、悬浮球、详情与全部居中浮层） -->
<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, provide, ref, watch } from 'vue'
import { api } from '../../api'
import { GALLERY_PREFS_BRIDGE_KEY, normalizeClusterGallerySortBy,
  type SpatialGalleryPrefsPatch } from '../../composables/spatial/folderClusterGalleryHelpers'
import type { SpatialSettingsSectionId } from '../../composables/spatial/settingsNavCore'
import { resolveSpatialBackAction } from '../../composables/spatial/spatialStageState'
import { createTrashDetailReturnController,
  onTrashDetailInvalidation } from '../../composables/spatial/useTrashDetailReturn'
import type { SearchResultTab } from '../../composables/search/searchResultTabs'
import type { AiSearchMeta } from '../../composables/useAiTagSearch'
import type { ToastAction } from '../../composables/useAppShellState'
import type { DetailChapterSwitchPayload } from '../../composables/useDetailChapters'
import { registerSpatialNavStateAdapter } from '../../composables/useNavHistory'
import type { ThemeAppearanceApi } from '../../composables/useThemeAppearance'
import { clearActiveTrashFolder } from '../../composables/useTrashLoader'
import type { WorkChapterGroup, WorkFolderSortBy } from '../../composables/useWorkFolderLoader'
import type {
  AppSettings, ArtistMediaFilter, CacheStats, CdpHubStatus, CreatorItem, DetailContext,
  FavoriteSyncEvent, HuntCandidateItem, HuntChatDeltaEvent, HuntSessionItem, LongVideoPreferences,
  NlTagGroup, PluginItem, SummaryCounts, UpdateStatus, WallpaperPreferences, WorkItem,
} from '../../types'
import SpatialPluginOrbs from './SpatialPluginOrbs.vue'
import SpatialShell from './SpatialShell.vue'

// 非首屏重型视图与居中浮层按需懒加载，剥离 @rive-app/canvas、设置页与详情页等
const DetailView = defineAsyncComponent(() => import('../DetailView.vue'))
const SpatialHunterOverlay = defineAsyncComponent(() => import('./SpatialHunterOverlay.vue'))
const SpatialPluginControlModal = defineAsyncComponent(() => import('./SpatialPluginControlModal.vue'))
const SpatialSettingsModal = defineAsyncComponent(() => import('./SpatialSettingsModal.vue'))
const SpatialTrashFolderStage = defineAsyncComponent(() => import('./SpatialTrashFolderStage.vue'))
const SpatialWallpaperPopover = defineAsyncComponent(() => import('./SpatialWallpaperPopover.vue'))

const DEFAULT_WALLPAPER: WallpaperPreferences = { enabled: true, mode: 'aurora', media_path: '', media_kind: 'image',
  dim_opacity: 0.45, blur_px: 0, playback_rate: 1.0, muted: true, pause_when_hidden: true,
  home_favorites_opacity: 0.88, home_favorites_edges: [], home_favorites_edge_span: 0.42 }

type OpenWorkPayload = {
  listTitle: string; items: WorkItem[]; index: number
  workFolderMode?: boolean; seriesChapters?: WorkChapterGroup[]; seriesTitle?: string; skipHistory?: boolean
}
type TrashItemRef = { id: number; source: string }

const props = defineProps<{
  ready: boolean; settings: AppSettings; themeApi: ThemeAppearanceApi
  summary: SummaryCounts; cacheStats: CacheStats; creatorsTree: Record<string, CreatorItem[]>
  plugins: PluginItem[]; cdpHubStatus: CdpHubStatus | null; scanning: boolean; refreshTick: number
  updateStatus: UpdateStatus | null; checkingUpdate: boolean; applyingUpdate: boolean; trashActionBusy: boolean
  canGoBack: boolean; canGoForward: boolean; activeWorkChapterKey: string | null; activeWorkSeriesId: number | null
  detailContext: DetailContext | null; detailZoom: number
  searchInput: string; committedSearch: string; committedSearchAuthor: string; activeSearchTab?: SearchResultTab
  aiMode: boolean; aiLoading: boolean; aiGroups: NlTagGroup[]; aiRawQuery: string; aiPendingQuery?: string; aiError?: string; aiMeta: AiSearchMeta | null
  currentStreamSortBy: string; currentStreamMediaType: 'all' | 'image' | 'video'
  streamScrollKey: string; scrollPositions: Record<string, number>; favoriteSync: FavoriteSyncEvent | null
  hunterSessions: HuntSessionItem[]; activeHunterSessionId: string | null
  latestHuntChatDelta: HuntChatDeltaEvent | null
  latestHuntCandidate: { session_id: string; candidate: HuntCandidateItem } | null
  autoFocusHunterSessionId: string | null
}>()

const emit = defineEmits<{
  (e: 'goBack'): void; (e: 'goForward'): void; (e: 'selectFavorites'): void
  (e: 'openFavoritesFolder'): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'selectAuthorFolder', handle: string, label: string, source: string): void
  (e: 'openFailedWorksFolder'): void
  (e: 'selectChapter', key: string | null, replace?: boolean): void
  (e: 'backFromWorkFolder'): void; (e: 'leaveWorkFolder'): void; (e: 'newWindow'): void
  (e: 'update:searchInput', val: string): void
  (e: 'submitSearch', val: string, mediaType?: 'all' | 'image' | 'video', source?: string): void
  (e: 'searchAuthor', handle: string, label: string, source?: string): void; (e: 'clearSearch'): void
  (e: 'updateSearchTab', tab: SearchResultTab): void
  (e: 'toggleAiMode'): void; (e: 'removeAiGroup', index: number): void; (e: 'searchTag', tag: string): void
  (e: 'update:streamSortBy', val: string): void; (e: 'update:streamMediaType', val: 'all' | 'image' | 'video'): void
  (e: 'openWorkInList', payload: OpenWorkPayload): void
  (e: 'scrollPositionChange', left: number, key?: string): void
  (e: 'update:artistSortBy', val: string): void; (e: 'update:artistMediaType', val: ArtistMediaFilter): void
  (e: 'update:workFolderSortBy', val: WorkFolderSortBy): void; (e: 'update:targetRowHeight', val: number): void
  (e: 'update:detailZoom', val: number): void; (e: 'toggleStrip', next: boolean): void
  (e: 'switchChapter', payload: DetailChapterSwitchPayload): void; (e: 'closeDetail', replaceHistory?: boolean): void
  (e: 'suspendDetailSilent'): void; (e: 'restoreDetailSilent', ctx: DetailContext): void
  (e: 'changeDetailIndex', newIndex: number, mediaIdx?: number): void
  (e: 'changeDetailMediaIndex', mediaIdx: number): void
  (e: 'restoreTrashItems', items: TrashItemRef[]): void; (e: 'requestPurgeTrashItems', items: TrashItemRef[]): void
  (e: 'requestEmptyTrash'): void
  (e: 'pluginUpdated', p: PluginItem): void; (e: 'refreshPlugins'): void
  (e: 'selectHunterSession', id: string): void; (e: 'createHunterSession'): void
  (e: 'deleteHunterSession', id: string): void; (e: 'hunterSessionUpdated', session: HuntSessionItem): void
  (e: 'hunterInputFocused'): void; (e: 'loadHunterSessions'): void
  (e: 'reorderPlugins', order: string[]): void; (e: 'update:cdpHubStatus', status: CdpHubStatus): void
  (e: 'updatePref', key: keyof AppSettings['preferences'], value: any): void
  (e: 'updateGalleryPrefs', patch: SpatialGalleryPrefsPatch): void
  (e: 'updateWallpaper', patch: Partial<WallpaperPreferences>): void
  (e: 'updateLongVideoPref', patch: Partial<LongVideoPreferences>): void
  (e: 'updatePluginsGlobal', patch: Record<string, any>): void; (e: 'refreshSettingsData'): void
  (e: 'triggerScan'): void; (e: 'checkUpdate'): void
  (e: 'applyUpdate'): void; (e: 'resetSettings'): void; (e: 'notify', msg: string, action?: ToastAction): void
}>()

const shellRef = ref<InstanceType<typeof SpatialShell> | null>(null)
provide(GALLERY_PREFS_BRIDGE_KEY, {
  source: computed(() => String(props.settings.ui_state.gallery_source || '').trim().toLowerCase()),
  sortBy: computed(() => normalizeClusterGallerySortBy(props.settings.ui_state.gallery_sort_by)),
  updatePrefs: (patch: SpatialGalleryPrefsPatch) => emit('updateGalleryPrefs', patch) })
const trashStageRef = ref<{ exitActiveFolder: () => boolean } | null>(null)
const settingsOpen = ref(false)
const settingsSection = ref<SpatialSettingsSectionId>('general')
const settingsSubPage = ref<string | undefined>(undefined)
const trashOpen = ref(false)
const reopenTrashAfterDetail = ref(false)
const trashReturn = createTrashDetailReturnController()
const unsubTrashInvalidation = onTrashDetailInvalidation((ev) => {
  if (ev.kind === 'works') trashReturn.recordInvalidatedWorks(ev.items)
  else trashReturn.recordInvalidatedCreator(ev.creatorId, ev.source)
})
function setReopenTrashAfterDetail(next: boolean): void {
  reopenTrashAfterDetail.value = next
  trashReturn.setReopenTrashAfterDetail(next)
}
const wallpaperPopoverOpen = ref(false)
const controlPluginId = ref<string | null>(null)
const hunterOpen = ref(false)
const mountedOverlays = ref({ wallpaper: false, control: false, hunter: false, settings: false })
const busyPluginIds = ref<Record<string, boolean>>({})
const hostWindowHidden = ref(false)
const docHidden = ref(typeof document !== 'undefined' ? document.hidden : false)

const resolvedWallpaper = computed<WallpaperPreferences>(() =>
  props.settings.preferences?.wallpaper
    ? { ...DEFAULT_WALLPAPER, ...props.settings.preferences.wallpaper }
    : DEFAULT_WALLPAPER,
)
const wallpaperPaused = computed(
  () => Boolean(resolvedWallpaper.value.pause_when_hidden !== false && (hostWindowHidden.value || docHidden.value)))
const anyHunterRunning = computed(() =>
  props.hunterSessions.some((s) => Boolean(s.running) || s.runtime_state === 'running' || s.runtime_state === 'paused'),
)
const controlPlugin = computed<PluginItem | null>(
  () => controlPluginId.value ? props.plugins.find((p) => p.id === controlPluginId.value) ?? null : null)
const activeOrbPluginId = computed<string | null>(() => (hunterOpen.value ? 'hunter' : controlPluginId.value))
const orbsAvailable = computed(
  () => !settingsOpen.value && !trashOpen.value && !hunterOpen.value && !controlPluginId.value)
const hasActiveOverlay = computed(
  () => settingsOpen.value || hunterOpen.value || Boolean(controlPluginId.value) || wallpaperPopoverOpen.value)

function closeAllCenteredOverlays(opts?: { keepSettingsOpen?: boolean }): void {
  if (!opts?.keepSettingsOpen) settingsOpen.value = false
  controlPluginId.value = null
  hunterOpen.value = false
  wallpaperPopoverOpen.value = false
}

function closeTrashStage(opts?: { restoreDetail?: boolean; alignHistoryOnDiscard?: boolean }): void {
  setReopenTrashAfterDetail(false)
  trashOpen.value = false
  clearActiveTrashFolder()
  if (opts?.restoreDetail) {
    const wasInvalidated = trashReturn.wasSuspendedInvalidated()
    const restorable = trashReturn.consumeRestorableDetail()
    if (restorable) emit('restoreDetailSilent', restorable)
    else if (wasInvalidated && !props.detailContext) emit('closeDetail', true)
    return
  }
  const discarded = trashReturn.clearSuspended()
  if (discarded && opts?.alignHistoryOnDiscard && !props.detailContext) {
    emit('closeDetail', true)
  }
}

function onOpenTrashWork(payload: OpenWorkPayload): void {
  const clicked = payload.items[payload.index]
  if (!clicked) {
    emit('openWorkInList', { ...payload, skipHistory: true })
    return
  }
  const plugin = props.plugins.find((p) => p.source === clicked.source || p.id === clicked.source)
  if (plugin?.manifest?.work_as_folder) {
    emit('openWorkInList', { ...payload, workFolderMode: true, skipHistory: true })
    return
  }
  if (clicked.series_id) {
    const nextItems = payload.items.slice()
    nextItems[payload.index] = { ...clicked, series_id: undefined }
    emit('openWorkInList', { ...payload, items: nextItems, skipHistory: true })
    return
  }
  emit('openWorkInList', { ...payload, skipHistory: true })
}

function openSettings(section: SpatialSettingsSectionId = 'general', subPage?: string): void {
  settingsSection.value = section
  settingsSubPage.value = subPage
  closeAllCenteredOverlays()
  settingsOpen.value = true
  emit('refreshSettingsData')
}

function toggleSettings(): void {
  if (settingsOpen.value) { settingsOpen.value = false; return }
  openSettings('general')
}

function onUpdateNlSearchConfig(patch: { model?: string; reasoning_effort?: string }): void {
  emit('updatePluginsGlobal', { nl_search: patch })
}

function onOpenSettings(section?: SpatialSettingsSectionId): void {
  if (section) openSettings(section)
  else toggleSettings()
}

function toggleTrash(): void {
  if (trashOpen.value) {
    closeTrashStage({ restoreDetail: true })
    return
  }
  closeAllCenteredOverlays()
  if (trashReturn.isReopenTrashAfterDetail() && props.detailContext) {
    emit('suspendDetailSilent')
    return
  }
  if (props.detailContext) {
    const isStrip = Boolean(props.detailContext.workFolderMode && props.settings.preferences.detail_strip_mode)
    trashReturn.suspendForTrash(props.detailContext, isStrip)
    emit('suspendDetailSilent')
    trashOpen.value = true
    return
  }
  trashOpen.value = true
}

function onDetailClose(): void {
  if (trashReturn.isReopenTrashAfterDetail()) emit('suspendDetailSilent')
  else emit('closeDetail')
}

function toggleWallpaperPopover(): void {
  if (wallpaperPopoverOpen.value) { wallpaperPopoverOpen.value = false; return }
  closeAllCenteredOverlays()
  wallpaperPopoverOpen.value = true
}

function onSelectOrbPlugin(pluginId: string): void {
  const plugin = props.plugins.find((p) => p.id === pluginId)
  if (!plugin) return
  closeAllCenteredOverlays()
  if (pluginId === 'hunter' && plugin.manifest.hide_generic_controls) {
    hunterOpen.value = true
    if (!props.hunterSessions.length) emit('loadHunterSessions')
  } else {
    controlPluginId.value = pluginId
  }
}

function onOpenPluginConfig(pluginId: string): void {
  openSettings(`plugin:${pluginId}`)
}

function onOpenControlFromSettings(pluginId: string): void {
  settingsOpen.value = false
  onSelectOrbPlugin(pluginId)
}

function onSelectCreatorFromSettings(creatorId: number, source: string): void {
  settingsOpen.value = false
  closeTrashStage()
  emit('selectCreator', creatorId, source)
}

function onOpenFailedWorksFolder(): void {
  settingsOpen.value = false
  closeTrashStage()
  emit('openFailedWorksFolder')
}

function onSelectCreatorFromDetail(creatorId: number, source: string): void {
  closeTrashStage()
  emit('selectCreator', creatorId, source)
}

function onSelectAuthorFromDetail(payload: { handle: string; label: string; source: string; creatorId?: number | null }): void {
  closeTrashStage()
  if (payload.creatorId && payload.creatorId > 0) emit('selectCreator', payload.creatorId, payload.source)
  else emit('selectAuthorFolder', payload.handle, payload.label, payload.source)
}

function onLeaveDetailGoBack(): void {
  if (!props.detailContext && !trashOpen.value) closeTrashStage()
  emit('goBack')
}
function onLeaveDetailGoForward(): void { closeTrashStage(); emit('goForward') }
function onLeaveDetailFavorites(): void { closeTrashStage(); emit('selectFavorites') }
function onLeaveDetailFavoritesFolder(): void { closeTrashStage(); emit('openFavoritesFolder') }
function onLeaveDetailToLibrary(): void { closeTrashStage(); emit('closeDetail') }
function onLeaveDetailSubmitSearch(val: string, mt?: 'all' | 'image' | 'video', src?: string): void {
  closeTrashStage(); emit('submitSearch', val, mt, src)
}
function onLeaveDetailSearchAuthor(h: string, l: string, src?: string): void {
  closeTrashStage(); emit('searchAuthor', h, l, src)
}
function onLeaveDetailSearchTag(tag: string): void {
  closeTrashStage(); emit('searchTag', tag)
}

async function runOrbQuickAction(pluginId: string, action: 'start' | 'stop'): Promise<void> {
  if (busyPluginIds.value[pluginId]) return
  const plugin = props.plugins.find((p) => p.id === pluginId)
  if (!plugin) return
  busyPluginIds.value = { ...busyPluginIds.value, [pluginId]: true }
  const label = plugin.manifest.short_name || plugin.manifest.name
  try {
    if (action === 'start') {
      const mode = plugin.config?.run_mode || plugin.manifest.modes?.[0]?.id || 'update'
      const res = await api.startPlugin(pluginId, { mode })
      if (res.status) Object.assign(plugin.status, res.status)
      emit('notify', res.already_running ? `${label} 已有任务运行中` : `已启动 ${label}`)
    } else {
      const res = await api.stopPlugin(pluginId)
      if (res.status) Object.assign(plugin.status, res.status)
      emit('notify', `已发送停止指令：${label}`)
    }
  } catch (err: any) {
    emit('notify', `${action === 'start' ? '启动' : '停止'} ${label} 失败: ${err?.message || err}`)
  } finally {
    busyPluginIds.value = { ...busyPluginIds.value, [pluginId]: false }
  }
}

watch(
  [wallpaperPopoverOpen, controlPlugin, hunterOpen, settingsOpen],
  ([wp, ctrl, hunt, st]) => {
    if (wp) mountedOverlays.value.wallpaper = true
    if (ctrl) mountedOverlays.value.control = true
    if (hunt) mountedOverlays.value.hunter = true
    if (st) mountedOverlays.value.settings = true
  },
  { flush: 'sync', immediate: true },
)

watch(
  () => Boolean(props.detailContext),
  (isOpen) => {
    if (isOpen) {
      wallpaperPopoverOpen.value = false
      controlPluginId.value = null
      settingsOpen.value = false
      hunterOpen.value = false
      if (trashOpen.value) { setReopenTrashAfterDetail(true); trashOpen.value = false }
    } else if (reopenTrashAfterDetail.value) {
      setReopenTrashAfterDetail(false)
      trashOpen.value = true
    }
  },
)

function onKeydown(ev: KeyboardEvent): void {
  if ((ev.ctrlKey || ev.metaKey) && ev.key === ',') { ev.preventDefault(); toggleSettings() }
}
function onVisibilityChange(): void { docHidden.value = document.hidden }
function onHostMessage(ev: any): void {
  if (ev?.data === 'window_hidden') hostWindowHidden.value = true
  else if (ev?.data === 'window_visible') hostWindowHidden.value = false
}

let pendingCursorSync: number | null = null
const unregisterSpatialNavAdapter = registerSpatialNavStateAdapter({
  capture: () =>
    shellRef.value?.captureSpatialSnapshot() ?? { spatialPickerOpen: null, folderReturnPicker: null },
  apply: (entry, spatial) => {
    shellRef.value?.applySpatialSnapshot(entry, spatial)
  },
  interceptForward: (cursor) =>
    !trashOpen.value && Boolean(shellRef.value?.consumeForwardToPicker?.(cursor)),
  syncCursor: (cursor) => {
    if (shellRef.value?.syncNavCursor) shellRef.value.syncNavCursor(cursor)
    else pendingCursorSync = cursor
  },
  onBranchTruncated: (fromCursor) => {
    shellRef.value?.onNavBranchTruncated?.(fromCursor)
  },
})

watch(trashOpen, (isOpen) => {
  if (isOpen) shellRef.value?.onNavBranchTruncated?.(0)
})

onMounted(() => {
  if (pendingCursorSync !== null) {
    shellRef.value?.syncNavCursor?.(pendingCursorSync)
    pendingCursorSync = null
  }
  window.addEventListener('keydown', onKeydown)
  document.addEventListener('visibilitychange', onVisibilityChange)
  ;(window as any).chrome?.webview?.addEventListener?.('message', onHostMessage)
})
onBeforeUnmount(() => {
  unsubTrashInvalidation()
  unregisterSpatialNavAdapter()
  window.removeEventListener('keydown', onKeydown)
  document.removeEventListener('visibilitychange', onVisibilityChange)
  ;(window as any).chrome?.webview?.removeEventListener?.('message', onHostMessage)
})

function handleBackAction(): boolean {
  if (trashReturn.isReopenTrashAfterDetail() && props.detailContext) {
    emit('suspendDetailSilent')
    return true
  }
  if (trashOpen.value && !props.detailContext && trashStageRef.value?.exitActiveFolder()) {
    return true
  }
  const action =
    shellRef.value?.resolveBack() ??
    resolveSpatialBackAction({ libraryOpen: false, trashOpen: trashOpen.value,
      detailOpen: Boolean(props.detailContext) })
  if (action === 'close_trash') {
    closeTrashStage({ restoreDetail: true })
    return true
  }
  if (action === 'close_library') {
    shellRef.value?.closeLibraryForBack?.()
    return true
  }
  if (action === 'return_to_picker') {
    return Boolean(shellRef.value?.consumeReturnToPicker(props.canGoBack))
  }
  return false
}

function handleBeforeForward(): void {
  shellRef.value?.prepareForward()
  closeTrashStage()
}

function resetToHome(opts?: { keepSettingsOpen?: boolean }): void {
  closeAllCenteredOverlays(opts)
  closeTrashStage()
  shellRef.value?.resetToHome()
}

defineExpose({ openSettings, closeAllCenteredOverlays, resetToHome, handleBackAction, handleBeforeForward })
</script>

<template>
  <SpatialShell ref="shellRef" :ready="ready" :settings="settings" :summary="summary" :creators-tree="creatorsTree"
    :plugins="plugins" :refresh-tick="refreshTick" :update-status="updateStatus" :can-go-back="canGoBack"
    :can-go-forward="canGoForward" :active-work-chapter-key="activeWorkChapterKey"
    :active-work-series-id="activeWorkSeriesId" :detail-context="detailContext" :search-input="searchInput"
    :committed-search="committedSearch" :committed-search-author="committedSearchAuthor"
    :active-search-tab="activeSearchTab" :ai-mode="aiMode" :ai-loading="aiLoading" :ai-groups="aiGroups"
    :ai-raw-query="aiRawQuery" :ai-pending-query="aiPendingQuery" :ai-error="aiError" :ai-meta="aiMeta"
    :current-stream-sort-by="currentStreamSortBy" :current-stream-media-type="currentStreamMediaType"
    :stream-scroll-key="streamScrollKey" :scroll-positions="scrollPositions" :favorite-sync="favoriteSync"
    :wallpaper-paused="wallpaperPaused" :wallpaper-popover-open="wallpaperPopoverOpen" :trash-open="trashOpen"
    :settings-open="settingsOpen" :overlay-open="hasActiveOverlay" :any-hunter-running="anyHunterRunning"
    @go-back="onLeaveDetailGoBack" @go-forward="onLeaveDetailGoForward" @select-favorites="onLeaveDetailFavorites"
    @open-favorites-folder="onLeaveDetailFavoritesFolder"
    @toggle-wallpaper-popover="toggleWallpaperPopover" @open-trash="toggleTrash"
    @close-trash="closeTrashStage({ restoreDetail: false, alignHistoryOnDiscard: true })"
    @close-detail-for-library="onLeaveDetailToLibrary" @new-window="emit('newWindow')" @open-settings="onOpenSettings"
    @open-model-settings="openSettings('nl_search')" @update-nl-search-config="onUpdateNlSearchConfig"
    @apply-update="emit('applyUpdate')" @select-running-plugin="onSelectOrbPlugin"
    @update:search-input="emit('update:searchInput', $event)" @submit-search="onLeaveDetailSubmitSearch"
    @search-author="onLeaveDetailSearchAuthor" @update-search-tab="emit('updateSearchTab', $event)"
    @clear-search="emit('clearSearch')" @toggle-ai-mode="emit('toggleAiMode')"
    @remove-ai-group="emit('removeAiGroup', $event)" @update:stream-sort-by="emit('update:streamSortBy', $event)"
    @update:stream-media-type="emit('update:streamMediaType', $event)" @select-creator="onSelectCreatorFromDetail"
    @select-author-folder="(h, l, s) => { closeTrashStage(); emit('selectAuthorFolder', h, l, s) }"
    @open-work-in-list="emit('openWorkInList', $event)"
    @scroll-position-change="(left, key) => emit('scrollPositionChange', left, key)"
    @update:artist-sort-by="emit('update:artistSortBy', $event)"
    @update:artist-media-type="emit('update:artistMediaType', $event)"
    @update:work-folder-sort-by="emit('update:workFolderSortBy', $event)"
    @update:target-row-height="emit('update:targetRowHeight', $event)" @update-pref="(k, v) => emit('updatePref', k, v)"
    @select-chapter="(key, rep) => emit('selectChapter', key, rep)" @back-from-work-folder="emit('backFromWorkFolder')"
    @leave-work-folder="emit('leaveWorkFolder')" @open-plugin-config="onOpenPluginConfig"
    @search-tag="onLeaveDetailSearchTag" @notify="(msg, action) => emit('notify', msg, action)">
    <template #trash="{ stagePaused }">
      <SpatialTrashFolderStage ref="trashStageRef" :target-row-height="settings.preferences.justified_target_row_height"
        :enable-tooltips="settings.preferences.enable_animations_and_tooltips" :refresh-tick="refreshTick"
        :busy="trashActionBusy" :initial-scroll-left="scrollPositions['trash_spatial'] || 0" :paused="stagePaused"
        @back="closeTrashStage({ restoreDetail: true })"
        @update:target-row-height="emit('update:targetRowHeight', $event)" @open-work-in-list="onOpenTrashWork"
        @restore-items="emit('restoreTrashItems', $event)" @request-purge-items="emit('requestPurgeTrashItems', $event)"
        @request-empty-trash="emit('requestEmptyTrash')"
        @scroll-position-change="(left) => emit('scrollPositionChange', left, 'trash_spatial')" />
    </template>

    <template #plugin-orbs="{ visible }">
      <SpatialPluginOrbs :plugins="plugins" :hidden-plugins="settings.plugins_global.hidden_plugins"
        :visible="visible && orbsAvailable" :active-plugin-id="activeOrbPluginId" :any-hunter-running="anyHunterRunning"
        :busy-plugin-ids="busyPluginIds" :enable-animations="settings.preferences.enable_animations_and_tooltips"
        @select-plugin="onSelectOrbPlugin" @quick-start="(id) => runOrbQuickAction(id, 'start')"
        @quick-stop="(id) => runOrbQuickAction(id, 'stop')" />
    </template>

    <template #detail="{ mindMapOpen }">
      <Transition :name="settings.preferences.enable_animations_and_tooltips ? 'pane-fade' : ''">
        <DetailView v-if="detailContext" key="spatial-detail" :context="detailContext" :zoom="detailZoom"
          :strip-pref="Boolean(settings.preferences.detail_strip_mode) && !reopenTrashAfterDetail" :spatial-mode="true"
          :shortcuts-paused="hasActiveOverlay || mindMapOpen" :long-video-prefs="settings.preferences?.long_video"
          @update:zoom="emit('update:detailZoom', $event)"
          @toggle-strip="emit('toggleStrip', $event)" @switch-chapter="emit('switchChapter', $event)"
          @update-long-video-pref="emit('updateLongVideoPref', $event)"
          @notify="emit('notify', $event)" @close-detail="onDetailClose"
          @change-index="(idx, mIdx) => emit('changeDetailIndex', idx, mIdx)"
          @change-media-index="emit('changeDetailMediaIndex', $event)" @search-tag="onLeaveDetailSearchTag"
          @select-creator="onSelectCreatorFromDetail" @select-author="onSelectAuthorFromDetail" />
      </Transition>
    </template>

    <template #overlays>
      <SpatialWallpaperPopover v-if="mountedOverlays.wallpaper || wallpaperPopoverOpen" :open="wallpaperPopoverOpen"
        :wallpaper="resolvedWallpaper" @close="wallpaperPopoverOpen = false"
        @update-wallpaper="emit('updateWallpaper', $event)" @open-wallpaper-settings="openSettings('wallpaper')"
        @notify="emit('notify', $event)" />

      <SpatialPluginControlModal v-if="mountedOverlays.control || Boolean(controlPlugin)" :open="Boolean(controlPlugin)"
        :plugin="controlPlugin" @close="controlPluginId = null" @plugin-updated="emit('pluginUpdated', $event)"
        @open-config="onOpenPluginConfig" @notify="emit('notify', $event)" />

      <SpatialHunterOverlay v-if="mountedOverlays.hunter || hunterOpen" :open="hunterOpen" :sessions="hunterSessions"
        :active-session-id="activeHunterSessionId" :latest-chat-delta="latestHuntChatDelta"
        :latest-candidate="latestHuntCandidate" :auto-focus-session-id="autoFocusHunterSessionId"
        @close="hunterOpen = false" @select-session="emit('selectHunterSession', $event)"
        @create-session="emit('createHunterSession')" @delete-session="emit('deleteHunterSession', $event)"
        @session-updated="emit('hunterSessionUpdated', $event)" @input-focused="emit('hunterInputFocused')"
        @open-config="onOpenPluginConfig('hunter')" @notify="emit('notify', $event)" />

      <SpatialSettingsModal v-if="mountedOverlays.settings || settingsOpen" :open="settingsOpen"
        :initial-section="settingsSection" :initial-sub-page="settingsSubPage" :settings="settings"
        :theme-api="themeApi" :summary="summary" :cache-stats="cacheStats" :plugins="plugins"
        :cdp-hub-status="cdpHubStatus" :scanning="scanning" :refresh-tick="refreshTick" :update-status="updateStatus"
        :checking-update="checkingUpdate" :applying-update="applyingUpdate" @close="settingsOpen = false"
        @update-pref="(k, v) => emit('updatePref', k, v)" @update-wallpaper="emit('updateWallpaper', $event)"
        @update-long-video-pref="emit('updateLongVideoPref', $event)"
        @update-plugins-global="emit('updatePluginsGlobal', $event)"
        @update:cdp-hub-status="emit('update:cdpHubStatus', $event)" @reorder-plugins="emit('reorderPlugins', $event)"
        @plugin-updated="emit('pluginUpdated', $event)" @refresh-plugins="emit('refreshPlugins')"
        @select-creator="onSelectCreatorFromSettings" @open-failed-works-folder="onOpenFailedWorksFolder"
        @open-control-modal="onOpenControlFromSettings" @trigger-scan="emit('triggerScan')"
        @check-update="emit('checkUpdate')" @apply-update="emit('applyUpdate')" @reset-settings="emit('resetSettings')"
        @notify="emit('notify', $event)" />
    </template>
  </SpatialShell>
</template>
