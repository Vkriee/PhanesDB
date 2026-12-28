// @role: 插件人机验证恢复与通用后台长任务控制接口封装
import { apiGet, apiPost } from '../api'
import type {
  PluginItem,
  PluginJobResponse,
  PluginStatus,
  StartPluginJobPayload,
} from '../types'

export interface PluginResumeResponse {
  ok: boolean
  synced_cookies?: boolean
  status?: PluginStatus
  plugin?: PluginItem | null
  error?: string
}

/**
 * 通知处于人机验证暂停态的插件继续执行，可选先同步浏览器 Cookies。
 */
export function resumePlugin(
  pluginId: string,
  body: { sync_cookies?: boolean } = {},
  signal?: AbortSignal,
): Promise<PluginResumeResponse> {
  return apiPost<PluginResumeResponse>(
    `/api/plugins/${encodeURIComponent(pluginId)}/resume`,
    body,
    signal,
  )
}

/**
 * 查询插件通用后台长任务的当前或最近一次状态快照。
 */
export function getPluginJobStatus(
  pluginId: string,
  jobType: string,
  signal?: AbortSignal,
): Promise<PluginJobResponse> {
  return apiGet<PluginJobResponse>(
    `/api/plugins/${encodeURIComponent(pluginId)}/jobs/${encodeURIComponent(jobType)}`,
    signal,
  )
}

/**
 * 启动插件通用后台长任务，支持透传未保存表单的 config_override 与声明式 action_params。
 */
export function startPluginJob(
  pluginId: string,
  jobType: string,
  body: StartPluginJobPayload = {},
  signal?: AbortSignal,
): Promise<PluginJobResponse> {
  return apiPost<PluginJobResponse>(
    `/api/plugins/${encodeURIComponent(pluginId)}/jobs/${encodeURIComponent(jobType)}`,
    body,
    signal,
  )
}

export interface PluginActionResponse<T = Record<string, any>> {
  ok: boolean
  status?: string
  data?: T
  error?: string
  config_saved?: boolean
  config?: Record<string, any>
  plugin?: PluginItem | null
}

/**
 * 调用插件通用动作接口（支持可选 payload / config_override，若后端持久化配置会一并返回脱敏后的 plugin/config）。
 */
export function runPluginAction<T = Record<string, any>>(
  pluginId: string,
  action: string,
  payload: Record<string, any> = {},
  options?: {
    config_override?: Record<string, any>
    signal?: AbortSignal
  },
): Promise<PluginActionResponse<T>> {
  const body: Record<string, any> = { payload }
  if (options?.config_override) {
    body.config_override = options.config_override
  }
  return apiPost<PluginActionResponse<T>>(
    `/api/plugins/${encodeURIComponent(pluginId)}/actions/${encodeURIComponent(action)}`,
    body,
    options?.signal,
  )
}

/**
 * 协作取消当前运行中的插件通用后台长任务。
 */
export function cancelPluginJob(
  pluginId: string,
  jobType: string,
  signal?: AbortSignal,
): Promise<PluginJobResponse> {
  return apiPost<PluginJobResponse>(
    `/api/plugins/${encodeURIComponent(pluginId)}/jobs/${encodeURIComponent(jobType)}/cancel`,
    {},
    signal,
  )
}
