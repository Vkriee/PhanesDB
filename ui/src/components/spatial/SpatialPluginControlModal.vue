<!-- @role: 沉浸空间插件居中轻控与实时日志玻璃浮窗 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { api } from '../../api'
import { ESCAPE_PRIORITY, useEscapeHandler } from '../../composables/useEscapeStack'
import { ICONS, resolvePluginBadgeSvg } from '../../icons'
import type { PluginBadgeTone, PluginItem } from '../../types'
import CatsMonitorPanel from '../CatsMonitorPanel.vue'

const props = defineProps<{
  open: boolean
  plugin: PluginItem | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'pluginUpdated', plugin: PluginItem): void
  (e: 'openConfig', pluginId: string): void
  (e: 'notify', msg: string): void
}>()

const starting = ref(false)
const stopping = ref(false)
let isUnmounted = false

const isConfigOnly = computed(() => Boolean(props.plugin?.manifest.hide_generic_controls))
const isRunning = computed(() => props.plugin?.status.state === 'running')
const modes = computed(() => props.plugin?.manifest.modes || [])
const activeMode = computed(
  () =>
    props.plugin?.status.mode ||
    props.plugin?.config?.run_mode ||
    props.plugin?.manifest.modes?.[0]?.id ||
    'update',
)
const activeModeIndex = computed(() => {
  const idx = modes.value.findIndex((m) => m.id === activeMode.value)
  return idx >= 0 ? idx : 0
})
const activeTask = computed(() => props.plugin?.status.active_task || null)
const queuedTasks = computed(() => props.plugin?.status.queue || [])

const stateText = computed(() => {
  if (!isRunning.value) return '空闲'
  if (activeTask.value?.is_single && activeTask.value.display_label) {
    return `同步中 · ${activeTask.value.display_label}`
  }
  return '运行中'
})

const badgeTone = computed<PluginBadgeTone>(() => {
  const raw = props.plugin?.manifest.badge_tone
  if (raw === 'info' || raw === 'warning' || raw === 'danger' || raw === 'purple') return raw
  return 'accent'
})

function isStillCurrent(pluginId: string): boolean {
  return !isUnmounted && props.plugin?.id === pluginId
}

function getModeTitle(modeId: string): string {
  const matched = modes.value.find((m) => m.id === modeId)
  if (matched?.title) return matched.title
  return modeId === 'traverse' ? '全部补齐' : '增量更新'
}

watch(
  () => props.plugin?.id,
  () => {
    starting.value = false
    stopping.value = false
  },
)

async function selectMode(modeId: string) {
  if (!props.plugin || isRunning.value || activeMode.value === modeId) return
  const pluginId = props.plugin.id
  const modeTitle = getModeTitle(modeId)
  try {
    const res = await api.savePluginConfig(pluginId, { run_mode: modeId })
    if (!isStillCurrent(pluginId)) return
    emit('pluginUpdated', res.plugin)
    emit('notify', `已切换运行模式：${modeTitle}`)
  } catch (err: any) {
    if (isStillCurrent(pluginId)) {
      emit('notify', `切换运行模式失败: ${err?.message || err}`)
    }
  }
}

async function startTask() {
  if (!props.plugin || starting.value || isRunning.value) return
  const pluginId = props.plugin.id
  const pluginName = props.plugin.manifest.name
  const mode = activeMode.value
  starting.value = true
  try {
    const res = await api.startPlugin(pluginId, { mode })
    if (!isStillCurrent(pluginId)) return
    if (res.status && props.plugin) {
      Object.assign(props.plugin.status, res.status)
    }
    if (res.already_running) {
      emit('notify', `${pluginName} 当前已有任务正在运行`)
    } else {
      emit('notify', `已启动 ${pluginName} (${mode})`)
    }
  } catch (err: any) {
    if (isStillCurrent(pluginId)) {
      emit('notify', `启动 ${pluginName} 失败: ${err?.message || err}`)
    }
  } finally {
    if (!isUnmounted) starting.value = false
  }
}

