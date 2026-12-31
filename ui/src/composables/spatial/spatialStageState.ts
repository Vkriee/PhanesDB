// @role: 沉浸空间主页/图库/文件夹三态视图解析与激活可见性信号定义
import type { ComputedRef, InjectionKey } from 'vue'

export type SpatialStageView = 'home' | 'library' | 'folder'

/**
 * 沉浸空间选夹视图来源：
 * - `'mindmap'`：左侧「分组」导图选夹界面
 * - `'cluster'`：主界面「图库」文件夹聚簇画布
 * 后续仍可扩展新来源标识。
 */
export type SpatialFolderPickerSource = 'mindmap' | 'cluster' | (string & {})

export const DEFAULT_FOLDER_PICKER_SOURCE: SpatialFolderPickerSource = 'mindmap'
export const CLUSTER_FOLDER_PICKER_SOURCE: SpatialFolderPickerSource = 'cluster'

export function normalizeFolderPickerSource(source?: string | null): SpatialFolderPickerSource {
  const normalized = typeof source === 'string' ? source.trim() : ''
  return normalized || DEFAULT_FOLDER_PICKER_SOURCE
}

export interface SpatialFolderEntryIdentity {
  activeView?: string | null
  creatorId?: number | null
  creatorSource?: string | null
  authorHandle?: string | null
  workId?: number | null
  workSource?: string | null
  seriesId?: number | null
}

export interface SpatialFolderEntryRecord {
  key: string
  pickerSource: SpatialFolderPickerSource
}

export function makeSpatialFolderEntryKey(input: SpatialFolderEntryIdentity): string | null {
  if (input.activeView === 'artist') {
    const src = typeof input.creatorSource === 'string' ? input.creatorSource.trim() : ''
    const ah = typeof input.authorHandle === 'string' ? input.authorHandle.trim().toLowerCase() : ''
    if (!src) return null
    if ((!input.creatorId || input.creatorId <= 0) && ah) return `artist:${src}:author:${ah}`
    if (input.creatorId == null) return null
    return `artist:${src}:${input.creatorId}`
  }
  if (input.activeView === 'work_folder') {
    const src = typeof input.workSource === 'string' ? input.workSource.trim() : ''
    if (input.workId == null || !src) return null
    const base = `work_folder:${src}:${input.workId}`
    return input.seriesId && input.seriesId > 0 ? `${base}:s${input.seriesId}` : base
  }
  if (input.activeView === 'ai_failed') return 'ai_failed'
  if (input.activeView === 'favorites_folder') return 'favorites_folder'
  return null
}

export interface SpatialStageStateInput {
  activeView: string
  libraryOpen: boolean
  clusterOpen?: boolean
  mindMapOpen?: boolean
  trashOpen: boolean
  detailOpen: boolean
  wallpaperPaused: boolean
}

export interface SpatialStageVisibility {
  stageView: SpatialStageView
  mindMapOpen: boolean
  clusterOpen: boolean
  homeStageVisible: boolean
  homeStageActive: boolean
  libraryStageVisible: boolean
  folderStageVisible: boolean
  showOrbs: boolean
  /** 历史兼容字段（主页暂停，未含 trashOpen 判据） */
  stagePaused: boolean
  homePaused: boolean
  folderPaused: boolean
  clusterPaused: boolean
  trashPaused: boolean
}

export interface SpatialStageStateContext {
  stageView: ComputedRef<SpatialStageView>
  homeStageVisible: ComputedRef<boolean>
  homeStageActive: ComputedRef<boolean>
  detailOpen: ComputedRef<boolean>
  mindMapOpen?: ComputedRef<boolean>
  clusterOpen?: ComputedRef<boolean>
  activePickerSource?: ComputedRef<SpatialFolderPickerSource>
  folderReturnPickerSource?: ComputedRef<SpatialFolderPickerSource | null>
}

export const SPATIAL_STAGE_STATE_KEY: InjectionKey<SpatialStageStateContext> = Symbol('spatial-stage-state')

export function resolveSpatialStageView(input: {
  activeView?: string | null
  libraryOpen?: boolean
  clusterOpen?: boolean
}): SpatialStageView {
  const showClusterStage =
    input.clusterOpen !== undefined ? Boolean(input.clusterOpen) : Boolean(input.libraryOpen)
  if (showClusterStage) return 'library'
  if (
    input.activeView === 'artist' ||
    input.activeView === 'work_folder' ||
    input.activeView === 'ai_failed' ||
    input.activeView === 'favorites_folder'
  ) return 'folder'
  return 'home'
}

export type SpatialLibraryToggleAction =
  | 'open_library'
  | 'go_home'
  | 'open_mindmap'
  | 'close_mindmap'

export interface SpatialLibraryToggleInput {
  activeView?: string | null
  libraryOpen?: boolean
  clusterOpen?: boolean
  mindMapOpen?: boolean
  trashOpen?: boolean
  detailOpen?: boolean
  pickerSource?: SpatialFolderPickerSource
}

export interface SpatialLibraryTogglePlan {
  action: SpatialLibraryToggleAction
  nextLibraryOpen: boolean
  nextMindMapOpen: boolean
  nextClusterOpen: boolean
  shouldCloseTrash: boolean
  shouldCloseDetail: boolean
  shouldGoHome: boolean
}

function isClusterPickerSource(source?: SpatialFolderPickerSource): boolean {
  return source !== undefined && normalizeFolderPickerSource(source) === CLUSTER_FOLDER_PICKER_SOURCE
}

