// @role: 沉浸空间三态视图解析与文件夹展开动效控制器单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  CLUSTER_FOLDER_PICKER_SOURCE,
  DEFAULT_FOLDER_PICKER_SOURCE,
  makeSpatialFolderEntryKey,
  normalizeFolderPickerSource,
  planSpatialLibraryToggle,
  resolveSpatialBackAction,
  resolveSpatialLibraryToggleAction,
  resolveSpatialStageView,
  resolveSpatialStageVisibility,
} from '../spatialStageState.ts'
import {
  computeFolderExpandClip,
  createFolderExpandController,
  FOLDER_EXPAND_DURATION_MS,
} from '../folderExpandTransition.ts'

test('resolveSpatialStageView resolves home, library, and folder states', () => {
  assert.equal(resolveSpatialStageView({ activeView: 'favorites', libraryOpen: false }), 'home')
  assert.equal(resolveSpatialStageView({ activeView: 'search', libraryOpen: false }), 'home')
  assert.equal(resolveSpatialStageView({ activeView: 'favorites', libraryOpen: true }), 'library')
  assert.equal(resolveSpatialStageView({ activeView: 'artist', libraryOpen: true }), 'library')
  assert.equal(resolveSpatialStageView({ activeView: 'work_folder', libraryOpen: true }), 'library')
  assert.equal(resolveSpatialStageView({ activeView: 'artist', libraryOpen: false }), 'folder')
  assert.equal(resolveSpatialStageView({ activeView: 'work_folder', libraryOpen: false }), 'folder')
})

test('resolveSpatialStageVisibility computes active/visible/paused signals consistently', () => {
  const home = resolveSpatialStageVisibility({
    activeView: 'favorites',
    libraryOpen: false,
    trashOpen: false,
    detailOpen: false,
    wallpaperPaused: false,
  })
  assert.equal(home.stageView, 'home')
  assert.equal(home.homeStageVisible, true)
  assert.equal(home.homeStageActive, true)
  assert.equal(home.libraryStageVisible, false)
  assert.equal(home.folderStageVisible, false)
  assert.equal(home.showOrbs, true)
  assert.equal(home.stagePaused, false)
  assert.equal(home.homePaused, false)
  assert.equal(home.folderPaused, true)
  assert.equal(home.trashPaused, true)

  const library = resolveSpatialStageVisibility({
    activeView: 'favorites',
    libraryOpen: true,
    trashOpen: false,
    detailOpen: false,
    wallpaperPaused: false,
  })
  assert.equal(library.stageView, 'library')
  assert.equal(library.homeStageVisible, false)
  assert.equal(library.homeStageActive, false)
  assert.equal(library.libraryStageVisible, true)
  assert.equal(library.showOrbs, false)
  assert.equal(library.stagePaused, true)
  assert.equal(library.homePaused, true)
  assert.equal(library.folderPaused, true)
  assert.equal(library.trashPaused, true)

  const folder = resolveSpatialStageVisibility({
    activeView: 'artist',
    libraryOpen: false,
    trashOpen: false,
    detailOpen: false,
    wallpaperPaused: false,
  })
  assert.equal(folder.stageView, 'folder')
  assert.equal(folder.homeStageVisible, false)
  assert.equal(folder.homeStageActive, false)
  assert.equal(folder.folderStageVisible, true)
  assert.equal(folder.showOrbs, false)
  assert.equal(folder.stagePaused, true)
  assert.equal(folder.homePaused, true)
  assert.equal(folder.folderPaused, false)
  assert.equal(folder.trashPaused, true)

  const detailInFolder = resolveSpatialStageVisibility({
    activeView: 'work_folder',
    libraryOpen: false,
    trashOpen: false,
    detailOpen: true,
    wallpaperPaused: false,
  })
  assert.equal(detailInFolder.folderStageVisible, true)
  assert.equal(detailInFolder.folderPaused, true)
  assert.equal(detailInFolder.homePaused, true)
  assert.equal(detailInFolder.trashPaused, true)

  const wallpaperPausedInFolder = resolveSpatialStageVisibility({
    activeView: 'artist',
    libraryOpen: false,
    trashOpen: false,
    detailOpen: false,
    wallpaperPaused: true,
  })
  assert.equal(wallpaperPausedInFolder.folderPaused, true)
  assert.equal(wallpaperPausedInFolder.homePaused, true)
  assert.equal(wallpaperPausedInFolder.trashPaused, true)

  const trashOverFolder = resolveSpatialStageVisibility({
    activeView: 'artist',
    libraryOpen: false,
    trashOpen: true,
    detailOpen: false,
    wallpaperPaused: false,
  })
  assert.equal(trashOverFolder.folderStageVisible, false)
  assert.equal(trashOverFolder.folderPaused, true)
  assert.equal(trashOverFolder.homePaused, true)
  assert.equal(trashOverFolder.trashPaused, false)

  const detailOnHome = resolveSpatialStageVisibility({
    activeView: 'favorites',
    libraryOpen: false,
    trashOpen: false,
    detailOpen: true,
    wallpaperPaused: false,
  })
  assert.equal(detailOnHome.homeStageVisible, true)
  assert.equal(detailOnHome.homeStageActive, false)
  assert.equal(detailOnHome.showOrbs, false)
  assert.equal(detailOnHome.stagePaused, true)
  assert.equal(detailOnHome.homePaused, true)
  assert.equal(detailOnHome.folderPaused, true)
  assert.equal(detailOnHome.trashPaused, true)

  const trashOnHome = resolveSpatialStageVisibility({
    activeView: 'favorites',
    libraryOpen: false,
    trashOpen: true,
    detailOpen: false,
    wallpaperPaused: false,
  })
  assert.equal(trashOnHome.homeStageVisible, false)
  assert.equal(trashOnHome.homeStageActive, false)
  assert.equal(trashOnHome.showOrbs, false)
  assert.equal(trashOnHome.homePaused, true)
  assert.equal(trashOnHome.folderPaused, true)
  assert.equal(trashOnHome.trashPaused, false)

  const detailOverTrash = resolveSpatialStageVisibility({
    activeView: 'favorites',
    libraryOpen: false,
    trashOpen: true,
    detailOpen: true,
    wallpaperPaused: false,
  })
  assert.equal(detailOverTrash.trashPaused, true)
  assert.equal(detailOverTrash.homePaused, true)
  assert.equal(detailOverTrash.folderPaused, true)
})

