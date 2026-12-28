import { markRaw, readonly, ref, type Ref } from 'vue'
import type { ThemeConfig } from '../theme'
import { invalidateSeriesCache, invalidateWorkFolderCache } from './useWorkFolderLoader'
import {
  isRatingAllowedByFilter,
  notifyTeenModeEvictWorks,
  resolveEffectiveAllowedRatings,
} from './useWorksStreamLoader'
import { handleSeriesAutoLinkEvent } from './useSeriesAutoLink'
import {
  handleAiModelDownloadEvent,
  handleAiTagJobEvent,
  handleAiThresholdsFtsProgressEvent,
  handleWorkTagsUpdatedEvent,
} from './useAiTagging'
import { setAiTagLanguage } from './useAiTagPreferences'
import { handleWorkOnlineUpdatedEvent } from './detail/useWorkOnlineSync'
import { onFolderDeleted } from './useFolderDelete'
import { dispatchRealtimeTrashDetailInvalidation, emitTrashDetailInvalidation } from './spatial/useTrashDetailReturn'
import { emitLibraryDelta } from './libraryDeltaBus'
import type {
  AiLibraryTagJobState,
  AiRatingRecomputeState,
  AiRatingRecomputeStatus,
  AppSettings,
  CacheStats,
  CdpHubStatus,
  CreatorItem,
  DetailContext,
  GalleryViewCache,
  HuntCandidateItem,
  HuntChatDeltaEvent,
  HuntSessionItem,
  PluginItem,
  SummaryCounts,
  UpdateStatus,
} from '../types'

export interface UseRealtimeSyncOptions {
  plugins: Ref<PluginItem[]>
  scanning: Ref<boolean>
  summary: Ref<SummaryCounts>
  creatorsTree: Ref<Record<string, CreatorItem[]>>
  cacheStats: Ref<CacheStats>
  settings: Ref<AppSettings>
  detailContext: Ref<DetailContext | null>
  galleryCache: Ref<GalleryViewCache | null>
  updateStatus: Ref<UpdateStatus | null>
  cdpHubStatus?: Ref<CdpHubStatus | null>
  refreshTick: Ref<number>
  refreshOverview: () => Promise<void>
  scheduleRefreshOverview: (delayMs?: number, bumpTick?: boolean) => void
  syncFavoriteAcrossMemory: (source: string, workId: string, isFav: boolean) => void
  onPluginUpdated: (updated: PluginItem) => void
  onPluginsGlobalUpdated?: () => void
  onThemeChanged?: (theme: ThemeConfig, version?: number) => void
  onLeaveWorkFolder?: () => void
  onHuntSessionUpdated?: (session: HuntSessionItem, deletedSessionId?: string) => void
  onHuntMascotState?: (sessionId: string, state: string, detail?: Record<string, any>) => void
  onHuntChatDelta?: (payload: HuntChatDeltaEvent) => void
  onHuntCandidateAdded?: (sessionId: string, candidate: HuntCandidateItem) => void
  showToast: (msg: string) => void
}

function summarySignature(s: SummaryCounts | null | undefined): string {
  if (!s) return ''
  const dbs = (s.databases || [])
    .map((d) => `${d.source}:${d.work_count}:${d.media_count}`)
    .sort()
    .join(',')
  return `${s.creator_count}|${s.work_count}|${s.media_count}|${s.photo_count ?? 0}|${s.video_count ?? 0}|${s.favorite_count}|${s.trash_count ?? 0}|${dbs}`
}

function creatorsTreeSignature(t: Record<string, CreatorItem[]> | null | undefined): string {
  if (!t) return ''
  return Object.keys(t)
    .sort()
    .map((src) => {
      const list = t[src] || []
      const items = list
        .map(
          (c) =>
            `${c.id}:${c.work_count}:${c.media_count}:${c.updated_at}:${c.latest_published_at ?? 0}:${c.latest_crawled_at ?? 0}:${c.latest_updated_at ?? 0}:${c.display_name}:${c.avatar_rel_path}:${c.favcat ?? ''}`,
        )
        .join(';')
      return `${src}[${list.length}]=${items}`
    })
    .join('|')
}

export interface AiLibraryTagRealtimeEvent {
  type: 'ai_library_tag_progress' | 'ai_library_tag_done'
  job: AiLibraryTagJobState
  seq: number
}

