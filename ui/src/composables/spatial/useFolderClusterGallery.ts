// @role: 沉浸空间聚簇图库分页加载、站点筛选、滚动记忆与视口切片控制器
import { computed, onBeforeUnmount, ref, watch, type Ref } from 'vue'
import { api } from '../../api'
import type { CreatorItem, PluginItem } from '../../types'
import { getAllSourceMeta, getSourceMeta, getSourceSortOrder } from '../../utils/pluginRegistry'
import {
  DEFAULT_CLUSTER_MAX_PREVIEWS,
  DEFAULT_FOLDER_CLUSTER_ZOOM,
  layoutFolderClusters,
  queryVisibleClusters,
  type ClusterPreviewInput,
  type FolderClusterInput,
  type FolderClusterLayoutResult,
  type PlacedFolderCluster,
} from './folderClusterLayoutCore'

export type ClusterGallerySortBy = 'works_desc' | 'updated_desc' | 'name_asc'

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
  paused?: Ref<boolean>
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

let sessionSnapshot: ClusterGallerySessionSnapshot | null = null

export function resetFolderClusterGallerySession(): void {
  sessionSnapshot = null
}

function makeCreatorKey(creator: Pick<CreatorItem, 'source' | 'id'>): string {
  return `${String(creator.source || '').trim().toLowerCase()}:${creator.id}`
}

function areCreatorListsEquivalent(prev: CreatorItem[], next: CreatorItem[]): boolean {
  if (prev.length !== next.length) return false
  for (let i = 0; i < prev.length; i++) {
    const a = prev[i]
    const b = next[i]
    if (
      a.id !== b.id ||
      a.source !== b.source ||
      a.handle !== b.handle ||
      a.display_name !== b.display_name ||
      a.work_count !== b.work_count ||
      a.media_count !== b.media_count ||
      a.photo_count !== b.photo_count ||
      a.video_count !== b.video_count ||
      a.total_bytes !== b.total_bytes ||
      a.updated_at !== b.updated_at ||
      (a.latest_published_at || 0) !== (b.latest_published_at || 0) ||
      (a.latest_updated_at || 0) !== (b.latest_updated_at || 0) ||
      a.avatar_url !== b.avatar_url ||
      a.avatar_rel_path !== b.avatar_rel_path
    ) {
      return false
    }
    const pa = Array.isArray(a.preview_works) ? a.preview_works : []
    const pb = Array.isArray(b.preview_works) ? b.preview_works : []
    if (pa.length !== pb.length) return false
    for (let j = 0; j < pa.length; j++) {
      const wa = pa[j]
      const wb = pb[j]
      if (
        wa.id !== wb.id ||
        wa.source !== wb.source ||
        wa.work_id !== wb.work_id ||
        wa.title !== wb.title ||
        wa.cover_rel_path !== wb.cover_rel_path ||
        wa.cover_type !== wb.cover_type ||
        wa.cover_width !== wb.cover_width ||
        wa.cover_height !== wb.cover_height ||
        wa.cover_duration_ms !== wb.cover_duration_ms ||
        wa.media_count !== wb.media_count ||
        Boolean(wa.has_video) !== Boolean(wb.has_video) ||
        Boolean(wa.is_favorite) !== Boolean(wb.is_favorite) ||
        (wa.rating_level || '') !== (wb.rating_level || '') ||
        (wa.series_id ?? 0) !== (wb.series_id ?? 0) ||
        (wa.series_title || '') !== (wb.series_title || '')
      ) {
        return false
      }
    }
  }
  return true
}

function creatorToClusterInput(creator: CreatorItem): FolderClusterInput {
  const source = String(creator.source || '').trim().toLowerCase()
  const rawPreviews = Array.isArray(creator.preview_works) ? creator.preview_works : []
  const previews: ClusterPreviewInput[] = rawPreviews.slice(0, CLUSTER_PREVIEW_LIMIT).map((w) => ({
    id: w.id,
    source: String(w.source || source).trim().toLowerCase(),
    width: w.cover_width,
    height: w.cover_height,
    isVideo: w.cover_type === 'video' || Boolean(w.has_video),
    mediaCount: w.media_count,
    workId: w.work_id,
  }))
  return {
    key: makeCreatorKey(creator),
    creatorId: creator.id,
    source,
    displayName: creator.display_name || creator.handle || '',
    handle: creator.handle || '',
    workCount: creator.work_count || 0,
    updatedAt: creator.latest_published_at || creator.latest_updated_at || creator.updated_at || 0,
    previews,
  }
}