test('computeFolderExpandClip produces valid clip-path insets and handles fault inputs', () => {
  assert.equal(computeFolderExpandClip(null, { left: 0, top: 0, width: 1000, height: 800 }), null)
  assert.equal(
    computeFolderExpandClip(
      { left: 256, top: 300, width: 0, height: 48 },
      { left: 0, top: 44, width: 1200, height: 800 },
    ),
    null,
  )
  assert.equal(
    computeFolderExpandClip(
      { left: Number.NaN, top: 300, width: 300, height: 48 },
      { left: 0, top: 44, width: 1200, height: 800 },
    ),
    null,
  )

  const kf = computeFolderExpandClip(
    { left: 256, top: 300, width: 340, height: 48 },
    { left: 0, top: 44, width: 1200, height: 800 },
  )
  assert.ok(kf)
  assert.equal(kf.fromClipPath, 'inset(256px 604px 496px 256px round 10px)')
  assert.equal(kf.toClipPath, 'inset(0px 0px 0px 0px round 0px)')
  assert.equal(kf.durationMs, FOLDER_EXPAND_DURATION_MS)
  assert.ok(kf.fromOpacity < kf.toOpacity)

  // Origin completely outside target degrades safely to horizontal slide + fade
  const outside = computeFolderExpandClip(
    { left: -400, top: 100, width: 200, height: 48 },
    { left: 0, top: 44, width: 1200, height: 800 },
  )
  assert.ok(outside)
  assert.equal(outside.fromClipPath, 'inset(0px 0px 0px 0px round 0px)')
  assert.ok(outside.fromTransform.includes('translate3d(-18px'))
})

