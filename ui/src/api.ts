import type { ThemeConfig } from './theme'
import type {
  AiFolderStats,
  AiModelDownloadState,
  AiModelPurgePayload,
  AiModelPurgeResponse,
  AiModelsCoverageResponse,
  AiPacingMode,
  AiRuntimeStatus,
  AiTaggingConfig,
  AiTaggingOptions,
  AiTagJobStatus,
  AppSettings,
  CacheStats,
  CdpHubStatus,
  ChromeProfileItem,
  CrawlTargetResultItem,
  CreatorItem,
  FavoriteFolderOption,
  HuntCandidateItem,
  HuntMessageItem,
  HuntPolicy,
  HuntSessionItem,
  NlTagSearchResponse,
  PluginItem,
  PluginReadiness,
  PluginStatus,
  PluginTargetRef,
  SearchSuggestionsResponse,
  SeriesAutoLinkJob,
  SeriesFolderSummary,
  SummaryCounts,
  TimelineBucket,
  TrashActionType,
  TrashItem,
  UpdateStatus,
  WorkDetail,
  WorkItem,
  WorkRatingLevel,
  WorkSeriesDetail,
} from './types'

export async function apiGet<T>(url: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(url, signal ? { signal } : undefined)
  if (!res.ok) {
    const err = await res.json().catch(() => ({ error: res.statusText }))
    throw new Error(err.error || `HTTP ${res.status}`)
  }
  return res.json()
}

export async function apiPost<T>(
  url: string,
  body: unknown = {},
  signalOrOpts?: AbortSignal | { signal?: AbortSignal; timeoutMs?: number },
): Promise<T> {
  const outer = signalOrOpts ? ('aborted' in signalOrOpts ? signalOrOpts : signalOrOpts.signal) : undefined
  const ms = signalOrOpts && !('aborted' in signalOrOpts) ? signalOrOpts.timeoutMs ?? 0 : 0
  const ctrl = Number.isFinite(ms) && ms > 0 ? new AbortController() : null
  const onAbort = () => ctrl?.abort()
  let timedOut = false, timer: ReturnType<typeof setTimeout> | null = null
  if (ctrl) {
    if (outer?.aborted) ctrl.abort()
    else { outer?.addEventListener('abort', onAbort, { once: true }); timer = setTimeout(() => { timedOut = true; ctrl.abort() }, ms) }
  }
  const signal = ctrl?.signal ?? outer
  try {
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      ...(signal ? { signal } : {}),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ error: res.statusText }))
      throw new Error(err.error || `HTTP ${res.status}`)
    }
    return res.json()
  } catch (err) {
    if (timedOut && !outer?.aborted) throw Object.assign(new Error('REQUEST_TIMEOUT'), { name: 'TimeoutError' })
    throw err
  } finally {
    if (timer !== null) clearTimeout(timer)
    if (ctrl) outer?.removeEventListener('abort', onAbort)
  }
}

export async function apiPut<T>(
  url: string,
  body: unknown = {},
  signal?: AbortSignal,
): Promise<T> {
  const res = await fetch(url, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    ...(signal ? { signal } : {}),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ error: res.statusText }))
    throw new Error(err.error || `HTTP ${res.status}`)
  }
  return res.json()
}

export async function apiPatch<T>(url: string, body: unknown = {}): Promise<T> {
  const res = await fetch(url, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ error: res.statusText }))
    throw new Error(err.error || `HTTP ${res.status}`)
  }
  return res.json()
}

export async function apiDelete<T>(url: string): Promise<T> {
  const res = await fetch(url, { method: 'DELETE' })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ error: res.statusText }))
    throw new Error(err.error || `HTTP ${res.status}`)
  }
  return res.json()
}

export interface BootstrapResponse {
  ws_url: string
  summary: SummaryCounts
  creators_tree: Record<string, CreatorItem[]>
  initial_gallery?: {
    sort_by: string
    total: number
    offset: number
    limit: number
    items: CreatorItem[]
  } | null
  from_snapshot?: boolean
  plugins: PluginItem[]
  plugins_dir: string
  settings: AppSettings
  cache_stats: CacheStats
  scan_state: Record<string, any>
  update_status?: UpdateStatus
}

