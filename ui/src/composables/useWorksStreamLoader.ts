import { computed, markRaw, onBeforeUnmount, onMounted, ref, shallowRef, triggerRef, watch } from 'vue'
import { api } from '../api'
import { onMediaClear } from './app/mediaClearSignal'
import { normalizeWorkKind, type WorkKindFilter } from './search/searchResultTabs'
import { buildBucketForWork, resolveTimelineMode } from './timelineBuckets'
import type {
  FavoriteSyncEvent,
  TimelineBucket,
  WorkItem,
  WorkRatingLevel,
} from '../types'

export const STREAM_FIRST_PAGE_SIZE = 300
export const STREAM_NEXT_PAGE_SIZE = 1200
export const STREAM_BOOST_PAGE_SIZE = 3000
export const STREAM_AUTO_PREFETCH_CAP = 8000
export const STREAM_MAX_ITEMS = STREAM_AUTO_PREFETCH_CAP
const STREAM_CACHE_MAX_ENTRIES = 8

interface CachedStreamView {
  items: WorkItem[]
  timeline: TimelineBucket[]
  total: number
  dateRange: string
  elapsedMs: number
  minTsSeen: number | null
  maxTsSeen: number | null
  complete: boolean
  refreshTick: number
}

const worksStreamLru = new Map<string, CachedStreamView>()

interface TeenModeEvictEvent {
  source: string
  workIds: number[]
  seq: number
}

const lastTeenModeEvict = ref<TeenModeEvictEvent | null>(null)
let teenModeEvictSeq = 0

export const ALL_CONTENT_FILTER_RATINGS = ['all_ages', 'r15', 'r18', 'r18g', 'unrated'] as const

export type ContentFilterRating = (typeof ALL_CONTENT_FILTER_RATINGS)[number]

const CONTENT_FILTER_RATING_SET: ReadonlySet<string> = new Set(ALL_CONTENT_FILTER_RATINGS)

export function normalizeContentFilterRatings(raw: unknown): ContentFilterRating[] {
  if (!Array.isArray(raw)) {
    return [...ALL_CONTENT_FILTER_RATINGS]
  }
  const picked = new Set<string>()
  for (const item of raw) {
    if (typeof item !== 'string') continue
    const norm = item.trim().toLowerCase()
    if (CONTENT_FILTER_RATING_SET.has(norm)) {
      picked.add(norm)
    }
  }
  return ALL_CONTENT_FILTER_RATINGS.filter((r) => picked.has(r))
}

export function resolveEffectiveAllowedRatings(teenMode: unknown,
  selectedRatings: unknown): Set<ContentFilterRating> | null {
  if (teenMode === true) {
    return new Set<ContentFilterRating>(['all_ages'])
  }
  const list = normalizeContentFilterRatings(selectedRatings)
  if (list.length === ALL_CONTENT_FILTER_RATINGS.length) {
    return null
  }
  return new Set<ContentFilterRating>(list)
}

export function getEffectiveRatingFilterKey(teenMode: unknown, selectedRatings: unknown): string {
  const allowed = resolveEffectiveAllowedRatings(teenMode, selectedRatings)
  if (allowed === null) return '*'
  return [...allowed].sort().join(',')
}

export function isRatingAllowedByFilter(ratingLevel: unknown, allowed: Set<ContentFilterRating> | null): boolean {
  if (allowed === null) return true
  if (allowed.size === 0) return false
  const norm = typeof ratingLevel === 'string' ? ratingLevel.trim().toLowerCase() : ''
  const mapped: ContentFilterRating = CONTENT_FILTER_RATING_SET.has(norm)
    ? (norm as ContentFilterRating)
    : 'unrated'
  return allowed.has(mapped)
}

export function isRatingAllowedInTeenMode(ratingLevel: unknown): boolean {
  if (typeof ratingLevel !== 'string') return false
  return ratingLevel.trim().toLowerCase() === 'all_ages'
}

export function clearWorksStreamCache(): void {
  worksStreamLru.clear()
}

