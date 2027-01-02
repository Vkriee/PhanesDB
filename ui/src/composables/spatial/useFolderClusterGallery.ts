// @role: 沉浸空间聚簇图库分页加载、站点筛选、滚动记忆与视口切片控制器
import { computed, onBeforeUnmount, ref, watch, type Ref } from 'vue'
import * as apiMod from '../../api'
import type { GalleryResponse } from '../../api'
import { subscribeLibraryDelta, type LibraryDeltaPayload } from '../libraryDeltaBus.ts'
import type { CreatorItem, PluginItem } from '../../types'
import { getAllSourceMeta, getSourceMeta, getSourceSortOrder } from '../../utils/pluginRegistry'
import { DEFAULT_CLUSTER_MAX_PREVIEWS, DEFAULT_FOLDER_CLUSTER_ZOOM, layoutFolderClusters, queryVisibleClusters,
  type FolderClusterInput, type FolderClusterLayoutResult, type PlacedFolderCluster } from './folderClusterLayoutCore'
import { areCreatorListsEquivalent, creatorToClusterInput, makeCreatorKey, mergeHeadClusterCreators,
  mergeTargetedClusterCreators, normalizeClusterGallerySortBy, splitDeltaCreatorIds, type ClusterGallerySortBy,
  type SpatialGalleryPrefsPatch } from './folderClusterGalleryHelpers.ts'

export { mergeHeadClusterCreators, mergeTargetedClusterCreators, splitDeltaCreatorIds, type ClusterGallerySortBy,
  type SpatialGalleryPrefsPatch }

export interface ClusterSiteTab {
  source: string
  label: string
  count: number
}

export interface UseFolderClusterGalleryOptions {
  plugins: Ref<PluginItem[]>
  creatorsTree: Ref<Record<string, CreatorItem[]>>
  refreshTick: Ref<number>
  containerWidth: Ref<number>
  viewportHeight: Ref<number>
  zoom?: Ref<number>
  wideCanvas?: Ref<boolean>
  paused?: Ref<boolean>
  initialSource?: Ref<string>
  initialSortBy?: Ref<string>
  onPersistPrefs?: (patch: SpatialGalleryPrefsPatch) => void
}

interface ClusterGallerySessionSnapshot {
  source: string
  sortBy: ClusterGallerySortBy
  scrollTop: number
  items: CreatorItem[]
  total: number
  refreshTick: number
}

const CLUSTER_PAGE_SIZE = 48
const CLUSTER_REFRESH_MAX_PAGE = 200
const CLUSTER_PREVIEW_LIMIT = DEFAULT_CLUSTER_MAX_PREVIEWS
const CLUSTER_OVERSCAN_PX = 480
const DELTA_DEBOUNCE_MS = 220
const NEW_CREATOR_REFRESH_THROTTLE_MS = 1500
export const MAX_RESTORE_AUTO_PAGES = 12

let sessionSnapshot: ClusterGallerySessionSnapshot | null = null
let sessionResetEpoch = 0
let thumbBustSeq = 0
let globalThumbCacheBustVersion = 0
const activeResetListeners = new Set<(epoch: number, bustVersion: number) => void>()

export function getFolderClusterThumbCacheBustVersion(): number {
  return globalThumbCacheBustVersion
}

export function resetFolderClusterGallerySession(): void {
  sessionResetEpoch += 1
  thumbBustSeq += 1
  globalThumbCacheBustVersion = thumbBustSeq
  sessionSnapshot = null
  for (const listener of Array.from(activeResetListeners)) {
    try {
      listener(sessionResetEpoch, globalThumbCacheBustVersion)
    } catch {
      // 单个实例清理异常不得阻断会话重置
    }
  }
}

function isMatchingSnapshot(snap: ClusterGallerySessionSnapshot | null, source: string,
  sortBy: ClusterGallerySortBy): snap is ClusterGallerySessionSnapshot {
  return snap !== null && snap.source === source && snap.sortBy === sortBy
}

function shouldFallbackToAllSource(tabs: ReadonlyArray<ClusterSiteTab>, source: string): boolean {
  return tabs.length > 0 && Boolean(source) && !tabs.some((t) => t.source === source)
}

