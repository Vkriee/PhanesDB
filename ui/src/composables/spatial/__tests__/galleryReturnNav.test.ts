// @role: 图库进文件夹跨搜索返回与状态栈保留回归单测
import test from 'node:test'
import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import { computed, effectScope, nextTick, ref } from 'vue'
import { registerSpatialNavStateAdapter, useNavHistory } from '../../useNavHistory.ts'
import type { ActiveViewType, AppSettings, DetailContext, WorkItem } from '../../../types/index.ts'

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      context.parentURL?.includes('/composables/spatial/') &&
      specifier.startsWith('./') &&
      !/\.[cm]?[jt]s$/.test(specifier)
    ) {
      return nextResolve(`${specifier}.ts`, context)
    }
    return nextResolve(specifier, context)
  },
})

const { useSpatialStageState } = await import('../useSpatialStageState.ts')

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

test('useSpatialStageState preserves folderEntryStack across search/settings and supports explicit home reset', async () => {
  const activeView = ref('favorites')
  const activeCreatorId = ref<number | null>(null)
  const activeCreatorSource = ref<string | undefined>('')
  const activeWorkId = ref<number | null | undefined>(null)
  const activeWorkSource = ref<string | undefined>('')
  const committedSearch = ref('')
  const committedSearchAuthor = ref('')
  const detailOpen = ref(false)
  const trashOpen = ref(false)
  const wallpaperPaused = ref(false)

  const scope = effectScope()
  const stage = scope.run(() =>
    useSpatialStageState({
      activeView,
      activeCreatorId,
      activeCreatorSource,
      activeWorkId,
      activeWorkSource,
      committedSearch,
      committedSearchAuthor,
      detailOpen,
      trashOpen,
      wallpaperPaused,
      onCloseTrash: () => {
        trashOpen.value = false
      },
    }),
  )!

  try {
    stage.openFolderPicker('cluster')
    await nextTick()
    assert.deepEqual(stage.captureSpatialSnapshot(), {
      spatialPickerOpen: 'cluster',
      folderReturnPicker: null,
    })

    // 从图库进入文件夹
    stage.triggerFolderExpand(null, 88, 'twitter', 'cluster')
    activeView.value = 'artist'
    activeCreatorId.value = 88
    activeCreatorSource.value = 'twitter'
    await nextTick()
    assert.deepEqual(stage.captureSpatialSnapshot(), {
      spatialPickerOpen: null,
      folderReturnPicker: 'cluster',
    })

    // 经由 search 与 settings 往返不得清空 folderEntryStack
    stage.resetForNavigation({ preserveFolderEntryStack: true })
    activeView.value = 'search'
    committedSearch.value = 'sky'
    await nextTick()

    activeView.value = 'settings'
    await nextTick()

    activeView.value = 'artist'
    await nextTick()
    assert.equal(stage.folderReturnPickerSource.value, 'cluster')

    // 若外部清空栈后通过历史快照回退到该文件夹，applySpatialSnapshot 可恢复返回来源
    stage.resetForNavigation()
    assert.equal(stage.folderReturnPickerSource.value, null)
    stage.applySpatialSnapshot(
      {
        view: 'artist',
        creatorId: 88,
        creatorSource: 'twitter',
        workId: null,
        workSource: '',
        workSeriesId: null,
      },
      { spatialPickerOpen: null, folderReturnPicker: 'cluster' },
    )
    assert.equal(stage.folderReturnPickerSource.value, 'cluster')

    // 退栈回图库时 pendingReopenPickerSource 不被旧快照的 spatialPickerOpen: null 覆写
    assert.equal(stage.consumeReturnToPicker(true), false)
    activeView.value = 'favorites'
    stage.applySpatialSnapshot(
      {
        view: 'favorites',
        creatorId: null,
        creatorSource: '',
        workId: null,
        workSource: '',
        workSeriesId: null,
      },
      { spatialPickerOpen: null, folderReturnPicker: null },
    )
    await nextTick()
    assert.equal(stage.clusterOpen.value, true)

    // 显式 resetForNavigation() 关闭浮层并清空返回栈
    stage.resetForNavigation()
    await nextTick()
    assert.equal(stage.clusterOpen.value, false)
    assert.equal(stage.folderReturnPickerSource.value, null)
  } finally {
    scope.stop()
  }
})

