<script setup lang="ts">
import { computed, ref } from 'vue'
import { api } from '../api'
import { ICONS, resolvePluginBadgeSvg } from '../icons'
import type { PluginItem, PluginSchemaPage, PluginsGlobalConfig } from '../types'
import CatsConfigPanel from './CatsConfigPanel.vue'
import CatsMonitorPanel from './CatsMonitorPanel.vue'
import CatsSubnavList from './config/CatsSubnavList.vue'

const props = defineProps<{
  plugin: PluginItem
  pluginsGlobal?: PluginsGlobalConfig
  activePageId?: string
  scrollPositions?: Record<string, number>
  refreshTick?: number
}>()

const emit = defineEmits<{
  (e: 'update:activePageId', pageId: string): void
  (e: 'scrollPositionChange', top: number, key: string): void
  (e: 'pluginUpdated', p: PluginItem): void
  (e: 'refreshPlugins'): void
  (e: 'notify', text: string): void
  (e: 'selectCreator', creatorId: number, source: string): void
}>()

const starting = ref(false)
const stopping = ref(false)

const isConfigOnly = computed(() => Boolean(props.plugin.manifest.hide_generic_controls))
const isRunning = computed(() => props.plugin.status.state === 'running')
const activeMode = computed(
  () => props.plugin.status.mode || props.plugin.config?.run_mode || 'update',
)
const activeModeIndex = computed(() => {
  const idx = props.plugin.manifest.modes.findIndex((m) => m.id === activeMode.value)
  return idx >= 0 ? idx : 0
})
const activeTask = computed(() => props.plugin.status.active_task || null)
const queuedTasks = computed(() => props.plugin.status.queue || [])
const stateText = computed(() => {
  if (!isRunning.value) return '空闲'
  if (activeTask.value?.is_single && activeTask.value.display_label) {
    return `同步中 · ${activeTask.value.display_label}`
  }
  return '运行中'
})

const configPages = computed<PluginSchemaPage[]>(() => props.plugin.schema?.pages || [])

const effectivePageId = computed<string>(() => {
  const req = props.activePageId || 'logs'
  if (req === 'logs') return 'logs'
  return configPages.value.some((p) => p.id === req) ? req : 'logs'
})

const activeConfigPage = computed<PluginSchemaPage | null>(() => {
  if (effectivePageId.value === 'logs') return null
  return configPages.value.find((p) => p.id === effectivePageId.value) || null
})

function selectPage(pageId: string) {
  emit('update:activePageId', pageId)
}

async function selectMode(modeId: string) {
  if (isRunning.value || activeMode.value === modeId) return
  const res = await api.savePluginConfig(props.plugin.id, { run_mode: modeId })
  emit('pluginUpdated', res.plugin)
  const target = props.plugin.manifest.modes.find((m) => m.id === modeId)
  emit('notify', `已切换运行模式：${target?.title || modeId}`)
}

async function startTask() {
  if (starting.value || isRunning.value) return
  starting.value = true
  selectPage('logs')
  try {
    const res = await api.startPlugin(props.plugin.id, { mode: activeMode.value })
    if (res.status) Object.assign(props.plugin.status, res.status)
    if (res.already_running) {
      emit('notify', `${props.plugin.manifest.name} 当前已有任务正在运行`)
    } else {
      emit('notify', `已启动 ${props.plugin.manifest.name} (${activeMode.value})`)
    }
  } catch (err: any) {
    emit('notify', `启动 ${props.plugin.manifest.name} 失败: ${err?.message || err}`)
  } finally {
    starting.value = false
  }
}

async function stopTask(clearQueue = true) {
  if (stopping.value) return
  stopping.value = true
  try {
    const res = await api.stopPlugin(props.plugin.id, { clear_queue: clearQueue })
    if (res.status) Object.assign(props.plugin.status, res.status)
    emit('notify', clearQueue ? '已发送平滑停止指令' : '已跳过当前任务，即将启动下一排队项')
  } catch (err: any) {
    emit(
      'notify',
      `${clearQueue ? '停止任务' : '跳过当前任务'}失败: ${err?.message || err}`,
    )
  } finally {
    stopping.value = false
  }
}