async function stopTask(clearQueue = true) {
  if (!props.plugin || stopping.value) return
  const pluginId = props.plugin.id
  stopping.value = true
  try {
    const res = await api.stopPlugin(pluginId, { clear_queue: clearQueue })
    if (!isStillCurrent(pluginId)) return
    if (res.status && props.plugin) {
      Object.assign(props.plugin.status, res.status)
    }
    emit('notify', clearQueue ? '已发送平滑停止指令' : '已跳过当前任务，即将启动下一排队项')
  } catch (err: any) {
    if (isStillCurrent(pluginId)) {
      emit('notify', `${clearQueue ? '停止任务' : '跳过当前任务'}失败: ${err?.message || err}`)
    }
  } finally {
    if (!isUnmounted) stopping.value = false
  }
}

async function removeQueueTask(taskId: string, label: string) {
  if (!props.plugin) return
  const pluginId = props.plugin.id
  try {
    const res = await api.removePluginQueueTask(pluginId, taskId)
    if (!isStillCurrent(pluginId)) return
    if (res.status && props.plugin) {
      Object.assign(props.plugin.status, res.status)
    }
    emit('notify', `已从队列移出：${label}`)
  } catch (err: any) {
    if (isStillCurrent(pluginId)) {
      emit('notify', `移出队列失败: ${err?.message || err}`)
    }
  }
}

async function clearAllQueue() {
  if (!props.plugin) return
  const pluginId = props.plugin.id
  try {
    const res = await api.clearPluginQueue(pluginId)
    if (!isStillCurrent(pluginId)) return
    if (res.status && props.plugin) {
      Object.assign(props.plugin.status, res.status)
    }
    if (res.cleared > 0) emit('notify', `已清空 ${res.cleared} 个待跑任务`)
  } catch (err: any) {
    if (isStillCurrent(pluginId)) {
      emit('notify', `清空队列失败: ${err?.message || err}`)
    }
  }
}

useEscapeHandler({
  priority: ESCAPE_PRIORITY.OVERLAY,
  enabled: () => props.open,
  onEscape: () => {
    emit('close')
  },
})

onBeforeUnmount(() => {
  isUnmounted = true
})
</script>

