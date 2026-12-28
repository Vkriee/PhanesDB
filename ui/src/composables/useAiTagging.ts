// @role: 文件夹级 AI 自动打标状态、切页恢复、旧模型待升级计数与取消控制
import { computed, ref, toValue, type MaybeRefOrGetter, type Ref } from 'vue'
import { api } from '../api'
import type {
  AiFolderStats,
  AiGallerySampling,
  AiModelDownloadState,
  AiTaggingOptions,
  AiTagJobStatus,
  AiThresholdsFtsProgress,
  DetailContext,
  GalleryViewCache,
  WorkRatingLevel,
} from '../types'

const STORAGE_KEY = 'phanesdb_ai_tag_options_v1'

export interface SavedAiTagOptions {
  enable_wd14: boolean
  enable_rating: boolean
  enable_face_extract: boolean
  gallery_sampling: AiGallerySampling
  sample_k: number
  force_recompute: boolean
}

export const DEFAULT_AI_TAG_OPTIONS: SavedAiTagOptions = {
  enable_wd14: true,
  enable_rating: true,
  enable_face_extract: false,
  gallery_sampling: 'adaptive',
  sample_k: 5,
  force_recompute: false,
}

export function loadSavedAiTagOptions(): SavedAiTagOptions {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (!raw) return { ...DEFAULT_AI_TAG_OPTIONS }
    const parsed = JSON.parse(raw)
    const sampling: AiGallerySampling =
      parsed.gallery_sampling === 'adaptive' ||
      parsed.gallery_sampling === 'sample_k' ||
      parsed.gallery_sampling === 'all' ||
      parsed.gallery_sampling === 'all_images' ||
      parsed.gallery_sampling === 'cover_only'
        ? parsed.gallery_sampling
        : DEFAULT_AI_TAG_OPTIONS.gallery_sampling
    return {
      enable_wd14: typeof parsed.enable_wd14 === 'boolean' ? parsed.enable_wd14 : true,
      enable_rating: typeof parsed.enable_rating === 'boolean' ? parsed.enable_rating : true,
      enable_face_extract:
        typeof parsed.enable_face_extract === 'boolean' ? parsed.enable_face_extract : false,
      gallery_sampling: sampling,
      sample_k: typeof parsed.sample_k === 'number' ? parsed.sample_k : 5,
      force_recompute: false, // 强制重算开关默认关，不持久化为 true 避免误重算
    }
  } catch {
    return { ...DEFAULT_AI_TAG_OPTIONS }
  }
}

export function saveAiTagOptions(opts: SavedAiTagOptions): void {
  try {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        enable_wd14: opts.enable_wd14,
        enable_rating: opts.enable_rating,
        enable_face_extract: opts.enable_face_extract,
        gallery_sampling: opts.gallery_sampling,
        sample_k: opts.sample_k,
      }),
    )
  } catch {
    // 忽略隐私模式或配额限制
  }
}

export interface WorkAiPatchEvent {
  source: string
  workIds: number[]
  action?: string
  workId?: number
  ratingLevel?: WorkRatingLevel | ''
  ratingLocked?: boolean
  seq: number
}

// 模块级单例：按 (source, creator_id) 跟踪运行态任务与统计，切页再返回自动恢复
const jobsByFolder = ref<Record<string, AiTagJobStatus>>({})
const folderStatsCache = ref<Record<string, AiFolderStats>>({})
const modelDownloads = ref<Record<string, AiModelDownloadState>>({})
const thresholdsFtsProgress = ref<AiThresholdsFtsProgress | null>(null)
let thresholdsFtsClearTimer: ReturnType<typeof setTimeout> | null = null
const lastWorkAiPatch = ref<WorkAiPatchEvent | null>(null)
let workAiPatchSeq = 0

function folderKey(source: string, creatorId: number): string {
  return `${source}:${creatorId}`
}

function isJobActive(job: AiTagJobStatus | null | undefined): boolean {
  return Boolean(job && (job.status === 'running' || job.status === 'queued'))
}

function putJob(job: AiTagJobStatus) {
  if (!job || !job.source || !(job.creator_id > 0)) return
  jobsByFolder.value = { ...jobsByFolder.value, [folderKey(job.source, job.creator_id)]: job }
}

function dropFinishedLater(job: AiTagJobStatus) {
  const key = folderKey(job.source, job.creator_id)
  window.setTimeout(() => {
    const cur = jobsByFolder.value[key]
    if (cur && cur.job_id === job.job_id && !isJobActive(cur)) {
      const next = { ...jobsByFolder.value }
      delete next[key]
      jobsByFolder.value = next
    }
  }, 4000)
}

