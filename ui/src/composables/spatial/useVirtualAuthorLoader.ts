// @role: 无本地文件夹原作者虚拟文件夹分页作品加载器（带中止、代际校验与时间轴）
import { computed, markRaw, onBeforeUnmount, ref, shallowRef, triggerRef, watch } from 'vue'
import { api } from '../../api'
import type { ArtistMediaFilter, CreatorItem, FavoriteSyncEvent, TimelineBucket, WorkItem, WorkRatingLevel } from '../../types'
import { normalizeWorkRatingFilter } from '../../utils/ratingOptions'
import { ARTIST_FIRST_PAGE_SIZE, ARTIST_MAX_FOLDER_ITEMS, ARTIST_NEXT_PAGE_SIZE } from '../useArtistBatchedLoader'
import { buildBucketForWork, resolveTimelineMode } from '../timelineBuckets'

export interface VirtualAuthorLoaderProps {
  source: string
  authorHandle: string
  authorLabel?: string
  sortBy: string
  mediaType: ArtistMediaFilter
  ratingLevel?: WorkRatingLevel | ''
  refreshTick: number
  favoriteSync?: FavoriteSyncEvent | null
}

function buildApiMediaType(mediaType: ArtistMediaFilter): string {
  return mediaType && mediaType !== 'all' ? mediaType : 'all'
}

