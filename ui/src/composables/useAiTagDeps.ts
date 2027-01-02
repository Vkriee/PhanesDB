// @role: 本地 AI 标注推理依赖状态管理、WS 实时进度同步与防竞态控制 Composable
import { computed, readonly, ref } from 'vue'
import {
  cancelAiDeps,
  getAiDepsStatus,
  installAiDeps,
  selectAiHardwareBackend,
  uninstallAiDeps,
} from '../api/aiTagDeps'
import type { AiDepsStatusResponse, AiDepsTaskState, AiHardwareBackend } from '../types'

const ACTIVE_STATUSES = new Set(['stopping', 'uninstalling', 'installing', 'verifying'])
const TERMINAL_STATUSES = new Set(['completed', 'failed', 'cancelled'])

const status = ref<AiDepsStatusResponse | null>(null)
const task = ref<AiDepsTaskState | null>(null)
const loading = ref(false)
const submitting = ref(false)
const depsSyncTickSource = ref(0)

let reqGen = 0
let taskMutationGen = 0
let fetchAbort: AbortController | null = null

export const aiDepsSyncTick = readonly(depsSyncTickSource)

function shouldAcceptTaskSnapshot(
  cur: AiDepsTaskState | null,
  next: AiDepsTaskState,
  source: 'http' | 'ws' | 'status',
  statusChangedDuringFetch = false,
): boolean {
  if (!cur || !cur.task_id) return true
  const curId = String(cur.task_id || '')
  const nextId = String(next.task_id || '')
  const curStatus = String(cur.status || '')
  const nextStatus = String(next.status || '')

  if (curId && nextId && curId === nextId) {
    // 同一任务绝不允许从终态倒退回进行中，也禁止发起响应的旧 stopping 快照覆盖已推进的状态
    if (TERMINAL_STATUSES.has(curStatus) && !TERMINAL_STATUSES.has(nextStatus)) return false
    if (source === 'http' && nextStatus === 'stopping' && curStatus !== 'stopping') return false
    const curUpdated = Number(cur.updated_at || 0)
    const nextUpdated = Number(next.updated_at || 0)
    if (curUpdated > 0 && nextUpdated > 0 && nextUpdated < curUpdated) return false
    if (curStatus === nextStatus && (next.logs?.length || 0) < (cur.logs?.length || 0)) return false
    return true
  }

  if (source === 'http') return Boolean(nextId)
  if (!nextId && (ACTIVE_STATUSES.has(curStatus) || statusChangedDuringFetch)) return false
  const curStarted = Number(cur.started_at || 0)
  const nextStarted = Number(next.started_at || 0)
  if (curStarted > 0 && nextStarted > 0 && nextStarted < curStarted) return false
  if (statusChangedDuringFetch && source === 'status') return false
  return true
}

function applyTaskSnapshot(
  nextTask: AiDepsTaskState | undefined,
  source: 'http' | 'ws' | 'status',
  statusChangedDuringFetch = false,
): boolean {
  if (!nextTask || typeof nextTask !== 'object') return false
  if (!shouldAcceptTaskSnapshot(task.value, nextTask, source, statusChangedDuringFetch)) return false
  task.value = nextTask
  if (status.value) {
    status.value = { ...status.value, task: nextTask }
  }
  taskMutationGen += 1
  return true
}

/** 供 useRealtimeSync 调用：处理 ai_deps_install_progress 实时推送。 */
export function handleAiDepsInstallEvent(data: AiDepsTaskState | undefined): void {
  if (!data || typeof data !== 'object') return
  const prevStatus = String(task.value?.status || '')
  if (!applyTaskSnapshot(data, 'ws')) return
  const curStatus = String(data.status || '')
  if (ACTIVE_STATUSES.has(prevStatus) && TERMINAL_STATUSES.has(curStatus)) {
    depsSyncTickSource.value += 1
    void refreshAiDepsStatus(true)
  }
}

export async function refreshAiDepsStatus(silent = false): Promise<AiDepsStatusResponse | null> {
  fetchAbort?.abort()
  const ac = new AbortController()
  fetchAbort = ac
  const gen = ++reqGen
  const startTaskGen = taskMutationGen
  if (!silent) loading.value = true
  try {
    const res = await getAiDepsStatus(ac.signal)
    if (gen !== reqGen || ac.signal.aborted) return null
    const taskMutated = taskMutationGen !== startTaskGen
    const keptTask = task.value
    status.value = res
    if (res.task) {
      if (!applyTaskSnapshot(res.task, 'status', taskMutated) && keptTask) {
        status.value = { ...res, task: keptTask }
      }
    }
    return status.value
  } catch (err: any) {
    if (ac.signal.aborted || err?.name === 'AbortError') return null
    throw err
  } finally {
    if (gen === reqGen && !silent) loading.value = false
    if (fetchAbort === ac) fetchAbort = null
  }
}

export function abortAiDepsRequests(): void {
  fetchAbort?.abort()
  fetchAbort = null
}

export function useAiTagDeps() {
  const isBusy = computed(() => ACTIVE_STATUSES.has(String(task.value?.status || '')))

  async function runInstall(backend: 'cpu' | 'nvidia' | 'amd', force = false): Promise<void> {
    if (submitting.value) return
    submitting.value = true
    try {
      const res = await installAiDeps(backend, force)
      applyTaskSnapshot(res.task, 'http')
    } finally {
      submitting.value = false
    }
  }

  async function runUninstall(): Promise<void> {
    if (submitting.value) return
    submitting.value = true
    try {
      const res = await uninstallAiDeps()
      applyTaskSnapshot(res.task, 'http')
    } finally {
      submitting.value = false
    }
  }

  async function runCancel(): Promise<void> {
    const res = await cancelAiDeps()
    applyTaskSnapshot(res.task, 'http')
  }

  async function runSelectBackend(backend: AiHardwareBackend): Promise<void> {
    if (submitting.value) return
    submitting.value = true
    try {
      await selectAiHardwareBackend(backend)
      depsSyncTickSource.value += 1
      await refreshAiDepsStatus(true)
    } finally {
      submitting.value = false
    }
  }

  return {
    status,
    task,
    loading,
    submitting,
    isBusy,
    refreshAiDepsStatus,
    abortAiDepsRequests,
    runInstall,
    runUninstall,
    runCancel,
    runSelectBackend,
  }
}
