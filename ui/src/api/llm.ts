// @role: 语言模型目录查询接口封装（POST /api/llm/models）
import { apiPost } from '../api'
import type { LlmModelItem, LlmModelsQueryParams, LlmModelsResponse } from '../types'

export type { LlmModelItem, LlmModelsQueryParams, LlmModelsResponse }

/**
 * 调用后端 `/api/llm/models` 获取可用模型列表与支持的思考强度档位。
 * 支持通过 `signal` 取消过时请求。
 */
export function fetchLlmModels(
  params: LlmModelsQueryParams,
  signal?: AbortSignal,
): Promise<LlmModelsResponse> {
  const body: Record<string, unknown> = { scope: params.scope }
  if (params.api_base !== undefined) body.api_base = params.api_base
  if (params.api_key !== undefined) body.api_key = params.api_key
  if (params.use_system_proxy !== undefined) body.use_system_proxy = params.use_system_proxy
  if (params.proxy !== undefined) body.proxy = params.proxy
  return apiPost<LlmModelsResponse>('/api/llm/models', body, signal)
}
