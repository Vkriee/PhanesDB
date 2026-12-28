// @role: 回收站作品与文件夹统一加载、还原与彻底删除状态
import { computed, onUnmounted, reactive, ref, shallowRef, watch, type Ref } from 'vue'
import { apiGet } from '../api'
import { fetchTrashFolderWorks, purgeTrashFolders, restoreTrashFolders } from '../api/trashFolders'
import type { TrashActionFilter, TrashFolderItem, TrashItem, TrashListResponse, WorkItem } from '../types'

export type FolderPendingAction = 'purging' | 'restoring'

export interface TrashNotifyAction {
  label: string
  onClick: () => void
}

export type TrashNotifyFn = (msg: string, action?: TrashNotifyAction) => void

const folderPendingActions = reactive(new Map<string, FolderPendingAction>())
const trashFolderMutationTick = ref(0)

const ACTIVE_FOLDER_PAGE_LIMIT = 60
const activeFolder = ref<TrashFolderItem | null>(null)
const activeFolderItems = shallowRef<WorkItem[]>([])
const activeFolderTotal = ref(0)
const activeFolderHasMore = ref(false)
const activeFolderLoading = ref(false)
const activeFolderLoadingMore = ref(false)
const activeFolderError = ref('')
let activeFolderAbortCtrl: AbortController | null = null
let activeFolderReqGen = 0

function isSameFolder(a: Pick<TrashFolderItem, 'source' | 'id'> | null, b: Pick<TrashFolderItem, 'source' | 'id'> | null): boolean {
  if (!a || !b) return false
  return makeFolderPendingKey(a.source, a.id) === makeFolderPendingKey(b.source, b.id)
}

export function clearActiveTrashFolder(): void {
  activeFolderReqGen += 1
  if (activeFolderAbortCtrl) {
    activeFolderAbortCtrl.abort()
    activeFolderAbortCtrl = null
  }
  activeFolder.value = null
  activeFolderItems.value = []
  activeFolderTotal.value = 0
  activeFolderHasMore.value = false
  activeFolderLoading.value = false
  activeFolderLoadingMore.value = false
  activeFolderError.value = ''
}

async function fetchActiveFolderPage(folder: TrashFolderItem, offset: number, append: boolean): Promise<void> {
  if (activeFolderAbortCtrl) activeFolderAbortCtrl.abort()
  const ctrl = new AbortController()
  activeFolderAbortCtrl = ctrl
  const gen = ++activeFolderReqGen
  if (append) {
    activeFolderLoadingMore.value = true
  } else {
    activeFolderLoading.value = true
    activeFolderError.value = ''
  }
  try {
    const res = await fetchTrashFolderWorks(folder.id, folder.source, offset, ACTIVE_FOLDER_PAGE_LIMIT, ctrl.signal)
    if (gen !== activeFolderReqGen || !isSameFolder(activeFolder.value, folder)) return
    const incoming = res.items || []
    if (append) {
      const seen = new Set(activeFolderItems.value.map((it) => `${it.source}:${it.id}`))
      const merged = activeFolderItems.value.slice()
      for (const it of incoming) {
        const k = `${it.source}:${it.id}`
        if (!seen.has(k)) {
          seen.add(k)
          merged.push(it)
        }
      }
      activeFolderItems.value = merged
    } else {
      activeFolderItems.value = incoming
    }
    activeFolderTotal.value = typeof res.total === 'number' ? res.total : activeFolderItems.value.length
    activeFolderHasMore.value = Boolean(res.has_more)
    if (res.folder && isSameFolder(res.folder, folder)) {
      activeFolder.value = res.folder
    }
    activeFolderError.value = ''
  } catch (e: any) {
    if (e?.name === 'AbortError' || gen !== activeFolderReqGen) return
    if (!append) {
      activeFolderError.value = e?.message || '加载回收站文件夹作品失败'
    }
  } finally {
    if (gen === activeFolderReqGen) {
      activeFolderLoading.value = false
      activeFolderLoadingMore.value = false
      activeFolderAbortCtrl = null
    }
  }
}

export function makeFolderPendingKey(source: string, id: number): string {
  return `${String(source || '').trim().toLowerCase()}:${Number(id)}`
}

export function getFolderPendingAction(source: string, id: number): FolderPendingAction | null {
  return folderPendingActions.get(makeFolderPendingKey(source, id)) ?? null
}

