// @role: 鼠标侧键后退/前进与沉浸空间回收站分层返回闭环单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import { ref } from 'vue'
import { useNavHistory } from '../../useNavHistory.ts'
import { buildCapabilitiesBySource, buildSearchScrollKey, extractQuerySourceFilter, formatSearchTabTitle, getSearchTabEmptyText, getSearchTabListTitle, getSearchTabLoadingText, isFolderSource, resolveDefaultSearchTab, SEARCH_RESULT_TABS, workKindForSearchTab, type SearchResultTab } from '../../search/searchResultTabs.ts'
import {
  DEFAULT_FOLDER_PICKER_SOURCE,
  makeSpatialFolderEntryKey,
  normalizeFolderPickerSource,
  resolveSpatialBackAction,
  type SpatialFolderEntryRecord,
  type SpatialFolderPickerSource,
} from '../spatialStageState.ts'
import type { ActiveViewType, AppSettings, DetailContext, WorkItem } from '../../../types/index.ts'

function createWork(id: number, source = 'twitter'): WorkItem {
  return {
    id,
    source,
    creator_id: 1,
    creator_name: 'tester',
    creator_handle: 'tester',
    text: `work-${id}`,
    is_favorite: 0,
    media_type: 'image',
    photo_count: 1,
    video_count: 0,
    like_count: 0,
    published_at: 1000 + id,
  } as WorkItem
}