test('Scene B: cluster -> artist -> detail -> search(tag/author) -> back -> back -> back returns to cluster, and explicit home still goes home', async () => {
  const settings = ref({
    ui_state: {
      active_view: 'favorites',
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
  const previousNonSettingsView = ref<ActiveViewType>('favorites')
  const detailContext = ref<DetailContext | null>(null)
  const trashOpen = ref(false)
  const wallpaperPaused = ref(false)

  let mockNow = 10000
  const origPerfNow = performance.now.bind(performance)
  performance.now = () => mockNow

  const liveScope = effectScope()
  const liveStage = liveScope.run(() =>
    useSpatialStageState({
      activeView: computed(() => settings.value.ui_state.active_view),
      activeCreatorId: computed(() => settings.value.ui_state.active_creator_id),
      activeCreatorSource: computed(() => settings.value.ui_state.active_creator_source),
      activeWorkId: computed(() => settings.value.ui_state.active_work_id),
      activeWorkSource: computed(() => settings.value.ui_state.active_work_source),
      activeWorkSeriesId: computed(() => activeWorkSeriesId.value),
      activeWorkChapterKey: computed(() => activeWorkChapterKey.value),
      committedSearch,
      committedSearchAuthor,
      detailOpen: computed(() => Boolean(detailContext.value)),
      trashOpen,
      wallpaperPaused,
      onCloseTrash: () => {
        trashOpen.value = false
      },
    }),
  )!

  const unregister = registerSpatialNavStateAdapter({
    capture: () => liveStage.captureSpatialSnapshot(),
    apply: (entry, spatial) => liveStage.applySpatialSnapshot(entry, spatial),
  })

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
    onBeforeBack: () => {
      const action = liveStage.resolveBack()
      if (action === 'close_trash') {
        trashOpen.value = false
        return true
      }
      if (action === 'close_library') {
        liveStage.closeLibrary()
        return true
      }
      if (action === 'return_to_picker') {
        return liveStage.consumeReturnToPicker(nav.navCursor.value > 0)
      }
      return false
    },
    onBeforeForward: () => {
      liveStage.prepareForward()
    },
  })

  try {
    // 0. 初始主页
    nav.pushNavSnapshot()
    assert.equal(nav.navCursor.value, 0)

    // 1. 打开图库 (cluster)
    liveStage.openFolderPicker('cluster')
    await nextTick()
    assert.equal(liveStage.clusterOpen.value, true)
    assert.equal(liveStage.stageView.value, 'library')

    // 2. 从图库进入文件夹 artist(pixiv:42)
    liveStage.triggerFolderExpand(null, 42, 'pixiv', 'cluster')
    settings.value.ui_state.active_view = 'artist'
    settings.value.ui_state.active_creator_id = 42
    settings.value.ui_state.active_creator_source = 'pixiv'
    nav.pushNavSnapshot()
    await nextTick()
    assert.equal(liveStage.clusterOpen.value, false)
    assert.equal(liveStage.folderReturnPickerSource.value, 'cluster')
    assert.equal(nav.navHistory.value[1].folderReturnPicker, 'cluster')

    // 3. 在文件夹内打开图片浏览页 (DetailView)
    detailContext.value = {
      listTitle: 'Artist 42',
      items: [createWork(101, 'pixiv')],
      currentIndex: 0,
      initialMediaIndex: 0,
      originView: 'artist',
    }
    nav.pushNavSnapshot()
    await nextTick()
    assert.equal(nav.navCursor.value, 2)
    assert.equal(nav.navHistory.value[2].folderReturnPicker, 'cluster')

    // 4. 在图片浏览页点击标签/作者跳转到 search 结果页
    detailContext.value = null
    committedSearch.value = 'sunset'
    committedSearchAuthor.value = ''
    settings.value.ui_state.active_view = 'search'
    nav.pushNavSnapshot()
    await nextTick()
    assert.equal(nav.navCursor.value, 3)
    assert.equal(settings.value.ui_state.active_view, 'search')

    // 5. 返回到图片浏览页
    mockNow += 100
    nav.navigateHistoryBack()
    await nextTick()
    assert.equal(nav.navCursor.value, 2)
    assert.equal(settings.value.ui_state.active_view, 'artist')
    assert.ok(detailContext.value)
    assert.equal(liveStage.folderReturnPickerSource.value, 'cluster')

    // 6. 返回到文件夹
    mockNow += 100
    nav.navigateHistoryBack()
    await nextTick()
    assert.equal(nav.navCursor.value, 1)
    assert.equal(settings.value.ui_state.active_view, 'artist')
    assert.equal(detailContext.value, null)
    assert.equal(liveStage.folderReturnPickerSource.value, 'cluster')

    // 7. 再次返回 -> 必须回到「图库」(cluster)，而不是主页！
    mockNow += 100
    nav.navigateHistoryBack()
    await nextTick()
    assert.equal(nav.navCursor.value, 0)
    assert.equal(liveStage.clusterOpen.value, true)
    assert.equal(liveStage.stageView.value, 'library')

    // 8. 验证嵌套前进后再从文件夹显式点击「主页」仍能正常回到主页
    mockNow += 100
    nav.navigateHistoryForward()
    await nextTick()
    assert.equal(settings.value.ui_state.active_view, 'artist')
    assert.equal(liveStage.folderReturnPickerSource.value, 'cluster')

    liveStage.resetForNavigation()
    detailContext.value = null
    settings.value.ui_state.active_view = 'favorites'
    nav.pushNavSnapshot()
    await nextTick()
    assert.equal(liveStage.clusterOpen.value, false)
    assert.equal(liveStage.mindMapOpen.value, false)
    assert.equal(liveStage.stageView.value, 'home')
    assert.equal(liveStage.folderReturnPickerSource.value, null)
  } finally {
    unregister()
    liveScope.stop()
    performance.now = origPerfNow
  }
})

test('Scene B nested: cluster -> artist -> work_folder -> detail -> search -> back steps back cleanly to cluster', async () => {
  const settings = ref({
    ui_state: {
      active_view: 'favorites',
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
  const previousNonSettingsView = ref<ActiveViewType>('favorites')
  const detailContext = ref<DetailContext | null>(null)
  const trashOpen = ref(false)
  const wallpaperPaused = ref(false)

  let mockNow = 20000
  const origPerfNow = performance.now.bind(performance)
  performance.now = () => mockNow

  const scope = effectScope()
  const stage = scope.run(() =>
    useSpatialStageState({
      activeView: computed(() => settings.value.ui_state.active_view),
      activeCreatorId: computed(() => settings.value.ui_state.active_creator_id),
      activeCreatorSource: computed(() => settings.value.ui_state.active_creator_source),
      activeWorkId: computed(() => settings.value.ui_state.active_work_id),
      activeWorkSource: computed(() => settings.value.ui_state.active_work_source),
      activeWorkSeriesId: computed(() => activeWorkSeriesId.value),
      activeWorkChapterKey: computed(() => activeWorkChapterKey.value),
      committedSearch,
      committedSearchAuthor,
      detailOpen: computed(() => Boolean(detailContext.value)),
      trashOpen,
      wallpaperPaused,
      onCloseTrash: () => {
        trashOpen.value = false
      },
    }),
  )!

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
    onCaptureSpatialState: () => stage.captureSpatialSnapshot(),
    onApplySpatialState: (entry, spatial) => stage.applySpatialSnapshot(entry, spatial),
    onBeforeBack: () => {
      const action = stage.resolveBack()
      if (action === 'close_library') {
        stage.closeLibrary()
        return true
      }
      if (action === 'return_to_picker') {
        return stage.consumeReturnToPicker(nav.navCursor.value > 0)
      }
      return false
    },
  })

  try {
    nav.pushNavSnapshot()
    stage.openFolderPicker('cluster')
    await nextTick()

    stage.triggerFolderExpand(null, 10, 'pixiv', 'cluster')
    settings.value.ui_state.active_view = 'artist'
    settings.value.ui_state.active_creator_id = 10
    settings.value.ui_state.active_creator_source = 'pixiv'
    nav.pushNavSnapshot()
    await nextTick()

    // 进入嵌套 work_folder
    settings.value.ui_state.active_view = 'work_folder'
    settings.value.ui_state.active_work_id = 555
    settings.value.ui_state.active_work_source = 'pixiv'
    nav.pushNavSnapshot()
    await nextTick()
    assert.equal(stage.folderReturnPickerSource.value, null)

    // 打开大图 -> 跳转 search
    detailContext.value = {
      listTitle: 'Work 555',
      items: [createWork(555, 'pixiv')],
      currentIndex: 0,
      initialMediaIndex: 0,
      originView: 'work_folder',
    }
    nav.pushNavSnapshot()
    await nextTick()

    detailContext.value = null
    committedSearch.value = 'tag_a'
    settings.value.ui_state.active_view = 'search'
    nav.pushNavSnapshot()
    await nextTick()

    // 逐级回退：search -> work_folder+detail -> work_folder -> artist -> cluster -> home
    mockNow += 100
    nav.navigateHistoryBack()
    await nextTick()
    assert.equal(settings.value.ui_state.active_view, 'work_folder')
    assert.ok(detailContext.value)

    mockNow += 100
    nav.navigateHistoryBack()
    await nextTick()
    assert.equal(settings.value.ui_state.active_view, 'work_folder')
    assert.equal(detailContext.value, null)

    mockNow += 100
    nav.navigateHistoryBack()
    await nextTick()
    assert.equal(settings.value.ui_state.active_view, 'artist')
    assert.equal(stage.folderReturnPickerSource.value, 'cluster')

    mockNow += 100
    nav.navigateHistoryBack()
    await nextTick()
    assert.equal(stage.clusterOpen.value, true)
    assert.equal(stage.stageView.value, 'library')

    mockNow += 100
    nav.navigateHistoryBack()
    await nextTick()
    assert.equal(stage.clusterOpen.value, false)
    assert.equal(stage.stageView.value, 'home')
  } finally {
    scope.stop()
    performance.now = origPerfNow
  }
})

function createForwardNavHarness(initialView: ActiveViewType = 'favorites') {
  const settings = ref({
    ui_state: {
      active_view: initialView, active_plugin_id: '', active_creator_id: null, active_creator_source: '',
      active_work_id: null, active_work_source: '', active_hunter_session_id: null,
    },
  } as AppSettings)
  const activePluginPageId = ref('logs'), activeCatsGlobalPageId = ref('plugins')
  const activeWorkChapterKey = ref<string | null>(null), activeWorkSeriesId = ref<number | null>(null)
  const searchInput = ref(''), committedSearch = ref(''), committedSearchAuthor = ref('')
  const previousNonSettingsView = ref<ActiveViewType>(initialView)
  const detailContext = ref<DetailContext | null>(null), trashOpen = ref(false), wallpaperPaused = ref(false)
  let beforeForwardCalls = 0, mockNow = 30000
  const origPerfNow = performance.now.bind(performance)
  performance.now = () => mockNow

  const scope = effectScope()
  const stage = scope.run(() => useSpatialStageState({
    activeView: computed(() => settings.value.ui_state.active_view),
    activeCreatorId: computed(() => settings.value.ui_state.active_creator_id),
    activeCreatorSource: computed(() => settings.value.ui_state.active_creator_source),
    activeWorkId: computed(() => settings.value.ui_state.active_work_id),
    activeWorkSource: computed(() => settings.value.ui_state.active_work_source),
    activeWorkSeriesId: computed(() => activeWorkSeriesId.value),
    activeWorkChapterKey: computed(() => activeWorkChapterKey.value),
    committedSearch, committedSearchAuthor, detailOpen: computed(() => Boolean(detailContext.value)),
    trashOpen, wallpaperPaused, onCloseTrash: () => { trashOpen.value = false },
  }))!
  const unregister = registerSpatialNavStateAdapter({
    capture: () => stage.captureSpatialSnapshot(),
    apply: (entry, spatial) => stage.applySpatialSnapshot(entry, spatial),
    interceptForward: (cursor) => !trashOpen.value && stage.consumeForwardToPicker(cursor),
    syncCursor: (cursor) => stage.syncNavCursor(cursor),
    onBranchTruncated: (fromCursor) => stage.onNavBranchTruncated(fromCursor),
  })
  const nav = useNavHistory({
    settings, activePluginPageId, activeCatsGlobalPageId, activeWorkChapterKey, activeWorkSeriesId,
    searchInput, committedSearch, committedSearchAuthor, previousNonSettingsView, detailContext,
    schedulePersistUiState: () => {},
    onBeforeBack: () => {
      const action = stage.resolveBack()
      if (action === 'close_trash') { trashOpen.value = false; return true }
      if (action === 'close_library') return stage.closeLibraryForBack()
      if (action === 'return_to_picker') return stage.consumeReturnToPicker(nav.navCursor.value > 0)
      return false
    },
    onBeforeForward: () => { beforeForwardCalls += 1; stage.prepareForward() },
  })
  const enterArtist = (id: number, src: string, picker?: 'cluster' | 'mindmap') => {
    stage.triggerFolderExpand(null, id, src, picker)
    Object.assign(settings.value.ui_state, { active_view: 'artist', active_creator_id: id, active_creator_source: src })
    nav.pushNavSnapshot()
  }
  const topBarBack = () => {
    const action = stage.resolveBack()
    if (action === 'close_trash') { trashOpen.value = false; return }
    if (action === 'close_library') { stage.closeLibraryForBack(); return }
    mockNow += 100; nav.navigateHistoryBack()
  }
  const topBarForward = () => {
    if (!trashOpen.value && stage.consumeForwardToPicker()) return
    stage.prepareForward()
    if (trashOpen.value) trashOpen.value = false
    mockNow += 100; nav.navigateHistoryForward()
  }
  const mouseBack = () => { mockNow += 100; nav.navigateHistoryBack() }
  const mouseForward = () => { mockNow += 100; nav.navigateHistoryForward() }
  const canUiGoForward = () => nav.navCursor.value < nav.navHistory.value.length - 1 || (!trashOpen.value && stage.canForwardToPicker.value)
  return {
    settings, committedSearch, detailContext, trashOpen, stage, nav, enterArtist,
    topBarBack, topBarForward, mouseBack, mouseForward, canUiGoForward,
    getBeforeForwardCalls: () => beforeForwardCalls,
    dispose: () => { unregister(); scope.stop(); performance.now = origPerfNow },
  }
}

test('Forward 1: Home -> Gallery -> Folder -> Back(Gallery) -> Back(Home) -> Forward(Gallery) -> Forward(Folder) twice via mouse & TopBar', async () => {
  const h = createForwardNavHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    h.stage.openFolderPicker('cluster'); await nextTick()
    h.enterArtist(42, 'pixiv', 'cluster'); await nextTick()
    // Round 1: mouse side buttons
    h.mouseBack(); await nextTick()
    assert.equal(h.stage.clusterOpen.value, true); assert.equal(h.nav.navCursor.value, 0)
    h.mouseBack(); await nextTick()
    assert.equal(h.stage.clusterOpen.value, false); assert.equal(h.stage.stageView.value, 'home')
    assert.equal(h.stage.canForwardToPicker.value, true); assert.equal(h.canUiGoForward(), true)
    const beforeCalls = h.getBeforeForwardCalls()
    h.mouseForward(); await nextTick()
    assert.equal(h.stage.clusterOpen.value, true); assert.equal(h.stage.stageView.value, 'library')
    assert.equal(h.nav.navCursor.value, 0); assert.equal(h.getBeforeForwardCalls(), beforeCalls)
    h.mouseForward(); await nextTick()
    assert.equal(h.stage.clusterOpen.value, false); assert.equal(h.settings.value.ui_state.active_view, 'artist')
    assert.equal(h.stage.folderReturnPickerSource.value, 'cluster'); assert.equal(h.nav.navCursor.value, 1)
    assert.equal(h.getBeforeForwardCalls(), beforeCalls + 1)
    // Round 2: TopBar buttons
    h.topBarBack(); await nextTick(); assert.equal(h.stage.clusterOpen.value, true)
    h.topBarBack(); await nextTick(); assert.equal(h.stage.stageView.value, 'home'); assert.equal(h.stage.canForwardToPicker.value, true)
    h.topBarForward(); await nextTick(); assert.equal(h.stage.clusterOpen.value, true); assert.equal(h.nav.navCursor.value, 0)
    h.topBarForward(); await nextTick()
    assert.equal(h.settings.value.ui_state.active_view, 'artist'); assert.equal(h.stage.folderReturnPickerSource.value, 'cluster')
    assert.equal(h.nav.navCursor.value, 1)
  } finally { h.dispose() }
})

test('Forward 2: Home -> MindMap -> Folder -> Back(MindMap) -> Back(Home) -> Forward(MindMap) -> Forward(Folder)', async () => {
  const h = createForwardNavHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    h.stage.openFolderPicker('mindmap'); await nextTick()
    h.enterArtist(7, 'twitter', 'mindmap'); await nextTick()
    h.mouseBack(); await nextTick(); assert.equal(h.stage.mindMapOpen.value, true); assert.equal(h.stage.clusterOpen.value, false)
    h.mouseBack(); await nextTick(); assert.equal(h.stage.mindMapOpen.value, false); assert.equal(h.stage.stageView.value, 'home'); assert.equal(h.stage.canForwardToPicker.value, true)
    h.mouseForward(); await nextTick(); assert.equal(h.stage.mindMapOpen.value, true); assert.equal(h.stage.clusterOpen.value, false); assert.equal(h.nav.navCursor.value, 0)
    h.mouseForward(); await nextTick()
    assert.equal(h.stage.mindMapOpen.value, false); assert.equal(h.settings.value.ui_state.active_view, 'artist')
    assert.equal(h.stage.folderReturnPickerSource.value, 'mindmap'); assert.equal(h.nav.navCursor.value, 1)
  } finally { h.dispose() }
})

