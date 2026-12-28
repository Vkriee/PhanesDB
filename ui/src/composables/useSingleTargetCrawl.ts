// @role: 单目标快捷爬取状态匹配、自动爬取偏好与提示文案工具

import { ref } from 'vue'
import type {
  CrawlTargetResultItem,
  PluginCrawlTask,
  PluginItem,
  PluginReadiness,
} from '../types'

const AUTO_CRAWL_STORAGE_KEY = 'phanes_auto_crawl_on_add'

function readStoredAutoCrawl(): boolean {
  try {
    const raw = window.localStorage.getItem(AUTO_CRAWL_STORAGE_KEY)
    if (raw === null) return true
    return raw !== '0' && raw !== 'false'
  } catch {
    return true
  }
}

const autoCrawlOnAdd = ref<boolean>(readStoredAutoCrawl())

export function useAutoCrawlPreference() {
  function setAutoCrawlOnAdd(val: boolean) {
    autoCrawlOnAdd.value = Boolean(val)
    try {
      window.localStorage.setItem(AUTO_CRAWL_STORAGE_KEY, autoCrawlOnAdd.value ? '1' : '0')
    } catch {
      // ignore storage errors
    }
  }
  return {
    autoCrawlOnAdd,
    setAutoCrawlOnAdd,
  }
}

export function getPluginReadiness(plugin: PluginItem | null | undefined): PluginReadiness | null {
  if (!plugin) return null
  return plugin.status?.readiness ?? plugin.readiness ?? null
}

export function isPluginReady(plugin: PluginItem | null | undefined): boolean {
  return Boolean(getPluginReadiness(plugin)?.ready)
}

export function getPluginReadinessReason(plugin: PluginItem | null | undefined): string {
  return getPluginReadiness(plugin)?.reason || '请先在插件配置中完成 Cookies 或浏览器连接'
}

function normalizeCandidate(val: string, caseInsensitive: boolean): string {
  const s = String(val || '').trim().replace(/^@+/, '')
  return caseInsensitive ? s.toLowerCase() : s
}

function taskMatchesCandidates(
  task: PluginCrawlTask | null | undefined,
  candidates: Set<string>,
  caseInsensitive: boolean,
  creatorId?: number | null,
): boolean {
  if (!task || !task.is_single) return false
  if (
    typeof creatorId === 'number' &&
    creatorId > 0 &&
    typeof task.creator_id === 'number' &&
    task.creator_id > 0 &&
    task.creator_id === creatorId
  ) {
    return true
  }
  if (candidates.size === 0) return false
  const cli = normalizeCandidate(task.cli_token || '', caseInsensitive)
  const dkey = normalizeCandidate(task.dedup_key || '', caseInsensitive)
  const dkeyTail = dkey.includes(':') ? dkey.slice(dkey.indexOf(':') + 1) : dkey
  return (
    (Boolean(cli) && candidates.has(cli)) ||
    (Boolean(dkey) && candidates.has(dkey)) ||
    (Boolean(dkeyTail) && candidates.has(dkeyTail))
  )
}

export interface TargetTaskState {
  state: 'idle' | 'running' | 'queued'
  task?: PluginCrawlTask
  position?: number
}

export function findTargetTaskState(
  plugin: PluginItem | null | undefined,
  rawCandidates: Array<string | number | null | undefined>,
  opts?: { creatorId?: number | null },
): TargetTaskState {
  if (!plugin) return { state: 'idle' }
  const caseInsensitive = Boolean(plugin.manifest?.target_ui?.case_insensitive)
  const candidates = new Set<string>()
  for (const raw of rawCandidates) {
    if (raw === null || raw === undefined) continue
    const norm = normalizeCandidate(String(raw), caseInsensitive)
    if (norm) candidates.add(norm)
  }
  const creatorId = opts?.creatorId ?? null
  if (candidates.size === 0 && !(typeof creatorId === 'number' && creatorId > 0)) {
    return { state: 'idle' }
  }

  const active = plugin.status?.active_task
  if (
    plugin.status?.state === 'running' &&
    taskMatchesCandidates(active, candidates, caseInsensitive, creatorId)
  ) {
    return { state: 'running', task: active || undefined, position: 0 }
  }
  const queue = plugin.status?.queue || []
  for (let i = 0; i < queue.length; i++) {
    if (taskMatchesCandidates(queue[i], candidates, caseInsensitive, creatorId)) {
      return { state: 'queued', task: queue[i], position: i + 1 }
    }
  }
  return { state: 'idle' }
}

export function summarizeCrawlResults(
  pluginLabel: string,
  results: CrawlTargetResultItem[],
  trigger: 'auto_add' | 'manual',
): { message: string; hasNotReady: boolean; notReadyReason?: string } {
  const started = results.filter((r) => r.status === 'started')
  const queued = results.filter((r) => r.status === 'queued')
  const running = results.filter((r) => r.status === 'already_running')
  const deduped = results.filter((r) => r.status === 'deduped')
  const notReady = results.filter((r) => r.status === 'not_ready')
  const invalid = results.filter((r) => r.status === 'invalid')

  if (started.length > 0 && queued.length === 0) {
    const label = started[0].display_label || pluginLabel
    return {
      message: started[0].mode === 'traverse' ? `已开始遍历补全：${label}` : `已开始同步：${label}`,
      hasNotReady: false,
    }
  }
  if (started.length > 0 && queued.length > 0) {
    return {
      message: `已开始同步 ${started[0].display_label || ''}，另有 ${queued.length} 项已加入队列`,
      hasNotReady: false,
    }
  }
  if (queued.length > 0) {
    if (queued.length === 1) {
      const q = queued[0]
      return {
        message: `已加入 ${pluginLabel} 队列（第 ${q.position ?? 1} 位）：${q.display_label || ''}`,
        hasNotReady: false,
      }
    }
    return {
      message: `已将 ${queued.length} 项加入 ${pluginLabel} 爬取队列`,
      hasNotReady: false,
    }
  }
  if (deduped.length > 0) {
    const d = deduped[0]
    if (d.upgraded) {
      return {
        message: `已将队列中的 ${d.display_label || ''} 升级为遍历补全`,
        hasNotReady: false,
      }
    }
    return {
      message: `${d.display_label || '目标'} 已在队列中（第 ${d.position ?? 1} 位）`,
      hasNotReady: false,
    }
  }
  if (running.length > 0) {
    return {
      message: `${running[0].display_label || '目标'} 正在同步中`,
      hasNotReady: false,
    }
  }
  if (notReady.length > 0) {
    const reason = notReady[0].reason || '尚未就绪'
    if (trigger === 'auto_add') {
      return {
        message: `已保存目标（${reason}，未自动开爬）`,
        hasNotReady: true,
        notReadyReason: reason,
      }
    }
    return {
      message: `${pluginLabel}：${reason}`,
      hasNotReady: true,
      notReadyReason: reason,
    }
  }
  if (invalid.length > 0) {
    return {
      message: invalid[0].reason || '无法识别的单目标标识',
      hasNotReady: false,
    }
  }
  return { message: '', hasNotReady: false }
}
