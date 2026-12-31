import { computed, markRaw, onBeforeUnmount, onMounted, ref, shallowRef, triggerRef, watch } from 'vue'
import { api } from '../api'
import type { ArtistMediaFilter, CreatorItem, FavoriteSyncEvent, PluginItem, TimelineBucket, WorkItem, WorkRatingLevel } from '../types'
import { normalizeWorkRatingFilter } from '../utils/ratingOptions'
import { buildBucketForWork, resolveTimelineMode } from './timelineBuckets'
import { subscribeLibraryDelta } from './libraryDeltaBus'

export const ARTIST_FIRST_PAGE_SIZE = 240
export const ARTIST_NEXT_PAGE_SIZE = 1200
export const ARTIST_BOOST_PAGE_SIZE = 3600
export const ARTIST_MAX_FOLDER_ITEMS = 15000
const ARTIST_CACHE_MAX_ENTRIES = 8

interface CachedArtistFolder {
  creator: CreatorItem | null
  items: WorkItem[]
  timeline: TimelineBucket[]
  total: number
  dateRange: string
  minTsSeen: number | null
  maxTsSeen: number | null
  complete: boolean
  refreshTick: number
}

const artistFolderLru = new Map<string, CachedArtistFolder>()

function touchArtistCache(key: string): CachedArtistFolder | undefined {
  const entry = artistFolderLru.get(key)
  if (!entry) return undefined
  artistFolderLru.delete(key)
  artistFolderLru.set(key, entry)
  return entry
}

function saveArtistCache(key: string, entry: CachedArtistFolder) {
  if (artistFolderLru.has(key)) artistFolderLru.delete(key)
  artistFolderLru.set(key, entry)
  while (artistFolderLru.size > ARTIST_CACHE_MAX_ENTRIES) {
    const oldest = artistFolderLru.keys().next().value
    if (oldest === undefined) break
    artistFolderLru.delete(oldest)
  }
}

function evictStaleArtistCache(currentRefreshTick: number) {
  for (const [k, v] of artistFolderLru.entries()) {
    if (v.refreshTick !== currentRefreshTick) {
      artistFolderLru.delete(k)
    }
  }
}

export function clearArtistFolderCache(): void {
  artistFolderLru.clear()
}

export interface ArtistLoaderProps {
  creatorId: number
  creatorSource?: string
  plugin?: PluginItem | null
  sortBy: string
  mediaType: ArtistMediaFilter
  ratingLevel?: WorkRatingLevel | ''
  refreshTick: number
  favoriteSync?: FavoriteSyncEvent | null
}

function areCreatorsEquivalent(a: CreatorItem | null, b: CreatorItem | null): boolean {
  if (a === b) return true
  if (!a || !b) return false
  return (
    a.id === b.id &&
    a.source === b.source &&
    a.handle === b.handle &&
    a.display_name === b.display_name &&
    a.avatar_url === b.avatar_url &&
    a.avatar_rel_path === b.avatar_rel_path &&
    (a.banner_url || '') === (b.banner_url || '') &&
    (a.bio || '') === (b.bio || '') &&
    (a.followers_count || 0) === (b.followers_count || 0) &&
    (a.following_count || 0) === (b.following_count || 0) &&
    a.work_count === b.work_count &&
    a.media_count === b.media_count &&
    a.photo_count === b.photo_count &&
    a.video_count === b.video_count &&
    a.total_bytes === b.total_bytes &&
    a.folder_rel_path === b.folder_rel_path &&
    (a.group_name || '') === (b.group_name || '') &&
    (a.group_type || '') === (b.group_type || '') &&
    (a.favcat ?? -1) === (b.favcat ?? -1) &&
    (a.favcat_name || '') === (b.favcat_name || '') &&
    a.updated_at === b.updated_at &&
    (a.latest_published_at || 0) === (b.latest_published_at || 0) &&
    (a.latest_crawled_at || 0) === (b.latest_crawled_at || 0) && (a.latest_updated_at || 0) === (b.latest_updated_at || 0) &&
    Boolean(a.is_likes_folder) === Boolean(b.is_likes_folder) &&
    Boolean(a.can_move_favorite) === Boolean(b.can_move_favorite)
  )
}