export function useVirtualAuthorLoader(props: VirtualAuthorLoaderProps) {
  const items = shallowRef<WorkItem[]>([])
  const timeline = shallowRef<TimelineBucket[]>([])
  const total = ref(0)
  const loading = ref(false)
  const loadingMore = ref(false)
  const loadError = ref(false)

  let loadSeq = 0
  let activeAbort: AbortController | null = null
  let timelineMap = new Map<string, TimelineBucket>()

  const effectiveSortBy = computed(() => props.sortBy || 'published_desc')
  const effectiveMediaType = computed<ArtistMediaFilter>(() => props.mediaType || 'all')

  const syntheticCreator = computed<CreatorItem>(() => {
    const handle = props.authorHandle.replace(/^@+/, '').trim()
    const first = items.value[0]
    const label = (props.authorLabel || '').trim() || first?.author_name || handle
    let photoCount = 0
    let videoCount = 0
    let mediaCount = 0
    for (const it of items.value) {
      mediaCount += it.media_count || 1
      if (it.has_video) videoCount++
      else photoCount++
    }
    return {
      id: 0,
      source: props.source,
      handle,
      display_name: label,
      avatar_url: '',
      avatar_rel_path: '',
      work_count: total.value || items.value.length,
      media_count: mediaCount,
      photo_count: photoCount,
      video_count: videoCount,
      total_bytes: 0,
      library_root: '',
      folder_rel_path: '',
      updated_at: 0,
      has_folder: false,
      is_virtual: true,
      folder_role: 'unlinked',
      folder_role_label: '',
      in_target_list: false,
      can_link_to_config: false,
    }
  })

  function cancelPending(): void {
    loadSeq++
    if (activeAbort) {
      activeAbort.abort()
      activeAbort = null
    }
  }

  function rebuildTimeline(list: WorkItem[]): void {
    const mode = resolveTimelineMode(effectiveSortBy.value)
    const pageStep = Math.max(10, Math.ceil(Math.max(list.length, total.value) / 24))
    const nextMap = new Map<string, TimelineBucket>()
    const nextBuckets: TimelineBucket[] = []
    for (let i = 0; i < list.length; i++) {
      const b = buildBucketForWork(list[i], i, mode, pageStep)
      if (!b) continue
      const existing = nextMap.get(b.key)
      if (existing) {
        existing.count += 1
      } else {
        nextMap.set(b.key, b)
        nextBuckets.push(b)
      }
    }
    timelineMap = nextMap
    timeline.value = nextBuckets
  }

  function appendTimeline(list: WorkItem[], startIndex: number): void {
    const mode = resolveTimelineMode(effectiveSortBy.value)
    const pageStep = Math.max(10, Math.ceil(Math.max(list.length, total.value) / 24))
    const added: TimelineBucket[] = []
    for (let i = startIndex; i < list.length; i++) {
      const b = buildBucketForWork(list[i], i, mode, pageStep)
      if (!b) continue
      const existing = timelineMap.get(b.key)
      if (existing) existing.count += 1
      else {
        timelineMap.set(b.key, b)
        added.push(b)
      }
    }
    if (added.length > 0) timeline.value = [...timeline.value, ...added]
  }

  async function loadPage(offset: number, limit: number, seq: number, signal: AbortSignal): Promise<boolean> {
    const handle = props.authorHandle.replace(/^@+/, '').trim()
    const rating = normalizeWorkRatingFilter(props.ratingLevel)
    const res = await api.works(
      {
        source: props.source,
        author_handle: handle,
        sort_by: effectiveSortBy.value,
        media_type: buildApiMediaType(effectiveMediaType.value),
        rating_level: rating || undefined,
        offset,
        limit,
      },
      signal,
    )
    if (seq !== loadSeq || signal.aborted) return false
    const batch = (res.items || []).map((x) => markRaw(x))
    total.value = Math.min(res.total || 0, ARTIST_MAX_FOLDER_ITEMS)
    if (offset === 0) {
      items.value = batch
      rebuildTimeline(batch)
    } else if (batch.length > 0) {
      const startIdx = items.value.length
      items.value = [...items.value, ...batch]
      appendTimeline(items.value, startIdx)
    }
    triggerRef(items)
    return batch.length > 0
  }

  async function reload(): Promise<void> {
    cancelPending()
    const handle = props.authorHandle.replace(/^@+/, '').trim()
    if (!props.source || !handle) {
      items.value = []
      timeline.value = []
      total.value = 0
      loading.value = false
      loadingMore.value = false
      loadError.value = false
      return
    }
    const seq = loadSeq
    const ac = new AbortController()
    activeAbort = ac
    loading.value = true
    loadingMore.value = false
    loadError.value = false
    try {
      await loadPage(0, ARTIST_FIRST_PAGE_SIZE, seq, ac.signal)
    } catch (err: unknown) {
      if (seq !== loadSeq || ac.signal.aborted || (err as { name?: string })?.name === 'AbortError') return
      items.value = []
      timeline.value = []
      total.value = 0
      loadError.value = true
    } finally {
      if (seq === loadSeq) {
        loading.value = false
        if (activeAbort === ac) activeAbort = null
      }
    }
  }

  async function ensureLoadedUpTo(targetIndex: number): Promise<void> {
    if (loading.value || loadingMore.value) return
    const cap = Math.min(total.value, ARTIST_MAX_FOLDER_ITEMS)
    if (items.value.length >= cap || targetIndex < items.value.length) return
    const seq = loadSeq
    const ac = new AbortController()
    activeAbort = ac
    loadingMore.value = true
    try {
      while (items.value.length < Math.min(cap, targetIndex + ARTIST_NEXT_PAGE_SIZE)) {
        const progressed = await loadPage(items.value.length, ARTIST_NEXT_PAGE_SIZE, seq, ac.signal)
        if (!progressed || seq !== loadSeq || ac.signal.aborted) break
      }
    } catch (err: unknown) {
      if (seq === loadSeq && !ac.signal.aborted && (err as { name?: string })?.name !== 'AbortError') {
        loadError.value = items.value.length === 0
      }
    } finally {
      if (seq === loadSeq) {
        loadingMore.value = false
        if (activeAbort === ac) activeAbort = null
      }
    }
  }

  watch(
    () => [props.source, props.authorHandle, effectiveSortBy.value, effectiveMediaType.value, props.ratingLevel, props.refreshTick],
    () => { void reload() },
    { immediate: true },
  )

  watch(
    () => props.favoriteSync,
    (ev) => {
      if (!ev || ev.source !== props.source) return
      const idx = items.value.findIndex((it) => it.work_id === ev.work_id)
      if (idx >= 0) {
        items.value[idx] = markRaw({ ...items.value[idx], is_favorite: ev.is_favorite })
        triggerRef(items)
      }
    },
  )

  onBeforeUnmount(() => {
    cancelPending()
  })

  return {
    creator: syntheticCreator,
    items,
    timeline,
    total,
    loading,
    loadingMore,
    loadError,
    effectiveSortBy,
    effectiveMediaType,
    ensureLoadedUpTo,
    reload,
  }
}