const lastAiLibraryTagEvent = ref<AiLibraryTagRealtimeEvent | null>(null)
let aiLibraryTagEventSeq = 0

const aiCoverageSyncTickSource = ref(0)
const aiLibraryRunningProgressTickSource = ref(0)

export const aiCoverageSyncTick = readonly(aiCoverageSyncTickSource)
export const aiLibraryRunningProgressTick = readonly(aiLibraryRunningProgressTickSource)

const AI_OVERVIEW_THROTTLE_MS = 10_000

export function useAiLibraryRealtimeSignals() {
  return {
    lastAiLibraryTagEvent: readonly(lastAiLibraryTagEvent),
  }
}

const VALID_RECOMPUTE_STATUSES: ReadonlySet<AiRatingRecomputeStatus> = new Set([
  'idle',
  'running',
  'done',
  'cancelled',
  'failed',
])

const lastAiRatingRecomputeEventSource = ref<AiRatingRecomputeState | null>(null)

function normalizeAiRatingRecomputeState(raw: Record<string, any>): AiRatingRecomputeState {
  const status: AiRatingRecomputeStatus = VALID_RECOMPUTE_STATUSES.has(raw.status)
    ? raw.status
    : 'idle'
  const percent = Number(raw.percent)
  return {
    job_id: String(raw.job_id || ''),
    status,
    total_works: Number(raw.total_works) || 0,
    processed_works: Number(raw.processed_works) || 0,
    updated_works: Number(raw.updated_works) || 0,
    updated_media: Number(raw.updated_media) || 0,
    locked_skipped: Number(raw.locked_skipped) || 0,
    current_source: String(raw.current_source || ''),
    percent: Number.isFinite(percent) ? Math.max(0, Math.min(100, percent)) : 0,
    started_at: Number(raw.started_at) || 0,
    finished_at: Number(raw.finished_at) || 0,
    error: String(raw.error || ''),
  }
}

export function useAiRatingRecomputeSignals() {
  return {
    lastAiRatingRecomputeEvent: readonly(lastAiRatingRecomputeEventSource),
  }
}