export function resolveSpatialLibraryToggleAction(input: SpatialLibraryToggleInput): SpatialLibraryToggleAction {
  const trashOpen = Boolean(input.trashOpen)
  if (input.pickerSource !== undefined) {
    const mindMapOpen = Boolean(input.mindMapOpen)
    const clusterOpen =
      input.clusterOpen !== undefined ? Boolean(input.clusterOpen) : Boolean(input.libraryOpen) && !mindMapOpen
    if (!isClusterPickerSource(input.pickerSource)) {
      return mindMapOpen ? 'close_mindmap' : 'open_mindmap'
    }
    if (mindMapOpen) return 'open_library'
    return clusterOpen && !trashOpen ? 'go_home' : 'open_library'
  }
  const stageView = resolveSpatialStageView({ activeView: input.activeView, libraryOpen: input.libraryOpen,
    clusterOpen: input.clusterOpen })
  return stageView === 'library' && !trashOpen ? 'go_home' : 'open_library'
}

export function planSpatialLibraryToggle(input: SpatialLibraryToggleInput): SpatialLibraryTogglePlan {
  const action = resolveSpatialLibraryToggleAction(input)
  const trashOpen = Boolean(input.trashOpen)
  const detailOpen = Boolean(input.detailOpen)
  const currentMindMapOpen = Boolean(input.mindMapOpen)
  const currentClusterOpen =
    input.clusterOpen !== undefined
      ? Boolean(input.clusterOpen)
      : Boolean(input.libraryOpen) && !currentMindMapOpen

  if (action === 'open_mindmap') {
    return { action, nextLibraryOpen: true, nextMindMapOpen: true, nextClusterOpen: currentClusterOpen,
      shouldCloseTrash: false, shouldCloseDetail: detailOpen, shouldGoHome: false }
  }
  if (action === 'close_mindmap') {
    return { action, nextLibraryOpen: currentClusterOpen, nextMindMapOpen: false, nextClusterOpen: currentClusterOpen,
      shouldCloseTrash: false, shouldCloseDetail: detailOpen, shouldGoHome: false }
  }
  if (action === 'go_home') {
    return { action, nextLibraryOpen: false, nextMindMapOpen: false, nextClusterOpen: false,
      shouldCloseTrash: trashOpen, shouldCloseDetail: detailOpen, shouldGoHome: true }
  }
  return { action, nextLibraryOpen: true, nextMindMapOpen: false, nextClusterOpen: true, shouldCloseTrash: trashOpen,
    shouldCloseDetail: detailOpen, shouldGoHome: false }
}

export type SpatialBackAction =
  | 'close_trash'
  | 'close_library'
  | 'return_to_picker'
  | 'history_back'

export function resolveSpatialBackAction(input: {
  libraryOpen?: boolean
  mindMapOpen?: boolean
  trashOpen?: boolean
  detailOpen?: boolean
  folderReturnPickerSource?: SpatialFolderPickerSource | null
}): SpatialBackAction {
  // 大图打开时优先由历史栈退回上一状态（从回收站/文件夹打开的大图退栈后由宿主自动恢复原视图）
  if (input.detailOpen) return 'history_back'
  // 分组浮层叠在回收站/主页/图库/文件夹之上，优先收起浮层回到原界面
  if (input.mindMapOpen) return 'close_library'
  if (input.trashOpen) return 'close_trash'
  if (input.libraryOpen) return 'close_library'
  if (input.folderReturnPickerSource) return 'return_to_picker'
  return 'history_back'
}

export function resolveSpatialStageVisibility(input: SpatialStageStateInput): SpatialStageVisibility {
  const mindMapOpen = Boolean(input.mindMapOpen)
  const clusterOpen =
    input.clusterOpen !== undefined
      ? Boolean(input.clusterOpen)
      : Boolean(input.libraryOpen) && !mindMapOpen
  const stageView = resolveSpatialStageView({ activeView: input.activeView, libraryOpen: input.libraryOpen,
    clusterOpen })
  const trashOpen = Boolean(input.trashOpen)
  const detailOpen = Boolean(input.detailOpen)
  const wallpaperPaused = Boolean(input.wallpaperPaused)

  const homeStageVisible = stageView === 'home' && !trashOpen
  const homeStageActive = homeStageVisible && !detailOpen && !wallpaperPaused && !mindMapOpen
  const libraryStageVisible = stageView === 'library' && !trashOpen
  const folderStageVisible = stageView === 'folder' && !trashOpen
  const showOrbs = homeStageVisible && !detailOpen && !mindMapOpen
  const homePaused = detailOpen || wallpaperPaused || stageView !== 'home' || trashOpen || mindMapOpen
  const folderPaused = detailOpen || wallpaperPaused || stageView !== 'folder' || trashOpen || mindMapOpen
  const clusterPaused = detailOpen || wallpaperPaused || stageView !== 'library' || trashOpen || mindMapOpen
  const trashPaused = detailOpen || wallpaperPaused || !trashOpen || mindMapOpen
  const stagePaused = detailOpen || stageView !== 'home' || wallpaperPaused || mindMapOpen

  return { stageView, mindMapOpen, clusterOpen, homeStageVisible, homeStageActive, libraryStageVisible,
    folderStageVisible, showOrbs, stagePaused, homePaused, folderPaused, clusterPaused, trashPaused }
}
