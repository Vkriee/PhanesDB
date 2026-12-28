// @role: 全库一键 AI 打标统计、启动与取消接口封装
import { apiGet, apiPost } from '../api'
import type {
  AiLibraryFailedWorksResponse,
  AiLibraryTagJobState,
  AiLibraryTagStatusResponse,
} from '../types'

/**
 * 获取全库 AI 打标覆盖统计与当前/最近一次任务快照。
 */
export function getAiLibraryTagStats(signal?: AbortSignal): Promise<AiLibraryTagStatusResponse> {
  return apiGet<AiLibraryTagStatusResponse>('/api/ai-tag/library-stats', signal)
}

/**
 * 分页获取跨分库 WD14 打标失败作品明细。
 */
export function getAiLibraryFailedWorks(
  limit = 60,
  offset = 0,
  signal?: AbortSignal,
  source?: string,
): Promise<AiLibraryFailedWorksResponse> {
  const safeLimit = Math.max(1, Math.min(200, Math.floor(limit)))
  const safeOffset = Math.max(0, Math.floor(offset))
  const srcParam = source && source !== 'all' ? `&source=${encodeURIComponent(source)}` : ''
  return apiGet<AiLibraryFailedWorksResponse>(
    `/api/ai-tag/library-failed?limit=${safeLimit}&offset=${safeOffset}${srcParam}`,
    signal,
  )
}

/**
 * 启动全库增量 AI 打标任务（仅处理待打标图片）。
 */
export function startAiLibraryTagJob(
  payload: Record<string, unknown> = {},
  signal?: AbortSignal,
): Promise<AiLibraryTagStatusResponse> {
  return apiPost<AiLibraryTagStatusResponse>('/api/ai-tag/library-job', payload, signal)
}

/**
 * 请求取消当前运行中的全库 AI 打标任务。
 */
export function cancelAiLibraryTagJob(
  signal?: AbortSignal,
): Promise<{ ok?: boolean; job: AiLibraryTagJobState | null }> {
  return apiPost<{ ok?: boolean; job: AiLibraryTagJobState | null }>(
    '/api/ai-tag/library-job/cancel',
    {},
    signal,
  )
}