test('createFolderExpandController guards stale payloads and sequence races', () => {
  let clock = 1000
  const ctrl = createFolderExpandController({ now: () => clock, ttlMs: 500 })

  // Fault inputs clear state and return null
  assert.equal(ctrl.trigger(null, 1, 'twitter'), null)
  assert.equal(ctrl.trigger({ left: 10, top: 20, width: 100, height: 40 }, Number.NaN, 'twitter'), null)
  assert.equal(ctrl.trigger({ left: 10, top: 20, width: 100, height: 40 }, 1, ''), null)

  const first = ctrl.trigger({ left: 200, top: 150, width: 300, height: 48 }, 42, 'pixiv')
  assert.ok(first)
  const second = ctrl.trigger({ left: 210, top: 220, width: 300, height: 48 }, 99, 'twitter')
  assert.ok(second)
  assert.ok(second.seq > first.seq)

  // Stale seq cannot consume newer transition
  assert.equal(ctrl.consume(first.seq), null)
  assert.equal(ctrl.peek()?.creatorId, 99)

  // Matching seq consumes exactly once
  assert.equal(ctrl.consume(second.seq)?.source, 'twitter')
  assert.equal(ctrl.consume(second.seq), null)

  // Expiry drops stale transitions automatically
  const third = ctrl.trigger({ left: 210, top: 220, width: 300, height: 48 }, 7, 'pixiv')
  assert.ok(third)
  clock += 501
  assert.equal(ctrl.peek(), null)
  assert.equal(ctrl.consume(third.seq), null)
})

function simulateLibraryToggle(state: {
  activeView: string
  libraryOpen: boolean
  trashOpen: boolean
  detailOpen?: boolean
}) {
  const plan = planSpatialLibraryToggle(state)
  return {
    plan,
    nextState: {
      activeView: plan.shouldGoHome ? 'favorites' : state.activeView,
      libraryOpen: plan.nextLibraryOpen,
      trashOpen: plan.shouldCloseTrash ? false : state.trashOpen,
      detailOpen: plan.shouldCloseDetail ? false : Boolean(state.detailOpen),
    },
  }
}

test('toggle library from home returns to home on second click', () => {
  const first = simulateLibraryToggle({ activeView: 'favorites', libraryOpen: false, trashOpen: false })
  assert.equal(first.plan.action, 'open_library')
  assert.equal(resolveSpatialStageView(first.nextState), 'library')

  const second = simulateLibraryToggle(first.nextState)
  assert.equal(second.plan.action, 'go_home')
  assert.equal(second.plan.shouldGoHome, true)
  assert.equal(second.nextState.activeView, 'favorites')
  assert.equal(second.nextState.libraryOpen, false)
  assert.equal(resolveSpatialStageView(second.nextState), 'home')

  // Search view also resets to favorites home on second click
  const searchOpen = simulateLibraryToggle({ activeView: 'search', libraryOpen: false, trashOpen: false })
  assert.equal(resolveSpatialStageView(searchOpen.nextState), 'library')
  const searchSecond = simulateLibraryToggle(searchOpen.nextState)
  assert.equal(searchSecond.plan.action, 'go_home')
  assert.equal(searchSecond.nextState.activeView, 'favorites')
  assert.equal(resolveSpatialStageView(searchSecond.nextState), 'home')
})

test('toggle library from artist or work_folder returns to home instead of original folder', () => {
  for (const activeView of ['artist', 'work_folder'] as const) {
    const opened = simulateLibraryToggle({ activeView, libraryOpen: false, trashOpen: false })
    assert.equal(opened.plan.action, 'open_library')
    assert.equal(resolveSpatialStageView(opened.nextState), 'library')
    assert.equal(opened.nextState.activeView, activeView)

    const closed = simulateLibraryToggle(opened.nextState)
    assert.equal(closed.plan.action, 'go_home')
    assert.equal(closed.plan.shouldGoHome, true)
    assert.equal(closed.nextState.libraryOpen, false)
    assert.equal(closed.nextState.activeView, 'favorites')
    assert.equal(resolveSpatialStageView(closed.nextState), 'home')
  }
})