function areWorkListsEquivalent(prev: WorkItem[], next: WorkItem[]): boolean {
  if (prev.length !== next.length) return false
  for (let i = 0; i < prev.length; i++) {
    const a = prev[i]
    const b = next[i]
    if (
      a.id !== b.id ||
      a.source !== b.source ||
      a.work_id !== b.work_id ||
      a.creator_id !== b.creator_id ||
      a.title !== b.title ||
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
      (a.series_id ?? 0) !== (b.series_id ?? 0) ||
      (a.series_title || '') !== (b.series_title || '') ||
      (a.series_work_count ?? 0) !== (b.series_work_count ?? 0) ||
      (a.series_chapter_count ?? 0) !== (b.series_chapter_count ?? 0) ||
      (a.series_origin || '') !== (b.series_origin || '') ||
      Boolean(a.series_is_locked) !== Boolean(b.series_is_locked)
    ) {
      return false
    }
  }
  return true
}

function formatDateTs(ts: number): string {
  const d = new Date(ts * 1000)
  return `${d.getFullYear()}年${String(d.getMonth() + 1).padStart(2, '0')}月${String(d.getDate()).padStart(2, '0')}日`
}

export function useArtistBatchedLoader(props: ArtistLoaderProps) {
  const creator = ref<CreatorItem | null>(null)
  const items = shallowRef<WorkItem[]>([])
  const timeline = shallowRef<TimelineBucket[]>([])
  const total = ref(0)
  const dateRange = ref('')
  const loading = ref(false)
  const loadingMore = ref(false)
  const loadError = ref('')

  let loadSeq = 0
  let activeAbort: AbortController | null = null
  let activeTargetKey = ''
  let inFlightRefreshTick = -1
  let minTsSeen: number | null = null
  let maxTsSeen: number | null = null
  let timelineBucketsMap = new Map<string, TimelineBucket>()
  let boostTargetIndex = 0
  let activePageSize = 0
  let boostWakeResolve: (() => void) | null = null
  let deltaTimer: ReturnType<typeof setTimeout> | null = null
  let unsubLibraryDelta: (() => void) | null = null
  const scheduleDeltaRefresh = () => {
    if (deltaTimer !== null) return
    deltaTimer = setTimeout(() => { deltaTimer = null; void silentRefreshArtistData() }, 200)
  }

  const effectiveSortBy = computed(() => props.sortBy)
  const effectiveMediaType = computed<ArtistMediaFilter>(() => {
    const val = props.mediaType || 'all'
    const supportsSidecarAudio = Boolean(
      (props.plugin?.manifest as unknown as Record<string, unknown> | undefined)?.supports_sidecar_audio)
    if (props.plugin != null && !supportsSidecarAudio && (val === 'live_images' || val === 'text')) {
      return 'all'
    }
    return val
  })

  const effectiveRatingLevel = computed<WorkRatingLevel | ''>(() => normalizeWorkRatingFilter(props.ratingLevel))

  function currentTargetKey(): string {
    return `${props.creatorSource || ''}:${props.creatorId}`
  }

  function currentCacheKey(): string {
    return `${props.creatorSource || ''}:${props.creatorId}:${effectiveSortBy.value}:${effectiveMediaType.value}:${effectiveRatingLevel.value}`
  }

  function wakePendingYield() {
    if (boostWakeResolve) {
      const fn = boostWakeResolve
      boostWakeResolve = null
      fn()
    }
  }

  function interruptibleYield(ms: number): Promise<void> {
    return new Promise((resolve) => {
      let settled = false
      const done = () => {
        if (settled) return
        settled = true
        if (boostWakeResolve === done) boostWakeResolve = null
        clearTimeout(timer)
        resolve()
      }
      const timer = setTimeout(done, ms)
      boostWakeResolve = done
    })
  }

  function boostToIndex(targetIndex: number) {
    ensureLoadedUpTo(targetIndex, { urgent: true })
  }

  function ensureLoadedUpTo(targetIndex: number, opts?: { urgent?: boolean }) {
    if (!Number.isFinite(targetIndex)) return
    const safeTarget = Math.min(Math.floor(targetIndex), ARTIST_MAX_FOLDER_ITEMS)
    const cap = total.value > 0 ? Math.min(total.value, ARTIST_MAX_FOLDER_ITEMS) : ARTIST_MAX_FOLDER_ITEMS
    const boundedTarget = Math.min(safeTarget, cap)
    if (boundedTarget <= items.value.length) return
    if (opts?.urgent) {
      boostTargetIndex = boundedTarget
    } else if (boundedTarget > boostTargetIndex) {
      boostTargetIndex = boundedTarget
    }
    if (loadingMore.value) {
      const shouldPreemptSlowPage =
        Boolean(opts?.urgent) &&
        activePageSize > 0 &&
        activePageSize <= ARTIST_NEXT_PAGE_SIZE &&
        boundedTarget > items.value.length + 2400
      if (shouldPreemptSlowPage && !loading.value && total.value > 0 && items.value.length < cap) {
        loadSeq++
        activePageSize = 0
        wakePendingYield()
        if (activeAbort) {
          activeAbort.abort()
          activeAbort = null
        }
        loadingMore.value = false
        const ctrl = new AbortController()
        activeAbort = ctrl
        const seq = loadSeq
        const cacheKey = currentCacheKey()
        void continueLoadRemaining(seq, ctrl.signal, cacheKey)
        return
      }
      wakePendingYield()
      return
    }
    if (loading.value || total.value <= 0 || items.value.length >= cap) return
    if (activeAbort) {
      activeAbort.abort()
      activeAbort = null
    }
    const ctrl = new AbortController()
    activeAbort = ctrl
    const seq = loadSeq
    const cacheKey = currentCacheKey()
    void continueLoadRemaining(seq, ctrl.signal, cacheKey)
  }

  function persistCacheSnapshot(cacheKey: string, complete: boolean) {
    if (total.value <= 0 || items.value.length === 0) return
    saveArtistCache(cacheKey, { creator: creator.value, items: items.value, timeline: timeline.value,
      total: total.value, dateRange: dateRange.value, minTsSeen, maxTsSeen, complete, refreshTick: props.refreshTick })
  }

  function restoreTimelineMapFromBuckets(buckets: TimelineBucket[]) {
    timelineBucketsMap = new Map<string, TimelineBucket>()
    for (const b of buckets) {
      timelineBucketsMap.set(b.key, { ...b })
    }
  }

  function resetTimelineState(firstItems: WorkItem[]) {
    minTsSeen = null
    maxTsSeen = null
    timelineBucketsMap = new Map<string, TimelineBucket>()
    appendTimelineState(firstItems, 0)
  }

  function appendTimelineState(batch: WorkItem[], startIndex: number) {
    const mode = resolveTimelineMode(effectiveSortBy.value)
    const pageStep = total.value >= 100 ? 20 : 10

    for (let i = 0; i < batch.length; i++) {
      const it = batch[i]
      const pub = Number(it.published_at || 0)
      if (pub > 0) {
        if (minTsSeen === null || pub < minTsSeen) minTsSeen = pub
        if (maxTsSeen === null || pub > maxTsSeen) maxTsSeen = pub
      }

      const bucket = buildBucketForWork(it, startIndex + i, mode, pageStep)
      if (!bucket) continue
      const existing = timelineBucketsMap.get(bucket.key)
      if (existing) {
        existing.count += 1
      } else {
        timelineBucketsMap.set(bucket.key, bucket)
      }
    }
    timeline.value = Array.from(timelineBucketsMap.values())
    if (minTsSeen !== null && maxTsSeen !== null) {
      const d1 = formatDateTs(minTsSeen)
      const d2 = formatDateTs(maxTsSeen)
      dateRange.value = d1 === d2 ? d1 : `${d1} - ${d2}`
    }
  }

  function cancelActiveRequests() {
    loadSeq++
    boostTargetIndex = 0
    activePageSize = 0
    wakePendingYield()
    if (activeAbort) {
      activeAbort.abort()
      activeAbort = null
    }
  }

  async function continueLoadRemaining(seq: number, signal: AbortSignal, cacheKey: string) {
    const targetCap = Math.min(total.value, ARTIST_MAX_FOLDER_ITEMS)
    if (seq !== loadSeq || items.value.length >= targetCap) {
      if (seq === loadSeq) persistCacheSnapshot(cacheKey, true)
      return
    }
    loadingMore.value = true
    let finishedAll = false
    try {
      while (seq === loadSeq && items.value.length < targetCap) {
        const needBoost = boostTargetIndex > items.value.length
        if (!needBoost) {
          await interruptibleYield(24)
        }
        if (seq !== loadSeq || signal.aborted) return
        const nextOffset = items.value.length
        const isBoostingNow = boostTargetIndex > nextOffset
        const desiredChunk = isBoostingNow
          ? Math.min(ARTIST_BOOST_PAGE_SIZE, Math.max(ARTIST_NEXT_PAGE_SIZE, boostTargetIndex - nextOffset + 240))
          : ARTIST_NEXT_PAGE_SIZE
        const nextLimit = Math.min(desiredChunk, targetCap - nextOffset)
        if (nextLimit <= 0) break
        activePageSize = nextLimit
        const more = await api.works(
          { creator_id: props.creatorId, source: props.creatorSource, media_type: effectiveMediaType.value,
            rating_level: effectiveRatingLevel.value || undefined,
            sort_by: effectiveSortBy.value, offset: nextOffset, limit: nextLimit },
          signal,
        )
        if (seq !== loadSeq || signal.aborted) return
        activePageSize = 0
        if (!more.items || more.items.length === 0) {
          finishedAll = true
          break
        }
        const rawBatch = more.items.map((x) => markRaw(x))
        const startIdx = items.value.length
        items.value = items.value.concat(rawBatch)
        appendTimelineState(rawBatch, startIdx)
        const reachedEnd = items.value.length >= targetCap
        persistCacheSnapshot(cacheKey, reachedEnd)
        if (reachedEnd) {
          finishedAll = true
          break
        }
      }
      if (seq === loadSeq && items.value.length >= targetCap) {
        finishedAll = true
      }
    } catch (err: any) {
      if (err?.name === 'AbortError' || signal.aborted) return
    } finally {
      if (seq === loadSeq) {
        activePageSize = 0
        loadingMore.value = false
        if (!signal.aborted) {
          persistCacheSnapshot(cacheKey, finishedAll || items.value.length >= targetCap)
        }
      }
    }
  }

  function tryRestoreFromCache(cacheKey: string, requireCreator: boolean): CachedArtistFolder | null {
    evictStaleArtistCache(props.refreshTick)
    const cached = touchArtistCache(cacheKey)
    if (!cached || cached.refreshTick !== props.refreshTick) return null
    if (requireCreator && !cached.creator) return null
    if (cached.creator) creator.value = cached.creator
    items.value = cached.items
    timeline.value = cached.timeline
    total.value = cached.total
    dateRange.value = cached.dateRange
    minTsSeen = cached.minTsSeen
    maxTsSeen = cached.maxTsSeen
    restoreTimelineMapFromBuckets(cached.timeline)
    return cached
  }

  async function loadWorksOnly() {
    if (!props.creatorId) return
    cancelActiveRequests()
    const seq = loadSeq
    inFlightRefreshTick = props.refreshTick
    const cacheKey = currentCacheKey()
    const cached = tryRestoreFromCache(cacheKey, false)
    if (cached) {
      loading.value = false
      loadingMore.value = false
      if (!cached.complete && items.value.length < Math.min(total.value, ARTIST_MAX_FOLDER_ITEMS)) {
        const ctrl = new AbortController()
        activeAbort = ctrl
        await continueLoadRemaining(seq, ctrl.signal, cacheKey)
      }
      return
    }

    const ctrl = new AbortController()
    activeAbort = ctrl
    loading.value = true
    loadingMore.value = false
    loadError.value = ''
    try {
      const wRes = await api.works(
        { creator_id: props.creatorId, source: props.creatorSource, media_type: effectiveMediaType.value,
          rating_level: effectiveRatingLevel.value || undefined,
          sort_by: effectiveSortBy.value, offset: 0, limit: ARTIST_FIRST_PAGE_SIZE },
        ctrl.signal,
      )
      if (seq !== loadSeq || ctrl.signal.aborted) return
      const firstRaw = wRes.items.map((x) => markRaw(x))
      items.value = firstRaw
      total.value = wRes.total
      dateRange.value = wRes.date_range
      resetTimelineState(firstRaw)
      if (wRes.timeline.length > 0 && timeline.value.length === 0) {
        timeline.value = wRes.timeline
      }
      persistCacheSnapshot(cacheKey, items.value.length >= Math.min(total.value, ARTIST_MAX_FOLDER_ITEMS))
    } catch (err: any) {
      if (err?.name === 'AbortError') return
      if (seq === loadSeq) {
        loadError.value = err?.message ? String(err.message) : '加载作品列表失败'
      }
      return
    } finally {
      if (seq === loadSeq) loading.value = false
    }
    await continueLoadRemaining(seq, ctrl.signal, cacheKey)
  }

  async function loadArtistData() {
    if (!props.creatorId) return
    cancelActiveRequests()
    const seq = loadSeq
    activeTargetKey = currentTargetKey()
    inFlightRefreshTick = props.refreshTick
    const cacheKey = currentCacheKey()
    const cached = tryRestoreFromCache(cacheKey, true)
    if (cached) {
      loading.value = false
      loadingMore.value = false
      if (!cached.complete && items.value.length < Math.min(total.value, ARTIST_MAX_FOLDER_ITEMS)) {
        const ctrl = new AbortController()
        activeAbort = ctrl
        await continueLoadRemaining(seq, ctrl.signal, cacheKey)
      }
      return
    }

    const ctrl = new AbortController()
    activeAbort = ctrl
    loading.value = true
    loadingMore.value = false
    loadError.value = ''
    try {
      const [cRes, wRes] = await Promise.all([
        api.creatorDetail(props.creatorId, props.creatorSource, ctrl.signal),
        api.works(
          { creator_id: props.creatorId, source: props.creatorSource, media_type: effectiveMediaType.value,
            rating_level: effectiveRatingLevel.value || undefined,
            sort_by: effectiveSortBy.value, offset: 0, limit: ARTIST_FIRST_PAGE_SIZE },
          ctrl.signal,
        ),
      ])
      if (seq !== loadSeq || ctrl.signal.aborted) return
      creator.value = cRes
      const firstRaw = wRes.items.map((x) => markRaw(x))
      items.value = firstRaw
      total.value = wRes.total
      dateRange.value = wRes.date_range
      resetTimelineState(firstRaw)
      if (wRes.timeline.length > 0 && timeline.value.length === 0) {
        timeline.value = wRes.timeline
      }
      persistCacheSnapshot(cacheKey, items.value.length >= Math.min(total.value, ARTIST_MAX_FOLDER_ITEMS))
    } catch (err: any) {
      if (err?.name === 'AbortError') return
      if (seq === loadSeq) {
        loadError.value = err?.message ? String(err.message) : '加载作品列表失败'
      }
      return
    } finally {
      if (seq === loadSeq) loading.value = false
    }
    await continueLoadRemaining(seq, ctrl.signal, cacheKey)
  }

  async function silentRefreshArtistData() {
    if (!props.creatorId) return
    const targetKey = currentTargetKey()
    if (loading.value) {
      if (activeTargetKey === targetKey && inFlightRefreshTick === props.refreshTick) return
      await loadArtistData()
      return
    }
    if (!creator.value || activeTargetKey !== targetKey) {
      await loadArtistData()
      return
    }
    const keepCount = Math.min(ARTIST_MAX_FOLDER_ITEMS, Math.max(ARTIST_FIRST_PAGE_SIZE, items.value.length))
    cancelActiveRequests()
    loadingMore.value = false
    const seq = loadSeq
    inFlightRefreshTick = props.refreshTick
    const cacheKey = currentCacheKey()
    const ctrl = new AbortController()
    activeAbort = ctrl
    try {
      const [cRes, wRes] = await Promise.all([
        api.creatorDetail(props.creatorId, props.creatorSource, ctrl.signal),
        api.works(
          { creator_id: props.creatorId, source: props.creatorSource, media_type: effectiveMediaType.value,
            rating_level: effectiveRatingLevel.value || undefined,
            sort_by: effectiveSortBy.value, offset: 0, limit: keepCount },
          ctrl.signal,
        ),
      ])
      if (seq !== loadSeq || ctrl.signal.aborted) return
      const nextRaw = wRes.items.map((x) => markRaw(x))
      if (!areCreatorsEquivalent(creator.value, cRes)) {
        creator.value = cRes
      }
      const itemsChanged = !areWorkListsEquivalent(items.value, nextRaw)
      const totalChanged = total.value !== wRes.total
      if (itemsChanged || totalChanged) {
        items.value = nextRaw
        total.value = wRes.total
        dateRange.value = wRes.date_range
        resetTimelineState(nextRaw)
        if (wRes.timeline.length > 0 && timeline.value.length === 0) {
          timeline.value = wRes.timeline
        }
      } else if (wRes.date_range && dateRange.value !== wRes.date_range) {
        dateRange.value = wRes.date_range
      }
      const cap = Math.min(total.value, ARTIST_MAX_FOLDER_ITEMS)
      const reachedEnd = items.value.length >= cap
      persistCacheSnapshot(cacheKey, reachedEnd)
      if (!reachedEnd && nextRaw.length > 0) {
        await continueLoadRemaining(seq, ctrl.signal, cacheKey)
      }
    } catch (err: any) {
      if (err?.name === 'AbortError' || ctrl.signal.aborted) return
    } finally {
      if (activeAbort === ctrl) activeAbort = null
    }
  }

  watch(
    [() => props.creatorId, () => props.creatorSource],
    () => {
      if (deltaTimer !== null) { clearTimeout(deltaTimer); deltaTimer = null }
      loadArtistData()
    },
  )

  watch(
    () => props.refreshTick,
    () => {
      void silentRefreshArtistData()
    },
  )

  watch(
    [() => props.sortBy, () => props.mediaType, () => props.ratingLevel],
    () => {
      loadWorksOnly()
    },
  )

  watch(
    () => props.favoriteSync?.seq,
    () => {
      const ev = props.favoriteSync
      if (!ev) return
      let changed = false
      for (const it of items.value) {
        if (it.source === ev.source && it.work_id === ev.work_id) {
          it.is_favorite = ev.is_favorite
          changed = true
        }
      }
      for (const cached of artistFolderLru.values()) {
        if (cached.items === items.value) continue
        for (const it of cached.items) {
          if (it.source === ev.source && it.work_id === ev.work_id) {
            it.is_favorite = ev.is_favorite
          }
        }
      }
      if (changed) triggerRef(items)
    },
  )

  onMounted(() => {
    loadArtistData()
    unsubLibraryDelta = subscribeLibraryDelta((p) => {
      const src = (props.creatorSource || '').trim().toLowerCase()
      if (!src || !props.creatorId || p.source !== src || !p.creator_ids.includes(props.creatorId)) return
      if (p.work_ids.length > 0 || p.file_saved_work_ids.length > 0) scheduleDeltaRefresh()
    })
  })

  onBeforeUnmount(() => {
    if (deltaTimer !== null) { clearTimeout(deltaTimer); deltaTimer = null }
    unsubLibraryDelta?.(); unsubLibraryDelta = null
    cancelActiveRequests()
  })

  function reload() {
    artistFolderLru.delete(currentCacheKey())
    loadArtistData()
  }

  return { creator, items, timeline, total, dateRange, loading, loadingMore, loadError, effectiveSortBy,
    effectiveMediaType, boostToIndex, ensureLoadedUpTo, reload }
}
