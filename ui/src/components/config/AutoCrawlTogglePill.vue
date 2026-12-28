<!-- @role: 配置卡片顶部「添加后自动爬取」就绪态开关胶囊 -->
<script setup lang="ts">
/** 配置卡片顶部的「就绪时添加后自动爬取」轻量开关胶囊。 */

import { computed } from 'vue'
import {
  getPluginReadiness,
  useAutoCrawlPreference,
} from '../../composables/useSingleTargetCrawl'
import type { PluginItem } from '../../types'

const props = defineProps<{
  plugin: PluginItem | null | undefined
}>()

const { autoCrawlOnAdd, setAutoCrawlOnAdd } = useAutoCrawlPreference()

const supportsSingle = computed(() =>
  Boolean(props.plugin?.manifest?.supports_single_creator_crawl),
)

const readiness = computed(() => getPluginReadiness(props.plugin))

const tipText = computed(() => {
  if (!autoCrawlOnAdd.value) return '已关闭：添加目标或勾选收藏夹后仅保存，不会自动开始抓取'
  if (readiness.value?.ready) {
    return `已就绪（${readiness.value.reason}）：添加目标或勾选收藏夹后会自动开始补充抓取`
  }
  return `未就绪（${readiness.value?.reason || '尚未登录或未连接浏览器'}）：添加目标会先保存，准备好后自动生效`
})
</script>

<template>
  <button
    v-if="supportsSingle"
    type="button"
    class="auto-crawl-pill"
    :class="{ active: autoCrawlOnAdd, ready: Boolean(readiness?.ready) }"
    :data-tip="tipText"
    @click="setAutoCrawlOnAdd(!autoCrawlOnAdd)"
  >
    <span class="ac-dot" :class="{ on: autoCrawlOnAdd && readiness?.ready }"></span>
    <span class="ac-label">添加后自动爬取</span>
    <span class="ac-state">{{ autoCrawlOnAdd ? '开' : '关' }}</span>
  </button>
</template>

<style scoped>
.auto-crawl-pill {
  height: 26px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  color: var(--text-muted);
  font-size: 11.5px;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
  transition: background-color 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}

.auto-crawl-pill:hover {
  border-color: var(--border-strong);
  background: var(--bg-hover);
  color: var(--text-primary);
}

.auto-crawl-pill.active.ready {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  color: var(--text-primary);
}

.ac-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--text-muted);
  opacity: 0.45;
  flex-shrink: 0;
}

.ac-dot.on {
  background: var(--status-success);
  opacity: 1;
}

.ac-state {
  font-weight: 600;
  opacity: 0.85;
}
</style>