export function notifyTeenModeEvictWorks(source: string, workIds: number[]): void {
  const cleanIds = Array.from(new Set(workIds.map((id) => Number(id)).filter((id) => id > 0)))
  if (cleanIds.length === 0) return
  const idSet = new Set(cleanIds)
  for (const [k, entry] of worksStreamLru.entries()) {
    if (entry.items.some((it) => idSet.has(it.id) && (!source || it.source === source))) {
      worksStreamLru.delete(k)
    }
  }
  teenModeEvictSeq += 1
  lastTeenModeEvict.value = { source, workIds: cleanIds, seq: teenModeEvictSeq }
}

function touchStreamCache(key: string): CachedStreamView | undefined {
  const entry = worksStreamLru.get(key)
  if (!entry) return undefined
  worksStreamLru.delete(key)
  worksStreamLru.set(key, entry)
  return entry
}

function saveStreamCache(key: string, entry: CachedStreamView) {
  if (worksStreamLru.has(key)) worksStreamLru.delete(key)
  worksStreamLru.set(key, entry)
  while (worksStreamLru.size > STREAM_CACHE_MAX_ENTRIES) {
    const oldest = worksStreamLru.keys().next().value
    if (oldest === undefined) break
    worksStreamLru.delete(oldest)
  }
}

function evictStaleStreamCache(currentRefreshTick: number) {
  for (const [k, v] of worksStreamLru.entries()) {
    if (v.refreshTick !== currentRefreshTick) {
      worksStreamLru.delete(k)
    }
  }
}

export interface WorksStreamLoaderProps {
  mode: 'favorites' | 'search'
  searchQuery: string
  authorHandle?: string
  excludeAuthor?: boolean
  aiLoading?: boolean
  sortBy: string
  mediaType: 'all' | 'image' | 'video'
  ratingLevel?: WorkRatingLevel | ''
  workKind?: WorkKindFilter
  paused?: boolean
  refreshTick: number
  favoriteSync?: FavoriteSyncEvent | null
}

const SILENT_SINGLE_BATCH_MAX = 15000

export interface LoadStreamOptions {
  silent?: boolean
}

