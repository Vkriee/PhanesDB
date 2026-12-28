// @role: 文件夹级 AI 关联多话任务状态、进度与取消控制 Composable（按 (source, creator_id) 模块级单例，切页可恢复）
import { computed, ref, toValue, type MaybeRefOrGetter } from 'vue'
import { api } from '../api'
import type { SeriesAutoLinkJob } from '../types'

const jobsByFolder = ref<Record<string, SeriesAutoLinkJob>>({})

function folderKey(source: string, creatorId: number): string {
  return `${source}:${creatorId}`
}

function putJob(job: SeriesAutoLinkJob) {
  jobsByFolder.value = { ...jobsByFolder.value, [folderKey(job.source, job.creator_id)]: job }
}

function dropFinishedLater(job: SeriesAutoLinkJob) {
  const key = folderKey(job.source, job.creator_id)
  setTimeout(() => {
    const cur = jobsByFolder.value[key]
    if (cur && cur.job_id === job.job_id && cur.status !== 'running') {
      const next = { ...jobsByFolder.value }
      delete next[key]
      jobsByFolder.value = next
    }
  }, 4000)
}

export function summarizeSeriesAutoLink(job: SeriesAutoLinkJob): string {
  const seriesCount = (job.created_series_count || 0) + (job.updated_series_count || 0)
  if (job.status === 'failed') return `AI 关联多话失败：${job.error || '未知错误'}`
  const prefix = job.status === 'cancelled' ? 'AI 关联已取消，' : ''
  if (seriesCount > 0) return `${prefix}已关联 ${seriesCount} 个系列共 ${job.linked_works_count} 本图集`
  return job.status === 'cancelled' ? 'AI 关联已取消' : '未发现可关联的多话图集'
}

/** 供 useRealtimeSync 调用：处理 series_autolink_progress / series_autolink_done */
export function handleSeriesAutoLinkEvent(
  type: string,
  data: SeriesAutoLinkJob | undefined,
  notify?: (msg: string) => void,
): void {
  if (!data || !data.job_id || !data.source) return
  putJob(data)
  if (type === 'series_autolink_done') {
    notify?.(summarizeSeriesAutoLink(data))
    dropFinishedLater(data)
  }
}

export function useSeriesAutoLink(source: MaybeRefOrGetter<string>, creatorId: MaybeRefOrGetter<number>) {
  const starting = ref(false)

  const job = computed(() => {
    const s = toValue(source)
    const c = toValue(creatorId)
    return s && c > 0 ? jobsByFolder.value[folderKey(s, c)] || null : null
  })
  const running = computed(() => starting.value || job.value?.status === 'running')
  const progressText = computed(() => {
    const j = job.value
    if (!j || j.status !== 'running') return starting.value ? '准备中…' : ''
    return j.total_buckets > 0 ? `${j.completed_buckets + j.skipped_buckets}/${j.total_buckets}` : '分析中…'
  })

  async function restore() {
    const s = toValue(source)
    const c = toValue(creatorId)
    if (!s || !(c > 0)) return
    try {
      const res = await api.seriesAutoLinkActive(s, c)
      if (res.job && res.job.status === 'running') putJob(res.job)
    } catch {
      // 恢复失败静默：不影响文件夹浏览
    }
  }

  async function start(mode: 'incremental' | 'full', notify?: (msg: string) => void) {
    const s = toValue(source)
    const c = toValue(creatorId)
    if (!s || !(c > 0) || running.value) return
    starting.value = true
    try {
      const res = await api.seriesAutoLink(s, c, mode)
      putJob(res)
      if (res.status !== 'running') {
        notify?.(summarizeSeriesAutoLink(res))
        dropFinishedLater(res)
      }
    } catch (e: any) {
      notify?.(`AI 关联多话启动失败：${e?.message || e}`)
      void restore()
    } finally {
      starting.value = false
    }
  }

  async function cancel(notify?: (msg: string) => void) {
    const j = job.value
    if (!j || j.status !== 'running') return
    try {
      const res = await api.seriesAutoLinkCancel(j.job_id, j.source)
      if (res && res.job_id) putJob(res)
    } catch (e: any) {
      notify?.(`取消失败：${e?.message || e}`)
    }
  }

  return { job, running, progressText, start, cancel, restore }
}
