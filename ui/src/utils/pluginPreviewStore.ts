// @role: 通用插件预演卡片的模块级内存状态缓存（跨切页持久化，仅下次预演或关闭程序时释放）
import { reactive } from 'vue'
import { api } from '../api'

export interface PreviewLlmUsage {
  prompt_tokens: number
  completion_tokens: number
  reasoning_tokens: number
  total_tokens: number
}

export interface PreviewSummary {
  raw_count: number
  filtered_count: number
  rule_dropped_count: number
  llm_dropped_count: number
  custom_excluded_count: number
  kept_count: number
  local_ref_count: number
  llm_enabled: boolean
  llm_invoked: boolean
  model_used: string
  elapsed_ms: number
  llm_attempts?: number
  llm_usage?: PreviewLlmUsage | null
}

export interface PreviewLlmDroppedItem {
  dropped_id: string
  dropped_title: string
  kept_id: string | null
  kept_title: string
  kept_is_local_only: boolean
  drop_type: string
  reason: string
}

export interface PreviewRuleDroppedItem {
  dropped_id: string
  dropped_title: string
  kept_id: string
  kept_title: string
  reason: string
}

export interface PreviewKeptItem {
  id: string
  title: string
  tags: string[]
  owned: boolean
}

export interface PreviewLocalRefItem {
  id: string
  title: string
  tags: string[]
  owned: boolean
  local_only: boolean
}

export interface PreviewCachePayload {
  cache_key: string
  post_download_key?: string
  author: string
  model: string
  drops: PreviewLlmDroppedItem[]
}

export interface PreviewResultData {
  target: string
  llm_error: string
  cache_payload?: PreviewCachePayload | null
  summary: PreviewSummary
  items: {
    llm_dropped: PreviewLlmDroppedItem[]
    rule_dropped: PreviewRuleDroppedItem[]
    kept: PreviewKeptItem[]
    local_references: PreviewLocalRefItem[]
  }
}

export type PreviewTabId = 'llm_dropped' | 'rule_dropped' | 'kept' | 'local_references'

export interface PluginPreviewSlotState {
  targetInput: string
  running: boolean
  savingCache: boolean
  savedCacheKey: string
  requestError: string
  result: PreviewResultData | null
  activeTab: PreviewTabId
  collapsed: boolean
}

const slotStore = reactive<Record<string, PluginPreviewSlotState>>({})
const activeControllers = new Map<string, AbortController>()

export function getPluginPreviewSlot(slotKey: string): PluginPreviewSlotState {
  if (!slotStore[slotKey]) {
    slotStore[slotKey] = {
      targetInput: '',
      running: false,
      savingCache: false,
      savedCacheKey: '',
      requestError: '',
      result: null,
      activeTab: 'llm_dropped',
      collapsed: false,
    }
  }
  return slotStore[slotKey]
}

export function cancelPluginPreview(slotKey: string): boolean {
  const ctrl = activeControllers.get(slotKey)
  if (ctrl) {
    activeControllers.delete(slotKey)
    ctrl.abort()
  }
  const slot = getPluginPreviewSlot(slotKey)
  const wasRunning = slot.running
  slot.running = false
  return wasRunning
}

export async function startPluginPreview(
  slotKey: string,
  opts: {
    pluginId: string
    action: string
    target: string
    config: Record<string, any>
    onNotify?: (text: string) => void
  },
): Promise<void> {
  const slot = getPluginPreviewSlot(slotKey)
  const target = opts.target.trim()
  const action = opts.action.trim()
  if (!target || !action || slot.running) return

  cancelPluginPreview(slotKey)
  const ctrl = new AbortController()
  activeControllers.set(slotKey, ctrl)

  slot.targetInput = target
  slot.running = true
  slot.requestError = ''
  slot.savedCacheKey = ''
  slot.collapsed = false

  try {
    const resp = await api.runPluginAction<PreviewResultData>(
      opts.pluginId,
      action,
      {
        payload: { target },
        config_override: opts.config || {},
      },
      ctrl.signal,
    )
    const data = resp?.data || null
    slot.result = data
    if (data) {
      if (data.items.llm_dropped.length > 0) {
        slot.activeTab = 'llm_dropped'
      } else if (data.items.rule_dropped.length > 0) {
        slot.activeTab = 'rule_dropped'
      } else {
        slot.activeTab = 'kept'
      }
      if (data.llm_error) {
        opts.onNotify?.('预演完成，但 AI 筛选失败，以下仅展示基础规则筛选结果')
      }
    }
  } catch (err: any) {
    if (err?.name === 'AbortError') {
      opts.onNotify?.('已取消预演')
    } else {
      slot.requestError = String(err?.message || err || '预演执行失败')
    }
  } finally {
    if (activeControllers.get(slotKey) === ctrl) {
      activeControllers.delete(slotKey)
    }
    slot.running = false
  }
}

export async function savePluginPreviewCache(
  slotKey: string,
  opts: {
    pluginId: string
    saveAction: string
    onNotify?: (text: string) => void
  },
): Promise<void> {
  const slot = getPluginPreviewSlot(slotKey)
  const cachePayload = slot.result?.cache_payload
  if (!cachePayload || !cachePayload.cache_key || slot.savingCache) return

  slot.savingCache = true
  try {
    await api.runPluginAction(opts.pluginId, opts.saveAction, {
      payload: { cache_payload: cachePayload },
    })
    slot.savedCacheKey = cachePayload.cache_key
    opts.onNotify?.(
      '已将预演结果保存至去重缓存（如修改了表单偏好，请记得保存插件配置以确保正式抓取命中）',
    )
  } catch (err: any) {
    opts.onNotify?.(`保存缓存失败：${String(err?.message || err || '未知错误')}`)
  } finally {
    slot.savingCache = false
  }
}
