import { onBeforeUnmount, ref, type Ref } from 'vue'
import type { ActiveViewType, AppSettings, DetailContext, NlTagGroup, WorkItem } from '../types'
import type { AiSearchMeta } from './useAiTagSearch'
import type { SearchResultTab } from './search/searchResultTabs'
import type { WorkChapterGroup } from './useWorkFolderLoader'
import type { SpatialFolderPickerSource } from './spatial/spatialStageState'

export interface SpatialNavStateSnapshot {
  spatialPickerOpen?: SpatialFolderPickerSource | null
  folderReturnPicker?: SpatialFolderPickerSource | null
}

export interface SpatialNavStateAdapter {
  capture: () => SpatialNavStateSnapshot
  apply: (
    entry: NavHistoryEntry,
    spatial: {
      spatialPickerOpen: SpatialFolderPickerSource | null
      folderReturnPicker: SpatialFolderPickerSource | null
    },
  ) => void
  interceptForward?: (cursor: number) => boolean
  syncCursor?: (cursor: number) => void
  onBranchTruncated?: (fromCursor: number) => void
}

let activeSpatialNavAdapter: SpatialNavStateAdapter | null = null
let activeNavCursorGetter: (() => number) | null = null

/** 注册沉浸空间历史快照适配器（用于在不修改顶层装配入口的前提下同步 picker/folderReturnPicker） */
export function registerSpatialNavStateAdapter(adapter: SpatialNavStateAdapter): () => void {
  activeSpatialNavAdapter = adapter
  if (activeNavCursorGetter) {
    adapter.syncCursor?.(activeNavCursorGetter())
  }
  return () => {
    if (activeSpatialNavAdapter === adapter) {
      activeSpatialNavAdapter = null
    }
  }
}

export interface NavHistoryEntry {
  view: ActiveViewType
  pluginId: string
  pluginPageId: string
  catsGlobalPageId: string
  creatorId: number | null
  creatorSource: string
  artistAuthorHandle?: string
  artistAuthorLabel?: string
  workId: number | null
  workSource: string
  workChapterKey: string | null
  workSeriesId: number | null
  hunterSessionId: string | null
  searchQuery: string
  searchAuthorHandle: string
  searchTab?: SearchResultTab
  aiSearchGroups?: NlTagGroup[]
  aiSearchRawQuery?: string
  aiSearchMeta?: AiSearchMeta | null
  /** 沉浸空间当前打开的选夹浮层（cluster / mindmap） */
  spatialPickerOpen?: SpatialFolderPickerSource | null
  /** 沉浸空间当前文件夹的返回来源（cluster / mindmap） */
  folderReturnPicker?: SpatialFolderPickerSource | null
  detail: {
    listTitle: string
    items: WorkItem[]
    currentIndex: number
    mediaIndex: number
    originView: ActiveViewType
    workFolderMode?: boolean
    seriesChapters?: WorkChapterGroup[]
    seriesTitle?: string
  } | null
}

export interface UseNavHistoryOptions {
  settings: Ref<AppSettings>
  activePluginPageId: Ref<string>
  activeCatsGlobalPageId: Ref<string>
  activeWorkChapterKey: Ref<string | null>
  activeWorkSeriesId: Ref<number | null>
  searchInput: Ref<string>
  committedSearch: Ref<string>
  committedSearchAuthor: Ref<string>
  activeSearchTab?: Ref<SearchResultTab>
  aiSearchGroups?: Ref<NlTagGroup[]>
  aiSearchRawQuery?: Ref<string>
  aiSearchMeta?: Ref<AiSearchMeta | null>
  onRestoreAiSearch?: (groups?: NlTagGroup[], rawQuery?: string, meta?: AiSearchMeta | null) => void
  previousNonSettingsView: Ref<ActiveViewType>
  detailContext: Ref<DetailContext | null>
  schedulePersistUiState: () => void
  /** 返回前置拦截：返回 true 表示已被当前外层宿主消费（如沉浸空间回收站/图库），不再退栈 */
  onBeforeBack?: () => boolean
  /** 前进前置钩子：确认历史栈可前进并即将切换前调用（如关闭覆盖其上的回收站） */
  onBeforeForward?: () => void
  /** 读取当前沉浸空间选夹浮层与文件夹返回来源快照 */
  onCaptureSpatialState?: () => SpatialNavStateSnapshot
  /** 应用历史条目时恢复沉浸空间选夹浮层与文件夹返回来源快照 */
  onApplySpatialState?: SpatialNavStateAdapter['apply']
}

