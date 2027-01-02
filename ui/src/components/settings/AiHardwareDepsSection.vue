<!-- @role: 设置页本地 AI 标注硬件探测、加速模式选择与依赖按需下载管理卡片 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ICONS } from '../../icons'
import { aiDepsSyncTick, useAiTagDeps } from '../../composables/useAiTagDeps'
import type { AiDepsOptionInfo, AiDepsStatusResponse } from '../../types'

const props = defineProps<{
  initialDeps?: AiDepsStatusResponse | null
}>()

const emit = defineEmits<{
  (e: 'notify', msg: string): void
  (e: 'changed'): void
}>()

const {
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
} = useAiTagDeps()

const pickedId = ref<'cpu' | 'nvidia' | 'amd'>('cpu')
const showLogs = ref(false)
const confirmUninstall = ref(false)
const probing = ref(false)
let unmounted = false

const effectiveStatus = computed(() => status.value || props.initialDeps || null)
const options = computed<AiDepsOptionInfo[]>(() => effectiveStatus.value?.options || [])

const activeOption = computed<AiDepsOptionInfo | null>(() => {
  return options.value.find((o) => o.id === pickedId.value) || options.value[0] || null
})

const overallBadge = computed<{ text: string; cls: string }>(() => {
  const t = task.value?.status
  if (isBusy.value) {
    if (t === 'stopping') return { text: '准备中', cls: 'warn' }
    if (t === 'uninstalling') return { text: '清理中', cls: 'warn' }
    if (t === 'verifying') return { text: '自检中', cls: 'warn' }
    return { text: '安装中', cls: 'warn' }
  }
  if (t === 'failed') return { text: '失败', cls: 'danger' }
  if (effectiveStatus.value?.ready) return { text: '已就绪', cls: 'ok' }
  return { text: '未安装依赖', cls: 'warn' }
})

const summaryText = computed(() => {
  const st = effectiveStatus.value
  if (!st) return '正在探测本机可用硬件与运行环境…'
  const inst = st.installed
  const gpu = st.hardware?.selected_gpu
  const hwLabel = gpu ? `${gpu.name}${st.hardware?.vram_gb ? ` (${st.hardware.vram_gb.toFixed(1)} GB)` : ''}` : '仅检测到 CPU'
  if (st.ready) {
    const modeLabel =
      inst.variant === 'nvidia' ? 'NVIDIA CUDA' : inst.variant === 'directml' ? 'DirectML 通用显卡' : 'CPU'
    return `${hwLabel} · 已安装 ${modeLabel}${inst.version ? ` v${inst.version}` : ''}`
  }
  if ((inst.installed_ort_packages?.length || 0) > 1) {
    return `${hwLabel} · 检测到多个冲突的推理包，请重新安装`
  }
  return `${hwLabel} · 尚未安装标注推理依赖（按需下载）`
})

const actionHint = computed(() => {
  const opt = activeOption.value
  if (!opt) return ''
  if (!opt.available) return opt.note
  if (opt.installed && !opt.selected) return '已安装对应依赖，点击「切换使用」即可生效。'
  if (opt.installed && opt.selected) return '当前正在使用此硬件模式。'
  return opt.note
})

const logs = computed(() => task.value?.logs || [])

function syncPickedFromStatus(st: AiDepsStatusResponse | null) {
  if (!st) return
  const sel = st.selected_backend
  if (sel === 'cpu' || sel === 'nvidia' || sel === 'amd') {
    const hit = st.options.find((o) => o.id === sel && o.available)
    if (hit) {
      pickedId.value = hit.id
      return
    }
  }
  const instHit = st.options.find((o) => o.installed && o.available)
  if (instHit) {
    pickedId.value = instHit.id
    return
  }
  const rec = st.recommended_backend
  if (rec && st.options.some((o) => o.id === rec && o.available)) {
    pickedId.value = rec
    return
  }
  pickedId.value = 'cpu'
}