function createHarness(initialView: ActiveViewType = 'favorites') {
  const settings = ref({
    ui_state: {
      active_view: initialView,
      active_plugin_id: '',
      active_creator_id: null,
      active_creator_source: '',
      active_work_id: null,
      active_work_source: '',
      active_hunter_session_id: null,
    },
  } as AppSettings)
  const activePluginPageId = ref('logs')
  const activeCatsGlobalPageId = ref('plugins')
  const activeWorkChapterKey = ref<string | null>(null)
  const activeWorkSeriesId = ref<number | null>(null)
  const searchInput = ref('')
  const committedSearch = ref('')
  const committedSearchAuthor = ref('')
  const previousNonSettingsView = ref<ActiveViewType>(initialView)
  const detailContext = ref<DetailContext | null>(null)

  const trashOpen = ref(false)
  const libraryOpen = ref(false)
  const activePickerSource = ref<SpatialFolderPickerSource>(DEFAULT_FOLDER_PICKER_SOURCE)
  const folderEntryStack = ref<SpatialFolderEntryRecord[]>([])
  const reopenTrashAfterDetail = ref(false)
  let pendingReopenPickerSource: SpatialFolderPickerSource | null = null
  let pendingForwardFromPicker: SpatialFolderPickerSource | null = null
  let spatialMode = true
  let forwardHookCalls = 0
  let mockNow = 1000
  const origPerfNow = performance.now.bind(performance)
  performance.now = () => mockNow

  function advanceMs(ms: number) {
    mockNow += ms
  }

  function currentFolderKey() {
    const ui = settings.value.ui_state
    return makeSpatialFolderEntryKey({
      activeView: ui.active_view,
      creatorId: ui.active_creator_id,
      creatorSource: ui.active_creator_source,
      workId: ui.active_work_id,
      workSource: ui.active_work_source,
      seriesId: activeWorkSeriesId.value,
    })
  }

  function matchingFolderEntry(): SpatialFolderEntryRecord | null {
    const stack = folderEntryStack.value
    const top = stack[stack.length - 1]
    if (!top) return null
    const cur = currentFolderKey()
    return cur && top.key === cur ? top : null
  }

  function syncStageAfterHistoryNav() {
    if (pendingReopenPickerSource) {
      activePickerSource.value = pendingReopenPickerSource
      pendingReopenPickerSource = null
      libraryOpen.value = true
      return
    }
    if (pendingForwardFromPicker) {
      const fwd = pendingForwardFromPicker
      pendingForwardFromPicker = null
      const cur = currentFolderKey()
      if (cur) folderEntryStack.value = [...folderEntryStack.value, { key: cur, pickerSource: fwd }]
    }
  }

  function closeTrashStage() {
    reopenTrashAfterDetail.value = false
    trashOpen.value = false
  }

  function syncDetailTrashWatch(isOpen: boolean) {
    if (isOpen) {
      if (trashOpen.value) {
        reopenTrashAfterDetail.value = true
        trashOpen.value = false
      }
    } else if (reopenTrashAfterDetail.value) {
      reopenTrashAfterDetail.value = false
      trashOpen.value = true
    }
  }

  function openFolderFromPicker(
    entry: {
      view: 'artist' | 'work_folder'
      creatorId?: number | null
      creatorSource?: string
      workId?: number | null
      workSource?: string
      seriesId?: number | null
    },
    pickerSource?: SpatialFolderPickerSource,
  ) {
    const resolvedSource = normalizeFolderPickerSource(pickerSource ?? activePickerSource.value)
    const ui = settings.value.ui_state
    ui.active_view = entry.view
    if (entry.view === 'artist') {
      ui.active_creator_id = entry.creatorId ?? null
      ui.active_creator_source = entry.creatorSource ?? ''
      ui.active_work_id = null
      ui.active_work_source = ''
      activeWorkSeriesId.value = null
    } else {
      ui.active_work_id = entry.workId ?? null
      ui.active_work_source = entry.workSource ?? ''
      activeWorkSeriesId.value = entry.seriesId ?? null
    }
    const key = currentFolderKey()
    if (key) {
      folderEntryStack.value = [...folderEntryStack.value, { key, pickerSource: resolvedSource }]
    }
    libraryOpen.value = false
    nav.pushNavSnapshot()
  }

  function handleSpatialBack(): boolean {
    const matched = matchingFolderEntry()
    const action = resolveSpatialBackAction({
      libraryOpen: libraryOpen.value,
      trashOpen: trashOpen.value,
      detailOpen: Boolean(detailContext.value),
      folderReturnPickerSource: matched?.pickerSource ?? null,
    })
    if (action === 'close_trash') {
      closeTrashStage()
      return true
    }
    if (action === 'close_library') {
      libraryOpen.value = false
      return true
    }
    if (action === 'return_to_picker' && matched) {
      folderEntryStack.value = folderEntryStack.value.slice(0, -1)
      if (nav.navCursor.value > 0) {
        pendingReopenPickerSource = matched.pickerSource
        return false
      }
      activePickerSource.value = matched.pickerSource
      libraryOpen.value = true
      return true
    }
    return false
  }

  const nav = useNavHistory({
    settings,
    activePluginPageId,
    activeCatsGlobalPageId,
    activeWorkChapterKey,
    activeWorkSeriesId,
    searchInput,
    committedSearch,
    committedSearchAuthor,
    previousNonSettingsView,
    detailContext,
    schedulePersistUiState: () => {},
    onBeforeBack: () => (spatialMode ? handleSpatialBack() : false),
    onBeforeForward: () => {
      if (!spatialMode) return
      forwardHookCalls += 1
      if (libraryOpen.value) {
        pendingForwardFromPicker = activePickerSource.value
        libraryOpen.value = false
      }
      if (trashOpen.value) closeTrashStage()
    },
  })

  function openDetail(workId: number) {
    detailContext.value = {
      listTitle: '回收站',
      items: [createWork(workId)],
      currentIndex: 0,
      initialMediaIndex: 0,
      originView: settings.value.ui_state.active_view,
    }
    syncDetailTrashWatch(true)
    nav.pushNavSnapshot()
  }

  function fireMouseBack() {
    let prevented = false
    nav.onGlobalMouseUp({
      button: 3,
      preventDefault() {
        prevented = true
      },
    } as MouseEvent)
    syncStageAfterHistoryNav()
    syncDetailTrashWatch(Boolean(detailContext.value))
    return prevented
  }

  function fireHostBack() {
    nav.onHostWebMessage({ data: 'nav_back' } as MessageEvent)
    syncStageAfterHistoryNav()
    syncDetailTrashWatch(Boolean(detailContext.value))
  }

  function fireMouseForward() {
    let prevented = false
    nav.onGlobalMouseUp({
      button: 4,
      preventDefault() {
        prevented = true
      },
    } as MouseEvent)
    syncStageAfterHistoryNav()
    syncDetailTrashWatch(Boolean(detailContext.value))
    return prevented
  }

  function dispose() {
    performance.now = origPerfNow
  }

  return {
    settings,
    detailContext,
    trashOpen,
    libraryOpen,
    activePickerSource,
    folderEntryStack,
    reopenTrashAfterDetail,
    nav,
    advanceMs,
    openDetail,
    openFolderFromPicker,
    fireMouseBack,
    fireHostBack,
    fireMouseForward,
    canGoBackToPicker: () =>
      !detailContext.value && !trashOpen.value && !libraryOpen.value && matchingFolderEntry() !== null,
    setSpatialMode: (val: boolean) => {
      spatialMode = val
    },
    getForwardHookCalls: () => forwardHookCalls,
    dispose,
  }
}