export interface WorksStreamResponse {
  total: number
  offset: number
  limit: number
  items: WorkItem[]
  timeline: TimelineBucket[]
  date_range: string
  elapsed_ms: number
}

export interface GalleryResponse {
  total: number
  offset: number
  limit: number
  items: CreatorItem[]
}

export const api = {
  bootstrap: () => apiGet<BootstrapResponse>('/api/bootstrap'),
  overview: () =>
    apiGet<{ summary: SummaryCounts; creators_tree: Record<string, CreatorItem[]>; cache_stats: CacheStats }>(
      '/api/overview',
    ),
  overviewCacheStats: () =>
    apiGet<{ cache_stats: CacheStats }>('/api/overview?only=cache_stats'),
  gallery: (
    params: {
      offset?: number
      limit?: number
      search?: string
      sort_by?: string
      source?: string
      preview_limit?: number
    },
    signal?: AbortSignal,
  ) => {
    const q = new URLSearchParams()
    if (params.offset !== undefined) q.set('offset', String(params.offset))
    if (params.limit !== undefined) q.set('limit', String(params.limit))
    if (params.search) q.set('search', params.search)
    if (params.sort_by) q.set('sort_by', params.sort_by)
    if (params.source) q.set('source', params.source)
    if (params.preview_limit !== undefined) q.set('preview_limit', String(params.preview_limit))
    return apiGet<GalleryResponse>(`/api/gallery?${q.toString()}`, signal)
  },
  works: (
    params: {
      creator_id?: number | null
      favorites_only?: boolean
      source?: string
      media_type?: string
      query?: string
      author_handle?: string
      sort_by?: string
      rating_level?: WorkRatingLevel | string
      work_kind?: 'all' | 'works' | 'galleries'
      has_faces?: boolean
      offset?: number
      limit?: number
    },
    signal?: AbortSignal,
  ) => {
    const q = new URLSearchParams()
    if (params.creator_id) q.set('creator_id', String(params.creator_id))
    if (params.favorites_only) q.set('favorites_only', '1')
    if (params.source) q.set('source', params.source)
    if (params.media_type && params.media_type !== 'all') q.set('media_type', params.media_type)
    if (params.query) q.set('query', params.query)
    if (params.author_handle) q.set('author_handle', params.author_handle)
    if (params.sort_by) q.set('sort_by', params.sort_by)
    if (params.rating_level) q.set('rating_level', params.rating_level)
    if (params.work_kind && params.work_kind !== 'all') q.set('work_kind', params.work_kind)
    if (params.has_faces) q.set('has_faces', 'true')
    if (params.offset !== undefined) q.set('offset', String(params.offset))
    if (params.limit !== undefined) q.set('limit', String(params.limit))
    return apiGet<WorksStreamResponse>(`/api/works?${q.toString()}`, signal)
  },
  seriesAutoLink: (source: string, creatorId: number, mode: 'incremental' | 'full' = 'incremental') =>
    apiPost<{ ok: boolean } & SeriesAutoLinkJob>('/api/series/auto-link', {
      source,
      creator_id: creatorId,
      mode,
    }),
  seriesAutoLinkActive: (source: string, creatorId: number) =>
    apiGet<{ ok: boolean; job: SeriesAutoLinkJob | null }>(
      `/api/series/auto-link?source=${encodeURIComponent(source)}&creator_id=${creatorId}`,
    ),
  seriesAutoLinkCancel: (jobId: string, source: string) =>
    apiPost<{ ok: boolean } & SeriesAutoLinkJob>(
      `/api/series/auto-link/${encodeURIComponent(jobId)}/cancel`,
      { source },
    ),
  listFolderSeries: (source: string, creatorId: number) =>
    apiGet<{ ok: boolean; items: SeriesFolderSummary[] }>(
      `/api/series?source=${encodeURIComponent(source)}&creator_id=${creatorId}`,
    ),
  seriesDetail: (seriesId: number, source: string) =>
    apiGet<WorkSeriesDetail>(`/api/series/${seriesId}?source=${encodeURIComponent(source)}`),
  createSeries: (source: string, creatorId: number, workIds: number[], title?: string) =>
    apiPost<{ ok: boolean; series_id: number }>('/api/series', {
      source,
      creator_id: creatorId,
      work_ids: workIds,
      ...(title ? { title } : {}),
    }),
  patchSeries: (
    seriesId: number,
    source: string,
    patch: {
      title?: string
      ordered_work_ids?: number[]
      add_work_ids?: number[]
      remove_work_id?: number
      record_exclusions?: boolean
    },
  ) =>
    apiPatch<{ ok: boolean; series_id: number; dissolved?: boolean }>(`/api/series/${seriesId}`, {
      source,
      ...patch,
    }),
  dissolveSeries: (seriesId: number, source: string, recordExclusions = true) =>
    apiDelete<{ ok: boolean }>(
      `/api/series/${seriesId}?source=${encodeURIComponent(source)}&record_exclusions=${
        recordExclusions ? '1' : '0'
      }`,
    ),
  toggleSeriesFavorite: (seriesId: number, source: string, desired?: boolean) =>
    apiPost<{
      ok: boolean
      is_favorite: number | boolean
      favorite_count?: number
      work_ids?: number[]
      external_work_ids?: string[]
    }>(`/api/series/${seriesId}/favorite`, {
      source,
      ...(desired !== undefined ? { is_favorite: desired } : {}),
    }),
  workDetail: (id: number, source?: string) =>
    apiGet<WorkDetail>(`/api/works/${id}${source ? `?source=${encodeURIComponent(source)}` : ''}`),
  toggleFavorite: (id: number, desired?: boolean, source?: string) =>
    apiPost<{
      id: number
      source: string
      work_id: string
      is_favorite: boolean
      favorited_at: number
      favorite_count: number
    }>(`/api/works/${id}/favorite`, {
      ...(desired !== undefined ? { is_favorite: desired } : {}),
      ...(source ? { source } : {}),
    }),
  onlineUnfavorite: (
    id: number,
    payload: { source?: string; actions?: string[]; also_delete_local?: boolean },
  ) =>
    apiPost<{
      ok: boolean
      id: number
      source: string
      work_id: string
      results: Record<string, string>
      queued?: boolean
      message: string
      deleted_local: boolean
      removed_disk_files: number
    }>(`/api/works/${id}/online-unfavorite`, payload),
  batchOnlineUnfavorite: (
    ids: number[],
    source: string,
    payload: {
      actions?: string[]
      also_delete_local?: boolean
      throttle_sec?: number
      series_ids?: number[]
    } = {},
  ) =>
    apiPost<{
      ok: boolean
      partial: boolean
      source: string
      succeeded: Array<{
        id: number
        work_id: string
        results: Record<string, string>
        queued?: boolean
        deleted_local: boolean
        removed_disk_files: number
      }>
      failed: Array<{ id: number; work_id?: string; error: string }>
      deleted_work_ids: number[]
      removed_disk_files: number
      aborted_early: boolean
    }>('/api/works/batch-online-unfavorite', {
      ids,
      source,
      also_delete_local: payload.also_delete_local ?? true,
      ...(payload.actions ? { actions: payload.actions } : {}),
      ...(payload.throttle_sec !== undefined ? { throttle_sec: payload.throttle_sec } : {}),
      ...(payload.series_ids?.length ? { series_ids: payload.series_ids } : {}),
    }),
  blacklistWorks: (
    ids: number[],
    source: string,
    deleteFiles = true,
    reason = '',
    seriesIds?: number[],
  ) =>
    apiPost<{
      ok: boolean
      source: string
      blacklisted_count?: number
      deleted_work_ids: number[]
      removed_disk_files?: number
    }>('/api/works/blacklist', {
      ids,
      source,
      delete_files: deleteFiles,
      ...(reason ? { reason } : {}),
      ...(seriesIds?.length ? { series_ids: seriesIds } : {}),
    }),
  deleteWork: (id: number, deleteFiles = true, source?: string) =>
    apiDelete<{ deleted_work_id: number; removed_disk_files: number }>(
      `/api/works/${id}?delete_files=${deleteFiles ? '1' : '0'}${
        source ? `&source=${encodeURIComponent(source)}` : ''
      }`,
    ),
  listFavoriteFolders: (pluginId: string) =>
    apiGet<{ ok: boolean; source: string; folders: FavoriteFolderOption[] }>(
      `/api/plugins/${encodeURIComponent(pluginId)}/favorite-folders`,
    ),
  moveFavoriteWorks: (
    ids: number[],
    source: string,
    targetFolderId: string,
    throttleSec?: number,
    seriesIds: number[] = [],
  ) =>
    apiPost<{
      ok: boolean
      partial: boolean
      source: string
      target_folder: { folder_id: string; name: string; creator_id: number | null }
      moved: Array<{
        id: number
        work_id: string
        from_creator_id: number
        to_creator_id: number
        merged_into_work_id?: number | null
        moved_files: number
        queued: boolean
        message: string
      }>
      skipped: Array<{ id: number; work_id?: string; reason: string }>
      failed: Array<{ id: number; work_id?: string; error: string }>
      moved_count: number
      queued_count: number
      aborted_early: boolean
    }>('/api/works/move-favorite', {
      ids,
      source,
      target_folder_id: targetFolderId,
      ...(seriesIds.length ? { series_ids: seriesIds } : {}),
      ...(throttleSec !== undefined ? { throttle_sec: throttleSec } : {}),
    }),
  getTrash: (
    params: {
      source?: string
      action_type?: 'all' | TrashActionType
      offset?: number
      limit?: number
    } = {},
    signal?: AbortSignal,
  ) => {
    const qs = new URLSearchParams()
    if (params.source) qs.set('source', params.source)
    if (params.action_type && params.action_type !== 'all') qs.set('action_type', params.action_type)
    if (params.offset !== undefined) qs.set('offset', String(params.offset))
    if (params.limit !== undefined) qs.set('limit', String(params.limit))
    return apiGet<{
      total: number
      offset: number
      limit: number
      items: TrashItem[]
      trash_count: number
    }>(`/api/trash?${qs.toString()}`, signal)
  },
  moveToTrash: (payload: {
    action_type: TrashActionType
    items?: Array<{ id: number; source: string; series_id?: number }>
    ids?: number[]
    source?: string
    actions?: string[]
    reason?: string
  }) =>
    apiPost<{
      ok: boolean
      action_type: TrashActionType
      trashed_work_ids: number[]
      trashed_items: Array<{ id: number; source: string }>
      trashed_count: number
      trash_count: number
    }>('/api/trash', payload),
  restoreTrash: (items: Array<{ id: number; source: string }>) =>
    apiPost<{
      ok: boolean
      restored_work_ids: number[]
      restored_items: Array<{ id: number; source: string }>
      restored_count: number
      trash_count: number
    }>('/api/trash/restore', { items }),
  purgeTrash: (items: Array<{ id: number; source: string }>, forceLocal = false) =>
    apiPost<{
      ok: boolean
      purged_work_ids: number[]
      purged_count: number
      removed_disk_files: number
      failed: Array<{ id: number; source: string; work_id: string; error: string }>
      trash_count: number
    }>('/api/trash/purge', { items, force_local: forceLocal }),
  emptyTrash: (forceLocal = false) =>
    apiPost<{
      ok: boolean
      purged_work_ids: number[]
      purged_count: number
      removed_disk_files: number
      failed: Array<{ id: number; source: string; work_id: string; error: string }>
      trash_count: number
    }>('/api/trash/empty', { force_local: forceLocal }),
  creatorDetail: (id: number, source?: string, signal?: AbortSignal) =>
    apiGet<CreatorItem>(
      `/api/creators/${id}${source ? `?source=${encodeURIComponent(source)}` : ''}`,
      signal,
    ),
  searchSuggest: (q: string, limit = 10) =>
    apiGet<SearchSuggestionsResponse>(
      `/api/search/suggest?q=${encodeURIComponent(q)}&limit=${limit}`,
    ),
  nlTagSearch: (
    query: string,
    opts?: { source?: string; model?: string; reasoning_effort?: string; signal?: AbortSignal },
  ) =>
    apiPost<NlTagSearchResponse>(
      '/api/search/nl-tags',
      {
        query,
        ...(opts?.source ? { source: opts.source } : {}),
        ...(opts?.model ? { model: opts.model } : {}),
        ...(opts?.reasoning_effort ? { reasoning_effort: opts.reasoning_effort } : {}),
      },
      { ...(opts?.signal ? { signal: opts.signal } : {}), timeoutMs: 95_000 },
    ),
  getSettings: () => apiGet<AppSettings>('/api/settings'),
  saveSettings: (patch: Record<string, any>) => apiPost<AppSettings>('/api/settings', patch),
  resetSettings: () => apiPost<{ ok: boolean; settings: AppSettings }>('/api/settings/reset'),
  getTheme: () => apiGet<ThemeConfig>('/api/theme'),
  saveTheme: (cfg: ThemeConfig) => apiPut<ThemeConfig>('/api/theme', cfg),
  resetTheme: () => apiPost<{ ok: boolean; theme: ThemeConfig }>('/api/theme/reset'),
  scanLibrary: () => apiPost<{ ok: boolean }>('/api/library/scan'),
  clearCache: () =>
    apiPost<{ removed_files: number; freed_mb: number; cache_stats: CacheStats }>('/api/cache/clear'),
  updateStatus: () => apiGet<UpdateStatus>('/api/update/status'),
  checkUpdate: () => apiPost<UpdateStatus>('/api/update/check'),
  applyUpdate: () => apiPost<{ ok: boolean; branch?: string; error?: string }>('/api/update/apply'),
  plugins: () => apiGet<{ plugins: PluginItem[] }>('/api/plugins'),
  probeChrome: (addr?: string) =>
    apiPost<{
      ok: boolean
      env: { ready: boolean; addr: string; mode: string; browser?: string }
    }>('/api/plugins/probe-chrome', addr ? { addr } : {}),
  chromeProfiles: (addr?: string) =>
    apiGet<{
      ok: boolean
      user_data_dir: string
      profiles: ChromeProfileItem[]
    }>(
      addr
        ? `/api/plugins/chrome-profiles?addr=${encodeURIComponent(addr)}`
        : '/api/plugins/chrome-profiles',
    ),
  cdpHubStatus: (signal?: AbortSignal) =>
    apiGet<{ ok: boolean; status: CdpHubStatus }>('/api/plugins/cdp-status', signal),
  disconnectCdpHub: (addr?: string) =>
    apiPost<{ ok: boolean; disconnected: number; status: CdpHubStatus }>(
      '/api/plugins/cdp-disconnect',
      addr ? { addr } : {},
    ),
  savePluginConfig: (pluginId: string, patch: Record<string, any>) =>
    apiPost<{ ok: boolean; plugin: PluginItem }>(`/api/plugins/${pluginId}/config`, patch),
  startPlugin: (pluginId: string, body: { mode?: string; single_creator?: string } = {}) =>
    apiPost<{ ok: boolean; already_running?: boolean; status?: PluginStatus }>(`/api/plugins/${pluginId}/start`, body),
  stopPlugin: (pluginId: string, body?: { clear_queue?: boolean }) =>
    apiPost<{ ok: boolean; status?: PluginStatus }>(
      `/api/plugins/${pluginId}/stop`,
      body ?? { clear_queue: true },
    ),
  crawlPluginTarget: (
    pluginId: string,
    body: {
      target_ref?: PluginTargetRef
      targets?: PluginTargetRef[]
      mode?: 'update' | 'traverse'
      trigger?: 'auto_add' | 'manual'
      max_pages?: number
    },
  ) =>
    apiPost<{
      ok: boolean
      plugin_id: string
      readiness: PluginReadiness
      results: CrawlTargetResultItem[]
      status: PluginStatus
    }>(`/api/plugins/${encodeURIComponent(pluginId)}/crawl-target`, body),
  removePluginQueueTask: (pluginId: string, taskId: string) =>
    apiDelete<{ ok: boolean; removed: boolean; task_id: string; status: PluginStatus }>(
      `/api/plugins/${encodeURIComponent(pluginId)}/queue/${encodeURIComponent(taskId)}`,
    ),
  clearPluginQueue: (pluginId: string) =>
    apiPost<{ ok: boolean; cleared: number; status: PluginStatus }>(
      `/api/plugins/${encodeURIComponent(pluginId)}/queue/clear`,
      {},
    ),
  syncPluginCookies: (pluginId: string) =>
    apiPost<{ ok: boolean; status_text: string; plugin: PluginItem }>(
      `/api/plugins/${pluginId}/sync-cookies`,
    ),
  syncPluginCollects: (pluginId: string) =>
    apiPost<{
      ok: boolean
      count: number
      collects: Array<{ id: string; name: string; total_number?: number; cover_url?: string }>
      status_text: string
      plugin: PluginItem
    }>(`/api/plugins/${pluginId}/sync-collects`),
  pluginTargetPreviews: (
    pluginId: string,
    body: { targets?: string[]; preview_limit?: number } = {},
  ) =>
    apiPost<{ ok: boolean; source: string; items: Record<string, CreatorItem> }>(
      `/api/plugins/${encodeURIComponent(pluginId)}/target-previews`,
      body,
    ),
  resolvePluginTargets: (pluginId: string, text: string, listKey?: string) =>
    apiPost<{
      ok: boolean
      targets: string[]
      resolved: Array<{ url?: string; sec_user_id?: string; [k: string]: any }>
      failed: Array<{ url?: string; raw?: string; reason: string; message: string }>
    }>(
      `/api/plugins/${encodeURIComponent(pluginId)}/resolve-targets`,
      listKey ? { text, list_key: listKey } : { text },
    ),
  runPluginAction: <T = Record<string, any>>(
    pluginId: string,
    action: string,
    body: {
      payload?: Record<string, unknown>
      config_override?: Record<string, unknown>
    } = {},
    signal?: AbortSignal,
  ) =>
    apiPost<{ ok: boolean; status: string; data: T }>(
      `/api/plugins/${encodeURIComponent(pluginId)}/actions/${encodeURIComponent(action)}`,
      body,
      signal,
    ),
  triggerPluginAction: (endpoint: string, method = 'POST', body: Record<string, any> = {}) => {
    const m = method.toUpperCase()
    if (m === 'GET') return apiGet<Record<string, any>>(endpoint)
    if (m === 'PATCH') return apiPatch<Record<string, any>>(endpoint, body)
    if (m === 'DELETE') return apiDelete<Record<string, any>>(endpoint)
    return apiPost<Record<string, any>>(endpoint, body)
  },
  hunterSessions: () => apiGet<{ sessions: HuntSessionItem[] }>('/api/plugins/hunter/sessions'),
  createHunterSession: (body: { title?: string; policy?: Partial<HuntPolicy> } = {}) =>
    apiPost<{ session: HuntSessionItem }>('/api/plugins/hunter/sessions', body),
  getHunterSession: (sessionId: string) =>
    apiGet<{ session: HuntSessionItem }>(`/api/plugins/hunter/sessions/${encodeURIComponent(sessionId)}`),
  updateHunterSession: (
    sessionId: string,
    patch: { title?: string; policy?: Partial<HuntPolicy> },
  ) =>
    apiPatch<{ session: HuntSessionItem }>(
      `/api/plugins/hunter/sessions/${encodeURIComponent(sessionId)}`,
      patch,
    ),
  deleteHunterSession: (sessionId: string) =>
    apiDelete<{ ok: boolean; deleted: boolean }>(
      `/api/plugins/hunter/sessions/${encodeURIComponent(sessionId)}`,
    ),
  hunterMessages: (sessionId: string, limit = 100) =>
    apiGet<{ messages: HuntMessageItem[] }>(
      `/api/plugins/hunter/sessions/${encodeURIComponent(sessionId)}/messages?limit=${limit}`,
    ),
  hunterChat: (sessionId: string, content: string) =>
    apiPost<{
      ok: boolean
      session: HuntSessionItem
      user_message: HuntMessageItem
      assistant_message: HuntMessageItem
      policy_diff: Record<string, any> | null
    }>(`/api/plugins/hunter/sessions/${encodeURIComponent(sessionId)}/chat`, { content }),
  hunterResults: (sessionId: string, decision?: string, limit = 200) => {
    const q = new URLSearchParams({ limit: String(limit) })
    if (decision) q.set('decision', decision)
    return apiGet<{ items: HuntCandidateItem[] }>(
      `/api/plugins/hunter/sessions/${encodeURIComponent(sessionId)}/results?${q.toString()}`,
    )
  },
  acceptHunterCandidate: (sessionId: string, candidateId: number, alsoFavorite = false) =>
    apiPost<{
      ok: boolean
      candidate: HuntCandidateItem
      session: HuntSessionItem
      work_row_id: number
    }>(
      `/api/plugins/hunter/sessions/${encodeURIComponent(sessionId)}/results/${candidateId}/accept`,
      { also_favorite: alsoFavorite },
    ),
  rejectHunterCandidate: (sessionId: string, candidateId: number) =>
    apiPost<{
      ok: boolean
      candidate: HuntCandidateItem
      session: HuntSessionItem
      removed_file: boolean
    }>(
      `/api/plugins/hunter/sessions/${encodeURIComponent(sessionId)}/results/${candidateId}/reject`,
    ),
  startHunterSession: (sessionId: string) =>
    apiPost<{ ok: boolean; status?: Record<string, any> }>(
      `/api/plugins/hunter/sessions/${encodeURIComponent(sessionId)}/start`,
    ),
  pauseHunterSession: (sessionId: string) =>
    apiPost<{ ok: boolean; paused?: boolean; status?: Record<string, any> }>(
      `/api/plugins/hunter/sessions/${encodeURIComponent(sessionId)}/pause`,
    ),
  stopHunterSession: (sessionId: string) =>
    apiPost<{ ok: boolean; status?: Record<string, any> }>(
      `/api/plugins/hunter/sessions/${encodeURIComponent(sessionId)}/stop`,
    ),
  systemOpen: (action: 'url' | 'folder' | 'select_file' | 'plugins_dir', target = '') =>
    apiPost<{ ok: boolean }>('/api/system/open', { action, target }),
  openNewWindow: () => apiPost<{ ok: boolean }>('/api/window/new'),

  // ==================== 本地 AI 自动打标 ====================
  aiTagRuntime: (signal?: AbortSignal) => apiGet<AiRuntimeStatus>('/api/ai-tag/runtime', signal),
  aiTagModelsCoverage: (signal?: AbortSignal) =>
    apiGet<AiModelsCoverageResponse>('/api/ai-tag/models/coverage', signal),
  aiTagPurgeModelData: (payload: AiModelPurgePayload) =>
    apiPost<AiModelPurgeResponse>('/api/ai-tag/models/purge', payload),
  aiTagDownloadModel: (modelId: string, force = false) =>
    apiPost<{ ok: boolean; download: AiModelDownloadState }>('/api/ai-tag/models/download', {
      model_id: modelId,
      force,
    }),
  aiTagCancelModelDownload: (modelId: string) =>
    apiPost<{ ok: boolean; model_id: string }>('/api/ai-tag/models/download/cancel', {
      model_id: modelId,
    }),
  aiTagSwitchModels: (payload: {
    active_wd_model?: string
    active_face_model?: string
    pacing_mode?: AiPacingMode
    fp16_enabled?: boolean
    questionable_as_r18?: boolean
  }) =>
    apiPost<{ ok: boolean; config: AiTaggingConfig }>(
      '/api/ai-tag/models/switch',
      payload,
    ),
  aiTagFolderStats: (source: string, creatorId: number, signal?: AbortSignal) =>
    apiGet<AiFolderStats>(
      `/api/ai-tag/folder-stats?source=${encodeURIComponent(source)}&creator_id=${creatorId}`,
      signal,
    ),
  aiTagStartJob: (body: AiTaggingOptions & { source: string; creator_id: number }) =>
    apiPost<{ ok: boolean; job: AiTagJobStatus }>('/api/ai-tag/jobs', body),
  aiTagRestoreJobs: (source?: string, creatorId?: number) => {
    const q = new URLSearchParams()
    q.set('restore', '1')
    if (source) q.set('source', source)
    if (creatorId) q.set('creator_id', String(creatorId))
    return apiGet<{
      active_jobs: AiTagJobStatus[]
      recent_jobs: AiTagJobStatus[]
      total_tracked: number
    }>(`/api/ai-tag/jobs?${q.toString()}`)
  },
  aiTagListJobs: (params: { source?: string; creator_id?: number; limit?: number } = {}) => {
    const q = new URLSearchParams()
    if (params.source) q.set('source', params.source)
    if (params.creator_id) q.set('creator_id', String(params.creator_id))
    if (params.limit) q.set('limit', String(params.limit))
    return apiGet<{ jobs: AiTagJobStatus[] }>(`/api/ai-tag/jobs?${q.toString()}`)
  },
  aiTagCancelJob: (jobId: string) =>
    apiPost<{ ok: boolean; job: AiTagJobStatus }>(
      `/api/ai-tag/jobs/${encodeURIComponent(jobId)}/cancel`,
    ),
  aiTagClear: (source: string, creatorId: number, workIds?: number[]) =>
    apiPost<{
      ok: boolean
      source: string
      creator_id: number
      cleared_work_ids: number[]
      cleared_work_count: number
    }>('/api/ai-tag/clear', {
      source,
      creator_id: creatorId,
      ...(workIds && workIds.length > 0 ? { work_ids: workIds } : {}),
    }),
  aiTagApplyThresholds: (body: {
    general?: number
    character?: number
    tag_thresholds?: { general?: number; character?: number }
    refresh_fts?: boolean
  }) =>
    apiPost<{
      ok: boolean
      tag_thresholds: { general: number; character: number; [key: string]: number }
      fts_refresh_scheduled: boolean
    }>('/api/ai-tag/thresholds/apply', body),
  aiTagSetRating: (body: {
    source: string
    work_id: number
    rating_level: WorkRatingLevel
    locked?: boolean
  }) =>
    apiPost<{
      ok: boolean
      source: string
      work_id: number
      rating_level: WorkRatingLevel
      rating_locked: boolean
      updated_at: number
    }>('/api/ai-tag/rating', body),
}