async function detectNow(isUserClick = false) {
  if (isUserClick) probing.value = true
  try {
    const res = await refreshAiDepsStatus(false)
    if (res) {
      syncPickedFromStatus(res)
      if (isUserClick) {
        emit('notify', res.ready ? '硬件探测完成，推理依赖已就绪' : '硬件探测完成，可按需选择模式并下载依赖')
      }
    }
  } catch (e: any) {
    emit('notify', `探测硬件与依赖失败：${e?.message || e}`)
  } finally {
    probing.value = false
  }
}

async function handleInstall(force = false) {
  const opt = activeOption.value
  if (!opt || !opt.available || isBusy.value || submitting.value) return
  confirmUninstall.value = false
  showLogs.value = true
  try {
    await runInstall(opt.id, force)
    emit('notify', force ? `开始重新安装 ${opt.short_label} 推理依赖` : `开始下载并安装 ${opt.short_label} 推理依赖`)
  } catch (e: any) {
    emit('notify', `启动安装失败：${e?.message || e}`)
  }
}

async function handleSelect() {
  const opt = activeOption.value
  if (!opt || !opt.available || isBusy.value || submitting.value) return
  try {
    await runSelectBackend(opt.id)
    emit('notify', `已切换为 ${opt.short_label} 模式`)
  } catch (e: any) {
    emit('notify', `切换硬件模式失败：${e?.message || e}`)
  }
}

async function handleUninstall() {
  if (isBusy.value || submitting.value) return
  confirmUninstall.value = false
  showLogs.value = true
  try {
    await runUninstall()
    emit('notify', '开始卸载本地 AI 标注推理依赖')
  } catch (e: any) {
    emit('notify', `启动卸载失败：${e?.message || e}`)
  }
}

async function handleCancel() {
  try {
    await runCancel()
    emit('notify', '已请求取消依赖任务')
  } catch (e: any) {
    emit('notify', `取消失败：${e?.message || e}`)
  }
}

watch(
  () => props.initialDeps,
  (val) => {
    if (val && !status.value) {
      status.value = val
      if (val.task && !task.value) task.value = val.task
      syncPickedFromStatus(val)
    }
  },
  { immediate: true },
)

watch(aiDepsSyncTick, () => {
  emit('changed')
})

watch(
  () => task.value?.status,
  (cur, prev) => {
    if (prev && cur !== prev && ['stopping', 'uninstalling', 'installing', 'verifying'].includes(prev)) {
      if (cur === 'completed') {
        emit('notify', task.value?.action === 'uninstall' ? '已卸载标注推理依赖' : '推理依赖安装并验证完成')
      } else if (cur === 'failed') {
        showLogs.value = true
        emit('notify', task.value?.error || '推理依赖变更失败，请展开日志查看')
      } else if (cur === 'cancelled') {
        emit('notify', '已取消推理依赖变更')
      }
    }
  },
)

onMounted(() => {
  unmounted = false
  if (!status.value) {
    void detectNow(false)
  } else {
    syncPickedFromStatus(status.value)
    void refreshAiDepsStatus(true)
      .then((res) => {
        if (!unmounted && res) syncPickedFromStatus(res)
      })
      .catch(() => {
        // 重进页面静默同步失败时保留现有展示，不打扰用户
      })
  }
})

onBeforeUnmount(() => {
  unmounted = true
  abortAiDepsRequests()
})
</script>