export function isFolderPending(source: string, id: number): boolean {
  return folderPendingActions.has(makeFolderPendingKey(source, id))
}

function getFolderDisplayName(folder: TrashFolderItem): string {
  return folder.display_name || folder.handle || `#${folder.creator_id}`
}

function runPurgeFolder(
  folder: TrashFolderItem,
  forceLocal: boolean,
  notify: TrashNotifyFn,
): boolean {
  const key = makeFolderPendingKey(folder.source, folder.id)
  if (folderPendingActions.has(key)) return false
  if (isSameFolder(activeFolder.value, folder)) clearActiveTrashFolder()
  const name = getFolderDisplayName(folder)
  folderPendingActions.set(key, 'purging')
  notify(
    forceLocal
      ? `正在后台仅彻底删除本地文件夹「${name}」…`
      : `已在后台彻底删除文件夹「${name}」…`,
  )

  void (async () => {
    try {
      const res = await purgeTrashFolders([{ id: folder.id, source: folder.source }], forceLocal)
      trashFolderMutationTick.value += 1
      if (res.purged_count > 0) {
        notify(`已彻底删除文件夹「${name}」`)
        return
      }
      const issue = res.failed?.[0] || res.deferred?.[0]
      const errMsg = issue?.error || '在线取消收藏失败，已保留本地回收站记录'
      if (folder.online_unfavorite && !forceLocal) {
        notify(
          `彻底删除「${name}」时在线取消收藏失败：${errMsg}（可点击「仅删本地」跳过远端取消）`,
          {
            label: '仅删本地',
            onClick: () => {
              runPurgeFolder(folder, true, notify)
            },
          },
        )
        return
      }
      notify(`彻底删除文件夹「${name}」失败：${errMsg}`)
    } catch (e: any) {
      const msg = e?.message || String(e)
      if (folder.online_unfavorite && !forceLocal) {
        notify(
          `彻底删除「${name}」请求失败：${msg}（可点击「仅删本地」跳过远端取消）`,
          {
            label: '仅删本地',
            onClick: () => {
              runPurgeFolder(folder, true, notify)
            },
          },
        )
      } else {
        notify(`彻底删除文件夹「${name}」失败：${msg}`)
      }
    } finally {
      folderPendingActions.delete(key)
    }
  })()

  return true
}

function runRestoreFolder(
  folder: TrashFolderItem,
  notify: TrashNotifyFn,
): boolean {
  const key = makeFolderPendingKey(folder.source, folder.id)
  if (folderPendingActions.has(key)) return false
  if (isSameFolder(activeFolder.value, folder)) clearActiveTrashFolder()
  const name = getFolderDisplayName(folder)
  folderPendingActions.set(key, 'restoring')
  notify(`正在后台还原文件夹「${name}」…`)

  void (async () => {
    try {
      const res = await restoreTrashFolders([{ id: folder.id, source: folder.source }])
      trashFolderMutationTick.value += 1
      if (res.restored_count > 0) {
        const extra =
          res.config_restored_count > 0
            ? res.config_summaries?.[0]
              ? `，已同步恢复：${res.config_summaries[0]}`
              : '，已同步恢复原目标列表/同步设置'
            : ''
        notify(`已还原文件夹「${name}」${extra}`)
        return
      }
      const errMsg = res.failed?.[0]?.error || '还原失败'
      notify(`还原文件夹「${name}」失败：${errMsg}`)
    } catch (e: any) {
      notify(`还原文件夹「${name}」失败：${e?.message || e}`)
    } finally {
      folderPendingActions.delete(key)
    }
  })()

  return true
}

function areTrashListsEquivalent(prev: TrashItem[], next: TrashItem[]): boolean {
  if (prev.length !== next.length) return false
  for (let i = 0; i < prev.length; i++) {
    const a = prev[i]
    const b = next[i]
    if (
      a.trash_id !== b.trash_id ||
      a.id !== b.id ||
      a.source !== b.source ||
      a.work_id !== b.work_id ||
      a.action_type !== b.action_type ||
      a.group_key !== b.group_key ||
      a.title !== b.title ||
      a.cover_rel_path !== b.cover_rel_path ||
      a.cover_type !== b.cover_type ||
      a.media_count !== b.media_count ||
      Boolean(a.is_favorite) !== Boolean(b.is_favorite) ||
      (a.rating_level || '') !== (b.rating_level || '') ||
      a.trashed_at !== b.trashed_at ||
      a.expires_at !== b.expires_at ||
      a.remaining_days !== b.remaining_days ||
      (a.last_error || '') !== (b.last_error || '') ||
      a.linked_count !== b.linked_count ||
      (a.photo_count ?? 0) !== (b.photo_count ?? 0) ||
      (a.video_count ?? 0) !== (b.video_count ?? 0) ||
      (a.total_bytes ?? 0) !== (b.total_bytes ?? 0)
    ) {
      return false
    }
  }
  return true
}