export function summarizeAiTagJob(job: AiTagJobStatus): string {
  if (job.status === 'failed') {
    return `AI 打标失败：${job.error || job.errors?.[0] || '未知错误'}`
  }
  const updated = job.updated_works_count ?? job.processed_works ?? 0
  if (job.status === 'cancelled') {
    return updated > 0 ? `AI 打标已取消，已完成 ${updated} 条作品` : 'AI 打标已取消'
  }
  if (updated > 0) {
    return `AI 打标完成：已处理 ${updated} 条作品`
  }
  return 'AI 打标完成（均为最新，无需重复计算）'
}

export function formatAiJobStage(job: AiTagJobStatus | null): string {
  if (!job) return '准备中'
  if (job.status === 'queued') return '排队中'
  if (job.status === 'running') {
    if (job.total_media <= 0) return '分析中'
    const opts = job.options || {}
    const parts: string[] = []
    if (opts.enable_wd14 !== false) parts.push('打标')
    if (opts.enable_face_extract) parts.push('人脸')
    if (parts.length === 0 && opts.enable_rating !== false) parts.push('分级')
    return parts.slice(0, 2).join('+') || '打标'
  }
  return '已完成'
}

export function formatAiJobPercent(job: AiTagJobStatus | null): number {
  if (!job || job.total_media <= 0) return 0
  const done = Math.min(job.total_media, (job.processed_media || 0) + (job.skipped_media || 0))
  return Math.max(0, Math.min(100, Math.round((done / job.total_media) * 100)))
}

/** 供 useRealtimeSync 调用：处理节流后的 ai_tag_progress / ai_tag_done */
export function handleAiTagJobEvent(
  type: 'ai_tag_progress' | 'ai_tag_done',
  data: AiTagJobStatus | undefined,
  notify?: (msg: string) => void,
): void {
  if (!data || !data.job_id || !data.source) return
  putJob(data)
  if (type === 'ai_tag_done') {
    notify?.(summarizeAiTagJob(data))
    dropFinishedLater(data)
    // 任务完成后静默刷新该文件夹的待打标/待升级统计（不触碰瀑布流）
    if (data.creator_id > 0) {
      void refreshFolderStatsSilent(data.source, data.creator_id)
    }
  }
}

/** 供 useRealtimeSync 调用：处理 ai_model_download_progress */
export function handleAiModelDownloadEvent(
  data: AiModelDownloadState | undefined,
  notify?: (msg: string) => void,
): void {
  if (!data || !data.model_id) return
  modelDownloads.value = { ...modelDownloads.value, [data.model_id]: data }
  if (data.status === 'completed') {
    notify?.(`模型 ${data.model_id} 下载完成`)
  } else if (data.status === 'failed') {
    notify?.(`模型 ${data.model_id} 下载失败：${data.error || '网络异常'}`)
  }
}

/** 供 useRealtimeSync 调用：处理 ai_thresholds_fts_progress */
export function handleAiThresholdsFtsProgressEvent(data: Record<string, any> | undefined): void {
  if (!data) return
  const status: AiThresholdsFtsProgress['status'] = data.status === 'done' ? 'done' : 'running'
  const rawDone = Number(data.done ?? data.synced_total ?? 0)
  const rawTotal = Number(data.total ?? data.total_source ?? 0)
  const next: AiThresholdsFtsProgress = {
    status,
    done: Number.isFinite(rawDone) ? rawDone : 0,
    total: Number.isFinite(rawTotal) ? rawTotal : 0,
  }
  if (typeof data.source === 'string') next.source = data.source
  if (typeof data.synced_source === 'number') next.synced_source = data.synced_source
  if (typeof data.total_source === 'number') next.total_source = data.total_source
  if (typeof data.synced_total === 'number') next.synced_total = data.synced_total
  thresholdsFtsProgress.value = next

  if (thresholdsFtsClearTimer !== null) {
    clearTimeout(thresholdsFtsClearTimer)
    thresholdsFtsClearTimer = null
  }
  if (status === 'done') {
    thresholdsFtsClearTimer = setTimeout(() => {
      thresholdsFtsClearTimer = null
      if (thresholdsFtsProgress.value?.status === 'done') {
        thresholdsFtsProgress.value = null
      }
    }, 3500)
  }
}

/**
 * 供 useRealtimeSync 调用：处理 work_tags_updated。
 * 严格遵循零卡顿原则：仅原地修补内存中的分级/详情信号，绝不触发瀑布流全量重拉或重排。
 */
