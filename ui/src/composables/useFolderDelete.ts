// @role: 插件文件夹右键菜单与删除弹窗单例状态
import { reactive } from 'vue'
import { moveFolderToTrash, previewTrashFolder } from '../api/trashFolders'
import type { TrashFolderPreview } from '../types'
import { isLocalFolderSource } from '../utils/pluginRegistry'

export interface FolderDeleteTarget {
  source: string
  creatorId: number
  displayName: string
  fullFolderPath?: string
}

export interface FolderDeletedEvent {
  source: string
  creatorId: number
  displayName: string
  configUnlinked: boolean
  configSummary: string
  trashCount?: number
}

export interface FolderContextMenuState {
  open: boolean
  x: number
  y: number
  source: string
  creatorId: number
  displayName: string
  fullFolderPath: string
}

export interface FolderDeleteModalState {
  open: boolean
  source: string
  creatorId: number
  displayName: string
  loading: boolean
  submitting: boolean
  error: string
  preview: TrashFolderPreview | null
  onlineUnfavorite: boolean
  mode: 'delete_folder' | 'remove_target'
  removedTargetPayload?: Record<string, any>
}

const contextMenuState = reactive<FolderContextMenuState>({
  open: false,
  x: 0,
  y: 0,
  source: '',
  creatorId: 0,
  displayName: '',
  fullFolderPath: '',
})

const deleteModalState = reactive<FolderDeleteModalState>({
  open: false,
  source: '',
  creatorId: 0,
  displayName: '',
  loading: false,
  submitting: false,
  error: '',
  preview: null,
  onlineUnfavorite: false,
  mode: 'delete_folder',
  removedTargetPayload: undefined,
})

let onlyRemoveTargetCb: (() => void) | null = null
let onDeletedCb: ((ev: FolderDeletedEvent) => void) | null = null
const folderDeletedListeners = new Set<(ev: FolderDeletedEvent) => void>()
const pendingDeleteFolders = reactive(new Set<string>())

export function makeDeleteFolderKey(source: string, creatorId: number): string {
  return `${String(source || '').trim().toLowerCase()}:${Number(creatorId)}`
}

export function isFolderDeletePending(source: string, creatorId: number): boolean {
  return pendingDeleteFolders.has(makeDeleteFolderKey(source, creatorId))
}

let previewAbortCtrl: AbortController | null = null
let previewReqSeq = 0

function isValidPluginTarget(target: FolderDeleteTarget | null | undefined): target is FolderDeleteTarget {
  if (!target) return false
  const src = String(target.source || '').trim()
  if (!src || isLocalFolderSource(src)) return false
  return Number(target.creatorId) > 0
}

function abortPreviewRequest(): void {
  previewReqSeq += 1
  if (previewAbortCtrl) {
    previewAbortCtrl.abort()
    previewAbortCtrl = null
  }
}

async function loadPreview(source: string, creatorId: number): Promise<void> {
  abortPreviewRequest()
  const ctrl = new AbortController()
  previewAbortCtrl = ctrl
  const seq = previewReqSeq

  deleteModalState.loading = true
  deleteModalState.error = ''
  deleteModalState.preview = null
  deleteModalState.onlineUnfavorite = false

  try {
    const res = await previewTrashFolder(source, creatorId, ctrl.signal)
    if (seq !== previewReqSeq) return
    deleteModalState.preview = res
    if (!deleteModalState.displayName && (res.display_name || res.handle)) {
      deleteModalState.displayName = res.display_name || res.handle
    }
  } catch (err: any) {
    if (err?.name === 'AbortError' || seq !== previewReqSeq) return
    deleteModalState.error = err?.message || '获取文件夹信息失败'
  } finally {
    if (seq === previewReqSeq) {
      deleteModalState.loading = false
      previewAbortCtrl = null
    }
  }
}

export function onFolderDeleted(cb: (ev: FolderDeletedEvent) => void): () => void {
  folderDeletedListeners.add(cb)
  return () => {
    folderDeletedListeners.delete(cb)
  }
}

export function openFolderContextMenu(ev: MouseEvent, target: FolderDeleteTarget): boolean {
  if (!isValidPluginTarget(target)) return false
  ev.preventDefault()
  ev.stopPropagation()
  contextMenuState.open = true
  contextMenuState.x = ev.clientX
  contextMenuState.y = ev.clientY
  contextMenuState.source = target.source.trim()
  contextMenuState.creatorId = Number(target.creatorId)
  contextMenuState.displayName = String(target.displayName || '').trim() || `#${target.creatorId}`
  contextMenuState.fullFolderPath = String(target.fullFolderPath || '').trim()
  return true
}

export function closeFolderContextMenu(): void {
  contextMenuState.open = false
}

export function requestDeleteFolder(
  target: FolderDeleteTarget,
  opts?: { onDeleted?: (ev: FolderDeletedEvent) => void },
): void {
  if (!isValidPluginTarget(target)) return
  closeFolderContextMenu()
  onlyRemoveTargetCb = null
  onDeletedCb = opts?.onDeleted ?? null

  deleteModalState.open = true
  deleteModalState.mode = 'delete_folder'
  deleteModalState.source = target.source.trim()
  deleteModalState.creatorId = Number(target.creatorId)
  deleteModalState.displayName = String(target.displayName || '').trim() || `#${target.creatorId}`
  deleteModalState.onlineUnfavorite = false
  deleteModalState.submitting = false
  deleteModalState.removedTargetPayload = undefined
  void loadPreview(deleteModalState.source, deleteModalState.creatorId)
}