test('spatial trash closes on mouse side back even when navCursor is 0 (from home)', () => {
  const h = createHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    assert.equal(h.nav.navCursor.value, 0)

    h.trashOpen.value = true
    assert.equal(h.fireMouseBack(), true)
    assert.equal(h.trashOpen.value, false)
    assert.equal(h.settings.value.ui_state.active_view, 'favorites')
    assert.equal(h.nav.navCursor.value, 0)

    // 宿主 nav_back 同样可以关闭回收站
    h.advanceMs(100)
    h.trashOpen.value = true
    h.fireHostBack()
    assert.equal(h.trashOpen.value, false)
    assert.equal(h.settings.value.ui_state.active_view, 'favorites')
  } finally {
    h.dispose()
  }
})

test('spatial trash returns to artist/search folder first, then pops history on next back', () => {
  const h = createHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    h.settings.value.ui_state.active_view = 'artist'
    h.settings.value.ui_state.active_creator_id = 42
    h.settings.value.ui_state.active_creator_source = 'twitter'
    h.nav.pushNavSnapshot()
    assert.equal(h.nav.navCursor.value, 1)

    h.trashOpen.value = true
    // 同一次侧键点击同时触发宿主 nav_back 与 DOM mouseup 时，防抖保证只关回收站不连退两级
    h.fireHostBack()
    h.advanceMs(5)
    h.fireMouseBack()
    assert.equal(h.trashOpen.value, false)
    assert.equal(h.settings.value.ui_state.active_view, 'artist')
    assert.equal(h.nav.navCursor.value, 1)

    // 再次按下侧键，正常退回主页
    h.advanceMs(100)
    h.fireMouseBack()
    assert.equal(h.settings.value.ui_state.active_view, 'favorites')
    assert.equal(h.nav.navCursor.value, 0)
  } finally {
    h.dispose()
  }
})

test('spatial trash with open detail steps back: detail -> trash -> underlying page -> home', () => {
  const h = createHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    h.settings.value.ui_state.active_view = 'artist'
    h.settings.value.ui_state.active_creator_id = 7
    h.settings.value.ui_state.active_creator_source = 'pixiv'
    h.nav.pushNavSnapshot()

    // 打开回收站 -> 打开回收站内大图
    h.trashOpen.value = true
    h.openDetail(901)
    assert.equal(h.trashOpen.value, false)
    assert.equal(h.reopenTrashAfterDetail.value, true)
    assert.ok(h.detailContext.value)

    // 第一次侧键：关闭大图并恢复回收站
    h.fireMouseBack()
    assert.equal(h.detailContext.value, null)
    assert.equal(h.trashOpen.value, true)
    assert.equal(h.reopenTrashAfterDetail.value, false)
    assert.equal(h.nav.navCursor.value, 1)

    // 第二次侧键：关闭回收站并回到画师文件夹
    h.advanceMs(100)
    h.fireMouseBack()
    assert.equal(h.trashOpen.value, false)
    assert.equal(h.settings.value.ui_state.active_view, 'artist')
    assert.equal(h.nav.navCursor.value, 1)

    // 第三次侧键：从画师文件夹退回主页
    h.advanceMs(100)
    h.fireMouseBack()
    assert.equal(h.settings.value.ui_state.active_view, 'favorites')
    assert.equal(h.nav.navCursor.value, 0)
  } finally {
    h.dispose()
  }
})

