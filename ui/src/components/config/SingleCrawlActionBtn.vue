<!-- @role: 配置行内单目标立即爬取、同步中与取消排队动作按钮 -->
<script setup lang="ts">
/** 配置行内单目标「立即爬取 / 同步中 / 排队中(点此取消)」紧凑动作按钮。 */

import { computed, ref } from 'vue'
import { api } from '../../api'
import { ICONS } from '../../icons'
import {
  findTargetTaskState,
  summarizeCrawlResults,
} from '../../composables/useSingleTargetCrawl'
import type { PluginItem, PluginTargetRef } from '../../types'

const props = defineProps<{
  plugin: PluginItem | null | undefined
  targetRef: PluginTargetRef
  matchValues: Array<string | number | null | undefined>
  mode?: 'update' | 'traverse'
}>()

const emit = defineEmits<{
  (e: 'notify', text: string): void
}>()

const busy = ref(false)

const supportsSingle = computed(() =>
  Boolean(props.plugin?.manifest?.supports_single_creator_crawl),
)

const taskState = computed(() => findTargetTaskState(props.plugin, props.matchValues))

const tooltipText = computed(() => {
  if (taskState.value.state === 'running') return '正在同步该目标'
  if (taskState.value.state === 'queued') {
    return `排队第 ${taskState.value.position ?? 1} 位，点击取消排队`
  }
  return '立即爬取该目标（增量模式）'
})

async function onClick() {
  if (!props.plugin || busy.value) return
  if (taskState.value.state === 'running') {
    emit('notify', `${props.targetRef.label || '该目标'} 正在同步中`)
    return
  }
  busy.value = true
  try {
    if (taskState.value.state === 'queued' && taskState.value.task) {
      const res = await api.removePluginQueueTask(props.plugin.id, taskState.value.task.task_id)
      if (res.status) Object.assign(props.plugin.status, res.status)
      emit('notify', `已取消排队：${taskState.value.task.display_label}`)
      return
    }
    const res = await api.crawlPluginTarget(props.plugin.id, {
      target_ref: props.targetRef,
      mode: props.mode || 'update',
      trigger: 'manual',
    })
    if (res.status) Object.assign(props.plugin.status, res.status)
    const summary = summarizeCrawlResults(
      props.plugin.manifest.short_name || props.plugin.id,
      res.results || [],
      'manual',
    )
    if (summary.message) emit('notify', summary.message)
  } catch (err: any) {
    emit('notify', `触发单目标爬取失败: ${err?.message || err}`)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <button
    v-if="supportsSingle"
    type="button"
    class="single-crawl-btn"
    :class="{
      running: taskState.state === 'running',
      queued: taskState.state === 'queued',
    }"
    :disabled="busy"
    :data-tip="tooltipText"
    @click.stop="onClick"
  >
    <span
      class="crawl-ico"
      :class="{ spin: taskState.state === 'running' || busy }"
      v-html="taskState.state === 'queued' ? ICONS.clear : ICONS.refresh"
    ></span>
    <span v-if="taskState.state === 'queued'" class="queue-pos">#{{ taskState.position }}</span>
  </button>
</template>

<style scoped>
.single-crawl-btn {
  min-width: 28px;
  height: 28px;
  padding: 0 6px;
  border-radius: 7px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 3px;
  cursor: pointer;
  flex-shrink: 0;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}

.single-crawl-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
  border-color: var(--border-subtle);
}

.single-crawl-btn.running {
  color: var(--accent);
  background: var(--accent-soft);
  border-color: var(--accent-border);
}

.single-crawl-btn.queued {
  color: var(--status-warning);
  background: var(--bg-hover);
  border-color: var(--border-strong);
  font-size: 11px;
  font-weight: 600;
}

.single-crawl-btn.queued:hover {
  color: var(--status-danger);
}

.single-crawl-btn:disabled {
  opacity: 0.6;
  cursor: wait;
}

.crawl-ico {
  width: 14px;
  height: 14px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.crawl-ico :deep(svg) {
  width: 14px;
  height: 14px;
}

.crawl-ico.spin {
  animation: sc-spin 0.9s linear infinite;
}

.queue-pos {
  line-height: 1;
}

@keyframes sc-spin {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
}
</style>