async function removeQueueTask(taskId: string, label: string) {
  try {
    const res = await api.removePluginQueueTask(props.plugin.id, taskId)
    if (res.status) Object.assign(props.plugin.status, res.status)
    emit('notify', `已从队列移出：${label}`)
  } catch (err: any) {
    emit('notify', `移出队列失败: ${err?.message || err}`)
  }
}

async function clearAllQueue() {
  try {
    const res = await api.clearPluginQueue(props.plugin.id)
    if (res.status) Object.assign(props.plugin.status, res.status)
    if (res.cleared > 0) emit('notify', `已清空 ${res.cleared} 个待跑任务`)
  } catch (err: any) {
    emit('notify', `清空队列失败: ${err?.message || err}`)
  }
}
</script>

<template>
  <div class="pane-padded cats-flat-root">
    <!-- 顶部精简控制栏 -->
    <header class="cats-topbar">
      <div class="cats-identity">
        <span
          v-if="resolvePluginBadgeSvg(plugin.manifest.badge)"
          class="badge-chip badge-chip-ico"
          v-html="resolvePluginBadgeSvg(plugin.manifest.badge)"
        ></span>
        <span v-else class="badge-chip">{{ plugin.manifest.badge }}</span>
        <div class="cats-title-block" :data-tip="plugin.manifest.description || undefined">
          <div class="cats-title-line">
            <span class="cats-name">{{ plugin.manifest.name }}</span>
            <span class="state-pill" :class="{ running: isRunning }">
              {{ stateText }}
            </span>
          </div>
        </div>
      </div>

      <!-- 一体化任务控制胶囊：模式分段滑块 + 启停主操作 -->
      <div v-if="!isConfigOnly" class="task-control-dock">
        <div
          v-if="plugin.manifest.modes.length > 0"
          class="mode-pill-switch"
          :class="{ locked: isRunning }"
          role="radiogroup"
          aria-label="运行模式"
          :style="{
            '--mode-count': plugin.manifest.modes.length,
            '--active-idx': activeModeIndex,
          }"
        >
          <span class="mode-pill-thumb" aria-hidden="true"></span>
          <button
            v-for="m in plugin.manifest.modes"
            :key="m.id"
            type="button"
            role="radio"
            class="mode-pill-btn"
            :class="{ active: activeMode === m.id }"
            :aria-checked="activeMode === m.id"
            :disabled="isRunning"
            :data-tip="isRunning ? '任务运行中，停止后可切换模式' : m.description"
            @click="selectMode(m.id)"
          >
            {{ m.title }}
          </button>
        </div>

        <span
          v-if="plugin.manifest.modes.length > 0"
          class="dock-divider"
          aria-hidden="true"
        ></span>

        <button
          v-if="!isRunning"
          type="button"
          class="dock-action-btn accent"
          :disabled="starting"
          @click="startTask"
        >
          <span class="btn-ico" v-html="ICONS.bolt"></span>
          <span>{{ starting ? '启动中...' : '启动任务' }}</span>
        </button>

        <button
          v-else
          type="button"
          class="dock-action-btn danger"
          :disabled="stopping"
          @click="stopTask(true)"
        >
          <span class="stop-sq"></span>
          <span>{{ stopping ? '停止中...' : queuedTasks.length > 0 ? '全部停止' : '停止任务' }}</span>
        </button>
      </div>
    </header>

    <!-- 待跑单目标队列条（仅在存在排队任务时显示，零常驻干扰） -->
    <div v-if="!isConfigOnly && queuedTasks.length > 0" class="cats-queue-strip">
      <div class="queue-strip-left">
        <span class="queue-strip-title">待跑队列 ({{ queuedTasks.length }})</span>
        <div class="queue-chip-list">
          <span
            v-for="(item, idx) in queuedTasks"
            :key="item.task_id"
            class="queue-chip"
            :data-tip="`${item.display_label} (${item.mode === 'traverse' ? '全部补齐' : '增量更新'})`"
          >
            <span class="queue-chip-idx">#{{ idx + 1 }}</span>
            <span class="queue-chip-name">{{ item.display_label }}</span>
            <span v-if="item.mode === 'traverse'" class="queue-chip-mode">遍历</span>
            <button
              type="button"
              class="queue-chip-rm"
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

    <!-- 双栏主从导航（对标 X / Twitter 设置页结构：左栏子页面列表 + 右栏详情区） -->
    <div class="cats-split-shell">
      <CatsSubnavList
        :pages="configPages"
        :active-page-id="effectivePageId"
        :is-running="isRunning"
        :log-count="plugin.logs.length"
        @select="selectPage"
      />

      <!-- 右侧详情内容区 -->
      <div class="cats-detail-pane">
        <Transition name="subpage-fade" mode="out-in">
          <div v-if="effectivePageId === 'logs'" key="logs" class="detail-pane-slot logs-slot">
            <CatsMonitorPanel
              :plugin="plugin"
              :is-running="isRunning"
              @notify="emit('notify', $event)"
            />
          </div>
          <div
            v-else-if="activeConfigPage"
            :key="activeConfigPage.id"
            class="detail-pane-slot"
          >
            <CatsConfigPanel
              :plugin="plugin"
              :plugins-global="pluginsGlobal"
              :page="activeConfigPage"
              :initial-scroll-top="scrollPositions?.[`cat:${plugin.id}:${activeConfigPage.id}`] || 0"
              :refresh-tick="refreshTick"
              @scroll-position-change="(top) => emit('scrollPositionChange', top, `cat:${plugin.id}:${activeConfigPage!.id}`)"
              @plugin-updated="emit('pluginUpdated', $event)"
              @refresh-plugins="emit('refreshPlugins')"
              @notify="emit('notify', $event)"
              @select-creator="(id, src) => emit('selectCreator', id, src)"
            />
          </div>
        </Transition>
      </div>
    </div>
  </div>
