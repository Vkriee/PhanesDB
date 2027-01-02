// @role: 本地 AI 标注推理依赖状态探测、安装、切换、卸载与取消接口封装
import { apiGet, apiPost } from '../api'
import type {
  AiDepsStatusResponse,
  AiDepsTaskState,
  AiHardwareBackend,
} from '../types'

/**
 * 获取当前 PC 硬件探测结果、三种加速选项与依赖安装任务快照。
 */
export function getAiDepsStatus(signal?: AbortSignal): Promise<AiDepsStatusResponse> {
  return apiGet<AiDepsStatusResponse>('/api/ai-tag/deps/status', signal)
}

/**
 * 启动指定硬件后端（CPU / NVIDIA / AMD）的依赖安装或切换任务。
 */
export function installAiDeps(
  backend: 'cpu' | 'nvidia' | 'amd',
  force = false,
  signal?: AbortSignal,
): Promise<{ ok?: boolean; task: AiDepsTaskState }> {
  return apiPost<{ ok?: boolean; task: AiDepsTaskState }>(
    '/api/ai-tag/deps/install',
    { backend, force },
    signal,
  )
}

/**
 * 请求取消当前运行中的依赖安装或卸载任务。
 */
export function cancelAiDeps(
  signal?: AbortSignal,
): Promise<{ ok?: boolean; task: AiDepsTaskState }> {
  return apiPost<{ ok?: boolean; task: AiDepsTaskState }>('/api/ai-tag/deps/cancel', {}, signal)
}

/**
 * 卸载本地 AI 标注推理依赖并清理磁盘占用。
 */
export function uninstallAiDeps(
  signal?: AbortSignal,
): Promise<{ ok?: boolean; task: AiDepsTaskState }> {
  return apiPost<{ ok?: boolean; task: AiDepsTaskState }>('/api/ai-tag/deps/uninstall', {}, signal)
}

/**
 * 当目标硬件对应依赖已就绪时，快速切换生效的硬件后端配置。
 */
export function selectAiHardwareBackend(
  backend: AiHardwareBackend,
  signal?: AbortSignal,
): Promise<{ ok?: boolean; hardware_backend: AiHardwareBackend }> {
  return apiPost<{ ok?: boolean; hardware_backend: AiHardwareBackend }>(
    '/api/ai-tag/deps/select-backend',
    { backend },
    signal,
  )
}