function isStreamSnapshotEqual(prevItems: WorkItem[], prevTotal: number, nextItems: WorkItem[],
  nextTotal: number): boolean {
  if (prevTotal !== nextTotal || prevItems.length !== nextItems.length) return false
  for (let i = 0; i < prevItems.length; i++) {
    const a = prevItems[i]
    const b = nextItems[i]
    if (
      a.source !== b.source || a.id !== b.id || a.work_id !== b.work_id ||
      (a.title || '') !== (b.title || '') || Boolean(a.is_favorite) !== Boolean(b.is_favorite) ||
      (a.rating_level || '') !== (b.rating_level || '') || (a.media_count ?? 0) !== (b.media_count ?? 0) ||
      (a.cover_rel_path || '') !== (b.cover_rel_path || '') || (a.cover_type || '') !== (b.cover_type || '') ||
      Boolean(a.has_video) !== Boolean(b.has_video) || (a.series_id ?? 0) !== (b.series_id ?? 0) ||
      (a.series_title || '') !== (b.series_title || '') || (a.series_work_count ?? 0) !== (b.series_work_count ?? 0) ||
      (a.series_chapter_count ?? 0) !== (b.series_chapter_count ?? 0) || (a.published_at ?? 0) !== (b.published_at ?? 0) ||
      (a.like_count ?? 0) !== (b.like_count ?? 0) || (a.favorited_at ?? 0) !== (b.favorited_at ?? 0)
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

export function useWorksStreamLoader(props: WorksStreamLoaderProps) {
  const items = shallowRef<WorkItem[]>([])
  const timeline = shallowRef<TimelineBucket[]>([])
  const total = ref(0)
  const dateRange = ref('')
  const elapsedMs = ref(0)
  const loading = ref(false)
  const loadingMore = ref(false)

  let loadSeq = 0
  let lastLoadedKey = ''
  let activeAbort: AbortController | null = null
  let minTsSeen: number | null = null
  let maxTsSeen: number | null = null
  let timelineBucketsMap = new Map<string, TimelineBucket>()
  let boostTargetIndex = 0
  let boostWakeResolve: (() => void) | null = null

  const photoCountInList = computed(() => items.value.filter((x) => !x.has_video).length)
  const videoCountInList = computed(() => items.value.filter((x) => Boolean(x.has_video)).length)

  function currentCacheKey(): string {
    return `${props.mode}|${normalizeWorkKind(props.workKind)}|${props.excludeAuthor ? 'noauth' : 'withauth'}|${props.authorHandle || ''}|${props.searchQuery}|${props.sortBy}|${props.mediaType}|${props.ratingLevel || ''}`
  }

  function buildBaseParams() {
    const workKind = normalizeWorkKind(props.workKind)
    return { favorites_only: props.mode === 'favorites', query: props.authorHandle ? '' : props.searchQuery,
      author_handle: props.authorHandle || undefined,
      exclude_author: props.excludeAuthor || undefined, media_type: props.mediaType,
      rating_level: props.ratingLevel || undefined, sort_by: props.sortBy,
      work_kind: workKind !== 'all' ? workKind : undefined }
  }

  function wakePendingYield() {
    if (boostWakeResolve) {
      const fn = boostWakeResolve
      boostWakeResolve = null
      fn()
    }
  }

  function interruptibleYield(ms: number): Promise<void> {
    if (ms <= 0) return Promise.resolve()
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        if (boostWakeResolve === finish) boostWakeResolve = null
        resolve()
      }, ms)
      const finish = () => {
        clearTimeout(timer)
        resolve()
      }
      boostWakeResolve = finish
    })
  }

  function currentTargetCap(): number {
    return Math.min(total.value, Math.max(STREAM_AUTO_PREFETCH_CAP, boostTargetIndex))
  }

  function boostToIndex(targetIdx: number) {
    const safeTotal = Math.max(0, total.value)
    const wanted = Math.min(safeTotal, Math.max(0, Math.floor(targetIdx)) + STREAM_BOOST_PAGE_SIZE)
    if (wanted > boostTargetIndex) {
      boostTargetIndex = wanted
    }
    wakePendingYield()
    if (!loading.value && !loadingMore.value && items.value.length < currentTargetCap()) {
      const seq = loadSeq
      const ctrl = new AbortController()
      activeAbort = ctrl
      void continueLoadRemaining(seq, ctrl.signal)
    }
  }

  function persistCurrentToCache(complete: boolean) {
    if (items.value.length === 0 && total.value > 0) return
    const overCap = items.value.length > STREAM_AUTO_PREFETCH_CAP
    const cachedItems = overCap ? items.value.slice(0, STREAM_AUTO_PREFETCH_CAP) : items.value
    const cachedTimeline = overCap
      ? timeline.value.filter((b) => b.first_index < STREAM_AUTO_PREFETCH_CAP)
      : timeline.value
    saveStreamCache(currentCacheKey(), { items: cachedItems, timeline: cachedTimeline, total: total.value,
      dateRange: dateRange.value, elapsedMs: elapsedMs.value, minTsSeen, maxTsSeen,
      complete: overCap ? false : complete, refreshTick: props.refreshTick })
  }

  function resetTimelineState(firstItems: WorkItem[]) {
    minTsSeen = null
    maxTsSeen = null
    timelineBucketsMap = new Map<string, TimelineBucket>()
    appendTimelineState(firstItems, 0)
  }

  function restoreTimelineMapFromBuckets(buckets: TimelineBucket[]) {
    timelineBucketsMap = new Map<string, TimelineBucket>()
    for (const b of buckets) {
      timelineBucketsMap.set(b.key, { ...b })
    }
  }

  function buildFallbackTimeline(sourceItems: WorkItem[]): TimelineBucket[] {
    const pageStep = Math.max(total.value, sourceItems.length) >= 100 ? 20 : 10
    const fallbackMap = new Map<string, TimelineBucket>()
    for (let i = 0; i < sourceItems.length; i++) {
      const bucket = buildBucketForWork(sourceItems[i], i, 'page', pageStep)
      if (!bucket) continue
      const existing = fallbackMap.get(bucket.key)
      if (existing) {
        existing.count += 1
      } else {
        fallbackMap.set(bucket.key, bucket)
      }
    }
    return Array.from(fallbackMap.values())
  }

  function appendTimelineState(batch: WorkItem[], startIndex: number) {
    const mode = resolveTimelineMode(props.sortBy)
    const pageStep = Math.max(total.value, items.value.length) >= 100 ? 20 : 10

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
    if (timelineBucketsMap.size > 0) {
      timeline.value = Array.from(timelineBucketsMap.values())
    } else if (items.value.length > 0) {
      timeline.value = buildFallbackTimeline(items.value)
    } else {
      timeline.value = []
    }
    if (minTsSeen !== null && maxTsSeen !== null) {
      const d1 = formatDateTs(minTsSeen)
      const d2 = formatDateTs(maxTsSeen)
      dateRange.value = d1 === d2 ? d1 : `${d1} - ${d2}`
    }
  }

  function cancelActiveRequests() {
    loadSeq++
    boostTargetIndex = 0
    wakePendingYield()
    if (activeAbort) {
      activeAbort.abort()
      activeAbort = null
    }
  }

  async function continueLoadRemaining(seq: number, signal: AbortSignal) {
    if (seq !== loadSeq || signal.aborted || items.value.length >= currentTargetCap()) {
      if (seq === loadSeq && !signal.aborted) {
        persistCurrentToCache(items.value.length >= total.value)
      }
      return
    }
    const baseParams = buildBaseParams()
    loadingMore.value = true
    try {
      while (seq === loadSeq && items.value.length < currentTargetCap()) {
        const targetCap = currentTargetCap()
        const urgent = boostTargetIndex > items.value.length
        await interruptibleYield(urgent ? 0 : 24)
        if (seq !== loadSeq || signal.aborted) return
        const nextOffset = items.value.length
        const batchSize =
          boostTargetIndex > nextOffset ? STREAM_BOOST_PAGE_SIZE : STREAM_NEXT_PAGE_SIZE
        const nextLimit = Math.min(batchSize, targetCap - nextOffset)
        if (nextLimit <= 0) break
        const more = await api.works({ ...baseParams, offset: nextOffset, limit: nextLimit }, signal)
        if (seq !== loadSeq || signal.aborted) return
        if (!more.items || more.items.length === 0) break
        const rawBatch = more.items.map((x) => markRaw(x))
        const startIdx = items.value.length
        items.value = items.value.concat(rawBatch)
        appendTimelineState(rawBatch, startIdx)
      }
      if (seq === loadSeq && !signal.aborted) {
        persistCurrentToCache(items.value.length >= total.value)
      }
    } catch (err: any) {
      if (err?.name !== 'AbortError') {
        // 忽略已取消请求
      }
    } finally {
      if (seq === loadSeq) {
        loadingMore.value = false
      }
    }
  }

  function shouldSkipSearchFetch(): boolean {
    if (props.mode !== 'search') return false
    if (props.aiLoading) return true
    return !props.searchQuery.trim() && !(props.authorHandle || '').trim()
  }

  function applyStreamSnapshot(nextItems: WorkItem[], nextTotal: number, nextDateRange: string,
    nextTimeline: TimelineBucket[]) {
    items.value = nextItems
    total.value = nextTotal
    dateRange.value = nextDateRange
    resetTimelineState(nextItems)
    if (nextTimeline.length > 0 && timelineBucketsMap.size === 0 && resolveTimelineMode(props.sortBy) === 'published') {
      timeline.value = nextTimeline
    }
  }

  async function runSilentRefresh(seq: number, ctrl: AbortController, wasLoadingMore: boolean, prevBoostTarget: number) {
    const baseParams = buildBaseParams()
    const desiredCount = Math.max(STREAM_FIRST_PAGE_SIZE, items.value.length)
    const stagedItems: WorkItem[] = []
    let fetchedTotal = 0
    let fetchedDateRange = ''
    let fetchedTimeline: TimelineBucket[] = []
    let offset = 0
    let succeeded = false
    try {
      while (offset < desiredCount) {
        const chunkLimit = Math.min(SILENT_SINGLE_BATCH_MAX, desiredCount - offset)
        const res = await api.works({ ...baseParams, offset, limit: chunkLimit }, ctrl.signal)
        if (seq !== loadSeq || ctrl.signal.aborted) return
        fetchedTotal = res.total
        if (offset === 0) { fetchedDateRange = res.date_range; fetchedTimeline = res.timeline }
        const batch = Array.isArray(res.items) ? res.items.map((x) => markRaw(x)) : []
        if (batch.length === 0) break
        stagedItems.push(...batch)
        offset += batch.length
        if (batch.length < chunkLimit || offset >= fetchedTotal) break
      }
      if (seq !== loadSeq || ctrl.signal.aborted) return
      succeeded = true
      if (!isStreamSnapshotEqual(items.value, total.value, stagedItems, fetchedTotal)) {
        applyStreamSnapshot(stagedItems, fetchedTotal, fetchedDateRange, fetchedTimeline)
      }
      persistCurrentToCache(stagedItems.length >= fetchedTotal)
    } catch (err: any) {
      if (err?.name === 'AbortError') return
    } finally {
      if (seq === loadSeq && !succeeded && !wasLoadingMore) loadingMore.value = false
    }
    if (seq !== loadSeq || ctrl.signal.aborted) return
    if (succeeded && (wasLoadingMore || (prevBoostTarget > items.value.length && items.value.length < currentTargetCap()))) {
      await continueLoadRemaining(seq, ctrl.signal)
    } else if (seq === loadSeq) {
      loadingMore.value = false
    }
  }

  async function loadStream(options?: LoadStreamOptions) {
    if (props.paused) return
    if (shouldSkipSearchFetch()) {
      cancelActiveRequests()
      lastLoadedKey = ''
      items.value = []
      timeline.value = []
      total.value = 0
      dateRange.value = ''
      elapsedMs.value = 0
      minTsSeen = null
      maxTsSeen = null
      timelineBucketsMap = new Map<string, TimelineBucket>()
      loading.value = false
      loadingMore.value = false
      return
    }
    const cacheKey = currentCacheKey()
    const isSilent = Boolean(options?.silent) && lastLoadedKey !== '' && cacheKey === lastLoadedKey
    evictStaleStreamCache(props.refreshTick)
    if (!isSilent) {
      const cached = touchStreamCache(cacheKey)
      if (cached && cached.refreshTick === props.refreshTick) {
        cancelActiveRequests()
        items.value = cached.items
        timeline.value = cached.timeline
        total.value = cached.total
        dateRange.value = cached.dateRange
        elapsedMs.value = cached.elapsedMs
        minTsSeen = cached.minTsSeen
        maxTsSeen = cached.maxTsSeen
        restoreTimelineMapFromBuckets(cached.timeline)
        lastLoadedKey = cacheKey
        loading.value = false
        loadingMore.value = false
        if (!cached.complete) {
          const seq = loadSeq
          const ctrl = new AbortController()
          activeAbort = ctrl
          await continueLoadRemaining(seq, ctrl.signal)
        }
        return
      }
    }

    const prevBoostTarget = isSilent ? boostTargetIndex : 0
    const wasLoadingMore = isSilent && loadingMore.value
    cancelActiveRequests()
    if (isSilent) boostTargetIndex = prevBoostTarget
    const seq = loadSeq
    const ctrl = new AbortController()
    activeAbort = ctrl
    if (isSilent) {
      await runSilentRefresh(seq, ctrl, wasLoadingMore, prevBoostTarget)
      return
    }

    if (cacheKey !== lastLoadedKey) {
      items.value = []
      total.value = 0
      timeline.value = []
      dateRange.value = ''
      minTsSeen = null
      maxTsSeen = null
      timelineBucketsMap = new Map<string, TimelineBucket>()
    }
    loading.value = true
    loadingMore.value = false
    const baseParams = buildBaseParams()
    try {
      const res = await api.works({ ...baseParams, offset: 0, limit: STREAM_FIRST_PAGE_SIZE }, ctrl.signal)
      if (seq !== loadSeq || ctrl.signal.aborted) return
      const firstRaw = res.items.map((x) => markRaw(x))
      lastLoadedKey = cacheKey
      elapsedMs.value = res.elapsed_ms
      applyStreamSnapshot(firstRaw, res.total, res.date_range, res.timeline)
      persistCurrentToCache(firstRaw.length >= res.total)
    } catch (err: any) {
      if (err?.name === 'AbortError') return
      throw err
    } finally {
      if (seq === loadSeq) loading.value = false
    }

    await continueLoadRemaining(seq, ctrl.signal)
  }

  watch(
    [() => props.mode, () => props.workKind, () => props.searchQuery, () => props.authorHandle, () => props.aiLoading],
    () => {
      void loadStream()
    },
  )

  watch(
    () => props.paused,
    (paused) => {
      if (paused) {
        if (items.value.length > 0) persistCurrentToCache(items.value.length >= total.value)
        cancelActiveRequests()
        loading.value = false
        loadingMore.value = false
      } else {
        void loadStream()
      }
    },
  )

  watch(
    [() => props.sortBy, () => props.mediaType, () => props.ratingLevel],
    () => {
      void loadStream()
    },
  )

  watch(
    () => props.refreshTick,
    () => {
      if (shouldSkipSearchFetch()) {
        void loadStream()
        return
      }
      const isCurrentKeyLoaded = lastLoadedKey !== '' && currentCacheKey() === lastLoadedKey
      void loadStream(isCurrentKeyLoaded ? { silent: true } : undefined)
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
      if (changed) triggerRef(items)
      // 同步缓存条目中的红心状态，并使收藏夹模式的缓存失效以防侧键切回看到已取消收藏项
      for (const [k, entry] of worksStreamLru.entries()) {
        if (k.startsWith('favorites|')) {
          worksStreamLru.delete(k)
          continue
        }
        for (const it of entry.items) {
          if (it.source === ev.source && it.work_id === ev.work_id) {
            it.is_favorite = ev.is_favorite
          }
        }
      }
    },
  )

  watch(
    () => lastTeenModeEvict.value?.seq,
    () => {
      const ev = lastTeenModeEvict.value
      if (!ev || ev.workIds.length === 0) return
      const idSet = new Set(ev.workIds)
      const next = items.value.filter((it) => !(idSet.has(it.id) && (!ev.source || it.source === ev.source)))
      if (next.length !== items.value.length) {
        const removed = items.value.length - next.length
        items.value = next
        total.value = Math.max(0, total.value - removed)
        dateRange.value = ''
        resetTimelineState(next)
      }
    },
  )

  const offMediaClear = onMediaClear(() => {
    cancelActiveRequests()
    lastLoadedKey = ''
    items.value = []
    timeline.value = []
    total.value = 0
    dateRange.value = ''
    elapsedMs.value = 0
    minTsSeen = null
    maxTsSeen = null
    timelineBucketsMap = new Map<string, TimelineBucket>()
    loadingMore.value = false
    loading.value = !props.paused && !shouldSkipSearchFetch()
  })

  onMounted(() => loadStream())
  onBeforeUnmount(() => {
    offMediaClear()
    if (items.value.length > 0) {
      persistCurrentToCache(items.value.length >= total.value)
    }
    cancelActiveRequests()
  })

  return { items, timeline, total, dateRange, elapsedMs, loading, loadingMore, photoCountInList, videoCountInList,
    boostToIndex }
}