</template>

<style scoped>
.cats-flat-root {
  display: flex;
  flex-direction: column;
  gap: 12px;
  flex: 1;
  min-height: 0;
  overflow: hidden;
}

.cats-topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--border-subtle);
  flex-shrink: 0;
}

.cats-identity {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.badge-chip {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 34px;
  height: 34px;
  padding: 0 9px;
  border-radius: 8px;
  background: var(--accent-soft);
  border: 1px solid var(--accent-border);
  color: var(--accent);
  font-size: 13px;
  font-weight: 700;
  flex-shrink: 0;
}

.badge-chip-ico {
  padding: 0;
  width: 34px;
}

.cats-title-block {
  min-width: 0;
}

.cats-title-line {
  display: flex;
  align-items: center;
  gap: 8px;
}

.cats-name {
  font-size: 16px;
  font-weight: 600;
  color: var(--text-primary);
}

.state-pill {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  color: var(--text-secondary);
}
.state-pill.running {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}

.task-control-dock {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px;
  border-radius: 999px;
  background: var(--bg-input);
  border: 1px solid var(--border-subtle);
  box-shadow: var(--shadow-inset-highlight);
  flex-shrink: 0;
}

.mode-pill-switch {
  position: relative;
  display: grid;
  grid-template-columns: repeat(var(--mode-count, 2), minmax(0, 1fr));
  align-items: center;
  border-radius: 999px;
  isolation: isolate;
}
.mode-pill-switch.locked {
  opacity: 0.68;
}

.mode-pill-thumb {
  position: absolute;
  top: 0;
  bottom: 0;
  left: 0;
  width: calc(100% / var(--mode-count, 2));
  border-radius: 999px;
  background: var(--bg-active);
  border: 1px solid var(--border-subtle);
  box-shadow:
    var(--shadow-inset-highlight),
    var(--shadow-sm);
  transform: translateX(calc(var(--active-idx, 0) * 100%));
  transition:
    transform 0.22s cubic-bezier(0.22, 1, 0.36, 1),
    background-color 0.16s ease,
    border-color 0.16s ease;
  pointer-events: none;
  z-index: 0;
}

.mode-pill-btn {
  position: relative;
  z-index: 1;
  height: 30px;
  padding: 0 14px;
  border-radius: 999px;
  border: none;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: color 0.16s ease;
}
.mode-pill-btn:hover:not(:disabled):not(.active) {
  color: var(--text-primary);
}
.mode-pill-btn.active {
  color: var(--text-primary);
  font-weight: 600;
}
.mode-pill-btn:disabled {
  cursor: not-allowed;
}

.dock-divider {
  width: 1px;
  height: 16px;
  background: var(--border-subtle);
  flex-shrink: 0;
}

.dock-action-btn {
  height: 30px;
  padding: 0 14px;
  border-radius: 999px;
  font-size: 12.5px;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  white-space: nowrap;
  transition:
    background 0.15s ease,
    border-color 0.15s ease,
    filter 0.15s ease,
    transform 0.1s ease;
}
.dock-action-btn:active {
  transform: scale(0.97);
}
.dock-action-btn:disabled {
  opacity: 0.65;
  cursor: wait;
}
.dock-action-btn.accent {
  background: var(--accent);
  border: 1px solid var(--accent);
  color: var(--text-on-accent);
  font-weight: 600;
}
.dock-action-btn.accent:hover {
  filter: brightness(1.08);
}
.dock-action-btn.danger {
  background: var(--status-danger-bg);
  border: 1px solid var(--status-danger-border);
  color: var(--status-danger);
  font-weight: 600;
}
.dock-action-btn.danger:hover {
  background: var(--status-danger-hover);
}

.btn-ico {
  width: 14px;
  height: 14px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.stop-sq {
  width: 8px;
  height: 8px;
  border-radius: 1.5px;
  background: currentColor;
  display: inline-block;
}

/* 双栏主从布局 */
.cats-split-shell {
  flex: 1;
  min-height: 0;
  display: flex;
  overflow: hidden;
}

.cats-detail-pane {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.detail-pane-slot {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.logs-slot {
  padding: 4px 0 0 18px;
}

.cats-queue-strip {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 7px 12px;
  margin-bottom: 10px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  font-size: 12px;
}

.queue-strip-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex: 1;
}

.queue-strip-title {
  color: var(--text-secondary);
  font-weight: 600;
  white-space: nowrap;
  flex-shrink: 0;
}

.queue-chip-list {
  display: flex;
  align-items: center;
  gap: 6px;
  overflow-x: auto;
  min-width: 0;
  scrollbar-width: none;
}
.queue-chip-list::-webkit-scrollbar {
  display: none;
}

.queue-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 24px;
  padding: 0 7px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-primary);
  white-space: nowrap;
  flex-shrink: 0;
}

.queue-chip-idx {
  color: var(--text-muted);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}

.queue-chip-name {
  max-width: 140px;
  overflow: hidden;
  text-overflow: ellipsis;
}

.queue-chip-mode {
  font-size: 10.5px;
  padding: 0 4px;
  border-radius: 4px;
  background: var(--accent-soft);
  color: var(--accent);
}

.queue-chip-rm {
  border: none;
  background: transparent;
  color: var(--text-muted);
  cursor: pointer;
  padding: 0 2px;
  font-size: 13px;
  line-height: 1;
}
.queue-chip-rm:hover {
  color: var(--text-primary);
}

.queue-strip-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.queue-act-btn {
  height: 24px;
  padding: 0 9px;
  border-radius: 6px;
  border: 1px solid var(--border-subtle);
  background: transparent;
  color: var(--text-secondary);
  font-size: 11.5px;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.queue-act-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
  border-color: var(--border-strong);
}
.queue-act-btn.danger:hover {
  color: var(--status-danger, var(--text-primary));
  border-color: var(--status-danger-border, var(--border-strong));
}

.subpage-fade-enter-active,
.subpage-fade-leave-active {
  transition: opacity 0.13s ease, transform 0.13s ease;
}
.subpage-fade-enter-from {
  opacity: 0;
  transform: translateY(4px);
}
.subpage-fade-leave-to {
  opacity: 0;
}

@media (max-width: 820px) {
  .cats-split-shell {
    flex-direction: column;
  }
  .logs-slot {
    padding: 10px 0 0 0;
  }
}
</style>
