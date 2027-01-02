// @role: 作品互动数据（点赞/浏览/书签/评论）按需后台补全接口封装
import { apiPost } from '../api'

export interface RefreshWorkMetricsResult {
  ok: boolean
  skipped?: boolean
  reason?: string
  error?: string
  metrics?: {
    like_count?: number
    bookmark_count?: number
    view_count?: number
    reply_count?: number
    retweet_count?: number
  }
  stats_extra?: Record<string, number>
  metrics_synced_at?: number
}

export function refreshWorkMetrics(
  workId: number,
  source: string,
  signal?: AbortSignal,
): Promise<RefreshWorkMetricsResult> {
  return apiPost<RefreshWorkMetricsResult>(
    `/api/works/${workId}/refresh-metrics`,
    { source },
    signal,
  )
}
