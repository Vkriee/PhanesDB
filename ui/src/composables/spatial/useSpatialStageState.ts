// @role: 沉浸空间主页/图库/文件夹三态切换与展开过渡响应式控制器
import { computed, onBeforeUnmount, provide, ref, watch, type Ref } from 'vue'
import {
  createFolderExpandController,
  type FolderExpandRect,
  type FolderExpandTransitionPayload,
} from './folderExpandTransition'
import {
  CLUSTER_FOLDER_PICKER_SOURCE,
  DEFAULT_FOLDER_PICKER_SOURCE,
  makeSpatialFolderEntryKey,
  normalizeFolderPickerSource,
  planSpatialLibraryToggle,
  resolveSpatialBackAction,
  resolveSpatialStageVisibility,
  SPATIAL_STAGE_STATE_KEY,
  type SpatialBackAction,
  type SpatialFolderEntryIdentity,
  type SpatialFolderEntryRecord,
  type SpatialFolderPickerSource,
} from './spatialStageState'

export interface UseSpatialStageStateOptions {
  activeView: Ref<string>
  activeCreatorId: Ref<number | null>
  activeCreatorSource: Ref<string | undefined>
  activeWorkId: Ref<number | null | undefined>
  activeWorkSource?: Ref<string | undefined>
  activeWorkSeriesId?: Ref<number | null | undefined>
  activeWorkChapterKey?: Ref<string | null | undefined>
  committedSearch: Ref<string>
  committedSearchAuthor: Ref<string>
  detailOpen: Ref<boolean>
  trashOpen: Ref<boolean>
  wallpaperPaused: Ref<boolean>
  onCloseTrash: () => void
  onCloseDetail?: () => void
  onGoHome?: () => void
}