export function useRealtimeSync(opts: UseRealtimeSyncOptions) {
  let ws: WebSocket | null = null
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null
  let disposed = false
  let lastAiOverviewRefreshAt = 0
  let aiOverviewThrottleTimer: ReturnType<typeof setTimeout> | null = null
  let aiLibraryLastSeenJobId = ''
  let aiLibraryLastSeenTagged = -1
  let aiLibraryLastSeenProcessedInRun = -1
  const aiFolderLastSeenCounts = new Map<string, number>()

  const unsubFolderDeleted = onFolderDeleted((ev) => {
    emitTrashDetailInvalidation({ kind: 'creator', creatorId: ev.creatorId, source: ev.source })
    const tree = opts.creatorsTree.value
    if (tree[ev.source]) tree[ev.source] = tree[ev.source].filter((c) => c.id !== ev.creatorId)
    if (opts.galleryCache.value) opts.galleryCache.value.creators = opts.galleryCache.value.creators.filter((c) => !(c.id === ev.creatorId && c.source === ev.source))
    if (typeof ev.trashCount === 'number') opts.summary.value.trash_count = ev.trashCount
    const ui = opts.settings.value.ui_state
    if (ui.active_view === 'artist' && ui.active_creator_id === ev.creatorId && ui.active_creator_source === ev.source) {
      if (opts.detailContext.value?.originView === 'artist') opts.detailContext.value = null
      ui.active_creator_id = null; ui.active_creator_source = ''
      opts.onLeaveWorkFolder?.()
    }
    opts.refreshTick.value += 1
    opts.scheduleRefreshOverview(120, false)
  })

  function clearAiOverviewThrottle() {
    if (aiOverviewThrottleTimer) { clearTimeout(aiOverviewThrottleTimer); aiOverviewThrottleTimer = null }
    lastAiOverviewRefreshAt = 0; aiLibraryLastSeenJobId = ''; aiLibraryLastSeenTagged = -1; aiLibraryLastSeenProcessedInRun = -1
    aiFolderLastSeenCounts.clear()
  }

  function isContentFilterActive(): boolean {
    return (
      resolveEffectiveAllowedRatings(
        opts.settings.value.preferences.teen_mode,
        opts.settings.value.preferences.content_filter_ratings,
      ) !== null
    )
  }

  function scheduleThrottledAiOverviewRefresh(delayMs = 600, bumpTick = false) {
    if (disposed) return
    const now = Date.now()
    const elapsed = now - lastAiOverviewRefreshAt
    if (lastAiOverviewRefreshAt === 0 || elapsed >= AI_OVERVIEW_THROTTLE_MS) {
      if (aiOverviewThrottleTimer) {
        clearTimeout(aiOverviewThrottleTimer)
        aiOverviewThrottleTimer = null
      }
      lastAiOverviewRefreshAt = now
      opts.scheduleRefreshOverview(delayMs, bumpTick)
      return
    }
    if (aiOverviewThrottleTimer) return
    const waitMs = Math.max(0, AI_OVERVIEW_THROTTLE_MS - elapsed)
    aiOverviewThrottleTimer = setTimeout(() => {
      aiOverviewThrottleTimer = null
      if (disposed) return
      lastAiOverviewRefreshAt = Date.now()
      opts.scheduleRefreshOverview(delayMs, bumpTick)
    }, waitMs)
  }

  function triggerAiTerminalSync(delayMs = 300, bumpTick = false) {
    if (aiOverviewThrottleTimer) {
      clearTimeout(aiOverviewThrottleTimer)
      aiOverviewThrottleTimer = null
    }
    lastAiOverviewRefreshAt = Date.now()
    opts.scheduleRefreshOverview(delayMs, bumpTick)
    aiCoverageSyncTickSource.value += 1
  }

  function connectWebSocket(wsUrl: string) {
    if (!wsUrl || disposed) return
    try {
      ws = new WebSocket(wsUrl)
      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(ev.data)
          if (msg.type === 'plugin_status') {
            if (typeof msg.instance_id === 'string' && msg.instance_id !== 'default') {
              return
            }
            const p = opts.plugins.value.find((x) => x.id === msg.plugin_id)
            if (p) {
              const prevVerificationRequired = Boolean(p.status.verification?.required)
              Object.assign(p.status, msg.data)
              if (msg.data && 'readiness' in msg.data) {
                p.readiness = msg.data.readiness
              }
              const nextVerificationRequired = Boolean(msg.data?.verification?.required)
              if (!prevVerificationRequired && nextVerificationRequired) {
                const pluginName =
                  p.manifest?.short_name || p.manifest?.name || msg.plugin_id || '插件'
                opts.showToast(
                  `「${pluginName}」遇到人机验证，请前往插件控制台完成验证后继续`,
                )
              }
            }
          } else if (msg.type === 'plugin_queue_halted') {
            const p = opts.plugins.value.find((x) => x.id === msg.plugin_id)
            const name = p?.manifest?.short_name || msg.plugin_id || '插件'
            const dropped = Number(msg.data?.dropped || 0)
            const reason = String(msg.data?.reason || '认证或浏览器连接异常')
            opts.showToast(
              dropped > 0
                ? `${name} 检测到${reason}，已自动清空后续 ${dropped} 个排队任务`
                : `${name}：${reason}`,
            )
          } else if (msg.type === 'plugin_log') {
            const p = opts.plugins.value.find((x) => x.id === msg.plugin_id)
            if (p) {
              p.logs.push(msg.data)
              if (p.logs.length > 1000) p.logs.splice(0, p.logs.length - 1000)
            }
          } else if (msg.type === 'scan_progress') {
            opts.scanning.value = Boolean(msg.data?.scanning)
          } else if (msg.type === 'scan_complete') {
            opts.scanning.value = false
            opts.refreshOverview()
            opts.showToast(
              `本地媒体库同步完成：${msg.data?.summary?.creator_count ?? 0} 位画师 / ${
                msg.data?.summary?.media_count ?? 0
              } 个文件`,
            )
          } else if (msg.type === 'library_delta' && msg.data) { emitLibraryDelta(msg.data)
          } else if (msg.type === 'library_updated' || msg.type === 'creator_updated') {
            opts.scheduleRefreshOverview()
          } else if (msg.type === 'favorite_toggled') {
            if (typeof msg.data?.favorite_count === 'number') {
              opts.summary.value.favorite_count = msg.data.favorite_count
            }
            if (msg.data?.source && msg.data?.work_id) {
              opts.syncFavoriteAcrossMemory(
                msg.data.source,
                String(msg.data.work_id),
                Boolean(msg.data.is_favorite),
              )
            }
          } else if (msg.type === 'work_deleted') {
            dispatchRealtimeTrashDetailInvalidation(msg.type, msg.data)
            const delId = Number(msg.data?.id || 0)
            const delSrc = String(msg.data?.source || '')
            if (delId > 0) invalidateWorkFolderCache(delId, delSrc || undefined)
            if (opts.detailContext.value && delId > 0) {
              const list = opts.detailContext.value.items
              const remaining = list.filter((x) => !(x.id === delId && (!delSrc || x.source === delSrc)))
              if (remaining.length !== list.length) {
                if (remaining.length === 0) {
                  opts.detailContext.value = null
                } else {
                  opts.detailContext.value = {
                    ...opts.detailContext.value,
                    items: markRaw(remaining),
                    currentIndex: Math.min(opts.detailContext.value.currentIndex, remaining.length - 1),
                  }
                }
              }
            }
            const ui = opts.settings.value.ui_state
            if (
              delId > 0 &&
              ui.active_view === 'work_folder' &&
              ui.active_work_id === delId &&
              (!delSrc || ui.active_work_source === delSrc)
            ) {
              opts.onLeaveWorkFolder?.()
            }
            if (opts.galleryCache.value && delId > 0) {
              for (const c of opts.galleryCache.value.creators) {
                if (c.preview_works) {
                  c.preview_works = c.preview_works.filter(
                    (w) => !(w.id === delId && (!delSrc || w.source === delSrc)),
                  )
                }
              }
            }
            opts.scheduleRefreshOverview(300)
          } else if (msg.type === 'trash_updated' && msg.data) {
            if (typeof msg.data.trash_count === 'number') opts.summary.value.trash_count = msg.data.trash_count
            dispatchRealtimeTrashDetailInvalidation(msg.type, msg.data)
            opts.refreshTick.value += 1
            opts.scheduleRefreshOverview(250, false)
          } else if (msg.type === 'work_moved' && msg.data) {
            const movedSrc = String(msg.data.source || '')
            const movedIds = Array.isArray(msg.data.work_ids)
              ? msg.data.work_ids.map((n: unknown) => Number(n)).filter((n: number) => n > 0)
              : []
            const fromIds = new Set<number>(
              Array.isArray(msg.data.from_creator_ids)
                ? msg.data.from_creator_ids.map((n: unknown) => Number(n)).filter((n: number) => n > 0)
                : [],
            )
            const movedSet = new Set<number>(movedIds)
            for (const wid of movedIds) {
              invalidateWorkFolderCache(wid, movedSrc || undefined)
            }
            const ui = opts.settings.value.ui_state
            if (
              movedSet.size > 0 &&
              opts.detailContext.value &&
              opts.detailContext.value.originView === 'artist' &&
              ui.active_creator_id &&
              fromIds.has(ui.active_creator_id)
            ) {
              const list = opts.detailContext.value.items
              const remaining = list.filter(
                (x) => !(movedSet.has(x.id) && (!movedSrc || x.source === movedSrc)),
              )
              if (remaining.length !== list.length) {
                if (remaining.length === 0) {
                  opts.detailContext.value = null
                } else {
                  opts.detailContext.value = {
                    ...opts.detailContext.value,
                    items: markRaw(remaining),
                    currentIndex: Math.min(opts.detailContext.value.currentIndex, remaining.length - 1),
                  }
                }
              }
            }
            opts.refreshTick.value += 1
            opts.scheduleRefreshOverview(250, false)
          } else if (
            (msg.type === 'series_autolink_progress' || msg.type === 'series_autolink_done') &&
            msg.data
          ) {
            handleSeriesAutoLinkEvent(msg.type, msg.data, opts.showToast)
          } else if (
            (msg.type === 'ai_tag_progress' || msg.type === 'ai_tag_done') &&
            msg.data
          ) {
            handleAiTagJobEvent(msg.type, msg.data, opts.showToast)
            const job = msg.data
            const jobId = String(job.job_id || '')
            const updatedWorks = Number(job.updated_works_count ?? job.processed_works ?? 0)
            const processedWorks = Number(job.processed_works ?? 0)
            const progressCount = Math.max(
              Number.isFinite(updatedWorks) ? updatedWorks : 0,
              Number.isFinite(processedWorks) ? processedWorks : 0,
            )
            if (msg.type === 'ai_tag_done') {
              if (jobId) aiFolderLastSeenCounts.delete(jobId)
              const status = String(job.status || '')
              if (progressCount > 0 || status === 'completed' || status === 'cancelled') {
                triggerAiTerminalSync(300)
              }
            } else if (jobId && progressCount > 0) {
              const prev = aiFolderLastSeenCounts.get(jobId) ?? 0
              if (progressCount > prev) {
                aiFolderLastSeenCounts.set(jobId, progressCount)
                if (isContentFilterActive()) {
                  scheduleThrottledAiOverviewRefresh(600)
                }
              }
            }
          } else if (
            (msg.type === 'ai_library_tag_progress' || msg.type === 'ai_library_tag_done') &&
            msg.data
          ) {
            const job = msg.data as AiLibraryTagJobState
            aiLibraryTagEventSeq += 1
            lastAiLibraryTagEvent.value = {
              type: msg.type,
              job,
              seq: aiLibraryTagEventSeq,
            }
            if (msg.type === 'ai_library_tag_done') {
              aiLibraryLastSeenJobId = ''
              aiLibraryLastSeenTagged = -1
              aiLibraryLastSeenProcessedInRun = -1
              triggerAiTerminalSync(300)
            } else {
              const jobId = String(job.job_id || '')
              const tagged = Number.isFinite(Number(job.tagged_images)) ? Number(job.tagged_images) : 0
              const processedInRun = Number.isFinite(Number(job.processed_in_run))
                ? Number(job.processed_in_run)
                : 0
              if (jobId !== aiLibraryLastSeenJobId) {
                aiLibraryLastSeenJobId = jobId
                aiLibraryLastSeenTagged = tagged
                aiLibraryLastSeenProcessedInRun = processedInRun
              } else {
                const grew =
                  tagged > aiLibraryLastSeenTagged ||
                  processedInRun > aiLibraryLastSeenProcessedInRun
                if (tagged > aiLibraryLastSeenTagged) aiLibraryLastSeenTagged = tagged
                if (processedInRun > aiLibraryLastSeenProcessedInRun) {
                  aiLibraryLastSeenProcessedInRun = processedInRun
                }
                if (grew) {
                  aiLibraryRunningProgressTickSource.value += 1
                  if (isContentFilterActive()) {
                    scheduleThrottledAiOverviewRefresh(600)
                  }
                }
              }
            }
          } else if (msg.type === 'ai_rating_recompute_progress') {
            const state = normalizeAiRatingRecomputeState(msg)
            lastAiRatingRecomputeEventSource.value = state
            if (Number(msg.updated_works || 0) > 0 && isContentFilterActive()) {
              scheduleThrottledAiOverviewRefresh(600)
            }
          } else if (msg.type === 'ai_rating_recompute_done') {
            const state = normalizeAiRatingRecomputeState(msg)
            lastAiRatingRecomputeEventSource.value = state
            if (Number(msg.updated_works || 0) > 0) {
              opts.galleryCache.value = null
              opts.refreshTick.value += 1
              triggerAiTerminalSync(250, false)
            }
          } else if (
            (msg.type === 'plugin_title_translate_progress' ||
              msg.type === 'plugin_title_translate_done') &&
            msg.data
          ) {
            window.dispatchEvent(new CustomEvent('phanes:plugin-job-update', { detail: msg.data }))
            if (msg.type === 'plugin_title_translate_done' && Number(msg.data.updated_works || 0) > 0) {
              invalidateSeriesCache(typeof msg.data.source === 'string' ? msg.data.source : undefined)
              opts.galleryCache.value = null
              opts.refreshTick.value += 1
              opts.scheduleRefreshOverview(250, false)
            }
          } else if (msg.type === 'work_ai_updated' && msg.data) {
            const hasUpdated = !Array.isArray(msg.data.work_ids) || msg.data.work_ids.length > 0
            if (hasUpdated) {
              handleWorkTagsUpdatedEvent(msg.data, opts.detailContext, opts.galleryCache)
              aiCoverageSyncTickSource.value += 1
              if (isContentFilterActive()) {
                scheduleThrottledAiOverviewRefresh(600, false)
              }
            }
          } else if (msg.type === 'ai_model_download_progress' && msg.data) {
            handleAiModelDownloadEvent(msg.data, opts.showToast)
          } else if (msg.type === 'ai_thresholds_fts_progress' && msg.data) {
            handleAiThresholdsFtsProgressEvent(msg.data)
          } else if (msg.type === 'work_online_updated' && msg.data) {
            const wid = Number(msg.data.id || 0)
            const src = String(msg.data.source || '')
            if (wid > 0) invalidateWorkFolderCache(wid, src || undefined)
            handleWorkOnlineUpdatedEvent(msg.data)
          } else if (msg.type === 'work_tags_updated' && msg.data) {
            // 严禁因后台打标触发瀑布流全量重拉或重排：仅原地修补内存分级与详情信号
            handleWorkTagsUpdatedEvent(msg.data, opts.detailContext, opts.galleryCache)
            // 仅当消息明确携带 rating_level 且不在当前生效允许集合内时才剔除，避免误删纯标签更新
            const allowedRatings = resolveEffectiveAllowedRatings(
              opts.settings.value.preferences.teen_mode,
              opts.settings.value.preferences.content_filter_ratings,
            )
            const hasRatingField = Object.prototype.hasOwnProperty.call(msg.data, 'rating_level')
            let evicted = false
            if (
              allowedRatings !== null &&
              hasRatingField &&
              !isRatingAllowedByFilter(msg.data.rating_level, allowedRatings)
            ) {
              const src = typeof msg.data.source === 'string' ? msg.data.source : ''
              const rawIds: number[] = []
              if (Array.isArray(msg.data.work_ids)) {
                for (const id of msg.data.work_ids) {
                  const n = Number(id)
                  if (n > 0) rawIds.push(n)
                }
              }
              const singleId = Number(msg.data.work_id || 0)
              if (singleId > 0) rawIds.push(singleId)
              const targetIds = Array.from(new Set(rawIds))
              if (targetIds.length > 0) {
                const idSet = new Set(targetIds)
                for (const wid of targetIds) {
                  invalidateWorkFolderCache(wid, src || undefined)
                }
                notifyTeenModeEvictWorks(src, targetIds)
                if (opts.detailContext.value) {
                  const dc = opts.detailContext.value
                  const cur = dc.items[dc.currentIndex]
                  const matchesTarget = (it: { id: number; source: string }) =>
                    idSet.has(it.id) && (!src || it.source === src)
                  if (cur && matchesTarget(cur)) {
                    opts.detailContext.value = null
                  } else {
                    const remaining = dc.items.filter((x) => !matchesTarget(x))
                    if (remaining.length !== dc.items.length) {
                      if (remaining.length === 0) {
                        opts.detailContext.value = null
                      } else {
                        const nextIdx = cur ? remaining.indexOf(cur) : -1
                        opts.detailContext.value = {
                          ...dc,
                          items: markRaw(remaining),
                          currentIndex:
                            nextIdx >= 0 ? nextIdx : Math.min(dc.currentIndex, remaining.length - 1),
                        }
                      }
                    }
                  }
                }
                if (opts.galleryCache.value) {
                  for (const c of opts.galleryCache.value.creators) {
                    if (c.preview_works) {
                      c.preview_works = c.preview_works.filter(
                        (w) => !(idSet.has(w.id) && (!src || w.source === src)),
                      )
                    }
                  }
                }
                const ui = opts.settings.value.ui_state
                if (
                  ui.active_view === 'work_folder' &&
                  ui.active_work_id &&
                  idSet.has(ui.active_work_id) &&
                  (!src || ui.active_work_source === src)
                ) {
                  opts.onLeaveWorkFolder?.()
                }
                if (aiOverviewThrottleTimer) {
                  clearTimeout(aiOverviewThrottleTimer)
                  aiOverviewThrottleTimer = null
                }
                lastAiOverviewRefreshAt = Date.now()
                opts.scheduleRefreshOverview(250, true)
                evicted = true
              }
            }
            if (allowedRatings !== null && !evicted) {
              scheduleThrottledAiOverviewRefresh(600)
            }
          } else if (msg.type === 'series_updated' && msg.data) {
            // 系列增删改/调序/整组联动：刷新折叠列表与图库预览（多窗口一致）
            invalidateSeriesCache(typeof msg.data.source === 'string' ? msg.data.source : undefined)
            opts.refreshTick.value += 1
            opts.scheduleRefreshOverview(250, false)
          } else if (msg.type === 'plugin_updated' && msg.data) {
            opts.onPluginUpdated(msg.data)
          } else if (msg.type === 'hunt_session_updated' && msg.data) {
            if (msg.data.action === 'deleted') {
              opts.onHuntSessionUpdated?.(msg.data.session, msg.data.session_id)
            } else if (msg.data.session) {
              opts.onHuntSessionUpdated?.(msg.data.session)
            }
          } else if (msg.type === 'hunt_mascot_state' && msg.data) {
            opts.onHuntMascotState?.(
              String(msg.data.session_id || msg.session_id || ''),
              String(msg.data.mascot_state || msg.data.state || 'waiting'),
              msg.data,
            )
          } else if (msg.type === 'hunt_chat_delta' && msg.data) {
            opts.onHuntChatDelta?.(msg.data as HuntChatDeltaEvent)
          } else if (msg.type === 'hunt_candidate_added' && msg.data?.candidate) {
            opts.onHuntCandidateAdded?.(
              String(msg.data.session_id || msg.session_id || ''),
              msg.data.candidate as HuntCandidateItem,
            )
          } else if (msg.type === 'preferences_updated' && msg.data) {
            const localLayout = opts.settings.value.preferences.ui_layout
            const merged = { ...opts.settings.value.preferences, ...msg.data }
            opts.settings.value.preferences = localLayout ? { ...merged, ui_layout: localLayout } : merged
          } else if (msg.type === 'theme_changed' && msg.data) {
            opts.onThemeChanged?.(
              msg.data as ThemeConfig,
              typeof msg.version === 'number' ? msg.version : undefined,
            )
          } else if (msg.type === 'plugins_global_updated' && msg.data) {
            opts.settings.value.plugins_global = msg.data
            opts.onPluginsGlobalUpdated?.()
          } else if (msg.type === 'ai_tagging_updated' && msg.data?.config) {
            opts.settings.value.ai_tagging = {
              ...(opts.settings.value.ai_tagging || {}),
              ...msg.data.config,
            }
            if (msg.data.config.tag_language) {
              setAiTagLanguage(msg.data.config.tag_language)
            }
          } else if (msg.type === 'settings_updated' && msg.data?.ai_tagging?.tag_language) {
            setAiTagLanguage(msg.data.ai_tagging.tag_language)
          } else if (msg.type === 'cdp_hub_status' && msg.data) {
            if (opts.cdpHubStatus) opts.cdpHubStatus.value = msg.data as CdpHubStatus
          } else if (msg.type === 'update_available' && msg.data) {
            opts.updateStatus.value = msg.data
          } else if (msg.type === 'overview_snapshot' && msg.data) {
            const sumChanged = summarySignature(opts.summary.value) !== summarySignature(msg.data.summary)
            const treeChanged =
              creatorsTreeSignature(opts.creatorsTree.value) !==
              creatorsTreeSignature(msg.data.creators_tree)
            if (sumChanged) opts.summary.value = msg.data.summary
            if (treeChanged) opts.creatorsTree.value = msg.data.creators_tree
            const ig = msg.data.initial_gallery
            if (
              ig &&
              ig.items &&
              opts.galleryCache.value &&
              opts.galleryCache.value.sortBy === ig.sort_by &&
              opts.galleryCache.value.filterText === '' &&
              opts.galleryCache.value.scrollTop === 0 &&
              opts.galleryCache.value.creators.length <= 35
            ) {
              opts.galleryCache.value = {
                creators: ig.items,
                total: ig.total,
                filterText: '',
                sortBy: ig.sort_by,
                scrollTop: 0,
                refreshTick: opts.refreshTick.value,
              }
            }
            if (sumChanged || treeChanged) {
              opts.refreshTick.value++
            }
          }
        } catch {}
      }
      ws.onclose = () => {
        clearAiOverviewThrottle()
        if (disposed) return
        if (reconnectTimer) clearTimeout(reconnectTimer)
        reconnectTimer = setTimeout(() => {
          reconnectTimer = null
          if (!disposed && ws && ws.readyState === WebSocket.CLOSED) connectWebSocket(wsUrl)
        }, 2500)
      }
    } catch {}
  }

  function disconnectWebSocket() {
    disposed = true
    unsubFolderDeleted()
    clearAiOverviewThrottle()
    if (reconnectTimer) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
    ws?.close()
    ws = null
  }

  return {
    connectWebSocket,
    disconnectWebSocket,
  }
}
