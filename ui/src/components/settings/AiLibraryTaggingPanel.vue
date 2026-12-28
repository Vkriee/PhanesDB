<!-- @role: 设置页全库现有图库 AI 打标进度监控与自动打标开关面板 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api, formatNumber } from '../../api'
import {
  cancelAiLibraryTagJob,
  getAiLibraryFailedWorks,
  getAiLibraryTagStats,
  startAiLibraryTagJob,
} from '../../api/aiLibraryTag'
import { aiCoverageSyncTick, useAiLibraryRealtimeSignals } from '../../composables/useRealtimeSync'
import { ICONS } from '../../icons'
import type {
  AiFailedWorkItem,
  AiLibraryTagJobState,
  AiLibraryTagStats,
  AiPacingMode,
} from '../../types'
import FluentSelect from '../FluentSelect.vue'
import AiFailedWorksStrip from './AiFailedWorksStrip.vue'

const props = withDefaults(
  defineProps<{
    autoTagOnIngest: boolean
    pacingMode?: AiPacingMode
    runtimeReady?: boolean
    busyDisabled?: boolean
  }>(),
  {
    pacingMode: 'balanced',
    runtimeReady: true,
    busyDisabled: false,
  },
)

const emit = defineEmits<{
  (e: 'toggleAutoTag', value: boolean): void
  (e: 'pacingModeChange', value: AiPacingMode): void
  (e: 'openFailedWorksFolder'): void
  (e: 'notify', message: string): void
}>()

const pacingOptions = [
  { label: '低占用 · 后台静默', value: 'eco' },
  { label: '平衡 · 推荐', value: 'balanced' },
  { label: '高速优先', value: 'fast' },
  { value: 'max', label: '极速 · 不限速' },
]

const localPacingMode = ref<AiPacingMode>(props.pacingMode)
const savingPacing = ref(false)

watch(
  () => props.pacingMode,
  (val) => {
    localPacingMode.value = val || 'balanced'
  },
)

const { lastAiLibraryTagEvent } = useAiLibraryRealtimeSignals()

const stats = ref<AiLibraryTagStats>({
  total_images: 0,
  tagged_images: 0,
  pending_images: 0,
  percent: 0,
  active_wd_model: '',
})
const job = ref<AiLibraryTagJobState | null>(null)
const loadingStats = ref(false)
const submitting = ref(false)
const failedItems = ref<AiFailedWorkItem[]>([])
const failedTotal = ref(0)
const failedHasMore = ref(false)
const loadingFailed = ref(false)
const loadingMoreFailed = ref(false)

let statsAbort: AbortController | null = null
let requestGen = 0
let failedAbort: AbortController | null = null
let loadMoreAbort: AbortController | null = null
let failedGen = 0
let lastSeenFailedInRun = 0
const FAILED_PAGE_SIZE = 60

const isRunning = computed(() => {
  const s = job.value?.status
  return s === 'running' || s === 'queued'
})

const statusBadge = computed<{ text: string; cls: string }>(() => {
  const s = job.value?.status || ''
  if (s === 'running') return { text: '运行中', cls: 'warn' }
  if (s === 'queued') return { text: '排队中', cls: 'warn' }
  if (s === 'completed') return { text: '已完成', cls: 'ok' }
  if (s === 'cancelled') return { text: '已取消', cls: 'muted' }
  if (s === 'failed') return { text: '失败', cls: 'danger' }
  return { text: '空闲', cls: 'muted' }
})

const displayTotal = computed(() => {
  if (isRunning.value && job.value && job.value.total_images >= 0) {
    return job.value.total_images
  }
  return stats.value.total_images
})

const displayTagged = computed(() => {
  if (isRunning.value && job.value && job.value.tagged_images >= 0) {
    return job.value.tagged_images
  }
  return stats.value.tagged_images
})

const displayPending = computed(() => {
  if (isRunning.value && job.value && job.value.pending_images >= 0) {
    return job.value.pending_images
  }
  return stats.value.pending_images
})