function arePreviewWorksEquivalent(a?: TrashFolderItem['preview_works'], b?: TrashFolderItem['preview_works']): boolean {
  const la = a || []
  const lb = b || []
  if (la.length !== lb.length) return false
  for (let i = 0; i < la.length; i++) {
    if (la[i].id !== lb[i].id || la[i].source !== lb[i].source || (la[i].width ?? 0) !== (lb[i].width ?? 0) || (la[i].height ?? 0) !== (lb[i].height ?? 0)) {
      return false
    }
  }
  return true
}

function areTrashFoldersEquivalent(prev: TrashFolderItem[], next: TrashFolderItem[]): boolean {
  if (prev.length !== next.length) return false
  for (let i = 0; i < prev.length; i++) {
    const a = prev[i]
    const b = next[i]
    if (
      a.id !== b.id ||
      a.source !== b.source ||
      a.creator_id !== b.creator_id ||
      a.display_name !== b.display_name ||
      a.work_count !== b.work_count ||
      a.media_count !== b.media_count ||
      a.total_bytes !== b.total_bytes ||
      a.remaining_days !== b.remaining_days ||
      Boolean(a.has_config_restore) !== Boolean(b.has_config_restore) ||
      Boolean(a.online_unfavorite) !== Boolean(b.online_unfavorite) ||
      (a.cover_work_row_id ?? 0) !== (b.cover_work_row_id ?? 0) ||
      !arePreviewWorksEquivalent(a.preview_works, b.preview_works)
    ) {
      return false
    }
  }
  return true
}