export function useFolderClusterGallery(options: UseFolderClusterGalleryOptions) {
  const selectedSource = ref<string>(sessionSnapshot?.source ?? '')
  const sortBy = ref<ClusterGallerySortBy>(sessionSnapshot?.sortBy ?? 'works_desc')
  const items = ref<CreatorItem[]>(
    sessionSnapshot && sessionSnapshot.refreshTick === options.refreshTick.value
      ? [...sessionSnapshot.items]
      : [],
  )
  const total = ref<number>(
    sessionSnapshot && sessionSnapshot.refreshTick === options.refreshTick.value
      ? sessionSnapshot.total
      : 0,
  )
  const loading = ref(false)
  const loadingMore = ref(false)
  const errorMessage = ref('')
  const scrollTop = ref<number>(sessionSnapshot?.scrollTop ?? 0)

  let activeAbort: AbortController | null = null
  let requestGen = 0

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
      tabs.push({
        source: src,
        label: p.manifest?.short_name || p.manifest?.name || src,
        count: list.length,
      })
    }

    const extraTabs: Array<{ tab: ClusterSiteTab; sortOrder: number; idx: number }> = []
    for (const [rawSrc, list] of Object.entries(tree)) {
      const src = rawSrc.trim().toLowerCase()
      if (!src || seen.has(src) || !Array.isArray(list) || list.length === 0) continue
      seen.add(src)
      const p = pluginMap.get(src)
      const meta = getSourceMeta(src) || sourceMeta[src]
      extraTabs.push({
        tab: {
          source: src,
          label:
            p?.manifest?.short_name ||
            p?.manifest?.name ||
            meta?.label ||
            meta?.short_name ||
            src,
          count: list.length,
        },
        sortOrder: getSourceSortOrder(src),
        idx: extraTabs.length,
      })
    }

    extraTabs.sort((a, b) => a.sortOrder - b.sortOrder || a.idx - b.idx)
    for (const entry of extraTabs) {
      tabs.push(entry.tab)
    }

    return tabs
  })

  const totalAcrossSites = computed(() =>
    siteTabs.value.reduce((sum, tab) => sum + tab.count, 0),
  )

  const hasMore = computed(() => items.value.length < total.value)

  const clusterInputs = computed<FolderClusterInput[]>(() =>
    items.value.map(creatorToClusterInput),
  )

  const layout = computed<FolderClusterLayoutResult>(() =>
    layoutFolderClusters(clusterInputs.value, {
      containerWidth: Math.max(320, options.containerWidth.value || 1280),
      maxPreviewsPerCluster: CLUSTER_PREVIEW_LIMIT,
      zoom: options.zoom ? options.zoom.value : DEFAULT_FOLDER_CLUSTER_ZOOM,
    }),
  )

  const visibleClusters = computed<PlacedFolderCluster[]>(() =>
    queryVisibleClusters(
      layout.value.clusters,
      scrollTop.value,
      Math.max(320, options.viewportHeight.value || 800),
      CLUSTER_OVERSCAN_PX,
    ),
  )

  function syncSessionSnapshot(): void {
    sessionSnapshot = {
      source: selectedSource.value,
      sortBy: sortBy.value,
      scrollTop: scrollTop.value,
      items: items.value,
      total: total.value,
      refreshTick: options.refreshTick.value,
    }
  }

  function abortPending(): void {
    if (activeAbort) {
      activeAbort.abort()
      activeAbort = null
    }
  }

  async function fetchPage(reset: boolean, silent = false): Promise<void> {
    if (options.paused?.value && !reset && items.value.length > 0) return
    if (!reset && (loading.value || loadingMore.value || !hasMore.value)) return

    const isSilent = reset && silent && !loading.value
    if (reset) {
      abortPending()
      requestGen += 1
      loadingMore.value = false
      if (!isSilent) {
        loading.value = true
        errorMessage.value = ''
      }
    } else {
      loadingMore.value = true
      errorMessage.value = ''
    }

    const gen = requestGen
    const ctrl = new AbortController()
    activeAbort = ctrl
    const offset = reset ? 0 : items.value.length

    try {
      if (isSilent) {
        const targetCount = Math.max(CLUSTER_PAGE_SIZE, items.value.length)
        const collected: CreatorItem[] = []
        const seen = new Set<string>()
        let rawOffset = 0
        let totalCount = 0
        while (true) {
          const pageLimit = Math.min(
            CLUSTER_REFRESH_MAX_PAGE,
            Math.max(CLUSTER_PAGE_SIZE, targetCount - collected.length),
          )
          const res = await api.gallery(
            {
              offset: rawOffset,
              limit: pageLimit,
              sort_by: sortBy.value,
              source: selectedSource.value || undefined,
              preview_limit: CLUSTER_PREVIEW_LIMIT,
            },
            ctrl.signal,
          )
          if (gen !== requestGen || ctrl.signal.aborted) return
          const incoming = Array.isArray(res.items) ? res.items : []
          totalCount = Number(res.total || 0)
          for (const it of incoming) {
            const key = makeCreatorKey(it)
            if (!seen.has(key)) {
              seen.add(key)
              collected.push(it)
            }
          }
          rawOffset += incoming.length
          if (
            incoming.length === 0 ||
            collected.length >= targetCount ||
            rawOffset >= totalCount
          ) {
            break
          }
        }
        errorMessage.value = ''
        const nextTotal = Math.max(collected.length, totalCount)
        if (!areCreatorListsEquivalent(items.value, collected) || total.value !== nextTotal) {
          items.value = collected
          total.value = nextTotal
        }
        syncSessionSnapshot()
        return
      }

      const res = await api.gallery(
        {
          offset,
          limit: CLUSTER_PAGE_SIZE,
          sort_by: sortBy.value,
          source: selectedSource.value || undefined,
          preview_limit: CLUSTER_PREVIEW_LIMIT,
        },
        ctrl.signal,
      )
      if (gen !== requestGen) return

      const incoming = Array.isArray(res.items) ? res.items : []
      if (reset) {
        items.value = incoming
      } else {
        const seen = new Set(items.value.map(makeCreatorKey))
        const appended: CreatorItem[] = []
        for (const it of incoming) {
          const key = makeCreatorKey(it)
          if (!seen.has(key)) {
            seen.add(key)
            appended.push(it)
          }
        }
        if (appended.length > 0) {
          items.value = [...items.value, ...appended]
        }
      }
      total.value = Math.max(items.value.length, Number(res.total || 0))
      syncSessionSnapshot()
    } catch (err: unknown) {
      if (gen !== requestGen) return
      if (err instanceof DOMException && err.name === 'AbortError') return
      if ((err as { name?: string } | null)?.name === 'AbortError') return
      if (!isSilent) {
        errorMessage.value = err instanceof Error ? err.message : '图库加载失败'
      }
    } finally {
      if (activeAbort === ctrl) activeAbort = null
      if (gen === requestGen) {
        if (!isSilent) loading.value = false
        loadingMore.value = false
      }
    }
  }

  function ensureInitialLoaded(): void {
    if (
      items.value.length > 0 &&
      sessionSnapshot &&
      sessionSnapshot.source === selectedSource.value &&
      sessionSnapshot.sortBy === sortBy.value &&
      sessionSnapshot.refreshTick === options.refreshTick.value
    ) {
      return
    }
    void fetchPage(true)
  }

  function loadMoreIfNeeded(currentScrollTop: number, viewportH: number): void {
    scrollTop.value = Math.max(0, currentScrollTop)
    syncSessionSnapshot()
    if (!hasMore.value || loading.value || loadingMore.value) return
    const remaining = layout.value.canvasHeight - (scrollTop.value + viewportH)
    if (remaining < 960) {
      void fetchPage(false)
    }
  }

  function setSource(source: string): void {
    const next = source.trim().toLowerCase()
    if (next === selectedSource.value) return
    selectedSource.value = next
    scrollTop.value = 0
    items.value = []
    total.value = 0
    syncSessionSnapshot()
    void fetchPage(true)
  }

  function setSortBy(nextSort: ClusterGallerySortBy): void {
    if (nextSort === sortBy.value) return
    sortBy.value = nextSort
    scrollTop.value = 0
    items.value = []
    total.value = 0
    syncSessionSnapshot()
    void fetchPage(true)
  }

  function reload(): void {
    void fetchPage(true)
  }

  // 若选中的站点被隐藏/移除则安全回退到全部
  watch(siteTabs, (tabs) => {
    if (selectedSource.value && !tabs.some((t) => t.source === selectedSource.value)) {
      setSource('')
    }
  })

  watch(options.refreshTick, () => {
    void fetchPage(true, true)
  })

  onBeforeUnmount(() => {
    syncSessionSnapshot()
    abortPending()
  })

  return {
    selectedSource,
    sortBy,
    items,
    total,
    loading,
    loadingMore,
    errorMessage,
    hasMore,
    scrollTop,
    siteTabs,
    totalAcrossSites,
    layout,
    visibleClusters,
    ensureInitialLoaded,
    loadMoreIfNeeded,
    setSource,
    setSortBy,
    reload,
  }
}