const displayPercent = computed(() => {
  const raw = isRunning.value && job.value ? job.value.percent : stats.value.percent
  if (!Number.isFinite(raw)) {
    return displayTotal.value > 0 ? (displayTagged.value / displayTotal.value) * 100 : 0
  }
  return Math.max(0, Math.min(100, raw))
})

const speedText = computed(() => {
  if (!isRunning.value || !job.value) return '—'
  const speed = Number(job.value.speed_ips || 0)
  return Number.isFinite(speed) && speed > 0 ? `${speed.toFixed(1)} 张/秒` : '0.0 张/秒'
})

const progressBarClass = computed(() => {
  const s = job.value?.status
  if (s === 'failed') return 'is-failed'
  if (s === 'completed' || (displayTotal.value > 0 && displayPending.value === 0 && !isRunning.value)) {
    return 'is-done'
  }
  return ''
})

const buttonDisabled = computed(() => {
  if (submitting.value || props.busyDisabled) return true
  if (!isRunning.value && !props.runtimeReady) return true
  return false
})

async function refreshStats() {
  statsAbort?.abort()
  const controller = new AbortController()
  statsAbort = controller
  const gen = ++requestGen
  loadingStats.value = true
  try {
    const res = await getAiLibraryTagStats(controller.signal)
    if (gen !== requestGen) return
    if (res.stats) stats.value = res.stats
    if ('job' in res) job.value = res.job ?? null
  } catch (e: any) {
    if (e?.name === 'AbortError' || gen !== requestGen) return
  } finally {
    if (gen === requestGen) loadingStats.value = false
  }
}

async function refreshFailedWorks() {
  failedAbort?.abort()
  loadMoreAbort?.abort()
  loadMoreAbort = null
  loadingMoreFailed.value = false
  const controller = new AbortController()
  failedAbort = controller
  const gen = ++failedGen
  loadingFailed.value = true
  try {
    const res = await getAiLibraryFailedWorks(FAILED_PAGE_SIZE, 0, controller.signal)
    if (gen !== failedGen) return
    failedItems.value = Array.isArray(res.items) ? res.items : []
    failedTotal.value = Math.max(0, Number(res.total || 0))
    failedHasMore.value = Boolean(res.has_more)
  } catch (e: any) {
    if (e?.name === 'AbortError' || gen !== failedGen) return
  } finally {
    if (gen === failedGen) loadingFailed.value = false
  }
}

async function loadMoreFailedWorks() {
  if (loadingMoreFailed.value || !failedHasMore.value) return
  loadMoreAbort?.abort()
  const controller = new AbortController()
  loadMoreAbort = controller
  const gen = failedGen
  loadingMoreFailed.value = true
  try {
    const res = await getAiLibraryFailedWorks(
      FAILED_PAGE_SIZE,
      failedItems.value.length,
      controller.signal,
    )
    if (gen !== failedGen) return
    const next = Array.isArray(res.items) ? res.items : []
    const seen = new Set(failedItems.value.map((x) => `${x.source}:${x.work_id}`))
    failedItems.value = [...failedItems.value, ...next.filter((x) => !seen.has(`${x.source}:${x.work_id}`))]
    failedTotal.value = Math.max(0, Number(res.total || failedItems.value.length))
    failedHasMore.value = Boolean(res.has_more)
  } catch (e: any) {
    if (e?.name !== 'AbortError') emit('notify', `加载更多失败作品异常：${e?.message || e}`)
  } finally {
    if (loadMoreAbort === controller) loadMoreAbort = null
    if (gen === failedGen) loadingMoreFailed.value = false
  }
}

