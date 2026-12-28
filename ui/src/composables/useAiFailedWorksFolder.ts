// @role: AI 打标失败作品虚拟文件夹加载、分页、来源筛选与收藏同步 Composable
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch, type Ref } from 'vue'
import { getAiLibraryFailedWorks } from '../api/aiLibraryTag'
import type { AiFailedWorkItem, FavoriteSyncEvent, WorkItem } from '../types'

const PAGE_SIZE = 80

function normalizeCoverType(raw?: string): WorkItem['cover_type'] {
  if (raw === 'video' || raw === 'gif') return raw
  return 'image'
}

export function failedItemToWorkItem(item: AiFailedWorkItem): WorkItem {
  const coverType = normalizeCoverType(item.cover_type)
  return {
    id: item.work_id,
    source: item.source,
    work_id: item.work_external_id || String(item.work_id),
    creator_id: item.creator_id,
    title: item.title || '',
    content_text: '',
    is_favorite: Boolean(item.is_favorite),
    published_at: Number(item.published_at || 0),
    crawled_at: Number(item.crawled_at || 0),
    media_count: Math.max(1, Number(item.media_count || 1)),
    has_video: Boolean(item.has_video || coverType === 'video'),
    cover_rel_path: item.cover_rel_path || '',
    cover_type: coverType,
    cover_width: Number(item.cover_width || 0),
    cover_height: Number(item.cover_height || 0),
    cover_duration_ms: Number(item.cover_duration_ms || 0),
    tags: [],
    author_handle: item.creator_handle || '',
    author_name: item.creator_name || '',
    creator_handle: item.creator_handle || '',
    creator_name: item.creator_name || '',
    like_count: 0,
    retweet_count: 0,
    view_count: 0,
    media_index: item.media_index || 0,
    rating_level: (item.rating_level || '') as WorkItem['rating_level'],
    ai_error_message: item.error_message,
    ai_failed_media_count: item.failed_media_count,
    ai_failed_at: item.failed_at,
  }
}

export interface UseAiFailedWorksFolderOptions {
  refreshTick: Ref<number>
  favoriteSync?: Ref<FavoriteSyncEvent | null | undefined>
}