export function useFolderClusterGallery(options: UseFolderClusterGalleryOptions) {
  const siteTabs = computed<ClusterSiteTab[]>(() => {
    const tree = options.creatorsTree.value || {}
    const sourceMeta = getAllSourceMeta()
    const pluginMap = new Map<string, PluginItem>()
    for (const p of options.plugins.value || []) {
      const src = String(p.source || p.id || '').trim().toLowerCase()
      if (src) pluginMap.set(src, p)
    }

    const tabs: ClusterSiteTab[] = []
    const seen = new Set<string>()
    for (const p of options.plugins.value || []) {
      const src = String(p.source || '').trim().toLowerCase()
      if (!src || seen.has(src)) continue
      const list = tree[src]
      if (!Array.isArray(list) || list.length === 0) continue
      seen.add(src)
      tabs.push({ source: src, label: p.manifest?.short_name || p.manifest?.name || src, count: list.length })
    }

    const extraTabs: Array<{ tab: ClusterSiteTab; sortOrder: number; idx: number }> = []
    for (const [rawSrc, list] of Object.entries(tree)) {
      const src = rawSrc.trim().toLowerCase()
      if (!src || seen.has(src) || !Array.isArray(list) || list.length === 0) continue
      seen.add(src)
      const p = pluginMap.get(src)
      const meta = getSourceMeta(src) || sourceMeta[src]
      extraTabs.push({
        tab: { source: src,
          label: p?.manifest?.short_name || p?.manifest?.name || meta?.label || meta?.short_name || src,
          count: list.length },
        sortOrder: getSourceSortOrder(src),
        idx: extraTabs.length,
      })
    }

    extraTabs.sort((a, b) => a.sortOrder - a.sortOrder || a.idx - b.idx)
    for (const entry of extraTabs) {
      tabs.push(entry.tab)
    }

    return tabs
  })

  const initialPersistedSource = String(options.initialSource?.value || '').trim().toLowerCase()
  const initialPersistedSort = normalizeClusterGallerySortBy(options.initialSortBy?.value)
  const rawInitialSource = sessionSnapshot?.source ?? initialPersistedSource
  const selectedSource = ref<string>(
    shouldFallbackToAllSource(siteTabs.value, rawInitialSource) ? '' : rawInitialSource,
  )
  const sortBy = ref<ClusterGallerySortBy>(
    sessionSnapshot ? normalizeClusterGallerySortBy(sessionSnapshot.sortBy) : initialPersistedSort)
  const initialSnap = isMatchingSnapshot(sessionSnapshot, selectedSource.value, sortBy.value)
    ? sessionSnapshot
    : null
  const items = ref<CreatorItem[]>(initialSnap ? [...initialSnap.items] : [])
  const total = ref<number>(initialSnap ? initialSnap.total : 0)
  const loading = ref(false)
  const loadingMore = ref(false)
  const errorMessage = ref('')
  const scrollTop = ref<number>(initialSnap?.scrollTop ?? 0)
  const restoreTargetScrollTop = ref<number | null>(
    initialSnap && initialSnap.scrollTop > 0 ? initialSnap.scrollTop : null)
  const isRestoringScroll = computed(() => restoreTargetScrollTop.value !== null && restoreTargetScrollTop.value > 0)

  let activeAbort: AbortController | null = null
  let deltaAbort: AbortController | null = null
  let deltaTimer: ReturnType<typeof setTimeout> | null = null
  let requestGen = 0
  let restoreAutoPagesUsed = 0
  let instanceEpoch = sessionResetEpoch
  let lastNewCreatorRefreshAt = 0
  let lastDeltaHandledAt = 0
  const pendingDeltaBySource = new Map<string, Set<number>>()
  const pendingFileSavedSources = new Set<string>()
  const thumbBustVersion = ref<number>(globalThumbCacheBustVersion)
  const clusterThumbVersions = ref<Record<string, number>>({})

  function getClusterThumbVersion(clusterKey: string): number {
    return clusterThumbVersions.value[clusterKey] ?? thumbBustVersion.value
  }

  const totalAcrossSites = computed(() => siteTabs.value.reduce((sum, tab) => sum + tab.count, 0))

  const hasMore = computed(() => items.value.length < total.value)

  const clusterInputs = computed<FolderClusterInput[]>(
    () => items.value.map((creator) => creatorToClusterInput(creator, CLUSTER_PREVIEW_LIMIT)))

  const layout = computed<FolderClusterLayoutResult>(() =>
    layoutFolderClusters(clusterInputs.value, { containerWidth: Math.max(320, options.containerWidth.value || 1280),
      maxPreviewsPerCluster: CLUSTER_PREVIEW_LIMIT,
      zoom: options.zoom ? options.zoom.value : DEFAULT_FOLDER_CLUSTER_ZOOM,
      wideCanvas: Boolean(options.wideCanvas?.value) }),
  )

  const visibleClusters = computed<PlacedFolderCluster[]>(() =>
    queryVisibleClusters(layout.value.clusters, scrollTop.value, Math.max(320, options.viewportHeight.value || 800),
      CLUSTER_OVERSCAN_PX),
  )

  function syncSessionSnapshot(): void {
    if (instanceEpoch !== sessionResetEpoch) return
    sessionSnapshot = { source: selectedSource.value, sortBy: sortBy.value, scrollTop: scrollTop.value,
      items: items.value, total: total.value, refreshTick: options.refreshTick.value }
  }

  function clearPendingDeltas(): void {
    if (deltaTimer !== null) { clearTimeout(deltaTimer); deltaTimer = null }
    pendingDeltaBySource.clear()
    pendingFileSavedSources.clear()
    if (deltaAbort) { deltaAbort.abort(); deltaAbort = null }
  }

  function abortPending(): void {
    if (activeAbort) { activeAbort.abort(); activeAbort = null }
  }

  function handleSessionReset(_epoch: number, bustVersion: number): void {
    // 故意不更新 instanceEpoch：若本实例随后卸载，syncSessionSnapshot 会拒绝回写旧快照
    clearPendingDeltas()
    abortPending()
    requestGen += 1
    loading.value = false
    loadingMore.value = false
    errorMessage.value = ''
    items.value = []
    total.value = 0
    scrollTop.value = 0
    restoreTargetScrollTop.value = null
    restoreAutoPagesUsed = 0
    lastDeltaHandledAt = 0
    lastNewCreatorRefreshAt = 0
    thumbBustVersion.value = bustVersion
    clusterThumbVersions.value = {}
  }

  async function flushPendingDeltas(): Promise<void> {
    deltaTimer = null
    if (instanceEpoch !== sessionResetEpoch || pendingDeltaBySource.size === 0) {
      pendingDeltaBySource.clear(); pendingFileSavedSources.clear()
      return
    }
    const batch = Array.from(pendingDeltaBySource.entries())
    const fileSaved = new Set(pendingFileSavedSources)
    pendingDeltaBySource.clear()
    pendingFileSavedSources.clear()
    if (deltaAbort) deltaAbort.abort()
    const ctrl = new AbortController()
    deltaAbort = ctrl
    const reqEpoch = sessionResetEpoch
    const reqSource = selectedSource.value
    const reqSort = sortBy.value
    try {
      let needHeadRefresh = false
      for (const [src, idSet] of batch) {
        if (reqSource && reqSource !== src) continue
        const { knownBatches, unknownIds } = splitDeltaCreatorIds(items.value, src, idSet)
        const forceBump = fileSaved.has(src)
        for (const chunk of knownBatches) {
          if (typeof apiMod.apiGet !== 'function') break
          const q = new URLSearchParams({ source: src, creator_ids: chunk.join(','), preview_limit: String(CLUSTER_PREVIEW_LIMIT) })
          const res = await apiMod.apiGet<GalleryResponse>(`/api/gallery?${q.toString()}`, ctrl.signal)
          if (ctrl.signal.aborted || reqEpoch !== sessionResetEpoch || selectedSource.value !== reqSource) return
          const merged = mergeTargetedClusterCreators(items.value, src, Array.isArray(res.items) ? res.items : [], forceBump)
          if (merged.changed) items.value = merged.items
          if (merged.updatedKeys.length > 0) {
            const nextVer = { ...clusterThumbVersions.value }
            for (const key of merged.updatedKeys) nextVer[key] = ++thumbBustSeq
            clusterThumbVersions.value = nextVer
            lastDeltaHandledAt = Date.now()
            syncSessionSnapshot()
          }
        }
        if (unknownIds.length > 0 && (reqSort === 'crawled_desc' || reqSort === 'published_desc' || items.value.length < CLUSTER_PAGE_SIZE)) {
          needHeadRefresh = true
        }
      }
      if (needHeadRefresh && Date.now() - lastNewCreatorRefreshAt >= NEW_CREATOR_REFRESH_THROTTLE_MS) {
        lastNewCreatorRefreshAt = Date.now()
        const headRes = await apiMod.api.gallery({ offset: 0, limit: CLUSTER_PAGE_SIZE, sort_by: reqSort, source: reqSource || undefined, preview_limit: CLUSTER_PREVIEW_LIMIT }, ctrl.signal)
        if (ctrl.signal.aborted || reqEpoch !== sessionResetEpoch || selectedSource.value !== reqSource || sortBy.value !== reqSort) return
        const headMerged = mergeHeadClusterCreators(items.value, Array.isArray(headRes.items) ? headRes.items : [])
        if (headMerged.changed) items.value = headMerged.items
        total.value = Math.max(items.value.length, Number(headRes.total || 0))
        lastDeltaHandledAt = Date.now()
        syncSessionSnapshot()
      }
    } catch (err: unknown) {
      if ((err as { name?: string } | null)?.name === 'AbortError') return
    } finally {
      if (deltaAbort === ctrl) deltaAbort = null
    }
  }

  function onLibraryDelta(payload: LibraryDeltaPayload): void {
    if (instanceEpoch !== sessionResetEpoch) return
    const src = String(payload.source || '').trim().toLowerCase()
    if (!src || (selectedSource.value && selectedSource.value !== src)) return
    if (!Array.isArray(payload.creator_ids) || payload.creator_ids.length === 0) return
    let bucket = pendingDeltaBySource.get(src)
    if (!bucket) { bucket = new Set<number>(); pendingDeltaBySource.set(src, bucket) }
    for (const rawId of payload.creator_ids) {
      const id = Number(rawId)
      if (Number.isFinite(id) && id > 0) bucket.add(id)
    }
    if (Array.isArray(payload.file_saved_work_ids) && payload.file_saved_work_ids.length > 0) {
      pendingFileSavedSources.add(src)
    }
    if (deltaTimer === null && bucket.size > 0) {
      deltaTimer = setTimeout(() => { void flushPendingDeltas() }, DELTA_DEBOUNCE_MS)
    }
  }

  async function fetchPage(reset: boolean, silent = false, preserveCount = 0, allowSourceFallback = true): Promise<void> {
    if (options.paused?.value && !reset && items.value.length > 0) return
    if (!reset && (instanceEpoch !== sessionResetEpoch || loading.value || loadingMore.value || !hasMore.value)) return

    const reqEpoch = sessionResetEpoch
    if (reset) instanceEpoch = reqEpoch
    const isSilent = reset && silent && !loading.value
    const targetCount = reset ? Math.max(CLUSTER_PAGE_SIZE, preserveCount || 0, items.value.length) : 0
    let retryingFallback = false
    if (reset) {
      abortPending()
      requestGen += 1
      loadingMore.value = false
      if (!isSilent) { loading.value = true; errorMessage.value = '' }
    } else {
      loadingMore.value = true
      errorMessage.value = ''
    }

    const gen = requestGen
    const ctrl = new AbortController()
    activeAbort = ctrl
    const offset = reset ? 0 : items.value.length

    try {
      if (reset && (isSilent || targetCount > CLUSTER_PAGE_SIZE)) {
        const collected: CreatorItem[] = []
        const seen = new Set<string>()
        let rawOffset = 0
        let totalCount = 0
        while (true) {
          const pageLimit = Math.min(CLUSTER_REFRESH_MAX_PAGE, Math.max(CLUSTER_PAGE_SIZE, targetCount - collected.length))
          const res = await apiMod.api.gallery({ offset: rawOffset, limit: pageLimit, sort_by: sortBy.value, source: selectedSource.value || undefined, preview_limit: CLUSTER_PREVIEW_LIMIT }, ctrl.signal)
          if (gen !== requestGen || ctrl.signal.aborted || reqEpoch !== sessionResetEpoch) return
          const incoming = Array.isArray(res.items) ? res.items : []
          totalCount = Number(res.total || 0)
          for (const it of incoming) {
            const key = makeCreatorKey(it)
            if (!seen.has(key)) { seen.add(key); collected.push(it) }
          }
          rawOffset += incoming.length
          if (incoming.length === 0 || collected.length >= targetCount || rawOffset >= totalCount) break
        }
        errorMessage.value = ''
        const nextTotal = Math.max(collected.length, totalCount)
        if (!isSilent || !areCreatorListsEquivalent(items.value, collected) || total.value !== nextTotal) {
          items.value = collected
          total.value = nextTotal
        }
        syncSessionSnapshot()
        return
      }

      const res = await apiMod.api.gallery({ offset, limit: CLUSTER_PAGE_SIZE, sort_by: sortBy.value, source: selectedSource.value || undefined, preview_limit: CLUSTER_PREVIEW_LIMIT }, ctrl.signal)
      if (gen !== requestGen || reqEpoch !== sessionResetEpoch) return

      const incoming = Array.isArray(res.items) ? res.items : []
      if (reset) {
        items.value = incoming
      } else {
        const seen = new Set(items.value.map(makeCreatorKey))
        const appended = incoming.filter((it) => { const k = makeCreatorKey(it); if (seen.has(k)) return false; seen.add(k); return true })
        if (appended.length > 0) items.value = [...items.value, ...appended]
      }
      total.value = Math.max(items.value.length, Number(res.total || 0))
      syncSessionSnapshot()
    } catch (err: unknown) {
      if (gen !== requestGen || reqEpoch !== sessionResetEpoch) return
      if ((err as { name?: string } | null)?.name === 'AbortError') return
      const errStatus = (err as { status?: number } | null)?.status
      if (reset && allowSourceFallback && errStatus === 404 && selectedSource.value) {
        retryingFallback = true
        selectedSource.value = ''
        items.value = []
        total.value = 0
        scrollTop.value = 0
        restoreTargetScrollTop.value = null
        restoreAutoPagesUsed = 0
        syncSessionSnapshot()
        if (activeAbort === ctrl) activeAbort = null
        void fetchPage(true, isSilent, preserveCount, false)
        return
      }
      if (!isSilent) errorMessage.value = err instanceof Error ? err.message : '图库加载失败'
    } finally {
      if (activeAbort === ctrl) activeAbort = null
      if (!retryingFallback && gen === requestGen && reqEpoch === sessionResetEpoch) {
        if (!isSilent) loading.value = false
        loadingMore.value = false
      }
    }
  }

  function ensureInitialLoaded(): void {
    const snap = isMatchingSnapshot(sessionSnapshot, selectedSource.value, sortBy.value)
      ? sessionSnapshot
      : null
    if (items.value.length > 0 && snap && snap.refreshTick === options.refreshTick.value) {
      return
    }
    const preserveCount = Math.max(CLUSTER_PAGE_SIZE, snap ? snap.items.length : 0, items.value.length)
    const hasStaleItems = items.value.length > 0 && snap !== null
    void fetchPage(true, hasStaleItems, preserveCount)
  }

  function beginScrollRestore(target: number | null): void {
    restoreAutoPagesUsed = 0
    if (target !== null && Number.isFinite(target) && target > 0) {
      restoreTargetScrollTop.value = target
      scrollTop.value = target
      syncSessionSnapshot()
    } else {
      restoreTargetScrollTop.value = null
    }
  }

  function finishScrollRestore(settledScrollTop: number): void {
    restoreTargetScrollTop.value = null
    restoreAutoPagesUsed = 0
    if (Number.isFinite(settledScrollTop)) {
      scrollTop.value = Math.max(0, settledScrollTop)
    }
    syncSessionSnapshot()
  }

  function cancelScrollRestore(currentScrollTop?: number): void {
    restoreTargetScrollTop.value = null
    restoreAutoPagesUsed = 0
    if (currentScrollTop !== undefined && Number.isFinite(currentScrollTop)) {
      scrollTop.value = Math.max(0, currentScrollTop)
      syncSessionSnapshot()
    }
  }

  function hasExhaustedRestorePages(): boolean {
    return restoreAutoPagesUsed >= MAX_RESTORE_AUTO_PAGES
  }

  function requestRestoreMorePages(viewportH: number): boolean {
    const target = restoreTargetScrollTop.value
    if (target === null || target <= 0) return false
    if (restoreAutoPagesUsed >= MAX_RESTORE_AUTO_PAGES) return false
    if (!hasMore.value || loading.value || loadingMore.value) return false
    if (layout.value.canvasHeight >= target + Math.max(0, viewportH)) return false
    restoreAutoPagesUsed += 1
    void fetchPage(false)
    return true
  }

  function loadMoreIfNeeded(currentScrollTop: number, viewportH: number): void {
    // 滚动恢复完成前禁止首帧 scrollTop=0 覆写已保存的深滚动位置，改为按需自动补页
    if (isRestoringScroll.value) {
      requestRestoreMorePages(viewportH)
      return
    }
    scrollTop.value = Math.max(0, currentScrollTop)
    syncSessionSnapshot()
    if (!hasMore.value || loading.value || loadingMore.value) return
    const remaining = layout.value.canvasHeight - (scrollTop.value + viewportH)
    if (remaining < 960) {
      void fetchPage(false)
    }
  }

  function resetListState(): void {
    clearPendingDeltas()
    restoreTargetScrollTop.value = null
    restoreAutoPagesUsed = 0
    scrollTop.value = 0
    items.value = []
    total.value = 0
    syncSessionSnapshot()
    void fetchPage(true)
  }

  function applySource(source: string, persist: boolean): void {
    const next = source.trim().toLowerCase()
    if (next === selectedSource.value) return
    selectedSource.value = next
    if (persist) options.onPersistPrefs?.({ source: next })
    resetListState()
  }

  function setSource(source: string): void {
    applySource(source, true)
  }

  function setSortBy(nextSort: ClusterGallerySortBy | 'updated_desc'): void {
    const normalized = normalizeClusterGallerySortBy(nextSort)
    if (normalized === sortBy.value) return
    sortBy.value = normalized
    options.onPersistPrefs?.({ sortBy: normalized })
    resetListState()
  }

  function reload(): void {
    void fetchPage(true, false, Math.max(CLUSTER_PAGE_SIZE, items.value.length))
  }

  // 若选中的站点被隐藏/移除（或因青少年模式/分级过滤为空）则仅内存回退到全部（空列表时不擦除记住的插件偏好）
  watch(siteTabs, (tabs) => {
    if (shouldFallbackToAllSource(tabs, selectedSource.value)) {
      applySource('', false)
    }
  })

  watch(options.refreshTick, () => {
    if (items.value.length > 0 && lastDeltaHandledAt > 0 && Date.now() - lastDeltaHandledAt < 350) return
    const snap = isMatchingSnapshot(sessionSnapshot, selectedSource.value, sortBy.value) ? sessionSnapshot : null
    const preserveCount = Math.max(CLUSTER_PAGE_SIZE, snap ? snap.items.length : 0, items.value.length)
    void fetchPage(true, true, preserveCount)
  })

  activeResetListeners.add(handleSessionReset)
  const unsubscribeDelta = subscribeLibraryDelta(onLibraryDelta)

  onBeforeUnmount(() => {
    activeResetListeners.delete(handleSessionReset)
    unsubscribeDelta()
    clearPendingDeltas()
    syncSessionSnapshot()
    abortPending()
  })

  return { selectedSource, sortBy, items, total, loading, loadingMore, errorMessage, hasMore, scrollTop,
    isRestoringScroll, restoreTargetScrollTop, thumbBustVersion, clusterThumbVersions, getClusterThumbVersion, siteTabs,
    totalAcrossSites, layout, visibleClusters, ensureInitialLoaded, loadMoreIfNeeded, beginScrollRestore,
    finishScrollRestore, cancelScrollRestore, hasExhaustedRestorePages, requestRestoreMorePages, setSource, setSortBy,
    reload }
}