async function onPrimaryAction() {
  if (submitting.value) return
  submitting.value = true
  try {
    if (isRunning.value) {
      const res = await cancelAiLibraryTagJob()
      if (res.job) job.value = res.job
      emit('notify', '已请求停止全库 AI 打标')
    } else {
      const res = await startAiLibraryTagJob()
      if (res.stats) stats.value = res.stats
      if (res.job) job.value = res.job
      emit('notify', '已启动现有图库 AI 打标')
    }
  } catch (e: any) {
    emit('notify', `${isRunning.value ? '停止' : '启动'}全库打标失败：${e?.message || e}`)
    void refreshStats()
  } finally {
    submitting.value = false
  }
}

async function onPacingChange(rawMode: string) {
  const nextMode = (rawMode || 'balanced') as AiPacingMode
  if (savingPacing.value || nextMode === localPacingMode.value) return
  const prevMode = localPacingMode.value
  localPacingMode.value = nextMode
  savingPacing.value = true
  try {
    const res = await api.aiTagSwitchModels({ pacing_mode: nextMode })
    const applied = (res.config?.pacing_mode || nextMode) as AiPacingMode
    localPacingMode.value = applied
    emit('pacingModeChange', applied)
    emit('notify', '已更新现有图库打标防卡顿档位')
  } catch (e: any) {
    localPacingMode.value = prevMode
    emit('notify', `切换防卡顿档位失败：${e?.message || e}`)
  } finally {
    savingPacing.value = false
  }
}

function handleToggleAutoTag() {
  if (props.busyDisabled) return
  emit('toggleAutoTag', !props.autoTagOnIngest)
}

function onVisibilityChange() {
  if (document.visibilityState === 'visible') {
    void refreshStats()
    void refreshFailedWorks()
  }
}

watch(lastAiLibraryTagEvent, (ev) => {
  if (!ev?.job) return
  job.value = ev.job
  stats.value = {
    ...stats.value,
    total_images: ev.job.total_images,
    tagged_images: ev.job.tagged_images,
    pending_images: ev.job.pending_images,
    percent: ev.job.percent,
  }
  const curFailed = Number(ev.job.failed_in_run || 0)
  if (curFailed > lastSeenFailedInRun) {
    lastSeenFailedInRun = curFailed
    void refreshFailedWorks()
  }
  if (ev.type === 'ai_library_tag_done') {
    lastSeenFailedInRun = 0
    if (ev.job.status === 'completed') {
      emit('notify', `全库 AI 打标完成：本轮处理 ${formatNumber(ev.job.processed_in_run)} 项`)
    } else if (ev.job.status === 'cancelled') {
      emit('notify', `全库 AI 打标已取消：本轮已处理 ${formatNumber(ev.job.processed_in_run)} 项`)
    } else if (ev.job.status === 'failed') {
      emit('notify', `全库 AI 打标失败：${ev.job.error || '未知错误'}`)
    }
    void refreshStats()
    void refreshFailedWorks()
  }
})

watch(aiCoverageSyncTick, () => {
  void refreshFailedWorks()
})

