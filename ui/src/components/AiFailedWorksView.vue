<!-- @role: Classic 经典工作台 AI 打标失败作品虚拟文件夹视图 -->
<script setup lang="ts">
import { toRef } from 'vue'
import { formatNumber } from '../api'
import { useAiFailedWorksFolder } from '../composables/useAiFailedWorksFolder'
import { ICONS } from '../icons'
import type { FavoriteSyncEvent, TimelineBucket, WorkItem } from '../types'
import { getPluginBadgeLabel, getPluginBadgeTone } from '../utils/pluginRegistry'
import JustifiedGrid from './JustifiedGrid.vue'

const props = defineProps<{
  targetRowHeight: number
  enableTooltips: boolean
  refreshTick: number
  initialScrollTop?: number
  paused?: boolean
  favoriteSync?: FavoriteSyncEvent | null
}>()

const emit = defineEmits<{
  (e: 'goBack'): void
  (e: 'openWorkInList', payload: { listTitle: string; items: WorkItem[]; index: number }): void
  (e: 'scrollPositionChange', top: number, key?: string): void
}>()

const EMPTY_IDS = new Set<number>()
const EMPTY_TIMELINE: TimelineBucket[] = []

const {
  total,
  loading,
  loadingMore,
  loadError,
  sourceFilter,
  availableSources,
  filteredWorkItems,
  reload,
  loadMore,
} = useAiFailedWorksFolder({
  refreshTick: toRef(props, 'refreshTick'),
  favoriteSync: toRef(props, 'favoriteSync'),
})

function onOpenWork(index: number) {
  const list = filteredWorkItems.value
  if (index < 0 || index >= list.length) return
  emit('openWorkInList', {
    listTitle: '打标失败作品',
    items: list,
    index,
  })
}

function itemDisplayTitle(item: WorkItem): string {
  return item.title || item.work_id || `#${item.id}`
}

function onNeedMore(targetIndex: number) {
  if (targetIndex >= filteredWorkItems.value.length - 12) {
    void loadMore()
  }
}
</script>

<template>
  <section class="afv-root" aria-label="打标失败作品">
    <header class="afv-bar">
      <div class="afv-left">
        <button
          type="button"
          class="afv-icon-btn"
          data-tip="返回"
          aria-label="返回"
          @click="emit('goBack')"
          v-html="ICONS.arrowLeft"
        ></button>
        <h2 class="afv-title">打标失败作品</h2>
        <span class="afv-count">{{ formatNumber(total) }} 个作品</span>

        <div v-if="availableSources.length > 1" class="afv-filters" role="tablist" aria-label="按来源筛选">
          <button
            type="button"
            class="afv-filter-pill"
            :class="{ active: sourceFilter === 'all' }"
            role="tab"
            :aria-selected="sourceFilter === 'all'"
            @click="sourceFilter = 'all'"
          >
            全部
          </button>
          <button
            v-for="src in availableSources"
            :key="src"
            type="button"
            class="afv-filter-pill"
            :class="[`tone-${getPluginBadgeTone(src)}`, { active: sourceFilter === src }]"
            role="tab"
            :aria-selected="sourceFilter === src"
            @click="sourceFilter = src"
          >
            {{ getPluginBadgeLabel(src) }}
          </button>
        </div>
      </div>

      <div class="afv-right">
        <button
          type="button"
          class="afv-icon-btn"
          data-tip="刷新列表"
          aria-label="刷新列表"
          :disabled="loading"
          @click="reload"
          v-html="ICONS.refresh"
        ></button>
      </div>
    </header>

    <div class="afv-body">
      <div v-if="loading && filteredWorkItems.length === 0" class="afv-state">正在加载打标失败作品...</div>
      <div v-else-if="loadError && filteredWorkItems.length === 0" class="afv-state is-error">
        <span>加载失败：{{ loadError }}</span>
        <button type="button" class="afv-retry-btn" @click="reload">重试</button>
      </div>
      <JustifiedGrid
        v-else
        :items="filteredWorkItems"
        :timeline="EMPTY_TIMELINE"
        :target-row-height="targetRowHeight"
        :enable-tooltips="enableTooltips"
        :select-mode="false"
        :selected-ids="EMPTY_IDS"
        :initial-scroll-top="initialScrollTop"
        :total-count="total"
        :loading-more="loadingMore"
        :paused="paused"
        empty-text="当前没有打标失败的作品"
        @open-work="onOpenWork"
        @reach-bottom="loadMore"
        @need-more-for-index="onNeedMore"
        @scroll-position-change="(top) => emit('scrollPositionChange', top, 'ai_failed')"
      >
        <template #cell-fallback="{ item }">
          <div class="afv-fallback">
            <span class="afv-fallback-ico" v-html="item.cover_type === 'video' ? ICONS.vidPlay : ICONS.gallery"></span>
            <span class="afv-fallback-src">{{ getPluginBadgeLabel(item.source) }}</span>
            <span class="afv-fallback-title">{{ itemDisplayTitle(item) }}</span>
          </div>
        </template>

        <template #cell-top-left="{ item }">
          <div class="afv-card-badges">
            <span class="afv-src-badge" :class="`tone-${getPluginBadgeTone(item.source)}`">
              {{ getPluginBadgeLabel(item.source) }}
            </span>
            <span v-if="(item.ai_failed_media_count || 0) > 1" class="afv-fail-count">
              ×{{ item.ai_failed_media_count }}
            </span>
          </div>
        </template>
      </JustifiedGrid>
    </div>
  </section>