export function useAiFailedWorksFolder(options: UseAiFailedWorksFolderOptions) {
  const items = shallowRef<AiFailedWorkItem[]>([])
  const total = ref(0)
  const hasMore = ref(false)
  const loading = ref(false)
  const loadingMore = ref(false)
  const loadError = ref('')
  const sourceFilter = ref<string>('all')
  const serverSources = ref<string[]>([])

  let reloadAbort: AbortController | null = null
  let loadMoreAbort: AbortController | null = null
  let reqGen = 0

  const availableSources = computed<string[]>(() => {
    if (serverSources.value.length > 0) return serverSources.value
    const seen = new Set<string>()
    const list: string[] = []
    for (const it of items.value) {
      const src = String(it.source || '').trim()
      if (src && !seen.has(src)) {
        seen.add(src)
        list.push(src)
      }
    }
    return list
  })

  const workItems = computed<WorkItem[]>(() => items.value.map(failedItemToWorkItem))

  const filteredWorkItems = computed<WorkItem[]>(() => workItems.value)

  function activeSourceParam(): string | undefined {
    return sourceFilter.value !== 'all' ? sourceFilter.value : undefined
  }

  function abortLoadMore() {
    loadMoreAbort?.abort()
    loadMoreAbort = null
    loadingMore.value = false
  }

  async function fetchWindow(targetCount: number, signal: AbortSignal, source?: string) {
    const collected: AiFailedWorkItem[] = []
    const seen = new Set<string>()
    let offset = 0
    let lastTotal = 0
    let lastHasMore = false
    let lastSources: string[] | undefined
    while (offset < targetCount) {
      const step = Math.min(200, Math.max(PAGE_SIZE, targetCount - offset))
      const res = await getAiLibraryFailedWorks(step, offset, signal, source)
      const batch = Array.isArray(res.items) ? res.items : []
      for (const it of batch) {
        const key = `${it.source}:${it.work_id}`
        if (!seen.has(key)) {
          seen.add(key)
          collected.push(it)
        }
      }
      lastTotal = Math.max(0, Number(res.total ?? collected.length))
      lastHasMore = Boolean(res.has_more)
      if (Array.isArray(res.available_sources)) lastSources = res.available_sources
      if (!lastHasMore || batch.length === 0) break
      offset += batch.length
    }
    return { items: collected, total: lastTotal, hasMore: lastHasMore, availableSources: lastSources }
  }

  async function reload(silent = false) {
    reloadAbort?.abort()
    abortLoadMore()
    const controller = new AbortController()
    reloadAbort = controller
    const gen = ++reqGen
    const targetCount = silent ? Math.max(PAGE_SIZE, items.value.length) : PAGE_SIZE
    const src = activeSourceParam()
    if (!silent || items.value.length === 0) loading.value = true
    loadError.value = ''
    try {
      const res = await fetchWindow(targetCount, controller.signal, src)
      if (gen !== reqGen) return
      items.value = res.items
      total.value = res.total
      hasMore.value = res.hasMore
      if (res.availableSources) serverSources.value = res.availableSources
      if (
        sourceFilter.value !== 'all' &&
        res.items.length === 0 &&
        res.total === 0 &&
        (!res.availableSources || !res.availableSources.includes(sourceFilter.value))
      ) {
        sourceFilter.value = 'all'
      }
    } catch (e: unknown) {
      const err = e as { name?: string; message?: string }
      if (err?.name === 'AbortError' || gen !== reqGen) return
      loadError.value = err?.message || '加载失败'
    } finally {
      if (reloadAbort === controller) reloadAbort = null
      if (gen === reqGen) loading.value = false
    }
  }

  async function loadMore() {
    if (loading.value || loadingMore.value || !hasMore.value) return
    loadMoreAbort?.abort()
    const controller = new AbortController()
    loadMoreAbort = controller
    const gen = reqGen
    loadingMore.value = true
    try {
      const res = await getAiLibraryFailedWorks(PAGE_SIZE, items.value.length, controller.signal, activeSourceParam())
      if (gen !== reqGen) return
      const next = Array.isArray(res.items) ? res.items : []
      const seen = new Set(items.value.map((x) => `${x.source}:${x.work_id}`))
      const merged = [...items.value, ...next.filter((x) => !seen.has(`${x.source}:${x.work_id}`))]
      items.value = merged
      total.value = Math.max(0, Number(res.total ?? merged.length))
      hasMore.value = Boolean(res.has_more)
      if (Array.isArray(res.available_sources)) serverSources.value = res.available_sources
    } catch (e: unknown) {
      const err = e as { name?: string; message?: string }
      if (err?.name === 'AbortError' || gen !== reqGen) return
      loadError.value = err?.message || '加载更多失败'
    } finally {
      if (loadMoreAbort === controller) loadMoreAbort = null
      if (gen === reqGen) loadingMore.value = false
    }
  }

  watch(sourceFilter, () => {
    void reload(false)
  })

  watch(options.refreshTick, () => {
    void reload(true)
  })

  if (options.favoriteSync) {
    watch(options.favoriteSync, (ev) => {
      if (!ev) return
      const idx = items.value.findIndex(
        (x) => x.source === ev.source && (x.work_external_id || String(x.work_id)) === ev.work_id,
      )
      if (idx < 0) return
      const cur = items.value[idx]
      if (Boolean(cur.is_favorite) === ev.is_favorite) return
      const next = items.value.slice()
      next[idx] = { ...cur, is_favorite: ev.is_favorite }
      items.value = next
    })
  }

  onMounted(() => {
    void reload(false)
  })

  onBeforeUnmount(() => {
    reqGen++
    reloadAbort?.abort()
    reloadAbort = null
    abortLoadMore()
  })

  return {
    items,
    total,
    hasMore,
    loading,
    loadingMore,
    loadError,
    sourceFilter,
    availableSources,
    workItems,
    filteredWorkItems,
    reload: () => reload(false),
    loadMore,
  }
}