export function requestRemoveTargetWithFolderOption(
  target: FolderDeleteTarget,
  onOnlyRemoveTarget: () => void,
  opts?: {
    removedTargetPayload?: Record<string, any>
    onDeleted?: (ev: FolderDeletedEvent) => void
  },
): void {
  if (!isValidPluginTarget(target)) {
    onOnlyRemoveTarget()
    return
  }
  closeFolderContextMenu()
  onlyRemoveTargetCb = onOnlyRemoveTarget
  onDeletedCb = opts?.onDeleted ?? null

  deleteModalState.open = true
  deleteModalState.mode = 'remove_target'
  deleteModalState.source = target.source.trim()
  deleteModalState.creatorId = Number(target.creatorId)
  deleteModalState.displayName = String(target.displayName || '').trim() || `#${target.creatorId}`
  deleteModalState.onlineUnfavorite = false
  deleteModalState.submitting = false
  deleteModalState.removedTargetPayload = opts?.removedTargetPayload
  void loadPreview(deleteModalState.source, deleteModalState.creatorId)
}

export function closeDeleteModal(): void {
  if (deleteModalState.submitting) return
  abortPreviewRequest()
  deleteModalState.open = false
  deleteModalState.loading = false
  deleteModalState.error = ''
  deleteModalState.preview = null
  deleteModalState.onlineUnfavorite = false
  deleteModalState.removedTargetPayload = undefined
  onlyRemoveTargetCb = null
  onDeletedCb = null
}

export function triggerOnlyRemoveTarget(): void {
  if (deleteModalState.submitting) return
  const cb = onlyRemoveTargetCb
  closeDeleteModal()
  cb?.()
}

export function formatFolderDeletedToast(ev: FolderDeletedEvent): string {
  const base = `已将「${ev.displayName}」移入回收站`
  if (ev.configUnlinked && ev.configSummary) {
    return `${base}，${ev.configSummary}`
  }
  return base
}

export function confirmDeleteFolder(notify?: (msg: string) => void): boolean {
  if (deleteModalState.submitting || deleteModalState.loading || !deleteModalState.open) return false
  const preview = deleteModalState.preview
  if (!preview || preview.crawler_running || preview.is_local_source) return false

  const source = deleteModalState.source
  const creatorId = deleteModalState.creatorId
  const displayName = deleteModalState.displayName || preview.display_name || preview.handle || `#${creatorId}`
  const onlineUnfavorite = Boolean(
    preview.is_likes_folder &&
      preview.supports_online_unfavorite &&
      deleteModalState.onlineUnfavorite,
  )
  const removedTargetPayload = deleteModalState.removedTargetPayload
  const localCb = onDeletedCb
  const key = makeDeleteFolderKey(source, creatorId)

  // 立刻关闭弹窗并释放表单状态，避免后台移入回收站期间全屏阻塞
  deleteModalState.submitting = false
  abortPreviewRequest()
  deleteModalState.open = false
  deleteModalState.loading = false
  deleteModalState.error = ''
  deleteModalState.preview = null
  deleteModalState.onlineUnfavorite = false
  deleteModalState.removedTargetPayload = undefined
  onlyRemoveTargetCb = null
  onDeletedCb = null

  if (pendingDeleteFolders.has(key)) {
    notify?.(`文件夹「${displayName}」正在移入回收站，请稍候…`)
    return false
  }

  pendingDeleteFolders.add(key)
  notify?.(`正在将文件夹「${displayName}」移入回收站…`)

  void (async () => {
    try {
      const res = await moveFolderToTrash({
        source,
        creator_id: creatorId,
        online_unfavorite: onlineUnfavorite,
        skip_config_unlink: false,
        removed_target_payload: removedTargetPayload,
      })

      const ev: FolderDeletedEvent = {
        source,
        creatorId,
        displayName,
        configUnlinked: Boolean(res.config_unlinked),
        configSummary: String(res.config_summary || '').trim(),
        trashCount: typeof res.trash_count === 'number' ? res.trash_count : undefined,
      }

      try {
        localCb?.(ev)
      } catch {
        // 单个回调异常不阻断全局订阅者刷新
      }
      for (const listener of folderDeletedListeners) {
        try {
          listener(ev)
        } catch {
          // 单个监听器异常不阻断其余订阅者刷新
        }
      }
      notify?.(formatFolderDeletedToast(ev))
    } catch (err: any) {
      notify?.(`移入回收站失败「${displayName}」：${err?.message || err}`)
    } finally {
      pendingDeleteFolders.delete(key)
    }
  })()

  return true
}

export function useFolderDelete() {
  return {
    contextMenuState,
    deleteModalState,
    pendingDeleteFolders,
    isFolderDeletePending,
    openFolderContextMenu,
    closeFolderContextMenu,
    requestDeleteFolder,
    requestRemoveTargetWithFolderOption,
    closeDeleteModal,
    triggerOnlyRemoveTarget,
    confirmDeleteFolder,
    onFolderDeleted,
    formatFolderDeletedToast,
  }
}