test('toggle library from trash opens library cleanly and second click returns home', () => {
  // Trash opened over a folder
  const fromTrashOverFolder = simulateLibraryToggle({
    activeView: 'artist',
    libraryOpen: false,
    trashOpen: true,
  })
  assert.equal(fromTrashOverFolder.plan.action, 'open_library')
  assert.equal(fromTrashOverFolder.plan.shouldCloseTrash, true)
  assert.equal(fromTrashOverFolder.nextState.trashOpen, false)
  assert.equal(resolveSpatialStageView(fromTrashOverFolder.nextState), 'library')

  const secondFromTrashOverFolder = simulateLibraryToggle(fromTrashOverFolder.nextState)
  assert.equal(secondFromTrashOverFolder.plan.action, 'go_home')
  assert.equal(secondFromTrashOverFolder.nextState.activeView, 'favorites')
  assert.equal(secondFromTrashOverFolder.nextState.trashOpen, false)
  assert.equal(resolveSpatialStageView(secondFromTrashOverFolder.nextState), 'home')

  // Trash opened while libraryOpen was still true underneath: clicking gallery reveals library first
  const fromTrashOverLibrary = simulateLibraryToggle({
    activeView: 'artist',
    libraryOpen: true,
    trashOpen: true,
  })
  assert.equal(
    resolveSpatialLibraryToggleAction({ activeView: 'artist', libraryOpen: true, trashOpen: true }),
    'open_library',
  )
  assert.equal(fromTrashOverLibrary.plan.shouldCloseTrash, true)
  assert.equal(fromTrashOverLibrary.nextState.libraryOpen, true)
  assert.equal(fromTrashOverLibrary.nextState.trashOpen, false)
  assert.equal(resolveSpatialStageView(fromTrashOverLibrary.nextState), 'library')

  const secondFromTrashOverLibrary = simulateLibraryToggle(fromTrashOverLibrary.nextState)
  assert.equal(secondFromTrashOverLibrary.plan.action, 'go_home')
  assert.equal(secondFromTrashOverLibrary.nextState.activeView, 'favorites')
  assert.equal(resolveSpatialStageView(secondFromTrashOverLibrary.nextState), 'home')
})

test('toggle library from detail closes detail before opening library and second click goes home', () => {
  const fromDetail = simulateLibraryToggle({
    activeView: 'artist',
    libraryOpen: false,
    trashOpen: false,
    detailOpen: true,
  })
  assert.equal(fromDetail.plan.action, 'open_library')
  assert.equal(fromDetail.plan.shouldCloseDetail, true)
  assert.equal(fromDetail.nextState.detailOpen, false)
  assert.equal(resolveSpatialStageView(fromDetail.nextState), 'library')

  const secondFromDetail = simulateLibraryToggle(fromDetail.nextState)
  assert.equal(secondFromDetail.plan.action, 'go_home')
  assert.equal(secondFromDetail.nextState.activeView, 'favorites')
  assert.equal(secondFromDetail.nextState.detailOpen, false)
  assert.equal(resolveSpatialStageView(secondFromDetail.nextState), 'home')
})

