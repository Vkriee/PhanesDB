// @role: 作品在线状态（如取消收藏与互动指标刷新）跨窗口 WS 实时同步信号
import { ref } from 'vue'

export type WorkMetricKey = 'like_count' | 'bookmark_count' | 'view_count' | 'reply_count' | 'retweet_count'
export type WorkMetricsPatch = Partial<Record<WorkMetricKey, number>>

const METRIC_KEYS: readonly WorkMetricKey[] = [
  'like_count',
  'bookmark_count',
  'view_count',
  'reply_count',
  'retweet_count',
]

export interface WorkOnlinePatchEvent {
  id: number
  source: string
  workId: string
  extraMetadata: Record<string, unknown>
  metrics?: WorkMetricsPatch
  seq: number
}

function sanitizeMetrics(raw: unknown): WorkMetricsPatch | undefined {
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) return undefined
  const src = raw as Record<string, unknown>
  const out: WorkMetricsPatch = {}
  let count = 0
  for (const key of METRIC_KEYS) {
    const val = src[key]
    if (typeof val === 'number' && Number.isInteger(val) && val >= 0) {
      out[key] = val
      count += 1
    }
  }
  return count > 0 ? out : undefined
}

const lastWorkOnlinePatch = ref<WorkOnlinePatchEvent | null>(null)
let workOnlinePatchSeq = 0

export function handleWorkOnlineUpdatedEvent(data: Record<string, any> | undefined): void {
  if (!data) return
  const id = Number(data.id)
  if (!Number.isInteger(id) || id <= 0) return
  const rawExtra = data.extra_metadata
  const hasExtra = typeof rawExtra === 'object' && rawExtra !== null && !Array.isArray(rawExtra)
  const metrics = sanitizeMetrics(data.metrics)
  if (!hasExtra && !metrics) return
  const source = typeof data.source === 'string' ? data.source : ''
  const workId = typeof data.work_id === 'string' || typeof data.work_id === 'number' ? String(data.work_id) : ''
  workOnlinePatchSeq += 1
  lastWorkOnlinePatch.value = {
    id,
    source,
    workId,
    extraMetadata: hasExtra ? { ...rawExtra } : {},
    ...(metrics ? { metrics } : {}),
    seq: workOnlinePatchSeq,
  }
}

export function useWorkOnlineSync() {
  return { lastWorkOnlinePatch }
}