test('spatial trash layered over library closes trash first, then library, without popping history', () => {
  const h = createHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    h.libraryOpen.value = true
    h.trashOpen.value = true

    h.fireMouseBack()
    assert.equal(h.trashOpen.value, false)
    assert.equal(h.libraryOpen.value, true)
    assert.equal(h.nav.navCursor.value, 0)

    h.advanceMs(100)
    h.fireMouseBack()
    assert.equal(h.libraryOpen.value, false)
    assert.equal(h.nav.navCursor.value, 0)
  } finally {
    h.dispose()
  }
})

test('onBeforeForward only triggers and closes trash when forward history exists', () => {
  const h = createHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    h.trashOpen.value = true
    // 无前进历史时不应误关回收站
    h.fireMouseForward()
    assert.equal(h.trashOpen.value, true)
    assert.equal(h.getForwardHookCalls(), 0)

    // 建立可前进栈：favorites -> artist -> back(favorites) -> open trash -> forward(artist)
    h.trashOpen.value = false
    h.settings.value.ui_state.active_view = 'artist'
    h.settings.value.ui_state.active_creator_id = 3
    h.settings.value.ui_state.active_creator_source = 'twitter'
    h.nav.pushNavSnapshot()
    h.advanceMs(100)
    h.fireMouseBack()
    assert.equal(h.settings.value.ui_state.active_view, 'favorites')

    h.trashOpen.value = true
    h.advanceMs(100)
    h.fireMouseForward()
    assert.equal(h.getForwardHookCalls(), 1)
    assert.equal(h.trashOpen.value, false)
    assert.equal(h.settings.value.ui_state.active_view, 'artist')
    assert.equal(h.nav.navCursor.value, 1)
  } finally {
    h.dispose()
  }
})

test('classic workbench trash back/forward works unaffected via normal nav history', () => {
  const h = createHarness('gallery')
  try {
    h.setSpatialMode(false)
    h.nav.pushNavSnapshot()

    h.settings.value.ui_state.active_view = 'trash'
    h.nav.pushNavSnapshot()
    h.openDetail(55)
    assert.equal(h.nav.navCursor.value, 2)

    // 大图 -> 经典回收站 -> 图库 -> 前进回经典回收站
    h.fireMouseBack()
    assert.equal(h.detailContext.value, null)
    assert.equal(h.settings.value.ui_state.active_view, 'trash')
    assert.equal(h.nav.navCursor.value, 1)

    h.advanceMs(100)
    h.fireMouseBack()
    assert.equal(h.settings.value.ui_state.active_view, 'gallery')
    assert.equal(h.nav.navCursor.value, 0)

    h.advanceMs(100)
    h.fireMouseForward()
    assert.equal(h.settings.value.ui_state.active_view, 'trash')
    assert.equal(h.nav.navCursor.value, 1)
  } finally {
    h.dispose()
  }
})

test('folder entered from mindmap picker returns to picker, then closes to home, and forward restores return source', () => {
  const h = createHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    h.libraryOpen.value = true
    h.activePickerSource.value = 'mindmap'

    h.openFolderFromPicker({ view: 'artist', creatorId: 42, creatorSource: 'twitter' }, 'mindmap')
    assert.equal(h.libraryOpen.value, false)
    assert.equal(h.canGoBackToPicker(), true)
    assert.equal(h.nav.navCursor.value, 1)

    // First back returns to mindmap picker while popping history back to home (no loop)
    h.fireMouseBack()
    assert.equal(h.libraryOpen.value, true)
    assert.equal(h.activePickerSource.value, 'mindmap')
    assert.equal(h.settings.value.ui_state.active_view, 'favorites')
    assert.equal(h.nav.navCursor.value, 0)

    // Forward enters artist folder again and restores picker return source
    h.advanceMs(100)
    h.fireMouseForward()
    assert.equal(h.libraryOpen.value, false)
    assert.equal(h.settings.value.ui_state.active_view, 'artist')
    assert.equal(h.canGoBackToPicker(), true)
    assert.equal(h.nav.navCursor.value, 1)

    // Back -> picker -> Back -> home
    h.advanceMs(100)
    h.fireHostBack()
    assert.equal(h.libraryOpen.value, true)
    assert.equal(h.activePickerSource.value, 'mindmap')
    assert.equal(h.nav.navCursor.value, 0)

    h.advanceMs(100)
    h.fireMouseBack()
    assert.equal(h.libraryOpen.value, false)
    assert.equal(h.settings.value.ui_state.active_view, 'favorites')
    assert.equal(h.nav.navCursor.value, 0)
  } finally {
    h.dispose()
  }
})