<template>
  <div class="s-card s-card-col hw-card">
    <div class="s-row-top">
      <div class="s-left">
        <div class="s-ico" v-html="ICONS.sparkle"></div>
        <div class="s-info">
          <div class="s-name">
            硬件加速与推理依赖
            <span class="ai-pill" :class="overallBadge.cls">{{ overallBadge.text }}</span>
          </div>
          <div class="s-hint">{{ summaryText }}</div>
        </div>
      </div>
      <button type="button" class="act-btn" :disabled="probing || loading" @click="detectNow(true)">
        {{ probing ? '探测中…' : '重新探测' }}
      </button>
    </div>

    <div v-if="options.length > 0" class="hw-grid" role="radiogroup" aria-label="选择标注硬件加速模式">
      <button
        v-for="opt in options"
        :key="opt.id"
        type="button"
        class="hw-opt"
        :class="{ active: pickedId === opt.id, disabled: !opt.available }"
        :disabled="!opt.available || isBusy"
        role="radio"
        :aria-checked="pickedId === opt.id"
        @click="pickedId = opt.id; confirmUninstall = false"
      >
        <div class="hw-opt-top">
          <span class="hw-opt-name">{{ opt.short_label }}</span>
          <span v-if="opt.recommended && opt.available" class="hw-tag is-rec">推荐</span>
          <span v-if="opt.installed" class="hw-tag is-ok">已安装</span>
          <span v-else-if="!opt.available" class="hw-tag is-muted">未检测到</span>
        </div>
        <div class="hw-opt-dev">{{ opt.device_name }}</div>
        <div class="hw-opt-meta">
          <template v-if="opt.vram_gb > 0">{{ opt.vram_gb.toFixed(1) }} GB 显存</template>
          <template v-else-if="opt.id === 'cpu'">兼容所有设备</template>
          <template v-else>—</template>
          <span v-if="opt.available && opt.needs_cuda_download && !opt.installed" class="hw-meta-note"> · 含加速库</span>
        </div>
      </button>
    </div>

    <div v-if="activeOption" class="hw-footer">
      <div class="hw-hint-text">{{ actionHint }}</div>
      <div class="hw-actions">
        <template v-if="isBusy">
          <button type="button" class="act-btn act-btn-danger" @click="handleCancel">取消</button>
        </template>
        <template v-else>
          <button
            v-if="activeOption.available && activeOption.installed && !activeOption.selected"
            type="button"
            class="act-btn act-btn-primary"
            :disabled="submitting"
            @click="handleSelect"
          >
            切换使用
          </button>
          <button
            v-else-if="activeOption.available && !activeOption.installed"
            type="button"
            class="act-btn act-btn-primary"
            :disabled="submitting"
            @click="handleInstall(false)"
          >
            {{ effectiveStatus?.ready ? '切换并安装' : '下载并安装' }}
          </button>
          <button
            v-if="activeOption.available && activeOption.installed"
            type="button"
            class="act-btn"
            :disabled="submitting"
            @click="handleInstall(true)"
          >
            重新安装
          </button>
          <button
            v-if="effectiveStatus?.ready || (effectiveStatus?.installed?.installed_ort_packages?.length || 0) > 0"
            type="button"
            class="act-btn act-btn-danger"
            :disabled="submitting"
            @click="confirmUninstall = !confirmUninstall"
          >
            卸载依赖
          </button>
        </template>
      </div>
    </div>

    <div v-if="confirmUninstall && !isBusy" class="hw-confirm">
      <span>确定卸载本地 AI 标注推理依赖？卸载后不会删除已下载的模型文件或已有标签数据。</span>
      <div class="hw-actions">
        <button type="button" class="act-btn" @click="confirmUninstall = false">取消</button>
        <button type="button" class="act-btn act-btn-danger" @click="handleUninstall">确认卸载</button>
      </div>
    </div>

    <div v-if="task && task.status !== 'idle'" class="hw-task">
      <div class="hw-task-bar">
        <span class="hw-task-stage" :class="{ 'is-error': task.status === 'failed' }">
          {{ task.error || task.stage_label || task.status }}
        </span>
        <button v-if="logs.length > 0" type="button" class="hw-log-toggle" @click="showLogs = !showLogs">
          {{ showLogs ? '收起日志' : `展开日志 (${logs.length})` }}
        </button>
      </div>
      <pre v-if="showLogs && logs.length > 0" class="hw-logs">{{ logs.join('\n') }}</pre>
    </div>
  </div>
</template>

