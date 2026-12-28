<!-- @role: 设置页历史分级 0 GPU 重算操作与实时进度面板 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { formatNumber } from '../../api'
import {
  cancelAiRatingRecompute,
  getAiRatingRecomputeStatus,
  startAiRatingRecompute,
} from '../../api/aiRatingRecompute'
import { useAiRatingRecomputeSignals } from '../../composables/useRealtimeSync'
import { ICONS } from '../../icons'
import type { AiRatingRecomputeState } from '../../types'

const { lastAiRatingRecomputeEvent } = useAiRatingRecomputeSignals()

const job = ref<AiRatingRecomputeState | null>(null)
const pending = ref(false)
const requestError = ref('')

let alive = true
let statusAbort: AbortController | null = null
let wsUpdateCount = 0

const isRunning = computed(() => job.value?.status === 'running')

const displayPercent = computed(() => {
  const raw = Number(job.value?.percent ?? 0)
  if (!Number.isFinite(raw)) return 0
  return Math.max(0, Math.min(100, raw))
})

const progressBarClass = computed(() => {
  const s = job.value?.status
  if (s === 'done') return 'is-done'
  if (s === 'failed') return 'is-failed'
  return ''
})

const statusLine = computed(() => {
  const j = job.value
  if (!j || j.status === 'idle') return ''
  if (j.status === 'running') {
    const prefix = j.current_source ? `正在重算 ${j.current_source}` : '正在重算'
    return `${prefix} · 已处理 ${formatNumber(j.processed_works)} / ${formatNumber(j.total_works)} 个作品 · 已更新 ${formatNumber(j.updated_works)}（跳过锁定 ${formatNumber(j.locked_skipped)}）`
  }
  if (j.status === 'done') {
    return `重算完成：扫描 ${formatNumber(j.total_works)} 个作品，更新 ${formatNumber(j.updated_works)} 个作品（${formatNumber(j.updated_media)} 张媒体），跳过人工锁定 ${formatNumber(j.locked_skipped)} 个`
  }
  if (j.status === 'cancelled') {
    return `已中止：已处理 ${formatNumber(j.processed_works)} / ${formatNumber(j.total_works)}，已更新 ${formatNumber(j.updated_works)} 个作品`
  }
  return ''
})

const errorText = computed(() => {
  if (requestError.value) return requestError.value
  if (job.value?.status === 'failed') return job.value.error || '重算历史分级失败'
  return ''
})

async function fetchStatus() {
  statusAbort?.abort()
  const controller = new AbortController()
  statusAbort = controller
  const seqAtStart = wsUpdateCount
  try {
    const res = await getAiRatingRecomputeStatus(controller.signal)
    if (!alive || controller.signal.aborted || wsUpdateCount !== seqAtStart) return
    if (res?.job) job.value = res.job
  } catch (e: any) {
    if (!alive || e?.name === 'AbortError' || wsUpdateCount !== seqAtStart) return
    requestError.value = e?.message || String(e)
  }
}

async function onActionClick() {
  if (pending.value) return
  pending.value = true
  requestError.value = ''
  try {
    const res = isRunning.value
      ? await cancelAiRatingRecompute()
      : await startAiRatingRecompute()
    if (!alive) return
    if (res?.job) job.value = res.job
  } catch (e: any) {
    if (!alive) return
    requestError.value = e?.message || String(e)
  } finally {
    if (alive) pending.value = false
  }
}

watch(lastAiRatingRecomputeEvent, (ev) => {
  if (!alive || !ev) return
  wsUpdateCount += 1
  requestError.value = ''
  job.value = { ...ev }
})

onMounted(() => {
  void fetchStatus()
})

onBeforeUnmount(() => {
  alive = false
  statusAbort?.abort()
})
</script>

<template>
  <div class="s-card s-card-col">
    <div class="s-row-top">
      <div class="s-left">
        <div class="s-ico" v-html="ICONS.syncUpdate"></div>
        <div class="s-info">
          <div class="s-name">重算历史分级（0 GPU）</div>
          <div class="s-hint">
            按当前分级规则与活跃标签阈值重算已打标作品分级（不调用 GPU，人工锁定分级不受影响）
          </div>
        </div>
      </div>
      <button
        type="button"
        class="act-btn"
        :class="isRunning ? 'act-btn-danger' : 'act-btn-primary'"
        :disabled="pending"
        @click="onActionClick"
      >
        {{ isRunning ? '取消重算' : '重算历史分级（0 GPU）' }}
      </button>
    </div>

    <div v-if="isRunning || statusLine || errorText" class="recompute-body">
      <div
        v-if="isRunning || job?.status === 'done'"
        class="recompute-progress-track"
        role="progressbar"
        :aria-valuenow="Math.round(displayPercent)"
        aria-valuemin="0"
        aria-valuemax="100"
      >
        <div
          class="recompute-progress-fill"
          :class="progressBarClass"
          :style="{ width: `${displayPercent}%` }"
        ></div>
      </div>

      <div v-if="statusLine" class="recompute-status" :class="{ 'is-done': job?.status === 'done' }">
        {{ statusLine }}
      </div>
      <div v-if="errorText" class="recompute-error" role="alert">
        {{ errorText }}
      </div>
    </div>
  </div>
</template>

<style scoped>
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
  gap: 10px;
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
.recompute-body {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.recompute-progress-track {
  width: 100%;
  height: 6px;
  border-radius: 999px;
  background: var(--bg-input);
  border: 1px solid var(--border-subtle);
  overflow: hidden;
}
.recompute-progress-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--accent);
  transition: width 0.25s ease;
}
.recompute-progress-fill.is-done {
  background: var(--status-success);
}
.recompute-progress-fill.is-failed {
  background: var(--status-danger);
}
.recompute-status {
  font-size: 12px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
  line-height: 1.45;
}
.recompute-status.is-done {
  color: var(--status-success);
}
.recompute-error {
  font-size: 12px;
  color: var(--status-danger);
  background: var(--status-danger-bg);
  border: 1px solid var(--status-danger-border);
  border-radius: 5px;
  padding: 7px 10px;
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
</style>
