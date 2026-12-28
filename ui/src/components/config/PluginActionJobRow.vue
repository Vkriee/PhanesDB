<!-- @role: Schema 驱动的插件后台长任务控制行（状态恢复、WS 进度订阅、启动与取消） -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { cancelPluginJob, getPluginJobStatus, startPluginJob } from '../../api/plugins'
import type { PluginJobState } from '../../types'

const PLUGIN_JOB_EVENT = 'phanes:plugin-job-update'
const FALLBACK_POLL_INTERVAL_MS = 2500
const WS_STALE_THRESHOLD_MS = 3000

const ERROR_MESSAGES: Record<string, string> = {
  llm_not_configured:
    '语言模型未配置或不可用，请先在「全局插件设置 → 语言模型」或本插件「语言模型」页完成配置',
  job_already_running: '当前已有同类任务正在运行，已同步最新进度',
  invalid_request: '请求参数无效，请检查配置后重试',
  invalid_job_type: '不支持的任务类型',
  plugin_not_found: '未找到对应插件',
  job_not_found: '未找到对应后台任务',
}

const props = defineProps<{
  pluginId: string
  field: Record<string, any>
  formConfig?: Record<string, any>
}>()

const emit = defineEmits<{
  (e: 'notify', text: string): void
}>()

const job = ref<PluginJobState | null>(null)
const loading = ref(false)
const starting = ref(false)
const cancelling = ref(false)
const actionError = ref('')

let fetchSeq = 0
let activeAbort: AbortController | null = null
let fallbackTimer: ReturnType<typeof setInterval> | null = null
let lastWsAt = 0
let lastObservedRunningJobId = ''
let lastNotifiedTerminalKey = ''

const jobType = computed(() => String(props.field.job_type || 'translate_existing_titles'))
const isRunning = computed(() => job.value?.status === 'running')
const hasFinishedOnce = computed(
  () =>
    job.value?.status === 'completed' ||
    job.value?.status === 'cancelled' ||
    job.value?.status === 'failed',
)
const allTranslated = computed(
  () => Boolean(job.value) && job.value!.total_works > 0 && job.value!.pending_works === 0,
)
const progressPercent = computed(() => {
  const p = Number(job.value?.percent ?? 0)
  return Number.isFinite(p) ? Math.max(0, Math.min(100, p)) : 0
})

const startButtonLabel = computed(() => {
  if (starting.value) return '启动中...'
  if (allTranslated.value && !isRunning.value) return '重新检查'
  if (hasFinishedOnce.value) return '再次翻译'
  return String(props.field.action_label || '开始翻译')
})

const statusBadge = computed<{ label: string; tone: 'neutral' | 'accent' | 'success' | 'warning' | 'danger' } | null>(() => {
  if (!job.value) return null
  if (job.value.status === 'running') return { label: '运行中', tone: 'accent' }
  if (job.value.status === 'completed') return { label: '已完成', tone: 'success' }
  if (job.value.status === 'cancelled') return { label: '已取消', tone: 'warning' }
  if (job.value.status === 'failed') return { label: '异常中止', tone: 'danger' }
  if (job.value.total_works > 0 && job.value.pending_works === 0) {
    return { label: '全部已翻译', tone: 'success' }
  }
  return null
})

function formatError(err: unknown): string {
  const raw = err instanceof Error ? err.message : String(err || '操作失败')
  return ERROR_MESSAGES[raw] || raw
}

function stopFallbackPolling() {
  if (fallbackTimer) {
    clearInterval(fallbackTimer)
    fallbackTimer = null
  }
}

function syncFallbackPolling() {
  if (isRunning.value) {
    if (!fallbackTimer) {
      fallbackTimer = setInterval(() => {
        if (!isRunning.value) {
          stopFallbackPolling()
          return
        }
        if (Date.now() - lastWsAt >= WS_STALE_THRESHOLD_MS) {
          void fetchStatus(true)
        }
      }, FALLBACK_POLL_INTERVAL_MS)
    }
  } else {
    stopFallbackPolling()
  }
}

function applyJobState(next: PluginJobState) {
  const prevStatus = job.value?.status
  const prevJobId = job.value?.job_id || ''
  job.value = next

  if (next.status === 'running') {
    lastObservedRunningJobId = next.job_id || prevJobId
    actionError.value = ''
  } else if (
    (next.status === 'completed' || next.status === 'cancelled' || next.status === 'failed') &&
    (prevStatus === 'running' || (next.job_id && next.job_id === lastObservedRunningJobId))
  ) {
    const terminalKey = `${next.job_id}:${next.status}`
    if (terminalKey !== lastNotifiedTerminalKey) {
      lastNotifiedTerminalKey = terminalKey
      lastObservedRunningJobId = ''
      if (next.status === 'completed') {
        emit(
          'notify',
          `标题翻译完成：已翻译 ${next.updated_works} 本 · 跳过 ${next.skipped_works} · 失败 ${next.failed_works}`,
        )
      } else if (next.status === 'cancelled') {
        emit('notify', `标题翻译已取消：已完成 ${next.updated_works} 本`)
      } else if (next.status === 'failed') {
        emit('notify', `标题翻译异常中止：${next.error || '请查看提示信息'}`)
      }
    }
  }
  syncFallbackPolling()
}