export function handleWorkTagsUpdatedEvent(
  data: Record<string, any> | undefined,
  detailContext: Ref<DetailContext | null>,
  galleryCache: Ref<GalleryViewCache | null>,
): void {
  if (!data) return
  const source = typeof data.source === 'string' ? data.source : ''
  const action = typeof data.action === 'string' ? data.action : undefined
  const workIds = Array.isArray(data.work_ids)
    ? data.work_ids.map((x: unknown) => Number(x)).filter((n: number) => n > 0)
    : []
  const singleWorkId = typeof data.work_id === 'number' ? data.work_id : undefined
  const ratingLevel =
    typeof data.rating_level === 'string' ? (data.rating_level as WorkRatingLevel | '') : undefined
  const ratingLocked =
    typeof data.rating_locked === 'boolean' ? data.rating_locked : undefined

  if (action === 'rating_updated' && source && singleWorkId && ratingLevel !== undefined) {
    if (detailContext.value) {
      for (const it of detailContext.value.items) {
        if (it.source === source && it.id === singleWorkId) {
          it.rating_level = ratingLevel
        }
      }
    }
    if (galleryCache.value) {
      for (const c of galleryCache.value.creators) {
        if (!c.preview_works) continue
        for (const w of c.preview_works) {
          if (w.source === source && w.id === singleWorkId) {
            w.rating_level = ratingLevel
          }
        }
      }
    }
  }

  workAiPatchSeq += 1
  lastWorkAiPatch.value = {
    source,
    workIds,
    action,
    workId: singleWorkId,
    ratingLevel,
    ratingLocked,
    seq: workAiPatchSeq,
  }
}

/** 供设置页与详情页读取模型下载进度与局部修补信号 */
export function useAiRealtimeSignals() {
  return {
    modelDownloads,
    thresholdsFtsProgress,
    lastWorkAiPatch,
    setModelDownloadState(state: AiModelDownloadState) {
      modelDownloads.value = { ...modelDownloads.value, [state.model_id]: state }
    },
    seedModelDownloads(map: Record<string, AiModelDownloadState> | undefined) {
      if (!map) return
      modelDownloads.value = { ...modelDownloads.value, ...map }
    },
  }
}

async function refreshFolderStatsSilent(source: string, creatorId: number): Promise<AiFolderStats | null> {
  if (!source || !(creatorId > 0)) return null
  try {
    const stats = await api.aiTagFolderStats(source, creatorId)
    folderStatsCache.value = {
      ...folderStatsCache.value,
      [folderKey(source, creatorId)]: stats,
    }
    return stats
  } catch {
    return null
  }
}

export function useAiTagging(
  source: MaybeRefOrGetter<string>,
  creatorId: MaybeRefOrGetter<number>,
) {
  const starting = ref(false)
  const loadingStats = ref(false)

  const job = computed<AiTagJobStatus | null>(() => {
    const s = toValue(source)
    const c = toValue(creatorId)
    return s && c > 0 ? jobsByFolder.value[folderKey(s, c)] || null : null
  })

  const folderStats = computed<AiFolderStats | null>(() => {
    const s = toValue(source)
    const c = toValue(creatorId)
    return s && c > 0 ? folderStatsCache.value[folderKey(s, c)] || null : null
  })

  const running = computed(() => starting.value || isJobActive(job.value))

  const progressText = computed(() => {
    if (starting.value && !job.value) return '准备中…'
    const j = job.value
    if (!j || !isJobActive(j)) return ''
    const stage = formatAiJobStage(j)
    if (j.total_media > 0) {
      return `${stage} · ${formatAiJobPercent(j)}%`
    }
    return `${stage}…`
  })

  async function restore() {
    const s = toValue(source)
    const c = toValue(creatorId)
    if (!s || !(c > 0)) return
    try {
      const res = await api.aiTagRestoreJobs(s, c)
      const active = (res.active_jobs || []).find(
        (j) => j.source === s && j.creator_id === c && isJobActive(j),
      )
      if (active) {
        putJob(active)
      }
    } catch {
      // 恢复失败静默，不影响文件夹浏览
    }
  }

  async function refreshStats() {
    const s = toValue(source)
    const c = toValue(creatorId)
    if (!s || !(c > 0)) return null
    loadingStats.value = true
    try {
      return await refreshFolderStatsSilent(s, c)
    } finally {
      loadingStats.value = false
    }
  }

  async function start(
    options: AiTaggingOptions,
    notify?: (msg: string) => void,
  ): Promise<boolean> {
    const s = toValue(source)
    const c = toValue(creatorId)
    if (!s || !(c > 0) || running.value) return false
    starting.value = true
    try {
      const res = await api.aiTagStartJob({
        ...options,
        source: s,
        creator_id: c,
      })
      if (res.job) {
        putJob(res.job)
        if (!isJobActive(res.job)) {
          notify?.(summarizeAiTagJob(res.job))
          dropFinishedLater(res.job)
        }
      }
      return true
    } catch (e: any) {
      notify?.(`AI 打标启动失败：${e?.message || e}`)
      void restore()
      return false
    } finally {
      starting.value = false
    }
  }

  async function cancel(notify?: (msg: string) => void) {
    const j = job.value
    if (!j || !isJobActive(j)) return
    try {
      const res = await api.aiTagCancelJob(j.job_id)
      if (res?.job) putJob(res.job)
    } catch (e: any) {
      notify?.(`取消 AI 打标失败：${e?.message || e}`)
    }
  }

  return {
    job,
    folderStats,
    loadingStats,
    running,
    progressText,
    restore,
    refreshStats,
    start,
    cancel,
  }
}