test('custom picker source (Task 5 cluster) and navCursor=0 return straight to original picker', () => {
  const h = createHarness('favorites')
  try {
    h.activePickerSource.value = 'cluster'
    h.openFolderFromPicker({ view: 'work_folder', workId: 88, workSource: 'pixiv', seriesId: 5 }, 'cluster')
    assert.equal(h.nav.navCursor.value, 0)
    assert.equal(h.canGoBackToPicker(), true)

    h.fireMouseBack()
    assert.equal(h.libraryOpen.value, true)
    assert.equal(h.activePickerSource.value, 'cluster')
    assert.equal(h.nav.navCursor.value, 0)
  } finally {
    h.dispose()
  }
})

test('nested work_folder inside artist steps back: work_folder -> artist -> picker -> home', () => {
  const h = createHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    h.libraryOpen.value = true
    h.openFolderFromPicker({ view: 'artist', creatorId: 10, creatorSource: 'twitter' }, 'mindmap')
    assert.equal(h.nav.navCursor.value, 1)

    // Open sub work_folder inside artist
    h.settings.value.ui_state.active_view = 'work_folder'
    h.settings.value.ui_state.active_work_id = 555
    h.settings.value.ui_state.active_work_source = 'twitter'
    h.nav.pushNavSnapshot()
    assert.equal(h.nav.navCursor.value, 2)
    assert.equal(h.canGoBackToPicker(), false)

    // Back #1: return to artist folder
    h.fireMouseBack()
    assert.equal(h.libraryOpen.value, false)
    assert.equal(h.settings.value.ui_state.active_view, 'artist')
    assert.equal(h.nav.navCursor.value, 1)
    assert.equal(h.canGoBackToPicker(), true)

    // Back #2: return to mindmap picker
    h.advanceMs(100)
    h.fireMouseBack()
    assert.equal(h.libraryOpen.value, true)
    assert.equal(h.activePickerSource.value, 'mindmap')
    assert.equal(h.nav.navCursor.value, 0)

    // Back #3: close picker to home
    h.advanceMs(100)
    h.fireMouseBack()
    assert.equal(h.libraryOpen.value, false)
    assert.equal(h.settings.value.ui_state.active_view, 'favorites')
  } finally {
    h.dispose()
  }
})

test('detail inside picker-entered folder steps back: detail -> folder -> picker -> home', () => {
  const h = createHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    h.libraryOpen.value = true
    h.openFolderFromPicker({ view: 'artist', creatorId: 12, creatorSource: 'pixiv' }, 'mindmap')
    h.openDetail(701)
    assert.equal(h.nav.navCursor.value, 2)
    assert.ok(h.detailContext.value)

    // Back #1: close detail, stay in artist folder
    h.fireMouseBack()
    assert.equal(h.detailContext.value, null)
    assert.equal(h.libraryOpen.value, false)
    assert.equal(h.settings.value.ui_state.active_view, 'artist')
    assert.equal(h.nav.navCursor.value, 1)
    assert.equal(h.canGoBackToPicker(), true)

    // Back #2: return to mindmap picker
    h.advanceMs(100)
    h.fireMouseBack()
    assert.equal(h.libraryOpen.value, true)
    assert.equal(h.activePickerSource.value, 'mindmap')
    assert.equal(h.nav.navCursor.value, 0)

    // Back #3: close picker to home
    h.advanceMs(100)
    h.fireMouseBack()
    assert.equal(h.libraryOpen.value, false)
    assert.equal(h.settings.value.ui_state.active_view, 'favorites')
  } finally {
    h.dispose()
  }
})