</template>

<style scoped>
.afv-root {
  display: flex;
  flex-direction: column;
  width: 100%;
  height: 100%;
  min-width: 0;
  min-height: 0;
}

.afv-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 18px;
  border-bottom: 1px solid var(--border-subtle);
  flex-shrink: 0;
}

.afv-left {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  flex: 1 1 auto;
  overflow: hidden;
  white-space: nowrap;
}

.afv-right {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: 0 0 auto;
}

.afv-title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
  flex-shrink: 0;
}

.afv-count {
  display: inline-flex;
  align-items: center;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  color: var(--status-danger);
  background: var(--status-danger-bg);
  border: 1px solid var(--status-danger-border);
  flex-shrink: 0;
}

.afv-filters {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  overflow-x: auto;
  scrollbar-width: none;
}

.afv-filters::-webkit-scrollbar {
  display: none;
}

.afv-filter-pill {
  height: 24px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle);
  color: var(--text-secondary);
  font-size: 11px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
}

.afv-filter-pill:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.afv-filter-pill.active {
  background: var(--accent-soft);
  color: var(--accent);
  border-color: var(--accent-border);
}

.afv-filter-pill.active.tone-info {
  background: var(--status-info-bg);
  color: var(--status-info);
  border-color: var(--status-info-border);
}

.afv-filter-pill.active.tone-warning {
  background: var(--status-warning-bg);
  color: var(--status-warning);
  border-color: var(--status-warning-border);
}

.afv-filter-pill.active.tone-danger {
  background: var(--status-danger-bg);
  color: var(--status-danger);
  border-color: var(--status-danger-border);
}

.afv-filter-pill.active.tone-purple {
  background: var(--status-purple-bg);
  color: var(--status-purple);
  border-color: var(--status-purple-border);
}

.afv-icon-btn {
  width: 30px;
  height: 30px;
  padding: 0;
  border-radius: 8px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-secondary);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.afv-icon-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.afv-icon-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.afv-icon-btn :deep(svg) {
  width: 15px;
  height: 15px;
}

.afv-body {
  position: relative;
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
}

.afv-state {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  font-size: 13px;
  color: var(--text-muted);
}

.afv-state.is-error {
  color: var(--status-danger);
}

.afv-retry-btn {
  padding: 3px 12px;
  border-radius: 999px;
  border: 1px solid var(--border-strong);
  background: var(--bg-elevated);
  color: var(--text-primary);
  font-size: 12px;
  cursor: pointer;
}

.afv-retry-btn:hover {
  background: var(--bg-hover);
  border-color: var(--accent);
}

.afv-fallback {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 10px;
  text-align: center;
  color: var(--text-muted);
  background: var(--bg-card);
}

.afv-fallback-ico :deep(svg) {
  width: 24px;
  height: 24px;
  opacity: 0.72;
}

.afv-fallback-src {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
}

.afv-fallback-title {
  font-size: 11px;
  line-height: 1.3;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.afv-card-badges {
  position: absolute;
  left: 7px;
  top: 7px;
  display: flex;
  align-items: center;
  gap: 4px;
  z-index: 4;
  pointer-events: none;
}

.afv-src-badge,
.afv-fail-count {
  display: inline-flex;
  align-items: center;
  height: 18px;
  padding: 0 6px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 600;
  background: var(--media-scrim);
  color: var(--media-fg);
}

.afv-fail-count {
  background: var(--status-danger-bg);
  color: var(--status-danger);
  border: 1px solid var(--status-danger-border);
}

.afv-src-badge.tone-info { color: var(--status-info); }
.afv-src-badge.tone-warning { color: var(--status-warning); }
.afv-src-badge.tone-danger { color: var(--status-danger); }
.afv-src-badge.tone-purple { color: var(--status-purple); }
</style>
