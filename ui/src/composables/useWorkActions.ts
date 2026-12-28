import { markRaw, ref, type Ref } from 'vue'
import { api } from '../api'
import { getPluginDefaultUnfavActions, getPluginManifest } from '../utils/pluginRegistry'
import { invalidateWorkFolderCache, type WorkChapterGroup } from './useWorkFolderLoader'
import type {
  AppSettings,
  DetailContext,
  FavoriteFolderOption,
  FavoriteSyncEvent,
  GalleryViewCache,
  PluginItem,
  SummaryCounts,
  UpdateStatus,
  WorkItem,
} from '../types'

interface NavHistoryEntry {
  detail?: {
    items: WorkItem[]
    currentIndex: number
    mediaIndex?: number
  } | null
}

interface UseWorkActionsDeps {
  settings: Ref<AppSettings>
  plugins: Ref<PluginItem[]>
  summary: Ref<SummaryCounts>
  scanning: Ref<boolean>
  detailContext: Ref<DetailContext | null>
  galleryCache: Ref<GalleryViewCache | null>
  updateStatus: Ref<UpdateStatus | null>
  navHistory: Ref<NavHistoryEntry[]>
  navCursor: Ref<number>
  pushNavSnapshot: () => void
  replaceCurrentNavSnapshot?: () => void
  onOpenWorkFolder: (workId: number, source: string, creatorId?: number | null) => void
  onOpenWorkSeries: (seriesId: number, workId: number, source: string, creatorId?: number | null) => void
  onLeaveWorkFolder: () => void
  refreshOverview: () => Promise<void>
  showToast: (msg: string) => void
}