test('trash layered over picker-entered folder steps back: trash -> folder -> picker -> home', () => {
  const h = createHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    h.libraryOpen.value = true
    h.openFolderFromPicker({ view: 'artist', creatorId: 21, creatorSource: 'twitter' }, 'mindmap')
    h.trashOpen.value = true

    h.fireMouseBack()
    assert.equal(h.trashOpen.value, false)
    assert.equal(h.libraryOpen.value, false)
    assert.equal(h.settings.value.ui_state.active_view, 'artist')
    assert.equal(h.nav.navCursor.value, 1)

    h.advanceMs(100)
    h.fireMouseBack()
    assert.equal(h.libraryOpen.value, true)
    assert.equal(h.activePickerSource.value, 'mindmap')
    assert.equal(h.nav.navCursor.value, 0)

    h.advanceMs(100)
    h.fireMouseBack()
    assert.equal(h.libraryOpen.value, false)
    assert.equal(h.settings.value.ui_state.active_view, 'favorites')
  } finally {
    h.dispose()
  }
})

test('seedHomeNavSnapshot enables back-to-home and forward-to-restored on classic cold start without mutating ui_state or persisting', () => {
  const settings = ref({ ui_state: { active_view: 'artist', active_plugin_id: 'pixiv', active_creator_id: 42, active_creator_source: 'pixiv', active_work_id: 100, active_work_source: 'pixiv', active_hunter_session_id: 'hs-1' } } as AppSettings)
  const activePluginPageId = ref('auth'), activeCatsGlobalPageId = ref('nl_search'), activeWorkChapterKey = ref<string | null>('ch-2'), activeWorkSeriesId = ref<number | null>(9)
  const searchInput = ref('sunset'), committedSearch = ref('sunset'), committedSearchAuthor = ref('alice')
  const previousNonSettingsView = ref<ActiveViewType>('artist'), detailContext = ref<DetailContext | null>(null)
  let persistCalls = 0, restoredAiArgs: unknown = null, mockNow = 2000
  const origPerfNow = performance.now.bind(performance); performance.now = () => mockNow
  const nav = useNavHistory({
    settings, activePluginPageId, activeCatsGlobalPageId, activeWorkChapterKey, activeWorkSeriesId,
    searchInput, committedSearch, committedSearchAuthor, previousNonSettingsView, detailContext,
    onRestoreAiSearch: (groups, rawQuery, meta) => { restoredAiArgs = { groups, rawQuery, meta } },
    schedulePersistUiState: () => { persistCalls += 1 },
  })
  try {
    nav.seedHomeNavSnapshot('gallery')
    assert.equal(persistCalls, 0)
    assert.equal(settings.value.ui_state.active_view, 'artist')
    assert.equal(settings.value.ui_state.active_creator_id, 42)
    nav.pushNavSnapshot()
    assert.deepEqual([nav.navHistory.value.length, nav.navCursor.value, nav.navHistory.value[0].view, nav.navHistory.value[1].view], [2, 1, 'gallery', 'artist'])
    nav.navigateHistoryBack()
    assert.deepEqual([nav.navCursor.value, settings.value.ui_state.active_view, settings.value.ui_state.active_plugin_id, settings.value.ui_state.active_creator_id, settings.value.ui_state.active_creator_source, settings.value.ui_state.active_work_id, settings.value.ui_state.active_work_source, settings.value.ui_state.active_hunter_session_id], [0, 'gallery', '', null, '', null, '', null])
    assert.deepEqual([activePluginPageId.value, activeCatsGlobalPageId.value, activeWorkChapterKey.value, activeWorkSeriesId.value, committedSearch.value, committedSearchAuthor.value, searchInput.value, detailContext.value, previousNonSettingsView.value, persistCalls], ['logs', 'plugins', null, null, '', '', '', null, 'gallery', 1])
    assert.deepEqual(restoredAiArgs, { groups: [], rawQuery: '', meta: null })
    mockNow += 100; nav.navigateHistoryForward()
    assert.deepEqual([nav.navCursor.value, settings.value.ui_state.active_view, settings.value.ui_state.active_creator_id, settings.value.ui_state.active_creator_source, activeWorkChapterKey.value, activeWorkSeriesId.value], [1, 'artist', 42, 'pixiv', 'ch-2', 9])
  } finally { performance.now = origPerfNow }
})