onMounted(() => {
  void refreshStats()
  void refreshFailedWorks()
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onBeforeUnmount(() => {
  statsAbort?.abort()
  failedAbort?.abort()
  loadMoreAbort?.abort()
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<template>
  <div class="ai-lib-wrap">
    <div class="s-card s-card-col">
      <div class="s-row-top" data-tip="仅处理尚未打标的图片与视频关键帧，可随时暂停并在下次继续">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.db"></div>
          <div class="s-info">
            <div class="s-name">
              现有图库打标
              <span class="ai-pill" :class="statusBadge.cls">{{ statusBadge.text }}</span>
            </div>
            <div v-if="loadingStats && displayTotal === 0" class="s-hint">
              正在统计全库待打标图片与视频…
            </div>
            <div v-else class="s-hint info-detail-only">
              仅处理尚未打标的图片与视频关键帧，可随时暂停并在下次继续
            </div>
          </div>
        </div>
        <button
          type="button"
          class="act-btn"
          :class="isRunning ? 'act-btn-danger' : 'act-btn-primary'"
          :disabled="buttonDisabled"
          @click="onPrimaryAction"
        >
          {{ isRunning ? (submitting ? '停止中…' : '停止打标') : submitting ? '启动中…' : '开始打标' }}
        </button>
      </div>

      <div class="ai-lib-progress">
        <div class="ai-progress-track" role="progressbar" :aria-valuenow="Math.round(displayPercent)" aria-valuemin="0" aria-valuemax="100">
          <div
            class="ai-progress-fill"
            :class="progressBarClass"
            :style="{ width: `${displayPercent}%` }"
          ></div>
        </div>

        <div class="ai-metrics-grid">
          <div class="ai-metric-item">
            <span class="ai-metric-label">总媒体</span>
            <span class="ai-metric-value">{{ formatNumber(displayTotal) }}</span>
          </div>
          <div class="ai-metric-item">
            <span class="ai-metric-label">已打标</span>
            <span class="ai-metric-value">{{ formatNumber(displayTagged) }}</span>
          </div>
          <div class="ai-metric-item">
            <span class="ai-metric-label">待打标</span>
            <span class="ai-metric-value">{{ formatNumber(displayPending) }}</span>
          </div>
          <div class="ai-metric-item">
            <span class="ai-metric-label">进度</span>
            <span class="ai-metric-value">{{ displayPercent.toFixed(1) }}%</span>
          </div>
          <div class="ai-metric-item">
            <span class="ai-metric-label">速度</span>
            <span class="ai-metric-value">{{ speedText }}</span>
          </div>
        </div>

        <div v-if="isRunning && job?.current_source" class="ai-lib-meta">
          当前数据源：{{ job.current_source }}
          <span v-if="job.processed_in_run > 0">· 本轮已处理 {{ formatNumber(job.processed_in_run) }} 张</span>
          <span v-if="job.failed_in_run > 0">· 失败 {{ formatNumber(job.failed_in_run) }} 张</span>
        </div>
        <div v-else-if="job?.status === 'failed' && job.error" class="ai-lib-meta is-error">
          错误信息：{{ job.error }}
        </div>
      </div>

      <AiFailedWorksStrip
        v-if="failedTotal > 0"
        :items="failedItems"
        :total="failedTotal"
        :loading="loadingFailed"
        :has-more="failedHasMore"
        :loading-more="loadingMoreFailed"
        @open-failed-folder="emit('openFailedWorksFolder')"
        @load-more="loadMoreFailedWorks"
      />

      <div class="ai-lib-pacing" data-tip="仅作用于现有图库打标，单文件夹与新入库任务默认使用平衡档位">
        <div class="ai-lib-pacing-info">
          <div class="ai-lib-pacing-title">
            <span class="ai-lib-pacing-ico" v-html="ICONS.bolt"></span>
            <span>防卡顿档位</span>
          </div>
          <div class="s-hint info-detail-only">
            仅作用于现有图库打标；单文件夹与新入库任务默认使用平衡档位
          </div>
          <div v-if="localPacingMode === 'max'" class="s-hint s-hint-warn">
            最高速会占满显卡，期间界面可能明显卡顿
          </div>
          <div v-else class="s-hint s-hint-warn info-detail-only">
            最高速会占满显卡，可能影响界面流畅度
          </div>
        </div>
        <FluentSelect
          :model-value="localPacingMode"
          :options="pacingOptions"
          min-width="210px"
          @update:model-value="onPacingChange($event)"
        />
      </div>
    </div>

    <div class="s-card" data-tip="单个作品下载完成后自动在后台打标">
      <div class="s-left">
        <div class="s-ico" v-html="ICONS.syncUpdate"></div>
        <div class="s-info">
          <div class="s-name">新入库自动打标</div>
          <div class="s-hint info-detail-only">单个作品下载完成后自动在后台打标</div>
        </div>
      </div>
      <div class="s-ctrl">
        <span>{{ props.autoTagOnIngest ? '开' : '关' }}</span>
        <div
          class="fluent-switch"
          :class="{ on: props.autoTagOnIngest, disabled: props.busyDisabled }"
          role="switch"
          tabindex="0"
          :aria-checked="props.autoTagOnIngest"
          @click="handleToggleAutoTag"
          @keydown.enter.prevent="handleToggleAutoTag"
          @keydown.space.prevent="handleToggleAutoTag"
        ></div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.ai-lib-wrap {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.s-card {
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  border-radius: 6px;
  min-height: 52px;
  padding: 11px 18px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
}
.s-card-col {
  flex-direction: column;
  align-items: stretch;
  gap: 12px;
}
.s-row-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.s-left {
  display: flex;
  align-items: center;
  gap: 16px;
  min-width: 0;
}
.s-info {
  min-width: 0;
}
.s-ico {
  color: var(--text-secondary);
  width: 22px;
  display: flex;
  justify-content: center;
  flex-shrink: 0;
}
.s-name {
  font-size: 13.5px;
  color: var(--text-primary);
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.s-hint {
  font-size: 12px;
  color: var(--text-muted);
  margin-top: 2px;
}
.s-ctrl {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 12.5px;
  color: var(--text-secondary);
  flex-shrink: 0;
}
.fluent-switch.disabled {
  opacity: 0.55;
  pointer-events: none;
}
.ai-pill {
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
}
.ai-pill.ok {
  color: var(--status-success);
  background: var(--status-success-bg);
  border: 1px solid var(--status-success-border);
}
.ai-pill.warn {
  color: var(--status-warning);
  background: var(--status-warning-bg);
  border: 1px solid var(--status-warning-border);
}
.ai-pill.danger {
  color: var(--status-danger);
  background: var(--status-danger-bg);
  border: 1px solid var(--status-danger-border);
}
.ai-pill.muted {
  color: var(--text-secondary);
  background: var(--bg-active);
  border: 1px solid var(--border-subtle);
}
.ai-lib-progress {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.ai-progress-track {
  width: 100%;
  height: 6px;
  border-radius: 999px;
  background: var(--bg-input);
  border: 1px solid var(--border-subtle);
  overflow: hidden;
}
.ai-progress-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--accent);
  transition: width 0.28s ease;
}
.ai-progress-fill.is-done {
  background: var(--status-success);
}
.ai-progress-fill.is-failed {
  background: var(--status-danger);
}
.ai-metrics-grid {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 8px;
}
.ai-metric-item {
  background: var(--bg-surface-subtle);
  border: 1px solid var(--border-subtle);
  border-radius: 6px;
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}
.ai-metric-label {
  font-size: 11px;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.ai-metric-value {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.ai-lib-meta {
  font-size: 11.5px;
  color: var(--text-muted);
  line-height: 1.4;
}
.ai-lib-meta.is-error {
  color: var(--status-danger);
}
.ai-lib-pacing {
  border-top: 1px solid var(--border-subtle);
  padding-top: 10px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.ai-lib-pacing-info {
  min-width: 0;
}
.ai-lib-pacing-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  color: var(--text-primary);
}
.ai-lib-pacing-ico {
  color: var(--text-secondary);
  width: 15px;
  height: 15px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.s-hint-warn {
  color: var(--status-warning);
  line-height: 1.45;
}
.act-btn {
  background: var(--bg-active);
  border: 1px solid var(--border-strong);
  border-radius: 5px;
  padding: 6px 12px;
  font-size: 12px;
  color: var(--text-primary);
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
  transition: background 0.14s ease;
}
.act-btn:hover:not(:disabled) {
  background: var(--bg-hover);
}
.act-btn:disabled {
  opacity: 0.55;
  cursor: default;
}
.act-btn-primary {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}
.act-btn-primary:hover:not(:disabled) {
  background: var(--accent-hover);
}
.act-btn-danger {
  background: var(--status-danger-bg);
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}
.act-btn-danger:hover:not(:disabled) {
  background: var(--status-danger-hover);
}
@media (max-width: 720px) {
  .ai-metrics-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .ai-lib-pacing {
    flex-direction: column;
    align-items: flex-start;
  }
}
</style>