export function useWorkActions(deps: UseWorkActionsDeps) {
  const {
    settings,
    plugins,
    summary,
    scanning,
    detailContext,
    galleryCache,
    updateStatus,
    navHistory,
    navCursor,
    pushNavSnapshot,
    replaceCurrentNavSnapshot,
    onOpenWorkFolder,
    onOpenWorkSeries,
    onLeaveWorkFolder,
    refreshOverview,
    showToast,
  } = deps

  const favoriteSync = ref<FavoriteSyncEvent | null>(null)
  const pendingTrashEmpty = ref(false)
  const trashActionBusy = ref(false)
  const pendingMoveFavorite = ref<{
    ids: number[]
    seriesIds: number[]
    source: string
    currentCreatorId?: number | null
  } | null>(null)
  const moveFavoriteFolders = ref<FavoriteFolderOption[]>([])
  const moveFavoriteLoading = ref(false)
  const moveFavoriteBusy = ref(false)
  const moveFavoriteQueue: Array<{
    ids: number[]
    seriesIds: number[]
    source: string
    currentCreatorId?: number | null
    folder: FavoriteFolderOption
  }> = []
  let drainingMoveFavoriteQueue = false
  const pendingUpdateConfirm = ref(false)
  const checkingUpdate = ref(false)
  const applyingUpdate = ref(false)

  let detailFullLoadSeq = 0
  let moveFoldersLoadSeq = 0

  function syncFavoriteAcrossMemory(source: string, workId: string, isFav: boolean) {
    favoriteSync.value = {
      source,
      work_id: workId,
      is_favorite: isFav,
      seq: (favoriteSync.value?.seq || 0) + 1,
    }
    if (detailContext.value) {
      for (const it of detailContext.value.items) {
        if (it.source === source && it.work_id === workId) {
          it.is_favorite = isFav
        }
      }
    }
    if (galleryCache.value) {
      for (const c of galleryCache.value.creators) {
        if (!c.preview_works) continue
        for (const w of c.preview_works) {
          if (w.source === source && w.work_id === workId) {
            w.is_favorite = isFav
          }
        }
      }
    }
  }

  // 整条推文/图集级收藏切换
  async function onToggleFavorite(item: WorkItem) {
    const desired = !item.is_favorite
    item.is_favorite = desired
    try {
      if (item.series_id) {
        // 系列卡：整组联动收藏，回填全局收藏总数并同步内存态
        const sres = await api.toggleSeriesFavorite(item.series_id, item.source, desired)
        const nextFav = Boolean(sres.is_favorite)
        item.is_favorite = nextFav
        if (typeof sres.favorite_count === 'number') {
          summary.value.favorite_count = sres.favorite_count
        }
        const extIds = Array.isArray(sres.external_work_ids) && sres.external_work_ids.length
          ? sres.external_work_ids
          : [item.work_id]
        for (const wid of extIds) {
          if (wid) syncFavoriteAcrossMemory(item.source, wid, nextFav)
        }
        return
      }
      const res = await api.toggleFavorite(item.id, desired, item.source)
      item.is_favorite = res.is_favorite
      summary.value.favorite_count = res.favorite_count
      syncFavoriteAcrossMemory(res.source, res.work_id, res.is_favorite)
    } catch (err: any) {
      item.is_favorite = !desired
      showToast(`操作失败: ${err.message}`)
    }
  }

  function shouldOpenAsWorkFolder(item: WorkItem): boolean {
    const plugin = plugins.value.find((p) => p.source === item.source || p.id === item.source)
    if (plugin && typeof plugin.manifest?.work_as_folder === 'boolean') {
      return plugin.manifest.work_as_folder
    }
    return Boolean(getPluginManifest(item.source)?.work_as_folder)
  }

  async function onOpenWorkInList(payload: {
    listTitle: string
    items: WorkItem[]
    index: number
    workFolderMode?: boolean
    seriesChapters?: WorkChapterGroup[]
    seriesTitle?: string
    skipHistory?: boolean
    asyncLoadFull?: {
      creatorId: number
      source: string
      sortBy: string
      clickedId: number
    }
  }) {
    const clicked = payload.items[payload.index]
    if (!payload.workFolderMode && clicked?.series_id) {
      onOpenWorkSeries(clicked.series_id, clicked.id, clicked.source, clicked.creator_id)
      return
    }
    if (!payload.workFolderMode && clicked && shouldOpenAsWorkFolder(clicked)) {
      onOpenWorkFolder(clicked.id, clicked.source, clicked.creator_id)
      return
    }

    const reqSeq = ++detailFullLoadSeq
    const activeView = settings.value.ui_state.active_view

    // 先用已有列表秒开大图，markRaw 避免 Vue 对上万条作品进行深层响应式代理造成卡顿
    detailContext.value = {
      listTitle: payload.listTitle,
      items: markRaw(payload.items),
      currentIndex: payload.index,
      initialMediaIndex: clicked?.media_index ?? 0,
      originView: activeView,
      loadingFull: Boolean(payload.asyncLoadFull),
      workFolderMode: payload.workFolderMode,
      seriesChapters: payload.seriesChapters,
      seriesTitle: payload.seriesTitle,
    }
    if (!payload.skipHistory) pushNavSnapshot()

    const loadTarget = payload.asyncLoadFull || null
    if (!loadTarget) return

    try {
      const res = await api.works({
        creator_id: loadTarget.creatorId,
        source: loadTarget.source,
        sort_by: loadTarget.sortBy,
        limit: 20000,
      })
      if (reqSeq !== detailFullLoadSeq || !detailContext.value) return
      if (res.items && res.items.length > 0) {
        const curViewing = detailContext.value.items[detailContext.value.currentIndex]
        const anchorId = curViewing?.id ?? loadTarget.clickedId
        const matchIdx = res.items.findIndex((it) => it.id === anchorId)
        const rawItems = markRaw(res.items)
        const nextIdx = matchIdx >= 0 ? matchIdx : 0
        detailContext.value = {
          ...detailContext.value,
          items: rawItems,
          currentIndex: nextIdx,
          loadingFull: false,
        }
        const curNav = navHistory.value[navCursor.value]
        if (curNav && curNav.detail) {
          curNav.detail.items = rawItems
          curNav.detail.currentIndex = nextIdx
        }
      } else if (detailContext.value) {
        detailContext.value = { ...detailContext.value, loadingFull: false }
      }
    } catch {
      if (reqSeq === detailFullLoadSeq && detailContext.value) {
        detailContext.value = { ...detailContext.value, loadingFull: false }
      }
    }
  }

  function onCloseDetail(replaceHistory?: boolean) {
    detailContext.value = null
    if (replaceHistory === true && replaceCurrentNavSnapshot) replaceCurrentNavSnapshot()
    else pushNavSnapshot()
  }

  function suspendDetailSilent() {
    detailFullLoadSeq++
    detailContext.value = null
  }

  function restoreDetailSilent(ctx: DetailContext) {
    detailFullLoadSeq++
    detailContext.value = {
      ...ctx,
      items: markRaw(ctx.items),
      loadingFull: false,
    }
  }

  function onChangeDetailIndex(newIndex: number, mediaIdx = 0) {
    if (!detailContext.value) return
    detailContext.value.currentIndex = newIndex
    detailContext.value.initialMediaIndex = mediaIdx
    // 在大图页内部翻页时就地更新栈顶快照，使得按鼠标侧键“后退”可一步回到列表，“前进”精准回到刚才浏览的那张图
    const cur = navHistory.value[navCursor.value]
    if (cur && cur.detail) {
      cur.detail.currentIndex = newIndex
      cur.detail.mediaIndex = mediaIdx
    }
  }

  // 大图内切话：用目标章节的页列表重建上下文并从第 0 页开始（历史栈由调用方随后原地替换）
  function onSwitchDetailChapter(payload: { listTitle: string; items: WorkItem[] }) {
    if (!detailContext.value || payload.items.length === 0) return
    detailContext.value = {
      ...detailContext.value,
      listTitle: payload.listTitle,
      items: markRaw(payload.items),
      currentIndex: 0,
      initialMediaIndex: payload.items[0]?.media_index ?? 0,
    }
  }

  function onChangeDetailMediaIndex(mediaIdx: number) {
    if (!detailContext.value) return
    detailContext.value.initialMediaIndex = mediaIdx
    const cur = navHistory.value[navCursor.value]
    if (cur && cur.detail) {
      cur.detail.mediaIndex = mediaIdx
    }
  }

  function removeWorkFromDetail(id: number, source?: string) {
    invalidateWorkFolderCache(id, source)
    if (detailContext.value) {
      const list = detailContext.value.items
      const remaining = list.filter((x) => !(x.id === id && (!source || x.source === source)))
      if (remaining.length !== list.length) {
        if (remaining.length === 0) {
          detailContext.value = null
        } else {
          detailContext.value = {
            ...detailContext.value,
            items: markRaw(remaining),
            currentIndex: Math.min(detailContext.value.currentIndex, remaining.length - 1),
          }
        }
      }
    }
    const ui = settings.value.ui_state
    if (
      ui.active_view === 'work_folder' &&
      ui.active_work_id === id &&
      (!source || ui.active_work_source === source)
    ) {
      onLeaveWorkFolder()
    }
  }

  async function _moveTargetsToTrash(
    actionType: 'delete' | 'blacklist' | 'unfavorite',
    items: Array<{ id: number; source: string; series_id?: number }>,
    extra?: { actions?: string[]; reason?: string },
  ) {
    const clean = items.filter((it) => (it.id > 0 || Boolean(it.series_id)) && Boolean(it.source))
    if (clean.length === 0) return
    try {
      const res = await api.moveToTrash({
        action_type: actionType,
        items: clean,
        ...(extra?.actions ? { actions: extra.actions } : {}),
        ...(extra?.reason ? { reason: extra.reason } : {}),
      })
      for (const item of res.trashed_items || []) {
        removeWorkFromDetail(item.id, item.source)
      }
      if (typeof res.trash_count === 'number') {
        summary.value.trash_count = res.trash_count
      }
      await refreshOverview()
      const label =
        actionType === 'blacklist'
          ? '加入黑名单'
          : actionType === 'unfavorite'
            ? '取消收藏'
            : '删除'
      showToast(`已将 ${res.trashed_count || clean.length} 条作品移入回收站（${label}）`)
    } catch (e: any) {
      showToast(`操作失败: ${e?.message || e}`)
    }
  }

  function onRequestDeleteWorks(
    targetsOrIds: number[] | Array<{ id: number; source: string; series_id?: number }>,
    defaultSource?: string,
  ) {
    if (!Array.isArray(targetsOrIds) || targetsOrIds.length === 0) return
    const items: Array<{ id: number; source: string; series_id?: number }> = []
    for (const entry of targetsOrIds) {
      if (typeof entry === 'number') {
        const src = String(defaultSource || '').trim()
        if (entry > 0 && src) items.push({ id: entry, source: src })
      } else if (entry && entry.id > 0 && entry.source) {
        items.push({
          id: entry.id,
          source: entry.source,
          ...(entry.series_id ? { series_id: entry.series_id } : {}),
        })
      }
    }
    void _moveTargetsToTrash('delete', items)
  }

  function onRequestDeleteSingleWork(item: WorkItem) {
    if (!item || !item.source) return
    void _moveTargetsToTrash('delete', [seriesAwareTarget(item)])
  }

  function onRequestBlacklistWorks(ids: number[], source: string, seriesIds: number[] = []) {
    if ((ids.length === 0 && seriesIds.length === 0) || !source) return
    const items: Array<{ id: number; source: string; series_id?: number }> = ids.map((id) => ({ id, source }))
    for (const sid of seriesIds) items.push({ id: 0, source, series_id: sid })
    void _moveTargetsToTrash('blacklist', items)
  }

  function onRequestBlacklistSingleWork(item: WorkItem) {
    if (!item || !item.source) return
    void _moveTargetsToTrash('blacklist', [seriesAwareTarget(item)])
  }

  function seriesAwareTarget(item: WorkItem): { id: number; source: string; series_id?: number } {
    return {
      id: item.id,
      source: item.source,
      ...(item.series_id ? { series_id: item.series_id } : {}),
    }
  }

  function onRequestBatchOnlineUnfavorite(ids: number[], source: string, seriesIds: number[] = []) {
    if ((ids.length === 0 && seriesIds.length === 0) || !source) return
    const defaultActions = getPluginDefaultUnfavActions(source)
    const items: Array<{ id: number; source: string; series_id?: number }> = ids.map((id) => ({ id, source }))
    // 系列卡以 series_id 标记（id 置 1 占位由后端按 series_id 展开）
    for (const sid of seriesIds) items.push({ id: 0, source, series_id: sid })
    void _moveTargetsToTrash('unfavorite', items, defaultActions ? { actions: defaultActions } : undefined)
  }

  function onRequestOnlineUnfavorite(item: WorkItem) {
    if (!item || !item.source) return
    const defaultActions = getPluginDefaultUnfavActions(item.source)
    void _moveTargetsToTrash(
      'unfavorite',
      [seriesAwareTarget(item)],
      defaultActions ? { actions: defaultActions } : undefined,
    )
  }

  async function onRequestMoveFavoriteWorks(
    ids: number[],
    source: string,
    currentCreatorId?: number | null,
    seriesIds: number[] = [],
  ) {
    const cleanIds = ids.filter((id) => Number(id) > 0)
    const cleanSeriesIds = seriesIds.filter((id) => Number(id) > 0)
    const src = String(source || '').trim()
    if ((cleanIds.length === 0 && cleanSeriesIds.length === 0) || !src) return
    pendingMoveFavorite.value = {
      ids: cleanIds,
      seriesIds: cleanSeriesIds,
      source: src,
      currentCreatorId: currentCreatorId ?? null,
    }
    moveFavoriteFolders.value = []
    moveFavoriteLoading.value = true
    const seq = ++moveFoldersLoadSeq
    try {
      const res = await api.listFavoriteFolders(src)
      if (seq !== moveFoldersLoadSeq) return
      moveFavoriteFolders.value = res.folders || []
    } catch (e: any) {
      if (seq === moveFoldersLoadSeq) {
        pendingMoveFavorite.value = null
        showToast(`获取收藏夹列表失败: ${e?.message || e}`)
      }
    } finally {
      if (seq === moveFoldersLoadSeq) {
        moveFavoriteLoading.value = false
      }
    }
  }

  function onRequestMoveFavoriteSingle(item: WorkItem, currentCreatorId?: number | null) {
    if (!item || !item.source) return
    const resolvedCreatorId =
      currentCreatorId !== undefined ? currentCreatorId : (item.creator_id || null)
    if (item.series_id) {
      void onRequestMoveFavoriteWorks([], item.source, resolvedCreatorId, [item.series_id])
      return
    }
    void onRequestMoveFavoriteWorks([item.id], item.source, resolvedCreatorId)
  }

  function cancelMoveFavorite() {
    moveFoldersLoadSeq += 1
    pendingMoveFavorite.value = null
    moveFavoriteFolders.value = []
    moveFavoriteLoading.value = false
  }

  async function drainMoveFavoriteQueue() {
    if (drainingMoveFavoriteQueue) return
    drainingMoveFavoriteQueue = true
    moveFavoriteBusy.value = true
    try {
      while (moveFavoriteQueue.length > 0) {
        const task = moveFavoriteQueue.shift()!
        try {
          const res = await api.moveFavoriteWorks(
            task.ids,
            task.source,
            task.folder.folder_id,
            undefined,
            task.seriesIds,
          )
          const movedIds = (res.moved || []).map((m) => m.id)
          for (const wid of movedIds) {
            invalidateWorkFolderCache(wid, task.source)
          }
          if (
            movedIds.length > 0 &&
            detailContext.value &&
            detailContext.value.originView === 'artist' &&
            task.currentCreatorId &&
            settings.value.ui_state.active_creator_id === task.currentCreatorId
          ) {
            for (const wid of movedIds) {
              removeWorkFromDetail(wid, task.source)
            }
          }
          await refreshOverview()
          const targetName = res.target_folder?.name || task.folder.name
          if (res.moved_count > 0 && res.failed.length === 0) {
            const queueNote = res.queued_count > 0 ? '（远端已加入待办，下次抓取自动同步）' : ''
            showToast(`已移动 ${res.moved_count} 项至「${targetName}」${queueNote}`)
          } else if (res.moved_count > 0 && res.failed.length > 0) {
            showToast(
              `已移动 ${res.moved_count} 项至「${targetName}」，失败 ${res.failed.length} 项: ${res.failed[0]?.error || ''}`,
            )
          } else if (res.failed.length > 0) {
            showToast(`移动失败: ${res.failed[0]?.error || '未知错误'}`)
          } else if (res.skipped.length > 0) {
            showToast(`所选作品已在「${targetName}」中`)
          }
        } catch (e: any) {
          showToast(`移动收藏夹失败: ${e?.message || e}`)
        }
      }
    } finally {
      drainingMoveFavoriteQueue = false
      moveFavoriteBusy.value = false
    }
  }

  function executeMoveFavorite(folder: FavoriteFolderOption) {
    const pending = pendingMoveFavorite.value
    if (!pending) return
    moveFoldersLoadSeq += 1
    pendingMoveFavorite.value = null
    moveFavoriteFolders.value = []
    moveFavoriteLoading.value = false

    const wasBusy = drainingMoveFavoriteQueue
    moveFavoriteQueue.push({
      ids: [...pending.ids],
      seriesIds: [...pending.seriesIds],
      source: pending.source,
      currentCreatorId: pending.currentCreatorId,
      folder,
    })
    const totalMoveCount = pending.ids.length + pending.seriesIds.length
    if (wasBusy) {
      showToast(`已加入后台移动队列（${totalMoveCount} 项 →「${folder.name}」）`)
    } else {
      showToast(`已在后台开始移动 ${totalMoveCount} 项至「${folder.name}」...`)
    }
    void drainMoveFavoriteQueue()
  }

  async function onRestoreTrashItems(items: Array<{ id: number; source: string }>): Promise<boolean> {
    if (items.length === 0 || trashActionBusy.value) return false
    trashActionBusy.value = true
    try {
      const res = await api.restoreTrash(items)
      for (const item of res.restored_items?.length ? res.restored_items : items) {
        invalidateWorkFolderCache(item.id, item.source)
      }
      if (typeof res.trash_count === 'number') {
        summary.value.trash_count = res.trash_count
      }
      await refreshOverview()
      showToast(`已还原 ${res.restored_count || items.length} 条作品`)
      return true
    } catch (e: any) {
      showToast(`还原失败: ${e?.message || e}`)
      return false
    } finally {
      trashActionBusy.value = false
    }
  }

  function onRequestPurgeTrashItems(items: Array<{ id: number; source: string }>) {
    if (items.length === 0) return
    void executePurgeTrashItems([...items], false)
  }

  async function executePurgeTrashItems(
    items: Array<{ id: number; source: string }>,
    forceLocal = false,
  ) {
    if (items.length === 0 || trashActionBusy.value) return
    trashActionBusy.value = true
    showToast(`已在后台开始彻底清除 ${items.length} 条作品...`)
    try {
      const res = await api.purgeTrash(items, forceLocal)
      if (typeof res.trash_count === 'number') {
        summary.value.trash_count = res.trash_count
      }
      await refreshOverview()
      const failCnt = res.failed?.length || 0
      if (failCnt === 0) {
        showToast(`已彻底清除 ${res.purged_count || items.length} 条作品`)
      } else {
        showToast(
          `已清除 ${res.purged_count} 条，${failCnt} 条在线取消收藏失败已保留（${res.failed[0]?.error || '请检查登录态'}）`,
        )
      }
    } catch (e: any) {
      showToast(`彻底清除失败: ${e?.message || e}`)
    } finally {
      trashActionBusy.value = false
    }
  }

  function onRequestEmptyTrash() {
    pendingTrashEmpty.value = true
  }

  async function executeEmptyTrash(forceLocal = false) {
    if (trashActionBusy.value) return
    pendingTrashEmpty.value = false
    trashActionBusy.value = true
    showToast('已在后台开始清空回收站...')
    try {
      const res = await api.emptyTrash(forceLocal)
      if (typeof res.trash_count === 'number') {
        summary.value.trash_count = res.trash_count
      }
      await refreshOverview()
      const failCnt = res.failed?.length || 0
      if (failCnt === 0) {
        showToast(`已清空回收站（共清除 ${res.purged_count} 条作品）`)
      } else {
        showToast(
          `已清除 ${res.purged_count} 条，${failCnt} 条在线取消收藏失败已保留（${res.failed[0]?.error || '请检查登录态'}）`,
        )
      }
    } catch (e: any) {
      showToast(`清空回收站失败: ${e?.message || e}`)
    } finally {
      trashActionBusy.value = false
    }
  }

  async function onTriggerScan() {
    scanning.value = true
    await api.scanLibrary()
    showToast('已在后台启动存量媒体库快速扫描...')
  }

  async function onCheckUpdate() {
    if (checkingUpdate.value) return
    checkingUpdate.value = true
    try {
      const st = await api.checkUpdate()
      updateStatus.value = st
      if (!st.is_git_repo) {
        showToast('当前目录未关联 Git 仓库')
      } else if (st.error) {
        showToast(`检查更新失败: ${st.error}`)
      } else if (st.has_update) {
        showToast(`发现 ${st.behind_count} 个新提交，可一键更新`)
      } else {
        showToast('当前已是最新版本')
      }
    } catch (e: any) {
      showToast(`检查更新失败: ${e?.message || e}`)
    } finally {
      checkingUpdate.value = false
    }
  }

  function onRequestApplyUpdate() {
    if (applyingUpdate.value) return
    pendingUpdateConfirm.value = true
  }

  async function executeApplyUpdate() {
    pendingUpdateConfirm.value = false
    applyingUpdate.value = true
    try {
      const res = await api.applyUpdate()
      if (!res.ok) {
        showToast(res.error || '无法启动更新程序')
        applyingUpdate.value = false
        return
      }
      showToast('已启动独立更新器，应用即将自动退出并在更新完成后重启...')
    } catch (e: any) {
      showToast(`一键更新失败: ${e?.message || e}`)
      applyingUpdate.value = false
    }
  }

  return {
    favoriteSync,
    pendingTrashEmpty,
    trashActionBusy,
    pendingMoveFavorite,
    moveFavoriteFolders,
    moveFavoriteLoading,
    moveFavoriteBusy,
    pendingUpdateConfirm,
    checkingUpdate,
    applyingUpdate,
    syncFavoriteAcrossMemory,
    onToggleFavorite,
    onOpenWorkInList,
    onCloseDetail,
    suspendDetailSilent,
    restoreDetailSilent,
    onChangeDetailIndex,
    onChangeDetailMediaIndex,
  onSwitchDetailChapter,
    onRequestDeleteWorks,
    onRequestDeleteSingleWork,
    onRequestBlacklistWorks,
    onRequestBlacklistSingleWork,
    onRequestBatchOnlineUnfavorite,
    onRequestOnlineUnfavorite,
    onRequestMoveFavoriteWorks,
    onRequestMoveFavoriteSingle,
    cancelMoveFavorite,
    executeMoveFavorite,
    onRestoreTrashItems,
    onRequestPurgeTrashItems,
    executePurgeTrashItems,
    onRequestEmptyTrash,
    executeEmptyTrash,
    onTriggerScan,
    onCheckUpdate,
    onRequestApplyUpdate,
    executeApplyUpdate,
  }
}