test('Forward 3: Home -> Gallery -> Back(Home) -> Forward(Gallery) works with single navHistory entry', async () => {
  const h = createForwardNavHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    assert.equal(h.nav.navHistory.value.length, 1); assert.equal(h.canUiGoForward(), false)
    h.stage.openFolderPicker('cluster'); await nextTick()
    h.mouseBack(); await nextTick()
    assert.equal(h.stage.clusterOpen.value, false); assert.equal(h.nav.navHistory.value.length, 1)
    assert.equal(h.stage.canForwardToPicker.value, true); assert.equal(h.canUiGoForward(), true)
    h.mouseForward(); await nextTick()
    assert.equal(h.stage.clusterOpen.value, true); assert.equal(h.stage.stageView.value, 'library')
    assert.equal(h.nav.navCursor.value, 0); assert.equal(h.getBeforeForwardCalls(), 0)
    assert.equal(h.stage.canForwardToPicker.value, false); assert.equal(h.canUiGoForward(), false)
  } finally { h.dispose() }
})

test('Forward 4: multi-cursor anchor safety Home(E0) -> Search(E1) -> Gallery -> Folder(E2) -> Back x3 -> Forward x3', async () => {
  const h = createForwardNavHarness('favorites')
  try {
    h.nav.pushNavSnapshot() // E0 Home
    h.settings.value.ui_state.active_view = 'search'; h.committedSearch.value = 'aurora'; h.nav.pushNavSnapshot(); await nextTick() // E1 Search
    h.stage.openFolderPicker('cluster'); await nextTick()
    h.enterArtist(19, 'pixiv', 'cluster'); await nextTick() // E2 Folder
    h.mouseBack(); await nextTick() // Gallery @ E1
    assert.equal(h.nav.navCursor.value, 1); assert.equal(h.settings.value.ui_state.active_view, 'search'); assert.equal(h.stage.clusterOpen.value, true)
    h.mouseBack(); await nextTick() // Search @ E1
    assert.equal(h.nav.navCursor.value, 1); assert.equal(h.settings.value.ui_state.active_view, 'search'); assert.equal(h.stage.clusterOpen.value, false)
    h.mouseBack(); await nextTick() // Home @ E0
    assert.equal(h.nav.navCursor.value, 0); assert.equal(h.settings.value.ui_state.active_view, 'favorites')
    assert.equal(h.stage.clusterOpen.value, false); assert.equal(h.stage.canForwardToPicker.value, false)
    // Forward from E0 must go to Search(E1), NOT Gallery
    h.mouseForward(); await nextTick()
    assert.equal(h.nav.navCursor.value, 1); assert.equal(h.settings.value.ui_state.active_view, 'search')
    assert.equal(h.stage.clusterOpen.value, false); assert.equal(h.stage.canForwardToPicker.value, true)
    h.mouseForward(); await nextTick(); assert.equal(h.nav.navCursor.value, 1); assert.equal(h.stage.clusterOpen.value, true)
    h.mouseForward(); await nextTick()
    assert.equal(h.nav.navCursor.value, 2); assert.equal(h.settings.value.ui_state.active_view, 'artist')
    assert.equal(h.stage.clusterOpen.value, false); assert.equal(h.stage.folderReturnPickerSource.value, 'cluster')
  } finally { h.dispose() }
})

