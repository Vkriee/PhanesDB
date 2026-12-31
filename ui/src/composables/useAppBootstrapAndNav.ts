import { markRaw, onBeforeUnmount, onMounted, watch, type Ref, type ShallowRef } from 'vue'
import { api } from '../api'
import { onLocalFoldersChanged } from '../api/localFolders'
import { setSourceMeta, syncPluginManifests } from '../utils/pluginRegistry'
import { runTeenModeHomeReset } from './app/teenModeReset'
import { normalizeClusterGallerySortBy } from './spatial/folderClusterGalleryHelpers'
import { resetFolderClusterGallerySession } from './spatial/useFolderClusterGallery'
import { invalidateSeriesCache } from './useWorkFolderLoader'
import { clearWorksStreamCache, getEffectiveRatingFilterKey, isRatingAllowedByFilter, resolveEffectiveAllowedRatings,
  type ContentFilterRating } from './useWorksStreamLoader'
import { buildCapabilitiesBySource, resolveDefaultSearchTab, type SearchResultTab } from './search/searchResultTabs'
import type { NavHistoryEntry } from './useNavHistory'
import type {
  ActiveViewType,
  AppSettings,
  CacheStats,
  CreatorItem,
  DetailContext,
  GalleryViewCache,
  HuntSessionItem,
  PluginItem,
  SourceMetaPayload,
  SummaryCounts,
  UpdateStatus,
} from '../types'

interface UseAppBootstrapAndNavDeps {
  ready: Ref<boolean>
  settings: Ref<AppSettings>
  summary: Ref<SummaryCounts>
  cacheStats: Ref<CacheStats>
  creatorsTree: ShallowRef<Record<string, CreatorItem[]>>
  plugins: Ref<PluginItem[]>
  scanning: Ref<boolean>
  refreshTick: Ref<number>
  searchInput: Ref<string>
  committedSearch: Ref<string>
  committedSearchAuthor: Ref<string>
  activeSearchTab: Ref<SearchResultTab>
  previousNonSettingsView: Ref<ActiveViewType>
  activePluginPageId: Ref<string>
  activeCatsGlobalPageId: Ref<string>
  activeWorkChapterKey: Ref<string | null>
  activeWorkSeriesId: Ref<number | null>
  detailContext: Ref<DetailContext | null>
  updateStatus: Ref<UpdateStatus | null>
  galleryCache: Ref<GalleryViewCache | null>
  scrollPositions: Ref<Record<string, number>>
  hunterSessions: Ref<HuntSessionItem[]>
  isSecondaryWindow: boolean
  schedulePersistUiState: () => void
  seedHomeNavSnapshot: (homeView: ActiveViewType) => void
  forceReturnHomeForTeenMode?: (homeView: ActiveViewType) => void
  pushNavSnapshot: () => void
  replaceCurrentNavSnapshot: () => void
  peekPreviousNavEntry: () => NavHistoryEntry | null
  navigateHistoryBack: () => void
  canNavigateBack: () => boolean
  onGlobalMouseDown: (ev: MouseEvent) => void
  onGlobalMouseUp: (ev: MouseEvent) => void
  onHostWebMessage: (ev: any) => void
  loadHunterSessions: () => Promise<void>
  connectWebSocket: (wsUrl: string) => void
  disconnectWebSocket: () => void
  cleanupShellTimers: () => void
}

const summarySig = (s: SummaryCounts | null | undefined) => !s ? '' :
  `${s.creator_count}|${s.work_count}|${s.media_count}|${s.photo_count ?? 0}|${s.video_count ?? 0}|${s.favorite_count}|${s.trash_count ?? 0}|${(s.databases || []).map((d) => `${d.source}:${d.work_count}:${d.media_count}`).sort().join(',')}`