test('resolveSpatialBackAction preserves Esc/back layering without changing underlying view', () => {
  assert.equal(resolveSpatialBackAction({ trashOpen: true, libraryOpen: true }), 'close_trash')
  assert.equal(resolveSpatialBackAction({ trashOpen: true, libraryOpen: false }), 'close_trash')
  assert.equal(resolveSpatialBackAction({ trashOpen: false, libraryOpen: true }), 'close_library')
  assert.equal(resolveSpatialBackAction({ trashOpen: false, libraryOpen: false }), 'history_back')

  // 大图打开时优先退栈关闭大图（即使底层回收站/图库标志尚未切换）
  assert.equal(resolveSpatialBackAction({ detailOpen: true, trashOpen: true, libraryOpen: true }), 'history_back')
  assert.equal(resolveSpatialBackAction({ detailOpen: true, trashOpen: true, libraryOpen: false }), 'history_back')
  assert.equal(resolveSpatialBackAction({ detailOpen: true, trashOpen: false, libraryOpen: true }), 'history_back')
  assert.equal(resolveSpatialBackAction({ detailOpen: true, trashOpen: false, libraryOpen: false }), 'history_back')

  // Closing library via Esc/back preserves underlying folder view
  assert.equal(resolveSpatialStageView({ activeView: 'artist', libraryOpen: true }), 'library')
  assert.equal(resolveSpatialStageView({ activeView: 'artist', libraryOpen: false }), 'folder')
})

test('resolveSpatialBackAction returns return_to_picker only when no higher layer is open', () => {
  assert.equal(
    resolveSpatialBackAction({
      detailOpen: false,
      trashOpen: false,
      libraryOpen: false,
      folderReturnPickerSource: 'mindmap',
    }),
    'return_to_picker',
  )
  assert.equal(
    resolveSpatialBackAction({
      detailOpen: false,
      trashOpen: false,
      libraryOpen: false,
      folderReturnPickerSource: 'cluster',
    }),
    'return_to_picker',
  )
  assert.equal(
    resolveSpatialBackAction({
      detailOpen: true,
      trashOpen: false,
      libraryOpen: false,
      folderReturnPickerSource: 'mindmap',
    }),
    'history_back',
  )
  assert.equal(
    resolveSpatialBackAction({
      detailOpen: false,
      trashOpen: true,
      libraryOpen: false,
      folderReturnPickerSource: 'mindmap',
    }),
    'close_trash',
  )
  assert.equal(
    resolveSpatialBackAction({
      detailOpen: false,
      trashOpen: false,
      libraryOpen: true,
      folderReturnPickerSource: 'mindmap',
    }),
    'close_library',
  )
  assert.equal(
    resolveSpatialBackAction({
      detailOpen: false,
      trashOpen: false,
      libraryOpen: false,
      folderReturnPickerSource: null,
    }),
    'history_back',
  )
})

test('folder picker source helpers default to mindmap and key artist/work_folder safely', () => {
  assert.equal(DEFAULT_FOLDER_PICKER_SOURCE, 'mindmap')
  assert.equal(normalizeFolderPickerSource(undefined), 'mindmap')
  assert.equal(normalizeFolderPickerSource('   '), 'mindmap')
  assert.equal(normalizeFolderPickerSource('cluster'), 'cluster')

  assert.equal(
    makeSpatialFolderEntryKey({ activeView: 'artist', creatorId: 42, creatorSource: 'twitter' }),
    'artist:twitter:42',
  )
  assert.equal(
    makeSpatialFolderEntryKey({ activeView: 'work_folder', workId: 100, workSource: 'pixiv' }),
    'work_folder:pixiv:100',
  )
  assert.equal(
    makeSpatialFolderEntryKey({
      activeView: 'work_folder',
      workId: 100,
      workSource: 'pixiv',
      seriesId: 9,
    }),
    'work_folder:pixiv:100:s9',
  )
  // Fault inputs return null safely
  assert.equal(makeSpatialFolderEntryKey({ activeView: 'favorites', creatorId: 1, creatorSource: 'twitter' }), null)
  assert.equal(makeSpatialFolderEntryKey({ activeView: 'artist', creatorId: null, creatorSource: 'twitter' }), null)
  assert.equal(makeSpatialFolderEntryKey({ activeView: 'artist', creatorId: 1, creatorSource: '' }), null)
  assert.equal(makeSpatialFolderEntryKey({ activeView: 'work_folder', workId: null, workSource: 'pixiv' }), null)
})