export function thumbUrl(workRowId: number, mediaIndex = 0, height = 420, source?: string): string {
  return `/api/thumb/${workRowId}/${mediaIndex}?h=${height}${
    source ? `&source=${encodeURIComponent(source)}` : ''
  }`
}

export function mediaUrl(workRowId: number, mediaIndex = 0, source?: string): string {
  return `/api/media/${workRowId}/${mediaIndex}${
    source ? `?source=${encodeURIComponent(source)}` : ''
  }`
}

export function audioUrl(workRowId: number, source?: string): string {
  return `/api/audio/${workRowId}${source ? `?source=${encodeURIComponent(source)}` : ''}`
}

export function avatarUrl(creatorId: number, source?: string): string {
  return `/api/avatar/${creatorId}${source ? `?source=${encodeURIComponent(source)}` : ''}`
}

export function hunterStagingUrl(sessionId: string, candidateId: number): string {
  return `/api/plugins/hunter/staging/${encodeURIComponent(sessionId)}/${candidateId}`
}

export function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let val = bytes
  let idx = 0
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024
    idx++
  }
  return `${val.toFixed(idx >= 2 ? 2 : 1)} ${units[idx]}`
}

export function formatNumber(n: number | undefined | null): string {
  return Number(n || 0).toLocaleString('zh-CN')
}