export function useNavHistory(opts: UseNavHistoryOptions) {
  const navHistory = ref<NavHistoryEntry[]>([])
  const navCursor = ref(-1)
  const isHistoryNavigating = ref(false)
  let lastSideNavAt = 0
  let navResetTimer: ReturnType<typeof setTimeout> | null = null
  const cursorGetter = () => navCursor.value
  activeNavCursorGetter = cursorGetter
  activeSpatialNavAdapter?.syncCursor?.(navCursor.value)

  function markHistoryNavigating() {
    isHistoryNavigating.value = true
    if (navResetTimer) clearTimeout(navResetTimer)
    navResetTimer = setTimeout(() => {
      navResetTimer = null
      isHistoryNavigating.value = false
    }, 80)
  }

  function captureCurrentNavEntry(): NavHistoryEntry {
    const ui = opts.settings.value.ui_state
    const spatial = opts.onCaptureSpatialState
      ? opts.onCaptureSpatialState()
      : activeSpatialNavAdapter?.capture()
    return {
      view: ui.active_view,
      pluginId: ui.active_plugin_id,
      pluginPageId: opts.activePluginPageId.value || 'logs',
      catsGlobalPageId: opts.activeCatsGlobalPageId.value || 'plugins',
      creatorId: ui.active_creator_id,
      creatorSource: ui.active_creator_source || '',
      artistAuthorHandle: ui.active_author_handle || '',
      artistAuthorLabel: ui.active_author_label || '',
      workId: ui.active_work_id ?? null,
      workSource: ui.active_work_source || '',
      workChapterKey: opts.activeWorkChapterKey.value || null,
      workSeriesId: opts.activeWorkSeriesId.value || null,
      hunterSessionId: ui.active_hunter_session_id || null,
      searchQuery: opts.committedSearch.value,
      searchAuthorHandle: opts.committedSearchAuthor.value,
      searchTab: ui.active_view === 'search' ? opts.activeSearchTab?.value : undefined,
      aiSearchGroups:
        ui.active_view === 'search' && opts.aiSearchGroups?.value?.length
          ? opts.aiSearchGroups.value.map((g) => ({ ...g, tags: [...g.tags],
            display_tags: [...(g.display_tags || [])] }))
          : [],
      aiSearchRawQuery:
        ui.active_view === 'search' && opts.aiSearchGroups?.value?.length
          ? opts.aiSearchRawQuery?.value || ''
          : '',
      aiSearchMeta:
        ui.active_view === 'search' && opts.aiSearchGroups?.value?.length && opts.aiSearchMeta?.value
          ? { ...opts.aiSearchMeta.value }
          : null,
      spatialPickerOpen: spatial?.spatialPickerOpen ?? null,
      folderReturnPicker: spatial?.folderReturnPicker ?? null,
      detail: opts.detailContext.value
        ? { listTitle: opts.detailContext.value.listTitle, items: opts.detailContext.value.items,
          currentIndex: opts.detailContext.value.currentIndex,
          mediaIndex: opts.detailContext.value.initialMediaIndex || 0, originView: opts.detailContext.value.originView,
          workFolderMode: opts.detailContext.value.workFolderMode,
          seriesChapters: opts.detailContext.value.seriesChapters, seriesTitle: opts.detailContext.value.seriesTitle }
        : null,
    }
  }

  function isSameNavEntry(a: NavHistoryEntry, b: NavHistoryEntry): boolean {
    if (Boolean(a.detail) !== Boolean(b.detail)) return false
    if (a.detail && b.detail) {
      const aWork = a.detail.items[a.detail.currentIndex]
      const bWork = b.detail.items[b.detail.currentIndex]
      return (
        a.detail.listTitle === b.detail.listTitle &&
        Boolean(a.detail.workFolderMode) === Boolean(b.detail.workFolderMode) &&
        aWork?.id === bWork?.id &&
        aWork?.source === bWork?.source
      )
    }
    return (
      a.view === b.view &&
      a.pluginId === b.pluginId &&
      (a.view !== 'cat' || a.pluginPageId === b.pluginPageId) &&
      (a.view !== 'cats_global' || a.catsGlobalPageId === b.catsGlobalPageId) &&
      a.creatorId === b.creatorId &&
      a.creatorSource === b.creatorSource &&
      (a.artistAuthorHandle || '') === (b.artistAuthorHandle || '') &&
      a.workId === b.workId &&
      a.workSource === b.workSource &&
      a.workChapterKey === b.workChapterKey &&
      a.workSeriesId === b.workSeriesId &&
      a.hunterSessionId === b.hunterSessionId &&
      a.searchQuery === b.searchQuery &&
      a.searchAuthorHandle === b.searchAuthorHandle &&
      (a.view !== 'search' || (a.searchTab ?? 'works') === (b.searchTab ?? 'works'))
    )
  }

  function createHomeNavEntry(homeView: ActiveViewType): NavHistoryEntry {
    return { view: homeView, pluginId: '', pluginPageId: 'logs', catsGlobalPageId: 'plugins', creatorId: null,
      creatorSource: '', artistAuthorHandle: '', artistAuthorLabel: '',
      workId: null, workSource: '', workChapterKey: null, workSeriesId: null, hunterSessionId: null,
      searchQuery: '', searchAuthorHandle: '', searchTab: undefined, aiSearchGroups: [], aiSearchRawQuery: '',
      aiSearchMeta: null, spatialPickerOpen: null, folderReturnPicker: null, detail: null }
  }

  /** 冷启动恢复非主页视图时，预置一条干净的主页底栈快照（不改动外部 ui_state，不触发持久化） */
  function seedHomeNavSnapshot(homeView: ActiveViewType) {
    const snap = createHomeNavEntry(homeView)
    const cur = navHistory.value[navCursor.value]
    if (cur && isSameNavEntry(cur, snap)) {
      navHistory.value[navCursor.value] = snap
      return
    }
    const prevCursor = navCursor.value
    activeSpatialNavAdapter?.onBranchTruncated?.(prevCursor)
    navHistory.value = [snap]
    navCursor.value = 0
    activeSpatialNavAdapter?.syncCursor?.(navCursor.value)
  }

  /** 清空全部前进/后退历史栈并重置当前为干净主页快照（如开启青少年模式） */
  function resetToHomeSnapshot(homeView: ActiveViewType) {
    if (navResetTimer) {
      clearTimeout(navResetTimer)
      navResetTimer = null
    }
    isHistoryNavigating.value = false
    const prevCursor = navCursor.value
    activeSpatialNavAdapter?.onBranchTruncated?.(prevCursor)
    navHistory.value = [createHomeNavEntry(homeView)]
    navCursor.value = 0
    activeSpatialNavAdapter?.syncCursor?.(navCursor.value)
  }

  function pushNavSnapshot() {
    const snap = captureCurrentNavEntry()
    const cur = navHistory.value[navCursor.value]
    if (cur && isSameNavEntry(cur, snap)) {
      navHistory.value[navCursor.value] = snap
      return
    }
    const prevCursor = navCursor.value
    activeSpatialNavAdapter?.onBranchTruncated?.(prevCursor)
    if (navCursor.value < navHistory.value.length - 1) {
      navHistory.value.splice(navCursor.value + 1)
    }
    navHistory.value.push(snap)
    if (navHistory.value.length > 80) {
      navHistory.value.shift()
    }
    navCursor.value = navHistory.value.length - 1
    activeSpatialNavAdapter?.syncCursor?.(navCursor.value)
  }

  function replaceCurrentNavSnapshot() {
    const snap = captureCurrentNavEntry()
    if (navCursor.value >= 0 && navCursor.value < navHistory.value.length) {
      navHistory.value[navCursor.value] = snap
    } else {
      pushNavSnapshot()
    }
  }

  function peekPreviousNavEntry(): NavHistoryEntry | null {
    return navCursor.value > 0 ? navHistory.value[navCursor.value - 1] || null : null
  }

  function applyNavEntry(entry: NavHistoryEntry) {
    opts.settings.value.ui_state.active_view = entry.view
    opts.settings.value.ui_state.active_plugin_id = entry.pluginId
    opts.activePluginPageId.value = entry.pluginPageId || 'logs'
    opts.activeCatsGlobalPageId.value = entry.catsGlobalPageId || 'plugins'
    opts.settings.value.ui_state.active_creator_id = entry.creatorId
    opts.settings.value.ui_state.active_creator_source = entry.creatorSource
    opts.settings.value.ui_state.active_author_handle = entry.artistAuthorHandle || ''
    opts.settings.value.ui_state.active_author_label = entry.artistAuthorLabel || ''
    opts.settings.value.ui_state.active_work_id = entry.workId
    opts.settings.value.ui_state.active_work_source = entry.workSource
    opts.activeWorkChapterKey.value = entry.workChapterKey || null
    opts.activeWorkSeriesId.value = entry.workSeriesId || null
    opts.settings.value.ui_state.active_hunter_session_id = entry.hunterSessionId
    opts.committedSearch.value = entry.searchQuery
    opts.committedSearchAuthor.value = entry.searchAuthorHandle || ''
    if (opts.activeSearchTab) {
      opts.activeSearchTab.value = entry.searchTab ?? 'works'
    }
    opts.onRestoreAiSearch?.(entry.aiSearchGroups, entry.aiSearchRawQuery, entry.aiSearchMeta)
    opts.searchInput.value = entry.aiSearchRawQuery || entry.searchQuery
    if (entry.view !== 'settings' && entry.view !== 'search') {
      opts.previousNonSettingsView.value = entry.view
    }
    if (entry.detail) {
      opts.detailContext.value = { listTitle: entry.detail.listTitle, items: entry.detail.items,
        currentIndex: entry.detail.currentIndex, initialMediaIndex: entry.detail.mediaIndex,
        originView: entry.detail.originView, workFolderMode: entry.detail.workFolderMode,
        seriesChapters: entry.detail.seriesChapters, seriesTitle: entry.detail.seriesTitle }
    } else {
      opts.detailContext.value = null
    }
    const applySpatial = opts.onApplySpatialState ?? activeSpatialNavAdapter?.apply
    applySpatial?.(entry, { spatialPickerOpen: entry.spatialPickerOpen ?? null,
      folderReturnPicker: entry.folderReturnPicker ?? null })
    opts.schedulePersistUiState()
  }

  function navigateHistoryBack() {
    const now = performance.now()
    if (now - lastSideNavAt < 45) return
    lastSideNavAt = now
    if (opts.onBeforeBack?.()) return
    if (navCursor.value <= 0) return
    markHistoryNavigating()
    navCursor.value--
    activeSpatialNavAdapter?.syncCursor?.(navCursor.value)
    applyNavEntry(navHistory.value[navCursor.value])
  }

  function navigateHistoryForward() {
    const now = performance.now()
    if (now - lastSideNavAt < 45) return
    lastSideNavAt = now
    if (activeSpatialNavAdapter?.interceptForward?.(navCursor.value)) return true
    if (navCursor.value >= navHistory.value.length - 1) return
    opts.onBeforeForward?.()
    markHistoryNavigating()
    navCursor.value++
    activeSpatialNavAdapter?.syncCursor?.(navCursor.value)
    applyNavEntry(navHistory.value[navCursor.value])
  }

  function onGlobalMouseDown(ev: MouseEvent) {
    if (ev.button === 3 || ev.button === 4) {
      ev.preventDefault()
    }
  }

  function onGlobalMouseUp(ev: MouseEvent) {
    if (ev.button === 3) {
      ev.preventDefault()
      navigateHistoryBack()
    } else if (ev.button === 4) {
      ev.preventDefault()
      navigateHistoryForward()
    }
  }

  function onHostWebMessage(ev: MessageEvent) {
    if (ev.data === 'nav_back') {
      navigateHistoryBack()
    } else if (ev.data === 'nav_forward') {
      navigateHistoryForward()
    }
  }

  onBeforeUnmount(() => {
    if (activeNavCursorGetter === cursorGetter) {
      activeNavCursorGetter = null
    }
    if (navResetTimer) {
      clearTimeout(navResetTimer)
      navResetTimer = null
    }
  })

  return { navHistory, navCursor, isHistoryNavigating, seedHomeNavSnapshot, resetToHomeSnapshot, pushNavSnapshot,
    replaceCurrentNavSnapshot, peekPreviousNavEntry, navigateHistoryBack, navigateHistoryForward, onGlobalMouseDown,
    onGlobalMouseUp, onHostWebMessage }
}