function simulateOverlayToggle(
  state: {
    activeView: string
    mindMapOpen: boolean
    clusterOpen: boolean
    trashOpen: boolean
    detailOpen?: boolean
  },
  pickerSource: string,
) {
  const plan = planSpatialLibraryToggle({
    activeView: state.activeView,
    libraryOpen: state.mindMapOpen || state.clusterOpen,
    mindMapOpen: state.mindMapOpen,
    clusterOpen: state.clusterOpen,
    trashOpen: state.trashOpen,
    detailOpen: state.detailOpen,
    pickerSource,
  })
  return {
    plan,
    nextState: {
      activeView: plan.shouldGoHome ? 'favorites' : state.activeView,
      mindMapOpen: plan.nextMindMapOpen,
      clusterOpen: plan.nextClusterOpen,
      trashOpen: plan.shouldCloseTrash ? false : state.trashOpen,
      detailOpen: plan.shouldCloseDetail ? false : Boolean(state.detailOpen),
    },
  }
}

test('mindmap overlay preserves underlying home, folder, trash, and cluster stages without unmounting', () => {
  // Home
  const overHome = resolveSpatialStageVisibility({
    activeView: 'favorites',
    libraryOpen: true,
    clusterOpen: false,
    mindMapOpen: true,
    trashOpen: false,
    detailOpen: false,
    wallpaperPaused: false,
  })
  assert.equal(overHome.stageView, 'home')
  assert.equal(overHome.mindMapOpen, true)
  assert.equal(overHome.clusterOpen, false)
  assert.equal(overHome.homeStageVisible, true)
  assert.equal(overHome.homeStageActive, false)
  assert.equal(overHome.showOrbs, false)
  assert.equal(overHome.homePaused, true)

  // Folder
  const overFolder = resolveSpatialStageVisibility({
    activeView: 'artist',
    libraryOpen: true,
    clusterOpen: false,
    mindMapOpen: true,
    trashOpen: false,
    detailOpen: false,
    wallpaperPaused: false,
  })
  assert.equal(overFolder.stageView, 'folder')
  assert.equal(overFolder.folderStageVisible, true)
  assert.equal(overFolder.folderPaused, true)
  assert.equal(overFolder.homeStageVisible, false)

  // Trash
  const overTrash = resolveSpatialStageVisibility({
    activeView: 'favorites',
    libraryOpen: true,
    clusterOpen: false,
    mindMapOpen: true,
    trashOpen: true,
    detailOpen: false,
    wallpaperPaused: false,
  })
  assert.equal(overTrash.mindMapOpen, true)
  assert.equal(overTrash.trashPaused, true)
  assert.equal(overTrash.homeStageVisible, false)

  // Cluster library
  const overCluster = resolveSpatialStageVisibility({
    activeView: 'artist',
    libraryOpen: true,
    clusterOpen: true,
    mindMapOpen: true,
    trashOpen: false,
    detailOpen: false,
    wallpaperPaused: false,
  })
  assert.equal(overCluster.stageView, 'library')
  assert.equal(overCluster.libraryStageVisible, true)
  assert.equal(overCluster.clusterOpen, true)
  assert.equal(overCluster.mindMapOpen, true)
  assert.equal(overCluster.clusterPaused, true)
})

test('mindmap toggle opens overlay and second click returns to original stage instead of home', () => {
  const cases = [
    { activeView: 'search', clusterOpen: false, trashOpen: false },
    { activeView: 'artist', clusterOpen: false, trashOpen: false },
    { activeView: 'work_folder', clusterOpen: false, trashOpen: false },
    { activeView: 'artist', clusterOpen: false, trashOpen: true },
    { activeView: 'favorites', clusterOpen: true, trashOpen: false },
  ]
  for (const base of cases) {
    const opened = simulateOverlayToggle({ ...base, mindMapOpen: false }, DEFAULT_FOLDER_PICKER_SOURCE)
    assert.equal(opened.plan.action, 'open_mindmap')
    assert.equal(opened.plan.shouldGoHome, false)
    assert.equal(opened.plan.shouldCloseTrash, false)
    assert.equal(opened.nextState.mindMapOpen, true)
    assert.equal(opened.nextState.activeView, base.activeView)
    assert.equal(opened.nextState.clusterOpen, base.clusterOpen)
    assert.equal(opened.nextState.trashOpen, base.trashOpen)

    const closed = simulateOverlayToggle(opened.nextState, DEFAULT_FOLDER_PICKER_SOURCE)
    assert.equal(closed.plan.action, 'close_mindmap')
    assert.equal(closed.plan.shouldGoHome, false)
    assert.equal(closed.plan.shouldCloseTrash, false)
    assert.equal(closed.nextState.mindMapOpen, false)
    assert.equal(closed.nextState.activeView, base.activeView)
    assert.equal(closed.nextState.clusterOpen, base.clusterOpen)
    assert.equal(closed.nextState.trashOpen, base.trashOpen)
  }
})