<template>
  <Transition name="spatial-ctrl-fade">
    <div
      v-if="open && plugin"
      class="spatial-ctrl-backdrop"
      @click.self="emit('close')"
      @wheel.stop
    >
      <section
        class="spatial-ctrl-modal"
        :data-tone="badgeTone"
        role="dialog"
        aria-modal="true"
        :aria-label="plugin.manifest.name"
        @wheel.stop
      >
        <header class="ctrl-header">
          <div class="ctrl-identity">
            <span
              v-if="resolvePluginBadgeSvg(plugin.manifest.badge)"
              class="ctrl-badge ctrl-badge-ico"
              v-html="resolvePluginBadgeSvg(plugin.manifest.badge)"
            ></span>
            <span v-else class="ctrl-badge">{{ plugin.manifest.badge }}</span>
            <div class="ctrl-title-group" :data-tip="plugin.manifest.description || undefined">
              <span class="ctrl-name">{{ plugin.manifest.name }}</span>
              <span class="ctrl-state-pill" :class="{ running: isRunning }">
                {{ stateText }}
              </span>
            </div>
          </div>

          <div class="ctrl-actions">
            <div v-if="!isConfigOnly" class="ctrl-task-dock">
              <div
                v-if="modes.length > 0"
                class="ctrl-mode-switch"
                :class="{ locked: isRunning }"
                role="radiogroup"
                aria-label="运行模式"
                :style="{
                  '--mode-count': modes.length,
                  '--active-idx': activeModeIndex,
                }"
              >
                <span class="ctrl-mode-thumb" aria-hidden="true"></span>
                <button
                  v-for="m in modes"
                  :key="m.id"
                  type="button"
                  role="radio"
                  class="ctrl-mode-btn"
                  :class="{ active: activeMode === m.id }"
                  :aria-checked="activeMode === m.id"
                  :disabled="isRunning"
                  :data-tip="isRunning ? '任务运行中，停止后可切换模式' : m.description"
                  @click="selectMode(m.id)"
                >
                  {{ m.title }}
                </button>
              </div>

              <span v-if="modes.length > 0" class="ctrl-dock-divider" aria-hidden="true"></span>

              <button
                v-if="!isRunning"
                type="button"
                class="ctrl-action-btn accent"
                :disabled="starting"
                @click="startTask"
              >
                <span class="ctrl-btn-ico" v-html="ICONS.bolt"></span>
                <span>{{ starting ? '启动中...' : '启动任务' }}</span>
              </button>

              <button
                v-else
                type="button"
                class="ctrl-action-btn danger"
                :disabled="stopping"
                @click="stopTask(true)"
              >
                <span class="ctrl-stop-sq" aria-hidden="true"></span>
                <span>{{ stopping ? '停止中...' : queuedTasks.length > 0 ? '全部停止' : '停止任务' }}</span>
              </button>
            </div>

            <button
              type="button"
              class="ctrl-cfg-btn"
              data-tip="打开完整配置"
              @click="emit('openConfig', plugin.id)"
            >
              <span class="ctrl-btn-ico" v-html="ICONS.gear"></span>
              <span>配置</span>
            </button>

            <button
              type="button"
              class="ctrl-close-btn"
              aria-label="关闭"
              data-tip="关闭 (Esc)"
              @click="emit('close')"
            >
              <span class="ctrl-btn-ico" v-html="ICONS.winClose"></span>
            </button>
          </div>
        </header>

        <div v-if="!isConfigOnly && queuedTasks.length > 0" class="ctrl-queue-strip">
          <div class="queue-strip-left">
            <span class="queue-strip-title">待跑队列 ({{ queuedTasks.length }})</span>
            <div class="queue-chip-list">
              <span
                v-for="(item, idx) in queuedTasks"
                :key="item.task_id"
                class="queue-chip"
                :data-tip="`${item.display_label} (${getModeTitle(item.mode)})`"
              >
                <span class="queue-chip-idx">#{{ idx + 1 }}</span>
                <span class="queue-chip-name">{{ item.display_label }}</span>
                <span class="queue-chip-mode">{{ item.mode === 'traverse' ? '遍历' : '增量' }}</span>
                <button
                  type="button"
                  class="queue-chip-rm"
                  aria-label="移出队列"
                  data-tip="移出队列"
                  @click="removeQueueTask(item.task_id, item.display_label)"
                >
                  ×
                </button>
              </span>
            </div>
          </div>

          <div class="queue-strip-actions">
            <button
              v-if="isRunning"
              type="button"
              class="queue-act-btn"
              :disabled="stopping"
              data-tip="跳过当前目标，直接开始下一项"
              @click="stopTask(false)"
            >
              跳过当前
            </button>
            <button
              type="button"
              class="queue-act-btn danger"
              data-tip="清空等待中的任务（不影响当前正在进行的任务）"
              @click="clearAllQueue"
            >
              清空队列
            </button>
          </div>
        </div>

        <div class="ctrl-body">
          <CatsMonitorPanel
            :plugin="plugin"
            :is-running="isRunning"
            @notify="emit('notify', $event)"
          />
        </div>
      </section>
    </div>
  </Transition>
</template>

<style scoped>
.spatial-ctrl-backdrop {
  position: fixed; inset: 0; z-index: 105; pointer-events: auto;
  background: var(--overlay-backdrop);
  display: flex; align-items: center; justify-content: center; padding: 24px;
}

.spatial-ctrl-modal {
  --ctrl-tone: var(--accent);
  --ctrl-tone-bg: var(--accent-soft);
  --ctrl-tone-border: var(--accent-border);
  width: min(920px, 88vw); height: min(680px, 78vh); border-radius: 16px;
  background: var(--dialog-panel-bg); border: 1px solid var(--dialog-border);
  box-shadow: var(--shadow-modal);
  display: flex; flex-direction: column; overflow: hidden;
}
.spatial-ctrl-modal[data-tone='info'] { --ctrl-tone: var(--status-info); --ctrl-tone-bg: var(--status-info-bg); --ctrl-tone-border: var(--status-info-border); }
.spatial-ctrl-modal[data-tone='warning'] { --ctrl-tone: var(--status-warning); --ctrl-tone-bg: var(--status-warning-bg); --ctrl-tone-border: var(--status-warning-border); }
.spatial-ctrl-modal[data-tone='danger'] { --ctrl-tone: var(--status-danger); --ctrl-tone-bg: var(--status-danger-bg); --ctrl-tone-border: var(--status-danger-border); }
.spatial-ctrl-modal[data-tone='purple'] { --ctrl-tone: var(--status-purple); --ctrl-tone-bg: var(--status-purple-bg); --ctrl-tone-border: var(--status-purple-border); }