test('Forward 5: branch truncation and manual picker open invalidate stale forward picker', async () => {
  const h = createForwardNavHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    h.stage.openFolderPicker('cluster'); await nextTick()
    h.enterArtist(3, 'twitter', 'cluster'); await nextTick()
    h.mouseBack(); await nextTick(); h.mouseBack(); await nextTick()
    assert.equal(h.stage.canForwardToPicker.value, true)
    // Case A: new search branch clears stale forward Gallery
    h.settings.value.ui_state.active_view = 'search'; h.committedSearch.value = 'night'; h.nav.pushNavSnapshot(); await nextTick()
    assert.equal(h.stage.canForwardToPicker.value, false)
    h.mouseBack(); await nextTick(); assert.equal(h.stage.canForwardToPicker.value, false)
    h.mouseForward(); await nextTick(); assert.equal(h.settings.value.ui_state.active_view, 'search'); assert.equal(h.stage.clusterOpen.value, false)
    // Case B: manual opening of a new picker / work detail clears stale forward entry
    h.mouseBack(); await nextTick()
    h.stage.openFolderPicker('cluster'); await nextTick()
    h.mouseBack(); await nextTick(); assert.equal(h.stage.canForwardToPicker.value, true)
    h.stage.toggleLibrary('mindmap'); await nextTick(); assert.equal(h.stage.canForwardToPicker.value, false)
    h.detailContext.value = { listTitle: 'Work 1', items: [createWork(1, 'twitter')], currentIndex: 0, initialMediaIndex: 0, originView: 'favorites' }
    h.nav.pushNavSnapshot(); await nextTick()
    h.mouseBack(); await nextTick(); assert.equal(h.stage.canForwardToPicker.value, false)
  } finally { h.dispose() }
})