export function useSpatialStageState(options: UseSpatialStageStateOptions) {
  const mindMapOpen = ref(false)
  const clusterOpen = ref(false)
  const mindMapSource = ref<SpatialFolderPickerSource>(DEFAULT_FOLDER_PICKER_SOURCE)
  const libraryOpen = computed(() => mindMapOpen.value || clusterOpen.value)
  const activePickerSource = computed<SpatialFolderPickerSource>(() => {
    if (mindMapOpen.value) return mindMapSource.value
    if (clusterOpen.value) return CLUSTER_FOLDER_PICKER_SOURCE
    return mindMapSource.value
  })
  const pendingLibrarySource = ref<string | undefined>(undefined)
  const pendingFolderExpand = ref<FolderExpandTransitionPayload | null>(null)
  const folderEntryStack = ref<SpatialFolderEntryRecord[]>([])
  const folderExpandCtrl = createFolderExpandController()
  let preserveLibraryOnDetailClose = false
  let pendingReopenPickerSource: SpatialFolderPickerSource | null = null
  let pendingForwardFromPicker: SpatialFolderPickerSource | null = null
  let enteringFolderTargetKey: string | null = null

  function getCurrentFolderEntryKey(): string | null {
    return makeSpatialFolderEntryKey({
      activeView: options.activeView.value,
      creatorId: options.activeCreatorId.value,
      creatorSource: options.activeCreatorSource.value,
      workId: options.activeWorkId.value,
      workSource: options.activeWorkSource?.value,
      seriesId: options.activeWorkSeriesId?.value,
    })
  }

  function matchingFolderEntry(): SpatialFolderEntryRecord | null {
    const stack = folderEntryStack.value
    const top = stack[stack.length - 1]
    if (!top) return null
    const curKey = getCurrentFolderEntryKey()
    return curKey && top.key === curKey ? top : null
  }

  function pushFolderEntry(key: string, pickerSource: SpatialFolderPickerSource): void {
    const normalized = normalizeFolderPickerSource(pickerSource)
    const stack = folderEntryStack.value
    const top = stack[stack.length - 1]
    if (top && top.key === key) {
      top.pickerSource = normalized
      folderEntryStack.value = [...stack]
      return
    }
    folderEntryStack.value = [...stack, { key, pickerSource: normalized }]
  }

  function popFolderEntry(key: string): SpatialFolderEntryRecord | null {
    const stack = folderEntryStack.value
    const top = stack[stack.length - 1]
    if (!top || top.key !== key) return null
    folderEntryStack.value = stack.slice(0, -1)
    return top
  }

  function clearFolderEntryStack(): void {
    if (folderEntryStack.value.length) folderEntryStack.value = []
  }

  const visibility = computed(() =>
    resolveSpatialStageVisibility({
      activeView: options.activeView.value,
      libraryOpen: libraryOpen.value,
      clusterOpen: clusterOpen.value,
      mindMapOpen: mindMapOpen.value,
      trashOpen: options.trashOpen.value,
      detailOpen: options.detailOpen.value,
      wallpaperPaused: options.wallpaperPaused.value,
    }),
  )

  const stageView = computed(() => visibility.value.stageView)
  const isMindMapStage = computed(() => mindMapOpen.value)
  const isClusterStage = computed(() => clusterOpen.value && !mindMapOpen.value)
  const homeStageVisible = computed(() => visibility.value.homeStageVisible)
  const homeStageActive = computed(() => visibility.value.homeStageActive)
  const isFolderStage = computed(() => stageView.value === 'folder')
  const stagePaused = computed(() => visibility.value.stagePaused)
  const homePaused = computed(() => visibility.value.homePaused)
  const folderPaused = computed(() => visibility.value.folderPaused)
  const clusterPaused = computed(() => visibility.value.clusterPaused)
  const trashPaused = computed(() => visibility.value.trashPaused)
  const showOrbs = computed(() => visibility.value.showOrbs)
  const folderReturnPickerSource = computed<SpatialFolderPickerSource | null>(() => {
    const entry = matchingFolderEntry()
    return entry ? entry.pickerSource : null
  })
  const canGoBackToPicker = computed(
    () =>
      !options.detailOpen.value &&
      !options.trashOpen.value &&
      !libraryOpen.value &&
      folderReturnPickerSource.value !== null,
  )

  provide(SPATIAL_STAGE_STATE_KEY, {
    stageView,
    homeStageVisible,
    homeStageActive,
    detailOpen: computed(() => options.detailOpen.value),
    mindMapOpen: computed(() => mindMapOpen.value),
    clusterOpen: computed(() => clusterOpen.value),
    activePickerSource,
    folderReturnPickerSource,
  })

  function clearFolderExpand(): void {
    folderExpandCtrl.clear()
    pendingFolderExpand.value = null
  }

  function closeAllLibraryLayers(): void {
    preserveLibraryOnDetailClose = false
    mindMapOpen.value = false
    clusterOpen.value = false
    pendingLibrarySource.value = undefined
  }

  function closeLibrary(): void {
    preserveLibraryOnDetailClose = false
    if (mindMapOpen.value) {
      mindMapOpen.value = false
      pendingLibrarySource.value = undefined
      return
    }
    clusterOpen.value = false
    pendingLibrarySource.value = undefined
  }

  function openFolderPicker(
    source?: SpatialFolderPickerSource,
    preferredLibrarySource?: string,
  ): void {
    clearFolderExpand()
    pendingReopenPickerSource = null
    pendingForwardFromPicker = null
    const normalized = normalizeFolderPickerSource(source)
    const isCluster = normalized === CLUSTER_FOLDER_PICKER_SOURCE
    if (isCluster && options.trashOpen.value) options.onCloseTrash()
    pendingLibrarySource.value =
      preferredLibrarySource !== undefined
        ? preferredLibrarySource || undefined
        : options.activeCreatorSource.value || undefined
    if (options.detailOpen.value && options.onCloseDetail) {
      preserveLibraryOnDetailClose = true
      options.onCloseDetail()
    }
    if (isCluster) {
      mindMapOpen.value = false
      clusterOpen.value = true
    } else {
      mindMapSource.value = normalized
      mindMapOpen.value = true
    }
  }

  function recordFolderPickerEntry(
    entry: SpatialFolderEntryIdentity & { pickerSource?: SpatialFolderPickerSource | null },
  ): void {
    const key = makeSpatialFolderEntryKey(entry)
    if (!key) return
    const resolvedSource = normalizeFolderPickerSource(
      entry.pickerSource ?? activePickerSource.value,
    )
    pushFolderEntry(key, resolvedSource)
    enteringFolderTargetKey = key
  }

  function toggleLibrary(pickerSource?: SpatialFolderPickerSource): void {
    const requestedSource = normalizeFolderPickerSource(pickerSource)
    const plan = planSpatialLibraryToggle({
      activeView: options.activeView.value,
      libraryOpen: libraryOpen.value,
      clusterOpen: clusterOpen.value,
      mindMapOpen: mindMapOpen.value,
      trashOpen: options.trashOpen.value,
      detailOpen: options.detailOpen.value,
      pickerSource: requestedSource,
    })
    clearFolderExpand()
    pendingReopenPickerSource = null
    pendingForwardFromPicker = null
    if (plan.shouldCloseTrash) options.onCloseTrash()
    if (plan.shouldGoHome) {
      closeAllLibraryLayers()
      clearFolderEntryStack()
      options.onGoHome?.()
      return
    }
    if (plan.action === 'close_mindmap') {
      preserveLibraryOnDetailClose = false
      mindMapOpen.value = false
      pendingLibrarySource.value = undefined
      return
    }
    if (plan.nextMindMapOpen) mindMapSource.value = requestedSource
    pendingLibrarySource.value = options.activeCreatorSource.value || undefined
    if (plan.shouldCloseDetail && options.onCloseDetail) {
      preserveLibraryOnDetailClose = true
      options.onCloseDetail()
    }
    mindMapOpen.value = plan.nextMindMapOpen
    clusterOpen.value = plan.nextClusterOpen
  }

  function resolveBack(): SpatialBackAction {
    return resolveSpatialBackAction({
      libraryOpen: libraryOpen.value,
      mindMapOpen: mindMapOpen.value,
      trashOpen: options.trashOpen.value,
      detailOpen: options.detailOpen.value,
      folderReturnPickerSource: folderReturnPickerSource.value,
    })
  }

  function consumeReturnToPicker(canHistoryGoBack: boolean): boolean {
    const entry = matchingFolderEntry()
    if (!entry) return false
    const source = normalizeFolderPickerSource(entry.pickerSource)
    popFolderEntry(entry.key)
    if (canHistoryGoBack) {
      pendingReopenPickerSource = source
      return false
    }
    openFolderPicker(source, options.activeCreatorSource.value || undefined)
    return true
  }

  function prepareForward(): void {
    if (libraryOpen.value) {
      pendingForwardFromPicker = activePickerSource.value
    }
    closeAllLibraryLayers()
    clearFolderExpand()
    pendingReopenPickerSource = null
  }

  function openPluginLibrary(
    source: string,
    pickerSource?: SpatialFolderPickerSource,
  ): void {
    openFolderPicker(pickerSource ?? DEFAULT_FOLDER_PICKER_SOURCE, source || undefined)
  }

  function triggerFolderExpand(
    originRect: FolderExpandRect | null | undefined,
    creatorId: number,
    source: string,
    pickerSource?: SpatialFolderPickerSource | null,
  ): void {
    const fromPicker = pickerSource ?? (libraryOpen.value ? activePickerSource.value : null)
    if (fromPicker) {
      recordFolderPickerEntry({
        activeView: 'artist',
        creatorId,
        creatorSource: source,
        pickerSource: fromPicker,
      })
    }
    pendingForwardFromPicker = null
    pendingReopenPickerSource = null
    pendingFolderExpand.value = originRect
      ? folderExpandCtrl.trigger(originRect, creatorId, source)
      : null
    closeAllLibraryLayers()
    if (options.trashOpen.value) options.onCloseTrash()
  }

  function consumeFolderExpand(seq: number): void {
    folderExpandCtrl.consume(seq)
    if (pendingFolderExpand.value?.seq === seq) pendingFolderExpand.value = null
  }

  function resetForNavigation(): void {
    closeAllLibraryLayers()
    clearFolderExpand()
    clearFolderEntryStack()
    pendingReopenPickerSource = null
    pendingForwardFromPicker = null
    enteringFolderTargetKey = null
  }

  watch(
    () => [
      options.activeView.value,
      options.activeCreatorId.value,
      options.activeCreatorSource.value,
      options.activeWorkId.value,
      options.activeWorkSource?.value,
      options.activeWorkSeriesId?.value,
      options.activeWorkChapterKey?.value,
      options.committedSearch.value,
      options.committedSearchAuthor.value,
    ],
    () => {
      if (pendingReopenPickerSource) {
        const reopenSource = pendingReopenPickerSource
        pendingReopenPickerSource = null
        pendingLibrarySource.value = options.activeCreatorSource.value || undefined
        if (reopenSource === CLUSTER_FOLDER_PICKER_SOURCE) {
          mindMapOpen.value = false
          clusterOpen.value = true
        } else {
          mindMapSource.value = reopenSource
          mindMapOpen.value = true
        }
        clearFolderExpand()
        return
      }
      if (pendingForwardFromPicker) {
        const fwdSource = pendingForwardFromPicker
        pendingForwardFromPicker = null
        const curKey = getCurrentFolderEntryKey()
        if (curKey) pushFolderEntry(curKey, fwdSource)
      }
      if (libraryOpen.value) closeAllLibraryLayers()
      const pending = pendingFolderExpand.value
      if (
        pending &&
        (options.activeView.value !== 'artist' ||
          options.activeCreatorId.value !== pending.creatorId ||
          options.activeCreatorSource.value !== pending.source)
      ) {
        clearFolderExpand()
      }
      const isFolder =
        options.activeView.value === 'artist' || options.activeView.value === 'work_folder'
      if (isFolder) {
        const curKey = getCurrentFolderEntryKey()
        if (enteringFolderTargetKey && curKey === enteringFolderTargetKey) {
          enteringFolderTargetKey = null
        }
      } else if (!enteringFolderTargetKey) {
        clearFolderEntryStack()
      }
    },
  )

  watch(options.detailOpen, (isOpen, wasOpen) => {
    if (wasOpen && !isOpen && preserveLibraryOnDetailClose) {
      preserveLibraryOnDetailClose = false
      return
    }
    preserveLibraryOnDetailClose = false
    if (libraryOpen.value) closeAllLibraryLayers()
  })

  onBeforeUnmount(clearFolderExpand)

  return {
    libraryOpen,
    mindMapOpen,
    clusterOpen,
    isMindMapStage,
    isClusterStage,
    activePickerSource,
    folderReturnPickerSource,
    canGoBackToPicker,
    pendingLibrarySource,
    pendingFolderExpand,
    stageView,
    homeStageVisible,
    homeStageActive,
    isFolderStage,
    stagePaused,
    homePaused,
    folderPaused,
    clusterPaused,
    trashPaused,
    showOrbs,
    closeLibrary,
    openFolderPicker,
    recordFolderPickerEntry,
    toggleLibrary,
    resolveBack,
    consumeReturnToPicker,
    prepareForward,
    openPluginLibrary,
    triggerFolderExpand,
    consumeFolderExpand,
    resetForNavigation,
    clearFolderExpand,
  }
}
