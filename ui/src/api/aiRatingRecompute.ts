// @role: 历史分级 0 GPU 重算任务状态查询、启动与取消接口封装
import { apiGet, apiPost } from '../api'
import type { AiRatingRecomputeResponse } from '../types'

/**
 * 获取历史分级重算任务的当前或最近一次状态快照。
 */
export function getAiRatingRecomputeStatus(
  signal?: AbortSignal,
): Promise<AiRatingRecomputeResponse> {
  return apiGet<AiRatingRecomputeResponse>('/api/ai-tag/ratings/recompute', signal)
}

/**
 * 启动历史分级 0 GPU 重算任务。
 */
export function startAiRatingRecompute(
  signal?: AbortSignal,
): Promise<AiRatingRecomputeResponse> {
  return apiPost<AiRatingRecomputeResponse>('/api/ai-tag/ratings/recompute', {}, signal)
}

/**
 * 请求取消当前运行中的历史分级重算任务。
 */
export function cancelAiRatingRecompute(
  signal?: AbortSignal,
): Promise<AiRatingRecomputeResponse> {
  return apiPost<AiRatingRecomputeResponse>('/api/ai-tag/ratings/recompute/cancel', {}, signal)
}