.ctrl-header {
  display: flex; align-items: center; justify-content: space-between;
  gap: 12px; flex-wrap: wrap; padding: 14px 18px 12px;
  border-bottom: 1px solid var(--dialog-divider); flex-shrink: 0;
}

.ctrl-identity { display: flex; align-items: center; gap: 10px; min-width: 0; }
.ctrl-badge {
  display: inline-flex; align-items: center; justify-content: center;
  min-width: 34px; height: 34px; padding: 0 9px; border-radius: 9px;
  background: var(--ctrl-tone-bg); border: 1px solid var(--ctrl-tone-border);
  color: var(--ctrl-tone); font-size: 13px; font-weight: 700; flex-shrink: 0;
}
.ctrl-badge-ico { width: 34px; padding: 0; }

.ctrl-title-group { display: flex; align-items: center; gap: 8px; min-width: 0; }
.ctrl-name { font-size: 16px; font-weight: 600; color: var(--text-primary); white-space: nowrap; }
.ctrl-state-pill {
  font-size: 11px; padding: 2px 8px; border-radius: 999px;
  border: 1px solid var(--border-subtle); background: var(--bg-surface); color: var(--text-secondary);
  white-space: nowrap; max-width: 240px; overflow: hidden; text-overflow: ellipsis;
}
.ctrl-state-pill.running { background: var(--ctrl-tone-bg); border-color: var(--ctrl-tone-border); color: var(--ctrl-tone); }

.ctrl-actions { display: flex; align-items: center; gap: 8px; flex-shrink: 0; }
.ctrl-task-dock {
  display: inline-flex; align-items: center; gap: 5px; padding: 3px;
  border-radius: 999px; background: var(--bg-input);
  border: 1px solid var(--border-subtle); box-shadow: var(--shadow-inset-highlight);
}

.ctrl-mode-switch {
  position: relative; display: grid; align-items: center;
  grid-template-columns: repeat(var(--mode-count, 2), minmax(0, 1fr));
  border-radius: 999px; isolation: isolate;
}
.ctrl-mode-switch.locked { opacity: 0.68; }
.ctrl-mode-thumb {
  position: absolute; inset: 0 auto 0 0; width: calc(100% / var(--mode-count, 2));
  border-radius: 999px; background: var(--bg-active); border: 1px solid var(--border-subtle);
  box-shadow: var(--shadow-inset-highlight), var(--shadow-sm);
  transform: translateX(calc(var(--active-idx, 0) * 100%));
  transition: transform 0.22s cubic-bezier(0.22, 1, 0.36, 1);
  pointer-events: none; z-index: 0;
}
.ctrl-mode-btn {
  position: relative; z-index: 1; height: 28px; padding: 0 12px;
  border-radius: 999px; border: none; background: transparent;
  color: var(--text-secondary); font-size: 12px; font-weight: 500;
  cursor: pointer; white-space: nowrap; transition: color 0.16s ease;
}
.ctrl-mode-btn:hover:not(:disabled):not(.active) { color: var(--text-primary); }
.ctrl-mode-btn.active { color: var(--text-primary); font-weight: 600; }
.ctrl-mode-btn:disabled { cursor: not-allowed; }
.ctrl-dock-divider { width: 1px; height: 16px; background: var(--border-subtle); }

.ctrl-action-btn {
  height: 28px; padding: 0 12px; border-radius: 999px;
  font-size: 12px; font-weight: 600; display: inline-flex; align-items: center;
  gap: 5px; cursor: pointer; white-space: nowrap;
  transition: background-color 0.15s ease, border-color 0.15s ease, filter 0.15s ease, transform 0.1s ease;
}
.ctrl-action-btn:active { transform: scale(0.97); }
.ctrl-action-btn:disabled { opacity: 0.65; cursor: wait; }
.ctrl-action-btn.accent { background: var(--accent); border: 1px solid var(--accent); color: var(--text-on-accent); }
.ctrl-action-btn.accent:hover:not(:disabled) { filter: brightness(1.08); }
.ctrl-action-btn.danger { background: var(--status-danger-bg); border: 1px solid var(--status-danger-border); color: var(--status-danger); }
.ctrl-action-btn.danger:hover:not(:disabled) { background: var(--status-danger-hover); }