function cancelActiveFetch() {
  if (activeAbort) {
    activeAbort.abort()
    activeAbort = null
  }
}

async function fetchStatus(silent = false) {
  if (!props.pluginId || !jobType.value) return
  cancelActiveFetch()
  const seq = ++fetchSeq
  const ctrl = new AbortController()
  activeAbort = ctrl
  if (!silent) loading.value = true
  try {
    const res = await getPluginJobStatus(props.pluginId, jobType.value, ctrl.signal)
    if (seq !== fetchSeq) return
    if (res && res.status) {
      applyJobState(res)
    }
  } catch (err: any) {
    if (ctrl.signal.aborted || seq !== fetchSeq) return
    if (!silent) {
      actionError.value = formatError(err)
    }
  } finally {
    if (activeAbort === ctrl) activeAbort = null
    if (!silent && seq === fetchSeq) loading.value = false
  }
}

function handleJobEvent(ev: Event) {
  const detail = (ev as CustomEvent<PluginJobState | undefined>).detail
  if (!detail) return
  if (detail.plugin_id !== props.pluginId || detail.job_type !== jobType.value) return
  lastWsAt = Date.now()
  applyJobState(detail)
}

async function onStart() {
  if (starting.value || isRunning.value || !props.pluginId) return
  starting.value = true
  actionError.value = ''
  try {
    const res = await startPluginJob(props.pluginId, jobType.value, {
      config_override: props.formConfig,
      action_params:
        props.field.action_params && typeof props.field.action_params === 'object'
          ? props.field.action_params
          : undefined,
    })
    if (res && res.status) {
      lastWsAt = Date.now()
      applyJobState(res)
    }
  } catch (err: unknown) {
    const raw = err instanceof Error ? err.message : String(err || '')
    actionError.value = formatError(err)
    if (raw === 'job_already_running') {
      await fetchStatus(true)
    }
  } finally {
    starting.value = false
  }
}

async function onCancel() {
  if (cancelling.value || !isRunning.value || !props.pluginId) return
  cancelling.value = true
  actionError.value = ''
  try {
    const res = await cancelPluginJob(props.pluginId, jobType.value)
    if (res && res.status) {
      applyJobState(res)
    }
  } catch (err: unknown) {
    actionError.value = formatError(err)
  } finally {
    cancelling.value = false
  }
}

watch(
  () => [props.pluginId, jobType.value],
  () => {
    lastObservedRunningJobId = ''
    lastNotifiedTerminalKey = ''
    actionError.value = ''
    job.value = null
    stopFallbackPolling()
    void fetchStatus()
  },
)

onMounted(() => {
  window.addEventListener(PLUGIN_JOB_EVENT, handleJobEvent)
  void fetchStatus()
})

onBeforeUnmount(() => {
  window.removeEventListener(PLUGIN_JOB_EVENT, handleJobEvent)
  cancelActiveFetch()
  stopFallbackPolling()
})
</script>

<template>
  <div class="job-row">
    <div class="job-head">
      <div class="job-meta" :data-tip="field.hint || undefined">
        <div class="job-title-line">
          <span class="job-title">{{ field.label }}</span>
          <span v-if="statusBadge" class="job-badge" :class="statusBadge.tone">
            {{ statusBadge.label }}
          </span>
        </div>
        <div v-if="field.hint" class="job-hint info-detail-only">{{ field.hint }}</div>
      </div>

      <div class="job-actions">
        <button
          v-if="isRunning"
          type="button"
          class="job-btn danger"
          :disabled="cancelling"
          @click="onCancel"
        >
          {{ cancelling ? '取消中...' : '取消' }}
        </button>
        <button
          v-else
          type="button"
          class="job-btn"
          :class="allTranslated ? 'secondary' : 'primary'"
          :disabled="starting || loading"
          @click="onStart"
        >
          {{ startButtonLabel }}
        </button>
      </div>
    </div>

    <!-- 进度条与统计信息 -->
    <div v-if="loading && !job" class="job-stats-line">正在读取任务状态...</div>

    <template v-else-if="job">
      <div v-if="isRunning" class="job-progress-wrap">
        <div class="job-progress-track">
          <div class="job-progress-fill" :style="{ width: `${progressPercent}%` }"></div>
        </div>
        <div class="job-stats-line running">
          <span>
            已处理 {{ job.processed_works }} / {{ job.total_works || job.pending_works }}（{{ progressPercent }}%）
          </span>
          <span class="stat-dot">·</span>
          <span>已翻译 {{ job.updated_works }}</span>
          <span class="stat-dot">·</span>
          <span>跳过 {{ job.skipped_works }}</span>
          <span class="stat-dot">·</span>
          <span :class="{ 'stat-danger': job.failed_works > 0 }">失败 {{ job.failed_works }}</span>
          <span v-if="job.model" class="stat-model">{{ job.model }}</span>
        </div>
      </div>

      <div
        v-else-if="job.status === 'completed' || job.status === 'cancelled'"
        class="job-summary"
        :class="job.status === 'completed' ? 'success' : 'warning'"
      >
        <span>
          {{ job.status === 'completed' ? '本轮完成' : '已取消' }}：
          已翻译 {{ job.updated_works }} 本
          <template v-if="job.updated_rows > job.updated_works">
            （同步 {{ job.updated_rows }} 条记录）
          </template>
          · 跳过 {{ job.skipped_works }}
          · 失败 {{ job.failed_works }}
        </span>
        <span class="stat-sep">
          待翻 {{ job.pending_works }} / 总计 {{ job.total_works }}
        </span>
      </div>

      <div v-else-if="job.status === 'failed'" class="job-banner danger">
        <span class="banner-text">
          {{ job.error || '批量翻译任务异常中止，请检查语言模型配置后重试' }}
        </span>
        <span class="banner-meta">
          待翻 {{ job.pending_works }} / 总计 {{ job.total_works }}
        </span>
      </div>

      <div v-else class="job-stats-line">
        <template v-if="job.total_works === 0">暂无已入库本子</template>
        <template v-else>
          待翻 <strong>{{ job.pending_works }}</strong>
          <span class="stat-dot">·</span>
          已翻 {{ job.translated_works }}
          <span class="stat-dot">·</span>
          总计 {{ job.total_works }}
          <span v-if="job.pending_works === 0" class="stat-all-done">全部已翻译</span>
        </template>
      </div>
    </template>

    <div v-if="actionError" class="job-banner danger">
      <span class="banner-text">{{ actionError }}</span>
    </div>
  </div>