const treeSig = (t: Record<string, CreatorItem[]> | null | undefined) => !t ? '' :
  Object.keys(t).sort().map((src) => { const list = t[src] || []; return `${src}[${list.length}]=${list.map((c) => `${c.id}:${c.work_count}:${c.media_count}:${c.updated_at}:${c.latest_published_at ?? 0}:${c.latest_crawled_at ?? 0}:${c.latest_updated_at ?? 0}:${c.display_name}:${c.avatar_rel_path}:${c.favcat ?? ''}`).join(';')}` }).join('|')

export function useAppBootstrapAndNav(deps: UseAppBootstrapAndNavDeps) {
  const {
    ready,
    settings,
    summary,
    cacheStats,
    creatorsTree,
    plugins,
    scanning,
    refreshTick,
    searchInput,
    committedSearch,
    committedSearchAuthor,
    activeSearchTab,
    previousNonSettingsView,
    activePluginPageId,
    activeCatsGlobalPageId,
    activeWorkChapterKey,
    activeWorkSeriesId,
    detailContext,
    updateStatus,
    galleryCache,
    scrollPositions,
    hunterSessions,
    isSecondaryWindow,
    schedulePersistUiState,
    seedHomeNavSnapshot,
    forceReturnHomeForTeenMode,
    pushNavSnapshot,
    replaceCurrentNavSnapshot,
    peekPreviousNavEntry,
    navigateHistoryBack,
    canNavigateBack,
    onGlobalMouseDown,
    onGlobalMouseUp,
    onHostWebMessage,
    loadHunterSessions,
    connectWebSocket,
    disconnectWebSocket,
    cleanupShellTimers,
  } = deps

  const OVERVIEW_MAX_WAIT_MS = 2200
  let overviewTimer: ReturnType<typeof setTimeout> | null = null, overviewFirstScheduledAt = 0
  let overviewInFlight = false, overviewPending = false, overviewPendingBump = false, overviewPendingForce = false, overviewSeq = 0
  let reloadingForTeenMode = false, teenReloadTimer: ReturnType<typeof setTimeout> | null = null, disposed = false

  function scheduleRefreshOverview(delayMs = 1200, bumpTick = true) {
    const now = Date.now()
    if (!overviewFirstScheduledAt) overviewFirstScheduledAt = now
    overviewPendingBump = overviewPendingBump || bumpTick
    const effDelay = Math.max(0, Math.min(delayMs, OVERVIEW_MAX_WAIT_MS - (now - overviewFirstScheduledAt)))
    if (overviewTimer) clearTimeout(overviewTimer)
    overviewTimer = setTimeout(() => {
      const shouldBump = overviewPendingBump
      overviewTimer = null; overviewFirstScheduledAt = 0
      if (!overviewInFlight) overviewPendingBump = false
      refreshOverview(shouldBump, false).catch(() => {})
    }, effDelay)
  }

  async function refreshOverview(bumpTick = true, forceBump = bumpTick) {
    if (overviewInFlight) {
      overviewPending = true
      if (bumpTick) overviewPendingBump = true
      if (forceBump) overviewPendingForce = true
      return
    }
    overviewInFlight = true
    let shouldBump = bumpTick, shouldForce = forceBump
    try {
      do {
        overviewPending = false
        const bumpThisRound = shouldBump || overviewPendingBump, forceThisRound = shouldForce || overviewPendingForce
        overviewPendingBump = false; overviewPendingForce = false; shouldBump = false; shouldForce = false
        const seq = ++overviewSeq
        const ov = (await api.overview()) as Awaited<ReturnType<typeof api.overview>> & SourceMetaPayload
        if (seq !== overviewSeq) continue
        const sumChanged = summarySig(summary.value) !== summarySig(ov.summary)
        const treeChanged = treeSig(creatorsTree.value) !== treeSig(ov.creators_tree)
        if (sumChanged) summary.value = ov.summary
        if (treeChanged) creatorsTree.value = ov.creators_tree
        if (ov.source_meta) setSourceMeta(ov.source_meta)
        cacheStats.value = ov.cache_stats
        if (forceThisRound || (bumpThisRound && (sumChanged || treeChanged))) refreshTick.value++
      } while (overviewPending)
    } finally {
      overviewInFlight = false
    }
  }

  function handleRatingFilterChanged(allowed: Set<ContentFilterRating> | null) {
    if (reloadingForTeenMode) return
    clearWorksStreamCache()
    galleryCache.value = null
    invalidateSeriesCache()
    resetFolderClusterGallerySession()
    if (allowed !== null && detailContext.value) {
      const dc = detailContext.value
      const cur = dc.items[dc.currentIndex]
      if (!cur || !isRatingAllowedByFilter(cur.rating_level, allowed)) {
        detailContext.value = null
      } else {
        const remaining = dc.items.filter((it) => isRatingAllowedByFilter(it.rating_level, allowed))
        if (remaining.length !== dc.items.length) {
          const nextIdx = remaining.indexOf(cur)
          detailContext.value = { ...dc, items: markRaw(remaining),
            currentIndex: nextIdx >= 0 ? nextIdx : Math.min(dc.currentIndex, Math.max(0, remaining.length - 1)) }
        }
      }
    }
    refreshTick.value += 1
    void refreshOverview(false)
  }

  async function refreshPluginsList() {
    const res = await api.plugins()
    plugins.value = res.plugins
    syncPluginManifests(res.plugins)
  }

  function onPluginUpdated(updated: PluginItem) {
    const idx = plugins.value.findIndex((p) => p.id === updated.id)
    if (idx >= 0) {
      const prev = plugins.value[idx]
      const mergedReadiness =
        updated.readiness ?? updated.status?.readiness ?? prev.readiness ?? prev.status?.readiness
      plugins.value[idx] = {
        ...updated,
        readiness: mergedReadiness,
        status: { ...(prev.status || {}), ...(updated.status || {}),
          ...(mergedReadiness ? { readiness: mergedReadiness } : {}) },
      }
    }
    syncPluginManifests(plugins.value)
  }

  watch(
    () => plugins.value.map((p) => p.manifest),
    () => {
      syncPluginManifests(plugins.value)
    },
    { immediate: true },
  )

  // 导航切换操作（自动关闭内嵌详情、记录前进后退历史并持久化栏目状态）
  function navigateTo(view: ActiveViewType) {
    detailContext.value = null
    if (view !== 'work_folder') { activeWorkSeriesId.value = null; activeWorkChapterKey.value = null }
    if (view !== 'settings' && view !== 'search' && view !== 'ai_failed' && view !== 'favorites_folder') {
      previousNonSettingsView.value = view
    }
    settings.value.ui_state.active_view = view
    schedulePersistUiState()
    pushNavSnapshot()
  }

  function onSelectGallery() {
    searchInput.value = ''
    committedSearch.value = ''
    navigateTo('gallery')
  }

  function onSelectFavorites() {
    navigateTo('favorites')
  }

  function onOpenFavoritesFolder() {
    navigateTo('favorites_folder')
  }

  function onSelectTrash() {
    navigateTo('trash')
  }

  function onSelectCatsGlobal() {
    navigateTo('cats_global')
  }

  function onSelectCatsGlobalPage(pageId: string) {
    const nextId = pageId || 'plugins'
    if (activeCatsGlobalPageId.value === nextId && settings.value.ui_state.active_view === 'cats_global') {
      return
    }
    activeCatsGlobalPageId.value = nextId
    if (settings.value.ui_state.active_view === 'cats_global') {
      pushNavSnapshot()
    }
  }

  function onSelectPlugin(pluginId: string, pageId?: string) {
    const isSwitching =
      settings.value.ui_state.active_view !== 'cat' ||
      settings.value.ui_state.active_plugin_id !== pluginId
    settings.value.ui_state.active_plugin_id = pluginId
    if (pageId) {
      activePluginPageId.value = pageId
    } else if (isSwitching) {
      activePluginPageId.value = 'logs'
    }
    navigateTo('cat')
  }

  function openPluginConfig(pluginId: string) {
    const p = plugins.value.find((x) => x.id === pluginId)
    const firstCfgPage = p?.schema?.pages?.[0]?.id
    onSelectPlugin(pluginId, firstCfgPage || 'logs')
  }

  function onSelectPluginPage(pageId: string) {
    const nextId = pageId || 'logs'
    if (activePluginPageId.value === nextId && settings.value.ui_state.active_view === 'cat') {
      return
    }
    activePluginPageId.value = nextId
    if (settings.value.ui_state.active_view === 'cat') {
      pushNavSnapshot()
    }
  }

  function onSelectCreator(creatorId: number, source: string) {
    const src = (source || '').trim()
    if (!src) return
    const isDifferent =
      settings.value.ui_state.active_creator_id !== creatorId ||
      (settings.value.ui_state.active_creator_source || '') !== src ||
      Boolean(settings.value.ui_state.active_author_handle) ||
      settings.value.ui_state.active_view !== 'artist'
    settings.value.ui_state.active_creator_id = creatorId
    settings.value.ui_state.active_creator_source = src
    settings.value.ui_state.active_author_handle = ''
    settings.value.ui_state.active_author_label = ''
    if (isDifferent) {
      scrollPositions.value[`artist:${src}:${creatorId}`] = 0
    }
    if (!settings.value.ui_state.artists_expanded) {
      settings.value.ui_state.artists_expanded = true
    }
    navigateTo('artist')
  }

  function onSelectAuthorFolder(handle: string, label: string, source: string) {
    const src = (source || '').trim()
    const cleanHandle = (handle || '').replace(/^@+/, '').trim()
    if (!src || !cleanHandle) return
    const isDifferent =
      settings.value.ui_state.active_creator_id !== 0 ||
      (settings.value.ui_state.active_creator_source || '') !== src ||
      (settings.value.ui_state.active_author_handle || '').toLowerCase() !== cleanHandle.toLowerCase() ||
      settings.value.ui_state.active_view !== 'artist'
    settings.value.ui_state.active_creator_id = 0
    settings.value.ui_state.active_creator_source = src
    settings.value.ui_state.active_author_handle = cleanHandle
    settings.value.ui_state.active_author_label = (label || cleanHandle).trim()
    if (isDifferent) {
      scrollPositions.value[`artist:${src}:author:${cleanHandle.toLowerCase()}`] = 0
    }
    navigateTo('artist')
  }

  function onOpenAiFailedFolder() { scrollPositions.value['ai_failed'] = 0; navigateTo('ai_failed') }
  function onOpenWorkFolder(workId: number, source: string, creatorId?: number | null) {
    const ui = settings.value.ui_state
    const isDifferent =
      ui.active_work_id !== workId ||
      (ui.active_work_source || '') !== source ||
      ui.active_view !== 'work_folder'
    ui.active_work_id = workId
    ui.active_work_source = source
    activeWorkChapterKey.value = null
    activeWorkSeriesId.value = null
    if (creatorId && creatorId > 0) {
      ui.active_creator_id = creatorId
      ui.active_creator_source = source
    }
    if (isDifferent) {
      scrollPositions.value[`work_folder:${source}:${workId}`] = 0
    }
    navigateTo('work_folder')
  }

  /** 打开多话系列（展平统一章节流）；workId 为系列第 1 话的 works.id，仅用作路由/滚动键锚点 */
  function onOpenWorkSeries(seriesId: number, workId: number, source: string, creatorId?: number | null) {
    const ui = settings.value.ui_state
    ui.active_work_id = workId
    ui.active_work_source = source
    activeWorkChapterKey.value = null
    activeWorkSeriesId.value = seriesId
    if (creatorId && creatorId > 0) {
      ui.active_creator_id = creatorId
      ui.active_creator_source = source
    }
    scrollPositions.value[`work_folder:${source}:${workId}:s${seriesId}`] = 0
    ui.active_view = 'work_folder'
    detailContext.value = null
    schedulePersistUiState()
    pushNavSnapshot()
  }

  function onSelectWorkChapter(chapterKey: string | null, replaceHistory = false) {
    activeWorkChapterKey.value = chapterKey
    if (replaceHistory) {
      replaceCurrentNavSnapshot()
    } else {
      pushNavSnapshot()
    }
  }

  function onBackFromWorkFolder() {
    if (activeWorkChapterKey.value && settings.value.ui_state.active_view === 'work_folder') {
      const ui = settings.value.ui_state
      const prev = peekPreviousNavEntry()
      if (
        prev &&
        !prev.detail &&
        prev.view === 'work_folder' &&
        prev.workId === (ui.active_work_id ?? null) &&
        prev.workSource === (ui.active_work_source || '') &&
        (prev.workSeriesId || null) === (activeWorkSeriesId.value || null) &&
        !prev.workChapterKey
      ) {
        navigateHistoryBack()
        return
      }
      activeWorkChapterKey.value = null
      pushNavSnapshot()
      return
    }
    onLeaveWorkFolder()
  }

  function onLeaveWorkFolder() {
    const leavingWorkId = settings.value.ui_state.active_work_id ?? null
    const leavingWorkSource = settings.value.ui_state.active_work_source || ''
    const leavingSeriesId = activeWorkSeriesId.value || null
    activeWorkChapterKey.value = null
    if (canNavigateBack()) {
      const prev = peekPreviousNavEntry()
      if (
        prev &&
        prev.view === 'work_folder' &&
        prev.workId === leavingWorkId &&
        prev.workSource === leavingWorkSource &&
        (prev.workSeriesId || null) === leavingSeriesId
      ) {
        const ui = settings.value.ui_state
        if (ui.active_creator_id && ui.active_creator_source) {
          onSelectCreator(ui.active_creator_id, ui.active_creator_source)
        } else {
          navigateTo('gallery')
        }
        return
      }
      navigateHistoryBack()
      return
    }
    const ui = settings.value.ui_state
    if (ui.active_creator_id && ui.active_creator_source) {
      onSelectCreator(ui.active_creator_id, ui.active_creator_source)
    } else {
      navigateTo('gallery')
    }
  }

  function onToggleSettings() {
    detailContext.value = null
    const cur = settings.value.ui_state.active_view
    navigateTo(cur === 'settings' ? previousNonSettingsView.value || 'gallery' : 'settings')
  }

  const resolveSearchTab = (query: string, source = ''): SearchResultTab => resolveDefaultSearchTab(source, query, buildCapabilitiesBySource(plugins.value))

  function onUpdateSearchTab(tab: SearchResultTab) {
    if (activeSearchTab.value === tab) return
    activeSearchTab.value = tab
    if (settings.value.ui_state.active_view === 'search') replaceCurrentNavSnapshot()
  }

  function onSubmitSearch(q: string, mediaType?: 'all' | 'image' | 'video', source?: string) {
    detailContext.value = null
    committedSearch.value = q.trim()
    committedSearchAuthor.value = ''
    if (mediaType) settings.value.ui_state.search_media_type = mediaType
    if (!committedSearch.value) {
      if (settings.value.ui_state.active_view === 'search') {
        navigateTo(previousNonSettingsView.value || 'gallery')
      }
      return
    }
    activeSearchTab.value = resolveSearchTab(committedSearch.value, source)
    navigateTo('search')
  }

  function onSearchAuthor(handle: string, displayLabel: string, source?: string) {
    detailContext.value = null
    committedSearchAuthor.value = handle.replace(/^@+/, '').trim()
    committedSearch.value = displayLabel.trim() || committedSearchAuthor.value
    searchInput.value = committedSearch.value
    activeSearchTab.value = resolveSearchTab(committedSearch.value, source)
    navigateTo('search')
  }

  function onClearSearch() {
    searchInput.value = ''
    committedSearch.value = ''
    committedSearchAuthor.value = ''
    activeSearchTab.value = 'works'
    if (settings.value.ui_state.active_view === 'search') {
      navigateTo(previousNonSettingsView.value || 'gallery')
    }
  }

  function onSearchTag(tagOrAuthor: string) {
    searchInput.value = tagOrAuthor
    committedSearch.value = tagOrAuthor
    committedSearchAuthor.value = ''
    detailContext.value = null
    activeSearchTab.value = resolveSearchTab(tagOrAuthor)
    navigateTo('search')
  }

  async function onOpenNewWindow() {
    try {
      const res = await api.openNewWindow()
      if (res.ok) return
    } catch {}
    window.open(window.location.href, '_blank')
  }

  function onGlobalKeydown(ev: KeyboardEvent) {
    if (ev.ctrlKey && !ev.shiftKey && !ev.altKey && ev.key.toLowerCase() === 'n') {
      ev.preventDefault()
      onOpenNewWindow()
    }
  }

  onMounted(async () => {
    window.addEventListener('mousedown', onGlobalMouseDown, true)
    window.addEventListener('mouseup', onGlobalMouseUp, true)
    window.addEventListener('keydown', onGlobalKeydown)
    ;(window as any).chrome?.webview?.addEventListener?.('message', onHostWebMessage)

    const boot = (await api.bootstrap()) as Awaited<ReturnType<typeof api.bootstrap>> & SourceMetaPayload
    summary.value = boot.summary
    creatorsTree.value = boot.creators_tree
    if (boot.source_meta) setSourceMeta(boot.source_meta)
    plugins.value = boot.plugins
    syncPluginManifests(boot.plugins)
    cacheStats.value = boot.cache_stats
    scanning.value = Boolean(boot.scan_state?.scanning)
    if (boot.update_status) updateStatus.value = boot.update_status

    // 应用持久化设置（排序下拉框选择始终保留）
    if (boot.settings?.ui_state) boot.settings.ui_state.gallery_sort_by = normalizeClusterGallerySortBy(boot.settings.ui_state.gallery_sort_by)
    settings.value = boot.settings
    if (
      boot.initial_gallery?.items?.length &&
      !galleryCache.value &&
      boot.initial_gallery.sort_by === (settings.value.ui_state.gallery_sort_by || 'works_desc')
    ) {
      galleryCache.value = { creators: boot.initial_gallery.items, total: boot.initial_gallery.total, filterText: '',
        sortBy: boot.initial_gallery.sort_by, scrollTop: 0, refreshTick: refreshTick.value }
    }
    const defaultHomeView = settings.value.preferences.ui_layout === 'spatial' ? 'favorites' : 'gallery'
    if (isSecondaryWindow || !settings.value.preferences.restore_last_session) {
      settings.value.ui_state.active_view = defaultHomeView
    }
    if (
      settings.value.ui_state.active_view === 'work_folder' &&
      (!settings.value.ui_state.active_work_id || !settings.value.ui_state.active_work_source)
    ) {
      settings.value.ui_state.active_view = settings.value.ui_state.active_creator_id ? 'artist' : defaultHomeView
    }
    if (
      settings.value.ui_state.active_view === 'artist' &&
      !settings.value.ui_state.active_creator_id &&
      !String(settings.value.ui_state.active_author_handle || '').trim()
    ) {
      const firstList = Object.values(boot.creators_tree)[0]
      if (firstList?.length) {
        settings.value.ui_state.active_creator_id = firstList[0].id
        settings.value.ui_state.active_creator_source = firstList[0].source
      } else {
        settings.value.ui_state.active_view = defaultHomeView
      }
    }
    if (
      settings.value.preferences.ui_layout === 'spatial' &&
      !['favorites', 'favorites_folder', 'search', 'artist', 'work_folder', 'ai_failed'].includes(settings.value.ui_state.active_view)
    ) {
      settings.value.ui_state.active_view = 'favorites'
    }
    if (settings.value.ui_state.active_view !== 'settings') {
      previousNonSettingsView.value = settings.value.ui_state.active_view
    }

    if (
      !isSecondaryWindow &&
      settings.value.preferences.restore_last_session &&
      settings.value.ui_state.active_view !== defaultHomeView
    ) {
      seedHomeNavSnapshot(defaultHomeView)
    }
    pushNavSnapshot()
    connectWebSocket(boot.ws_url)

    if (plugins.value.some((p) => p.id === 'hunter')) {
      if (settings.value.ui_state.active_view === 'hunter_session') {
        await loadHunterSessions()
        if (!hunterSessions.value.length) {
          settings.value.ui_state.active_view = 'cat'
          settings.value.ui_state.active_plugin_id = 'hunter'
          previousNonSettingsView.value = 'cat'
          replaceCurrentNavSnapshot()
        }
      } else {
        loadHunterSessions().catch(() => {})
      }
    }

    ready.value = true
    setTimeout(() => {
      refreshPluginsList().catch(() => {})
    }, 2500)
  })

  watch(
    () => [ready.value, settings.value.ui_state.active_view] as const,
    ([isReady, activeView]) => {
      if (!isReady || activeView !== 'settings') return
      api
        .overviewCacheStats()
        .then((ov) => {
          if (ov?.cache_stats) cacheStats.value = ov.cache_stats
        })
        .catch(() => {})
      api
        .getSettings()
        .then((latest) => {
          if (latest?.preferences) {
            const localLayout = ready.value ? settings.value.preferences.ui_layout : undefined
            settings.value.preferences = { ...settings.value.preferences, ...latest.preferences, ...(localLayout ? { ui_layout: localLayout } : {}) }
          }
        })
        .catch(() => {})
    },
    { immediate: true },
  )

  async function triggerTeenModeReload() {
    if (reloadingForTeenMode) return
    await runTeenModeHomeReset({ settings, galleryCache, refreshTick, isSecondaryWindow, isDisposed: () => disposed,
      setResetting: (active) => { reloadingForTeenMode = active }, forceReturnHomeForTeenMode, refreshOverview,
      onRegisterTimer: (t) => { teenReloadTimer = t } })
  }

  watch(
    () => Boolean(settings.value.preferences.teen_mode),
    (enabled, prev) => {
      if (!ready.value || !enabled || prev !== false) return
      void triggerTeenModeReload()
    },
    { flush: 'sync' },
  )

  watch(
    () =>
      getEffectiveRatingFilterKey(settings.value.preferences.teen_mode,
        settings.value.preferences.content_filter_ratings),
    (nextKey, prevKey) => {
      if (!ready.value || prevKey === nextKey) return
      const allowed = resolveEffectiveAllowedRatings(settings.value.preferences.teen_mode,
        settings.value.preferences.content_filter_ratings)
      handleRatingFilterChanged(allowed)
    },
    { flush: 'sync' },
  )

  const offLocalFoldersChanged = onLocalFoldersChanged(() => { void refreshOverview(true) })

  onBeforeUnmount(() => {
    disposed = true
    offLocalFoldersChanged()
    cleanupShellTimers()
    if (overviewTimer) clearTimeout(overviewTimer)
    if (teenReloadTimer) { clearTimeout(teenReloadTimer); teenReloadTimer = null }
    window.removeEventListener('mousedown', onGlobalMouseDown, true)
    window.removeEventListener('mouseup', onGlobalMouseUp, true)
    window.removeEventListener('keydown', onGlobalKeydown)
    ;(window as any).chrome?.webview?.removeEventListener?.('message', onHostWebMessage)
    disconnectWebSocket()
  })

  return { scheduleRefreshOverview, refreshOverview, refreshPluginsList, onPluginUpdated, navigateTo, onSelectGallery,
    onSelectFavorites, onOpenFavoritesFolder, onSelectTrash, onSelectCatsGlobal, onSelectCatsGlobalPage, onSelectPlugin, openPluginConfig,
    onSelectPluginPage, onSelectCreator, onSelectAuthorFolder, onOpenAiFailedFolder, onOpenWorkFolder, onOpenWorkSeries, onSelectWorkChapter,
    onBackFromWorkFolder, onLeaveWorkFolder, onToggleSettings, resolveSearchTab, onUpdateSearchTab, onSubmitSearch,
    onSearchAuthor, onClearSearch, onSearchTag, onOpenNewWindow }
}