export function useTrashLoader(opts: {
  actionFilter: Ref<TrashActionFilter>
  refreshTick: Ref<number>
}) {
  const items = shallowRef<TrashItem[]>([])
  const folders = shallowRef<TrashFolderItem[]>([])
  const total = ref(0)
  const folderCount = ref(0)
  const trashCount = ref(0)
  const loading = ref(false)
  const loadError = ref('')
  const folderBusy = computed(() => false)

  const pendingPurgeFolder = ref<TrashFolderItem | null>(null)
  const purgeRetryForceLocal = ref(false)
  const purgeRetryMessage = ref('')

  let abortCtrl: AbortController | null = null
  let reqSeq = 0
  let disposed = false

  async function load(silent = false) {
    if (abortCtrl) abortCtrl.abort()
    abortCtrl = new AbortController()
    const seq = ++reqSeq
    const keepLoading = loading.value
    const isSilent = silent && !keepLoading
    if (!isSilent) {
      loading.value = true
      loadError.value = ''
    }
    try {
      const qs = new URLSearchParams({
        action_type: opts.actionFilter.value,
        offset: '0',
        limit: '1000',
      })
      const res = await apiGet<TrashListResponse>(`/api/trash?${qs.toString()}`, abortCtrl.signal)
      if (seq !== reqSeq) return
      const nextItems = res.items || []
      const nextFolders = res.folders || []
      const nextTotal = res.total || 0
      const nextFolderCount =
        typeof res.folder_count === 'number'
          ? res.folder_count
          : opts.actionFilter.value === 'all' || opts.actionFilter.value === 'folder'
            ? nextFolders.length
            : folderCount.value
      const nextTrashCount =
        typeof res.trash_count === 'number' ? res.trash_count : nextTotal + nextFolderCount

      loadError.value = ''
      if (!silent || !areTrashListsEquivalent(items.value, nextItems)) {
        items.value = nextItems
      }
      if (!silent || !areTrashFoldersEquivalent(folders.value, nextFolders)) {
        folders.value = nextFolders
      }
      if (activeFolder.value && (opts.actionFilter.value === 'all' || opts.actionFilter.value === 'folder')) {
        const matched = nextFolders.find((f) => isSameFolder(f, activeFolder.value))
        if (!matched) {
          clearActiveTrashFolder()
        } else if (!areTrashFoldersEquivalent([activeFolder.value], [matched])) {
          activeFolder.value = matched
        }
      }
      if (!silent || total.value !== nextTotal) {
        total.value = nextTotal
      }
      if (!silent || folderCount.value !== nextFolderCount) {
        folderCount.value = nextFolderCount
      }
      if (!silent || trashCount.value !== nextTrashCount) {
        trashCount.value = nextTrashCount
      }
    } catch (e: any) {
      if (e?.name === 'AbortError' || seq !== reqSeq) return
      if (!isSilent || (items.value.length === 0 && folders.value.length === 0)) {
        loadError.value = e?.message || '加载回收站失败'
      }
    } finally {
      if (seq === reqSeq && !isSilent) loading.value = false
    }
  }

  function requestPurgeFolder(folder: TrashFolderItem): void {
    if (isFolderPending(folder.source, folder.id)) return
    purgeRetryForceLocal.value = false
    purgeRetryMessage.value = ''
    pendingPurgeFolder.value = folder
  }

  function cancelPurgeFolder(): void {
    pendingPurgeFolder.value = null
    purgeRetryForceLocal.value = false
    purgeRetryMessage.value = ''
  }

  function restoreFolder(
    folder: TrashFolderItem,
    notify: TrashNotifyFn,
  ): boolean {
    return runRestoreFolder(folder, notify)
  }

  function confirmPurgeFolder(notify: TrashNotifyFn): boolean {
    const folder = pendingPurgeFolder.value
    if (!folder) return false
    const forceLocal = purgeRetryForceLocal.value
    // 立刻关闭确认弹窗，避免后台清理期间全屏遮罩卡死
    pendingPurgeFolder.value = null
    purgeRetryForceLocal.value = false
    purgeRetryMessage.value = ''
    return runPurgeFolder(folder, forceLocal, notify)
  }

  function openFolder(folder: TrashFolderItem, notify?: TrashNotifyFn): boolean {
    if (isFolderPending(folder.source, folder.id)) {
      notify?.('该文件夹正在后台处理中，请稍候')
      return false
    }
    const switching = !isSameFolder(activeFolder.value, folder)
    activeFolder.value = folder
    if (switching) {
      activeFolderItems.value = []
      activeFolderTotal.value = Number(folder.work_count || 0)
      activeFolderHasMore.value = false
      activeFolderError.value = ''
    }
    void fetchActiveFolderPage(folder, 0, false)
    return true
  }

  function loadMoreActiveFolder(): void {
    const folder = activeFolder.value
    if (!folder || activeFolderLoading.value || activeFolderLoadingMore.value || !activeFolderHasMore.value) return
    void fetchActiveFolderPage(folder, activeFolderItems.value.length, true)
  }

  function retryActiveFolder(): void {
    const folder = activeFolder.value
    if (!folder || activeFolderLoading.value) return
    void fetchActiveFolderPage(folder, 0, false)
  }

  function closeActiveFolder(): void {
    clearActiveTrashFolder()
  }

  if (activeFolder.value && activeFolderItems.value.length === 0 && !activeFolderLoading.value && !activeFolderError.value) {
    void fetchActiveFolderPage(activeFolder.value, 0, false)
  }

  watch(opts.actionFilter, () => {
    void load(false)
  }, { immediate: true })

  watch(opts.refreshTick, () => {
    if (!disposed) void load(true)
  })

  watch(trashFolderMutationTick, () => {
    if (!disposed) void load(true)
  })

  onUnmounted(() => {
    disposed = true
    if (abortCtrl) abortCtrl.abort()
    if (activeFolderAbortCtrl) {
      activeFolderAbortCtrl.abort()
      activeFolderAbortCtrl = null
      activeFolderLoading.value = false
      activeFolderLoadingMore.value = false
    }
  })

  return {
    items,
    folders,
    total,
    folderCount,
    trashCount,
    loading,
    loadError,
    folderBusy,
    getFolderPendingAction,
    isFolderPending,
    activeFolder,
    activeFolderItems,
    activeFolderTotal,
    activeFolderHasMore,
    activeFolderLoading,
    activeFolderLoadingMore,
    activeFolderError,
    openFolder,
    loadMoreActiveFolder,
    retryActiveFolder,
    closeActiveFolder,
    pendingPurgeFolder,
    purgeRetryForceLocal,
    purgeRetryMessage,
    requestPurgeFolder,
    cancelPurgeFolder,
    restoreFolder,
    confirmPurgeFolder,
    reload: () => load(false),
  }
}