test('seedHomeNavSnapshot supports spatial cold start, avoids duplicates at home, and keeps hunter_session fallback back target', () => {
  const spatial = createHarness('work_folder')
  try {
    Object.assign(spatial.settings.value.ui_state, { active_work_id: 303, active_work_source: 'twitter', active_creator_id: 11, active_creator_source: 'twitter' })
    spatial.nav.seedHomeNavSnapshot('favorites'); spatial.nav.pushNavSnapshot()
    assert.deepEqual([spatial.nav.navHistory.value.length, spatial.nav.navCursor.value], [2, 1])
    spatial.fireMouseBack()
    assert.deepEqual([spatial.nav.navCursor.value, spatial.settings.value.ui_state.active_view, spatial.settings.value.ui_state.active_work_id, spatial.settings.value.ui_state.active_creator_id], [0, 'favorites', null, null])
    spatial.advanceMs(100); spatial.fireMouseForward()
    assert.deepEqual([spatial.nav.navCursor.value, spatial.settings.value.ui_state.active_view, spatial.settings.value.ui_state.active_work_id], [1, 'work_folder', 303])
  } finally { spatial.dispose() }

  const atHome = createHarness('favorites')
  try {
    atHome.nav.pushNavSnapshot(); atHome.nav.seedHomeNavSnapshot('favorites'); atHome.nav.seedHomeNavSnapshot('favorites'); atHome.nav.pushNavSnapshot()
    assert.deepEqual([atHome.nav.navHistory.value.length, atHome.nav.navCursor.value, atHome.nav.navHistory.value[0].view], [1, 0, 'favorites'])
    atHome.fireMouseBack()
    assert.deepEqual([atHome.nav.navCursor.value, atHome.settings.value.ui_state.active_view], [0, 'favorites'])
  } finally { atHome.dispose() }

  const hunter = createHarness('hunter_session')
  try {
    hunter.settings.value.ui_state.active_hunter_session_id = 'stale-session'
    hunter.nav.seedHomeNavSnapshot('gallery'); hunter.nav.pushNavSnapshot()
    hunter.settings.value.ui_state.active_view = 'cat'; hunter.settings.value.ui_state.active_plugin_id = 'hunter'
    hunter.nav.replaceCurrentNavSnapshot()
    assert.deepEqual([hunter.nav.navHistory.value.length, hunter.nav.navHistory.value[0].view, hunter.nav.navHistory.value[1].view, hunter.nav.navHistory.value[1].pluginId], [2, 'gallery', 'cat', 'hunter'])
    hunter.fireMouseBack()
    assert.deepEqual([hunter.settings.value.ui_state.active_view, hunter.settings.value.ui_state.active_plugin_id, hunter.settings.value.ui_state.active_hunter_session_id], ['gallery', '', null])
    hunter.advanceMs(100); hunter.fireMouseForward()
    assert.deepEqual([hunter.settings.value.ui_state.active_view, hunter.settings.value.ui_state.active_plugin_id], ['cat', 'hunter'])
  } finally { hunter.dispose() }
})