test('clicking cluster button while mindmap overlay is open dismisses overlay and reveals cluster', () => {
  // From home + mindmap overlay -> cluster
  const toCluster = simulateOverlayToggle(
    { activeView: 'artist', mindMapOpen: true, clusterOpen: false, trashOpen: false },
    CLUSTER_FOLDER_PICKER_SOURCE,
  )
  assert.equal(toCluster.plan.action, 'open_library')
  assert.equal(toCluster.plan.shouldGoHome, false)
  assert.equal(toCluster.nextState.mindMapOpen, false)
  assert.equal(toCluster.nextState.clusterOpen, true)

  // From trash + mindmap overlay -> closes trash and mindmap, enters cluster
  const fromTrashToCluster = simulateOverlayToggle(
    { activeView: 'artist', mindMapOpen: true, clusterOpen: false, trashOpen: true },
    CLUSTER_FOLDER_PICKER_SOURCE,
  )
  assert.equal(fromTrashToCluster.plan.action, 'open_library')
  assert.equal(fromTrashToCluster.plan.shouldCloseTrash, true)
  assert.equal(fromTrashToCluster.nextState.mindMapOpen, false)
  assert.equal(fromTrashToCluster.nextState.clusterOpen, true)
  assert.equal(fromTrashToCluster.nextState.trashOpen, false)

  // From cluster + mindmap overlay -> dismisses mindmap and keeps cluster visible
  const revealCluster = simulateOverlayToggle(
    { activeView: 'favorites', mindMapOpen: true, clusterOpen: true, trashOpen: false },
    CLUSTER_FOLDER_PICKER_SOURCE,
  )
  assert.equal(revealCluster.plan.action, 'open_library')
  assert.equal(revealCluster.plan.shouldGoHome, false)
  assert.equal(revealCluster.nextState.mindMapOpen, false)
  assert.equal(revealCluster.nextState.clusterOpen, true)

  // Second click on cluster button closes cluster back to home
  const exitCluster = simulateOverlayToggle(revealCluster.nextState, CLUSTER_FOLDER_PICKER_SOURCE)
  assert.equal(exitCluster.plan.action, 'go_home')
  assert.equal(exitCluster.nextState.clusterOpen, false)
  assert.equal(exitCluster.nextState.activeView, 'favorites')
})

test('resolveSpatialBackAction prioritizes detail over mindmap overlay over trash over cluster', () => {
  assert.equal(
    resolveSpatialBackAction({ detailOpen: true, mindMapOpen: true, trashOpen: true, libraryOpen: true }),
    'history_back',
  )
  assert.equal(
    resolveSpatialBackAction({ detailOpen: false, mindMapOpen: true, trashOpen: true, libraryOpen: true }),
    'close_library',
  )
  assert.equal(
    resolveSpatialBackAction({ detailOpen: false, mindMapOpen: true, trashOpen: false, libraryOpen: true }),
    'close_library',
  )
  assert.equal(
    resolveSpatialBackAction({ detailOpen: false, mindMapOpen: false, trashOpen: true, libraryOpen: true }),
    'close_trash',
  )
  assert.equal(
    resolveSpatialBackAction({ detailOpen: false, mindMapOpen: false, trashOpen: false, libraryOpen: true }),
    'close_library',
  )
})