<style scoped>
.hw-card { gap: 12px; }
.hw-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
.hw-opt {
  text-align: left;
  padding: 10px 12px;
  border-radius: 6px;
  background: var(--dialog-seg-track-bg);
  border: 1px solid var(--border-subtle);
  color: var(--text-primary);
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 4px;
  transition: border-color 0.14s ease, background 0.14s ease;
}
.hw-opt:hover:not(:disabled):not(.active) { background: var(--bg-hover); border-color: var(--border-strong); }
.hw-opt.active { background: var(--accent-soft); border-color: var(--accent); }
.hw-opt.disabled { opacity: 0.52; cursor: not-allowed; }
.hw-opt-top { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.hw-opt-name { font-size: 13px; font-weight: 600; color: var(--text-primary); }
.hw-opt-dev { font-size: 12px; color: var(--text-secondary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.hw-opt-meta { font-size: 11.5px; color: var(--text-muted); }
.hw-meta-note { color: var(--status-warning); }
.hw-tag { padding: 0 6px; border-radius: 999px; font-size: 10.5px; font-weight: 600; line-height: 1.5; }
.hw-tag.is-rec { color: var(--accent); background: var(--accent-soft); border: 1px solid var(--accent); }
.hw-tag.is-ok { color: var(--status-success); background: var(--status-success-bg); border: 1px solid var(--status-success-border); }
.hw-tag.is-muted { color: var(--text-muted); background: var(--bg-active); border: 1px solid var(--border-subtle); }
.hw-footer { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.hw-hint-text { font-size: 12px; color: var(--text-muted); min-width: 0; flex: 1; }
.hw-actions { display: flex; align-items: center; gap: 8px; flex-shrink: 0; }
.hw-confirm {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 9px 12px;
  border-radius: 6px;
  font-size: 12px;
  color: var(--text-primary);
  background: var(--status-danger-bg);
  border: 1px solid var(--status-danger-border);
  flex-wrap: wrap;
}
.hw-task { display: flex; flex-direction: column; gap: 6px; padding-top: 4px; border-top: 1px solid var(--border-subtle); }
.hw-task-bar { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.hw-task-stage { font-size: 12px; color: var(--text-secondary); min-width: 0; word-break: break-word; }
.hw-task-stage.is-error { color: var(--status-danger); }
.hw-log-toggle {
  border: none;
  background: var(--surface-transparent);
  color: var(--accent);
  font-size: 12px;
  cursor: pointer;
  padding: 2px 4px;
  flex-shrink: 0;
}
.hw-logs {
  margin: 0;
  padding: 8px 10px;
  max-height: 180px;
  overflow: auto;
  border-radius: 5px;
  background: var(--bg-surface-subtle);
  border: 1px solid var(--border-subtle);
  color: var(--text-secondary);
  font-size: 11px;
  line-height: 1.45;
  white-space: pre-wrap;
  word-break: break-all;
}
.s-card { background: var(--bg-elevated); border: 1px solid var(--border-subtle); border-radius: 6px; padding: 11px 18px; display: flex; }
.s-card-col { flex-direction: column; align-items: stretch; }
.s-row-top { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
.s-left { display: flex; align-items: center; gap: 16px; min-width: 0; }
.s-info { min-width: 0; }
.s-ico { color: var(--text-secondary); width: 22px; display: flex; justify-content: center; flex-shrink: 0; }
.s-name { font-size: 13.5px; color: var(--text-primary); display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.s-hint { font-size: 12px; color: var(--text-muted); margin-top: 2px; }
.ai-pill { padding: 1px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
.ai-pill.ok { color: var(--status-success); background: var(--status-success-bg); border: 1px solid var(--status-success-border); }
.ai-pill.warn { color: var(--status-warning); background: var(--status-warning-bg); border: 1px solid var(--status-warning-border); }
.ai-pill.danger { color: var(--status-danger); background: var(--status-danger-bg); border: 1px solid var(--status-danger-border); }
.act-btn { background: var(--bg-active); border: 1px solid var(--border-strong); border-radius: 5px; padding: 6px 12px; font-size: 12px;
  color: var(--text-primary); cursor: pointer; white-space: nowrap; flex-shrink: 0; transition: background 0.14s ease; }
.act-btn:hover:not(:disabled) { background: var(--bg-hover); }
.act-btn:disabled { opacity: 0.55; cursor: default; }
.act-btn-primary { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); }
.act-btn-danger { background: var(--status-danger-bg); border-color: var(--status-danger-border); color: var(--status-danger); }
.act-btn-danger:hover:not(:disabled) { background: var(--status-danger-hover); }
</style>