test('search galleries tab survives replaceCurrentNavSnapshot, folder/detail entry, side back, and scroll restore', () => {
  const settings = ref({ ui_state: { active_view: 'search', active_plugin_id: '', active_creator_id: null, active_creator_source: '', active_work_id: null, active_work_source: '', active_hunter_session_id: null } } as AppSettings)
  const activePluginPageId = ref('logs'), activeCatsGlobalPageId = ref('plugins'), activeWorkChapterKey = ref<string | null>(null), activeWorkSeriesId = ref<number | null>(null), searchInput = ref('witch'), committedSearch = ref('witch'), committedSearchAuthor = ref(''), activeSearchTab = ref<SearchResultTab>('works'), previousNonSettingsView = ref<ActiveViewType>('favorites'), detailContext = ref<DetailContext | null>(null), scrollPositions: Record<string, number> = {}
  let mockNow = 5000; const origPerfNow = performance.now.bind(performance); performance.now = () => mockNow; const nav = useNavHistory({ settings, activePluginPageId, activeCatsGlobalPageId, activeWorkChapterKey, activeWorkSeriesId, searchInput, committedSearch, committedSearchAuthor, activeSearchTab, previousNonSettingsView, detailContext, schedulePersistUiState: () => {} })
  try {
    nav.pushNavSnapshot(); scrollPositions[buildSearchScrollKey(activeSearchTab.value, committedSearch.value)] = 180; assert.equal(nav.navHistory.value[0].searchTab, 'works')
    activeSearchTab.value = 'galleries'; nav.replaceCurrentNavSnapshot(); scrollPositions[buildSearchScrollKey(activeSearchTab.value, committedSearch.value)] = 640; assert.deepEqual([nav.navHistory.value.length, nav.navHistory.value[0].searchTab], [1, 'galleries'])
    Object.assign(settings.value.ui_state, { active_view: 'work_folder', active_work_id: 888, active_work_source: 'sample_gallery' }); nav.pushNavSnapshot(); nav.onGlobalMouseUp({ button: 3, preventDefault() {} } as MouseEvent); assert.deepEqual([nav.navCursor.value, settings.value.ui_state.active_view, activeSearchTab.value, scrollPositions[buildSearchScrollKey(activeSearchTab.value, committedSearch.value)], scrollPositions[buildSearchScrollKey('works', committedSearch.value)]], [0, 'search', 'galleries', 640, 180])
    mockNow += 100; detailContext.value = { listTitle: 'witch', items: [createWork(902, 'sample_gallery')], currentIndex: 0, initialMediaIndex: 0, originView: 'search' }; nav.pushNavSnapshot(); nav.onHostWebMessage({ data: 'nav_back' } as MessageEvent); assert.deepEqual([detailContext.value, settings.value.ui_state.active_view, activeSearchTab.value], [null, 'search', 'galleries']); mockNow += 100; nav.onGlobalMouseUp({ button: 4, preventDefault() {} } as MouseEvent); assert.equal(Boolean(detailContext.value), true)
    const caps = buildCapabilitiesBySource([{ id: 'alpha', source: 'alpha_src', manifest: { work_as_folder: true } }, { id: 'beta', source: 'beta_src', manifest: { work_as_folder: false } }]); assert.deepEqual([SEARCH_RESULT_TABS.map((t) => t.id), workKindForSearchTab('works'), workKindForSearchTab('galleries'), workKindForSearchTab('creators'), workKindForSearchTab('galleries', true), isFolderSource('alpha_src', caps), isFolderSource('alpha', caps), isFolderSource('beta_src', caps), isFolderSource('unknown_src', null)], [['works', 'galleries', 'creators'], 'works', 'galleries', 'works', 'all', true, true, false, false])
    assert.deepEqual([extractQuerySourceFilter('source:alpha_src cat'), extractQuerySourceFilter('(source:"ALPHA_SRC") cat'), extractQuerySourceFilter('source:alpha_src source:alpha_src'), extractQuerySourceFilter('source:alpha_src source:beta_src'), extractQuerySourceFilter('-source:alpha_src'), extractQuerySourceFilter('NOT source:alpha_src'), extractQuerySourceFilter('tag:source:alpha_src'), resolveDefaultSearchTab('alpha_src', '', caps), resolveDefaultSearchTab('beta_src', 'source:alpha_src', caps), resolveDefaultSearchTab('', 'source:alpha_src fantasy', caps), resolveDefaultSearchTab('', 'fantasy', caps), buildSearchScrollKey('galleries', 'w'), buildSearchScrollKey(undefined, 'w'), formatSearchTabTitle('galleries', 1200), formatSearchTabTitle('creators', 12), formatSearchTabTitle('works', 3, true), getSearchTabListTitle('galleries'), getSearchTabEmptyText('galleries').includes('图集'), getSearchTabLoadingText('galleries').includes('图集')], ['alpha_src', 'alpha_src', 'alpha_src', '', '', '', '', 'galleries', 'works', 'galleries', 'works', 'search:galleries:w', 'search:works:w', '图集结果 · 1,200 项', '匹配作者 · 12 位', '收藏图鉴 · 3', '图集结果', true, true])
  } finally { performance.now = origPerfNow }
})