test('Forward 6: stacked layers Home -> Gallery -> MindMap -> Back(Gallery) -> Back(Home) -> Forward(Gallery) -> Forward(MindMap)', async () => {
  const h = createForwardNavHarness('favorites')
  try {
    h.nav.pushNavSnapshot()
    h.stage.openFolderPicker('cluster'); await nextTick()
    h.stage.openFolderPicker('mindmap'); await nextTick()
    assert.equal(h.stage.clusterOpen.value, true); assert.equal(h.stage.mindMapOpen.value, true)
    h.mouseBack(); await nextTick(); assert.equal(h.stage.mindMapOpen.value, false); assert.equal(h.stage.clusterOpen.value, true)
    h.mouseBack(); await nextTick(); assert.equal(h.stage.mindMapOpen.value, false); assert.equal(h.stage.clusterOpen.value, false); assert.equal(h.stage.stageView.value, 'home')
    h.mouseForward(); await nextTick(); assert.equal(h.stage.clusterOpen.value, true); assert.equal(h.stage.mindMapOpen.value, false)
    h.mouseForward(); await nextTick(); assert.equal(h.stage.clusterOpen.value, true); assert.equal(h.stage.mindMapOpen.value, true); assert.equal(h.stage.canForwardToPicker.value, false)
  } finally { h.dispose() }
})