</template>

<style scoped>
.job-row {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 13px 16px;
  border-bottom: 1px solid var(--border-subtle);
  transition: background 0.14s ease;
}
.job-row:last-child {
  border-bottom: none;
}
.job-row:hover {
  background: var(--bg-surface-subtle);
}

.job-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
}

.job-meta {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  flex: 1;
}

.job-title-line {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.job-title {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-primary);
  line-height: 1.35;
}

.job-hint {
  font-size: 11.5px;
  color: var(--text-muted);
  line-height: 1.45;
}

.job-badge {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-muted);
  font-weight: 500;
}
.job-badge.accent {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}
.job-badge.success {
  background: var(--status-success-bg);
  border-color: var(--status-success-border);
  color: var(--status-success);
}
.job-badge.warning {
  background: var(--status-warning-bg);
  border-color: var(--status-warning-border);
  color: var(--status-warning);
}
.job-badge.danger {
  background: var(--status-danger-bg);
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}

.job-actions {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 8px;
}

.job-btn {
  height: 30px;
  padding: 0 14px;
  border-radius: 8px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-primary);
  transition: background 0.14s ease, border-color 0.14s ease, opacity 0.14s ease;
}
.job-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.job-btn.primary {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}
.job-btn.primary:not(:disabled):hover {
  background: var(--accent-hover);
  border-color: var(--accent);
}
.job-btn.secondary:not(:disabled):hover {
  border-color: var(--border-strong);
  background: var(--bg-active);
}
.job-btn.danger {
  background: var(--status-danger-bg);
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}
.job-btn.danger:not(:disabled):hover {
  background: var(--status-danger-hover);
}

.job-progress-wrap {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.job-progress-track {
  width: 100%;
  height: 6px;
  border-radius: 999px;
  background: var(--bg-input);
  border: 1px solid var(--border-subtle);
  overflow: hidden;
}

.job-progress-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--accent);
  transition: width 0.2s ease;
}

.job-stats-line {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 11.5px;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}
.job-stats-line strong {
  color: var(--text-primary);
  font-weight: 600;
}
.job-stats-line.running {
  color: var(--text-secondary);
}

.stat-dot {
  color: var(--text-muted);
}
.stat-danger {
  color: var(--status-danger);
  font-weight: 500;
}
.stat-model {
  margin-left: auto;
  color: var(--text-muted);
}
.stat-all-done {
  margin-left: 4px;
  color: var(--status-success);
  font-weight: 500;
}

.job-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 7px 11px;
  border-radius: 8px;
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
  border: 1px solid var(--border-subtle);
}
.job-summary.success {
  background: var(--status-success-bg);
  border-color: var(--status-success-border);
  color: var(--status-success);
}
.job-summary.warning {
  background: var(--status-warning-bg);
  border-color: var(--status-warning-border);
  color: var(--status-warning);
}
.stat-sep {
  color: var(--text-muted);
}

.job-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 7px 11px;
  border-radius: 8px;
  font-size: 11.5px;
  line-height: 1.45;
  border: 1px solid var(--border-subtle);
}
.job-banner.danger {
  background: var(--status-danger-bg);
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}
.banner-text {
  min-width: 0;
  word-break: break-word;
}
.banner-meta {
  flex-shrink: 0;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}

@media (max-width: 780px) {
  .job-head {
    flex-direction: column;
    align-items: flex-start;
    gap: 10px;
  }
}
</style>