export function formatDuration(ms: number | undefined | null): string {
  if (!ms || ms <= 0) return '0:00'
  const totalSec = Math.max(1, Math.round(ms / 1000))
  const m = Math.floor(totalSec / 60)
  const s = totalSec % 60
  return `${m}:${String(s).padStart(2, '0')}`
}

export function formatDateTime(unixSec: number | undefined | null): string {
  if (!unixSec || unixSec <= 0) return ''
  const d = new Date(unixSec * 1000)
  const y = d.getFullYear()
  const mo = d.getMonth() + 1
  const day = d.getDate()
  const hh = String(d.getHours()).padStart(2, '0')
  const mm = String(d.getMinutes()).padStart(2, '0')
  return `${y}年${mo}月${day}日 ${hh}:${mm}`
}

export function formatRelativeSync(unixSec: number | undefined | null): string {
  if (!unixSec || unixSec <= 0) return '本地存量收录'
  const diff = Math.max(0, Math.floor(Date.now() / 1000) - unixSec)
  if (diff < 60) return '刚刚同步'
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前同步`
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前同步`
  const d = new Date(unixSec * 1000)
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} 同步`
}

export function formatRelativeUpdate(unixSec: number | undefined | null): string {
  if (!unixSec || unixSec <= 0) return ''
  const diff = Math.max(0, Math.floor(Date.now() / 1000) - unixSec)
  if (diff < 3600) return `${Math.max(1, Math.floor(diff / 60))} 分钟前更新`
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前更新`
  if (diff < 86400 * 7) return `${Math.floor(diff / 86400)} 天前更新`
  const d = new Date(unixSec * 1000)
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} 更新`
}

export function postHostMessage(msg: string): boolean {
  if (window.chrome?.webview?.postMessage) {
    window.chrome.webview.postMessage(msg)
    return true
  }
  return false
}
