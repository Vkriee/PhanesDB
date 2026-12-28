// @role: 图集与系列元数据加载、LRU 缓存与双态视图 Composable
import { computed, markRaw, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { apiGet } from '../api'
import type {
  FavoriteSyncEvent,
  TimelineBucket,
  WorkDetail,
  WorkItem,
  WorkSeriesDetail,
} from '../types'
import {
  buildChapterTimeline,
  buildPageTimeline,
  extractWorkChapters,
  projectChaptersToWorkItems,
  projectMediaListToPageItems,
  projectSeriesChapterPages,
  seriesChapterAsDetail,
  seriesToChapterGroups,
  type WorkChapterGroup,
  type WorkFolderSortBy,
} from './workFolderChapters'

export {
  extractWorkChapters,
  projectMediaListToPageItems,
  projectSeriesChapterPages,
  seriesChapterAsDetail,
  type WorkChapterGroup,
  type WorkFolderSortBy,
}

export interface UseWorkFolderLoaderProps {
  workId: number
  workSource: string
  /** 系列模式：非空时按 GET /api/series/{id} 展平多话 */
  seriesId?: number | null
  sortBy: WorkFolderSortBy
  refreshTick: number
  activeChapterKey?: string | null
  favoriteSync?: FavoriteSyncEvent | null
}


interface WorkFolderCacheEntry {
  detail: WorkDetail
  refreshTick: number
  series?: WorkSeriesDetail | null
}

function areMediaListsEquivalent(
  a: WorkDetail['media_files'] | undefined,
  b: WorkDetail['media_files'] | undefined,
): boolean {
  const la = Array.isArray(a) ? a : []
  const lb = Array.isArray(b) ? b : []
  if (la.length !== lb.length) return false
  for (let i = 0; i < la.length; i++) {
    const x = la[i]
    const y = lb[i]
    if (
      x.id !== y.id ||
      x.media_index !== y.media_index ||
      x.rel_path !== y.rel_path ||
      x.media_type !== y.media_type ||
      x.width !== y.width ||
      x.height !== y.height ||
      x.duration_ms !== y.duration_ms ||
      x.file_size !== y.file_size ||
      x.alt_text !== y.alt_text
    ) {
      return false
    }
  }
  return true
}

function areWorkDetailsEquivalent(a: WorkDetail | null, b: WorkDetail | null): boolean {
  if (a === b) return true
  if (!a || !b) return false
  if (
    a.id !== b.id ||
    a.source !== b.source ||
    a.work_id !== b.work_id ||
    a.creator_id !== b.creator_id ||
    a.title !== b.title ||
    a.content_text !== b.content_text ||
    Boolean(a.is_favorite) !== Boolean(b.is_favorite) ||
    a.published_at !== b.published_at ||
    a.media_count !== b.media_count ||
    Boolean(a.has_video) !== Boolean(b.has_video) ||
    Boolean(a.has_audio) !== Boolean(b.has_audio) ||
    a.cover_rel_path !== b.cover_rel_path ||
    a.cover_type !== b.cover_type ||
    a.cover_width !== b.cover_width ||
    a.cover_height !== b.cover_height ||
    a.cover_duration_ms !== b.cover_duration_ms ||
    (a.rating_level || '') !== (b.rating_level || '') ||
    Boolean(a.rating_locked) !== Boolean(b.rating_locked) ||
    (a.trashed_at || 0) !== (b.trashed_at || 0) ||
    (a.trash_info?.trash_id ?? 0) !== (b.trash_info?.trash_id ?? 0) ||
    (a.series_id ?? 0) !== (b.series_id ?? 0) ||
    (a.series_title || '') !== (b.series_title || '') ||
    (a.series_work_count ?? 0) !== (b.series_work_count ?? 0) ||
    (a.series_chapter_count ?? 0) !== (b.series_chapter_count ?? 0) ||
    a.source_url !== b.source_url ||
    a.creator_display_name !== b.creator_display_name ||
    (a.full_folder_path || '') !== (b.full_folder_path || '')
  ) {
    return false
  }
  const ta = Array.isArray(a.tags) ? a.tags : []
  const tb = Array.isArray(b.tags) ? b.tags : []
  if (ta.length !== tb.length) return false
  for (let i = 0; i < ta.length; i++) {
    if (
      ta[i].name !== tb[i].name ||
      (ta[i].namespace || '') !== (tb[i].namespace || '') ||
      (ta[i].translated_name || '') !== (tb[i].translated_name || '')
    ) {
      return false
    }
  }
  return areMediaListsEquivalent(a.media_files, b.media_files)
}

function areSeriesDetailsEquivalent(a: WorkSeriesDetail | null, b: WorkSeriesDetail | null): boolean {
  if (a === b) return true
  if (!a || !b) return false
  if (
    a.id !== b.id ||
    a.source !== b.source ||
    a.creator_id !== b.creator_id ||
    a.title !== b.title ||
    (a.origin || '') !== (b.origin || '') ||
    (a.is_locked ?? 0) !== (b.is_locked ?? 0) ||
    Boolean(a.is_favorite) !== Boolean(b.is_favorite) ||
    a.work_count !== b.work_count ||
    a.chapter_count !== b.chapter_count ||
    a.total_pages !== b.total_pages
  ) {
    return false
  }
  if (a.members.length !== b.members.length || a.chapters.length !== b.chapters.length) return false
  for (let i = 0; i < a.members.length; i++) {
    const x = a.members[i]
    const y = b.members[i]
    if (
      x.work_row_id !== y.work_row_id ||
      x.sort_order !== y.sort_order ||
      (x.chapter_label || '') !== (y.chapter_label || '') ||
      (x.title || '') !== (y.title || '') ||
      (x.media_count ?? 0) !== (y.media_count ?? 0) ||
      Boolean(x.is_favorite) !== Boolean(y.is_favorite)
    ) {
      return false
    }
  }
  for (let i = 0; i < a.chapters.length; i++) {
    const x = a.chapters[i]
    const y = b.chapters[i]
    if (
      x.key !== y.key ||
      x.index !== y.index ||
      x.work_row_id !== y.work_row_id ||
      x.title !== y.title ||
      (x.work_title || '') !== (y.work_title || '') ||
      x.page_count !== y.page_count ||
      x.total_bytes !== y.total_bytes ||
      Boolean(x.completed) !== Boolean(y.completed) ||
      !areMediaListsEquivalent(x.media_files, y.media_files)
    ) {
      return false
    }
  }
  return true
}

const workFolderCache = new Map<string, WorkFolderCacheEntry>()
const MAX_WORK_FOLDER_CACHE = 10

function touchWorkFolderCache(key: string, entry: WorkFolderCacheEntry) {
  workFolderCache.delete(key)
  workFolderCache.set(key, entry)
  while (workFolderCache.size > MAX_WORK_FOLDER_CACHE) {
    const oldest = workFolderCache.keys().next().value
    if (!oldest) break
    workFolderCache.delete(oldest)
  }
}

export function invalidateWorkFolderCache(workId: number, source?: string) {
  for (const key of Array.from(workFolderCache.keys())) {
    const [src, idStr] = key.split(':')
    if (idStr.startsWith('s')) {
      // 系列缓存：任一成员变动都可能影响展平章节，同站点整体失效
      if (!source || src === source) workFolderCache.delete(key)
      continue
    }
    if (Number(idStr) === workId && (!source || src === source)) {
      workFolderCache.delete(key)
    }
  }
}

/** 系列增删改后清理该站点全部系列展平缓存 */
export function invalidateSeriesCache(source?: string) {
  for (const key of Array.from(workFolderCache.keys())) {
    const [src, idStr] = key.split(':')
    if (idStr.startsWith('s') && (!source || src === source)) workFolderCache.delete(key)
  }
}

/** 清空全部图集与系列展平缓存 */
export function clearWorkFolderCache(): void {
  workFolderCache.clear()
}

/** 将系列章节包装为该章所属底层图集的 WorkDetail 视图（id/work_id/title 切到对应成员） */

export function useWorkFolderLoader(
  props: UseWorkFolderLoaderProps,
  onNotFound?: () => void,
  onInvalidChapter?: () => void,
) {
  const detail = ref<WorkDetail | null>(null)
  const loading = ref(false)
  const loadError = ref(false)
  let loadSeq = 0
  let activeAbort: AbortController | null = null
  let activeTargetKey = ''
  let inFlightRefreshTick = -1

  function cancelActiveRequests() {
    loadSeq++
    if (activeAbort) {
      activeAbort.abort()
      activeAbort = null
    }
  }

  const effectiveSortBy = computed<WorkFolderSortBy>(() =>
    props.sortBy === 'page_desc' ? 'page_desc' : 'page_asc',
  )

  const chapters = shallowRef<WorkChapterGroup[]>([])
  const orderedChapterItems = shallowRef<WorkChapterGroup[]>([])
  const items = shallowRef<WorkItem[]>([])
  const timeline = shallowRef<TimelineBucket[]>([])

  const series = shallowRef<WorkSeriesDetail | null>(null)
  const isSeriesMode = computed(() => Boolean(props.seriesId))
  const isMultiChapter = computed(() =>
    isSeriesMode.value ? chapters.value.length >= 1 : chapters.value.length >= 2,
  )

  const activeChapterIndex = computed(() => {
    if (!isMultiChapter.value) return -1
    const key = String(props.activeChapterKey || '').trim()
    if (!key) return -1
    return chapters.value.findIndex((ch) => ch.key === key)
  })

  const activeChapter = computed<WorkChapterGroup | null>(() => {
    const idx = activeChapterIndex.value
    return idx >= 0 ? chapters.value[idx] : null
  })

  const prevChapter = computed<WorkChapterGroup | null>(() => {
    const idx = activeChapterIndex.value
    return idx > 0 ? chapters.value[idx - 1] : null
  })

  const nextChapter = computed<WorkChapterGroup | null>(() => {
    const idx = activeChapterIndex.value
    return idx >= 0 && idx + 1 < chapters.value.length ? chapters.value[idx + 1] : null
  })

  const isChapterListMode = computed(() => isMultiChapter.value && activeChapter.value === null)

  function rebuildProjection() {
    if (!detail.value) {
      orderedChapterItems.value = []
      items.value = []
      timeline.value = []
      return
    }
    const desc = effectiveSortBy.value === 'page_desc'
    if (isMultiChapter.value) {
      if (activeChapter.value) {
        orderedChapterItems.value = []
        const projected = markRaw(
          isSeriesMode.value
            ? projectSeriesChapterPages(
                detail.value,
                activeChapter.value,
                effectiveSortBy.value,
                detail.value.title || detail.value.work_id,
              )
            : projectMediaListToPageItems(
                detail.value,
                activeChapter.value.mediaFiles,
                effectiveSortBy.value,
                `${detail.value.title || detail.value.work_id} · ${activeChapter.value.title}`,
              ),
        )
        items.value = projected
        timeline.value = buildPageTimeline(projected.length, desc)
      } else {
        const res = projectChaptersToWorkItems(detail.value, chapters.value, effectiveSortBy.value)
        orderedChapterItems.value = res.orderedChapters
        items.value = markRaw(res.items)
        timeline.value = buildChapterTimeline(res.orderedChapters, desc)
      }
      return
    }

    orderedChapterItems.value = []
    const medias = Array.isArray(detail.value.media_files) ? detail.value.media_files : []
    const projected = markRaw(projectMediaListToPageItems(detail.value, medias, effectiveSortBy.value))
    items.value = projected
    timeline.value = buildPageTimeline(projected.length, desc)
  }

  function applyLoadedDetail(loaded: WorkDetail, loadedSeries: WorkSeriesDetail | null = null) {
    detail.value = loaded
    series.value = loadedSeries
    chapters.value = markRaw(
      isSeriesMode.value ? seriesToChapterGroups(loadedSeries || ({ chapters: [] } as unknown as WorkSeriesDetail)) : extractWorkChapters(loaded),
    )
    if (props.activeChapterKey && (!isMultiChapter.value || activeChapterIndex.value < 0)) {
      onInvalidChapter?.()
    }
    rebuildProjection()
  }

  function chapterForGridIndex(gridIdx: number): WorkChapterGroup | null {
    if (!isChapterListMode.value) return null
    return orderedChapterItems.value[gridIdx] || null
  }

  const totalBytes = computed(() => {
    if (isSeriesMode.value) return chapters.value.reduce((acc, ch) => acc + ch.totalBytes, 0)
    const medias = detail.value?.media_files || []
    let sum = 0
    for (const mf of medias) {
      sum += Number(mf.file_size || 0)
    }
    return sum
  })

  const totalPageCount = computed(() =>
    isSeriesMode.value
      ? chapters.value.reduce((acc, ch) => acc + ch.pageCount, 0)
      : detail.value?.media_files?.length || 0,
  )

  const displayBytes = computed(() =>
    activeChapter.value ? activeChapter.value.totalBytes : totalBytes.value,
  )

  function cacheKey(): string {
    return props.seriesId
      ? `${props.workSource}:s${props.seriesId}`
      : `${props.workSource}:${props.workId}`
  }

  async function fetchSeriesDetail(signal: AbortSignal): Promise<{ detail: WorkDetail; series: WorkSeriesDetail }> {
    const s = await apiGet<WorkSeriesDetail>(
      `/api/series/${Number(props.seriesId)}?source=${encodeURIComponent(props.workSource)}`,
      signal,
    )
    const firstRow = s.members?.[0]?.work_row_id || props.workId
    const base = await apiGet<WorkDetail>(
      `/api/works/${firstRow}${props.workSource ? `?source=${encodeURIComponent(props.workSource)}` : ''}`,
      signal,
    )
    const merged: WorkDetail = {
      ...base,
      title: s.title || base.title,
      is_favorite: Boolean(s.is_favorite),
      media_files: [],
      tags: [],
      series_id: s.id,
    } as WorkDetail
    return { detail: merged, series: s }
  }

  async function loadWorkFolder(forceReload = false, silent = false) {
    const key = cacheKey()
    if (silent && loading.value && activeTargetKey === key && inFlightRefreshTick === props.refreshTick) {
      return
    }
    const isSilent = silent && !loading.value && detail.value !== null && activeTargetKey === key
    cancelActiveRequests()
    const seq = loadSeq
    activeTargetKey = key
    inFlightRefreshTick = props.refreshTick
    const cached = workFolderCache.get(key)
    if (!forceReload && cached && cached.refreshTick === props.refreshTick) {
      loading.value = false
      loadError.value = false
      applyLoadedDetail(cached.detail, cached.series || null)
      return
    }

    const ctrl = new AbortController()
    activeAbort = ctrl
    if (!isSilent) {
      loading.value = true
      loadError.value = false
    }
    try {
      if (props.seriesId) {
        const res = await fetchSeriesDetail(ctrl.signal)
        if (seq !== loadSeq || ctrl.signal.aborted) return
        touchWorkFolderCache(key, { detail: res.detail, refreshTick: props.refreshTick, series: res.series })
        loadError.value = false
        if (
          isSilent &&
          areWorkDetailsEquivalent(detail.value, res.detail) &&
          areSeriesDetailsEquivalent(series.value, res.series)
        ) {
          return
        }
        applyLoadedDetail(res.detail, res.series)
        return
      }
      const loaded = await apiGet<WorkDetail>(
        `/api/works/${props.workId}${props.workSource ? `?source=${encodeURIComponent(props.workSource)}` : ''}`,
        ctrl.signal,
      )
      if (seq !== loadSeq || ctrl.signal.aborted) return
      touchWorkFolderCache(key, { detail: loaded, refreshTick: props.refreshTick })
      loadError.value = false
      if (isSilent && areWorkDetailsEquivalent(detail.value, loaded)) {
        return
      }
      applyLoadedDetail(loaded)
    } catch (err: any) {
      if (err?.name === 'AbortError' || seq !== loadSeq || ctrl.signal.aborted) return
      const msg = String(err?.message || '')
      if (msg.includes('404') || msg.toLowerCase().includes('not found')) {
        onNotFound?.()
        return
      }
      if (!isSilent) {
        loadError.value = true
      }
    } finally {
      if (seq === loadSeq) {
        if (!isSilent) loading.value = false
        if (activeAbort === ctrl) activeAbort = null
      }
    }
  }

  watch(
    () => [props.workId, props.workSource, props.seriesId],
    () => loadWorkFolder(false, false),
  )

  watch(
    () => [props.sortBy, props.activeChapterKey],
    () => rebuildProjection(),
  )

  watch(
    () => props.refreshTick,
    () => loadWorkFolder(true, true),
  )

  watch(
    () => props.favoriteSync?.seq,
    () => {
      const ev = props.favoriteSync
      if (!ev || !detail.value) return
      if (isSeriesMode.value) {
        // 系列模式：成员收藏联动由后端 favorite_toggled 广播，series_updated 会触发整体重载
        return
      }
      if (detail.value.source === ev.source && detail.value.work_id === ev.work_id) {
        const updated = { ...detail.value, is_favorite: ev.is_favorite }
        touchWorkFolderCache(cacheKey(), {
          detail: updated,
          refreshTick: props.refreshTick,
        })
        applyLoadedDetail(updated)
      }
    },
  )

  onMounted(() => {
    loadWorkFolder(false)
  })

  onBeforeUnmount(() => {
    cancelActiveRequests()
  })

  return {
    detail,
    series,
    isSeriesMode,
    chapters,
    isMultiChapter,
    isChapterListMode,
    activeChapter,
    activeChapterIndex,
    prevChapter,
    nextChapter,
    items,
    timeline,
    totalBytes,
    displayBytes,
    totalPageCount,
    loading,
    loadError,
    effectiveSortBy,
    chapterForGridIndex,
    reload: () => loadWorkFolder(true),
  }
}