.ctrl-cfg-btn,
.ctrl-close-btn {
  height: 32px; border-radius: 9px; border: 1px solid var(--border-subtle);
  background: var(--bg-surface); color: var(--text-secondary);
  display: inline-flex; align-items: center; justify-content: center; gap: 5px; cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}
.ctrl-cfg-btn { padding: 0 11px; font-size: 12px; font-weight: 500; white-space: nowrap; }
.ctrl-close-btn { width: 32px; padding: 0; }
.ctrl-cfg-btn:hover,
.ctrl-close-btn:hover { background: var(--bg-hover); border-color: var(--border-strong); color: var(--text-primary); }

.ctrl-btn-ico { width: 14px; height: 14px; display: inline-flex; align-items: center; justify-content: center; }
.ctrl-stop-sq { width: 8px; height: 8px; border-radius: 1.5px; background: currentColor; }

.ctrl-queue-strip {
  flex-shrink: 0; display: flex; align-items: center; justify-content: space-between;
  gap: 12px; padding: 8px 18px; border-bottom: 1px solid var(--border-subtle);
  background: color-mix(in srgb, var(--bg-surface) 78%, transparent); font-size: 12px;
}
.queue-strip-left { display: flex; align-items: center; gap: 8px; min-width: 0; flex: 1; }
.queue-strip-title { color: var(--text-secondary); font-weight: 600; white-space: nowrap; flex-shrink: 0; }
.queue-chip-list { display: flex; align-items: center; gap: 6px; overflow-x: auto; min-width: 0; scrollbar-width: none; }
.queue-chip-list::-webkit-scrollbar { display: none; }

.queue-chip {
  display: inline-flex; align-items: center; gap: 5px; height: 24px; padding: 0 7px;
  border-radius: 999px; border: 1px solid var(--border-subtle); background: var(--bg-input);
  color: var(--text-primary); white-space: nowrap; flex-shrink: 0;
}
.queue-chip-idx { color: var(--text-muted); font-size: 11px; font-variant-numeric: tabular-nums; }
.queue-chip-name { max-width: 140px; overflow: hidden; text-overflow: ellipsis; }
.queue-chip-mode { font-size: 10.5px; padding: 0 4px; border-radius: 4px; background: var(--ctrl-tone-bg); color: var(--ctrl-tone); }
.queue-chip-rm { border: none; background: transparent; color: var(--text-muted); cursor: pointer; padding: 0 2px; font-size: 13px; line-height: 1; }
.queue-chip-rm:hover { color: var(--text-primary); }

.queue-strip-actions { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
.queue-act-btn {
  height: 24px; padding: 0 9px; border-radius: 6px; border: 1px solid var(--border-subtle);
  background: transparent; color: var(--text-secondary); font-size: 11.5px; cursor: pointer;
  white-space: nowrap; transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.queue-act-btn:hover:not(:disabled) { background: var(--bg-hover); color: var(--text-primary); border-color: var(--border-strong); }
.queue-act-btn:disabled { opacity: 0.6; cursor: wait; }
.queue-act-btn.danger:hover { color: var(--status-danger); border-color: var(--status-danger-border); }

.ctrl-body { flex: 1; min-height: 0; padding: 14px 18px 16px; display: flex; flex-direction: column; overflow: hidden; }

.spatial-ctrl-fade-enter-active,
.spatial-ctrl-fade-leave-active { transition: opacity 0.18s ease; }
.spatial-ctrl-fade-enter-active .spatial-ctrl-modal,
.spatial-ctrl-fade-leave-active .spatial-ctrl-modal { transition: transform 0.22s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.18s ease; }
.spatial-ctrl-fade-enter-from,
.spatial-ctrl-fade-leave-to { opacity: 0; }
.spatial-ctrl-fade-enter-from .spatial-ctrl-modal,
.spatial-ctrl-fade-leave-to .spatial-ctrl-modal { opacity: 0; transform: translateY(10px) scale(0.975); }
</style>
