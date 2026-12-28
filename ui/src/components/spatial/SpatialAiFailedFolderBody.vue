<!-- @role: 沉浸空间 AI 打标失败作品虚拟文件夹横向浏览视图 -->
<script setup lang="ts">
import { computed, inject, toRef } from 'vue'
import { formatNumber } from '../../api'
import { useSpatialDensity } from '../../composables/spatial/spatialDensity'
import { SPATIAL_STAGE_STATE_KEY } from '../../composables/spatial/spatialStageState'
import { useAiFailedWorksFolder } from '../../composables/useAiFailedWorksFolder'
import { ICONS } from '../../icons'
import type { FavoriteSyncEvent, WorkItem } from '../../types'
import { getPluginBadgeLabel, getPluginBadgeTone } from '../../utils/pluginRegistry'
import SpatialMasonryRail from './SpatialMasonryRail.vue'

const props = defineProps<{
  targetRowHeight: number
  enableTooltips: boolean
  refreshTick: number
  initialScrollLeft?: number
  paused?: boolean
  favoriteSync?: FavoriteSyncEvent | null
}>()

const emit = defineEmits<{
  (e: 'goBack'): void
  (e: 'openWorkInList', payload: { listTitle: string; items: WorkItem[]; index: number }): void
  (e: 'scrollPositionChange', left: number, key?: string): void
}>()

const stageState = inject(SPATIAL_STAGE_STATE_KEY, undefined)
const railPaused = computed(() => Boolean(props.paused || stageState?.detailOpen.value))
const { densityLabel, densityTitle, cycleDensity } = useSpatialDensity()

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

function onNeedMore(targetIndex: number) {
  if (targetIndex >= filteredWorkItems.value.length - 12) {
    void loadMore()
  }
}

function itemDisplayTitle(item: WorkItem): string {
  return item.title || item.work_id || `#${item.id}`
}
</script>

<template>
  <div class="saf-root">
    <header class="saf-bar" aria-label="打标失败作品工具栏">
      <div class="saf-left">
        <button
          type="button"
          class="saf-icon-btn"
          data-tip="返回"
          aria-label="返回"
          @click="emit('goBack')"
          v-html="ICONS.arrowLeft"
        ></button>

        <span class="saf-title">打标失败作品</span>
        <span class="saf-count">{{ formatNumber(total) }} 个作品</span>

        <div v-if="availableSources.length > 1" class="saf-filters" role="tablist" aria-label="按来源筛选">
          <button
            type="button"
            class="saf-filter-pill"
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
            class="saf-filter-pill"
            :class="[`tone-${getPluginBadgeTone(src)}`, { active: sourceFilter === src }]"
            role="tab"
            :aria-selected="sourceFilter === src"
            @click="sourceFilter = src"
          >
            {{ getPluginBadgeLabel(src) }}
          </button>
        </div>
      </div>

      <div class="saf-right">
        <button
          type="button"
          class="saf-icon-btn"
          :data-tip="densityTitle"
          :aria-label="`切换视图密度（当前：${densityLabel}）`"
          @click="cycleDensity"
          v-html="ICONS.tbGrid"
        ></button>

        <button
          type="button"
          class="saf-icon-btn"
          data-tip="刷新列表"
          aria-label="刷新列表"
          :disabled="loading"
          @click="reload"
          v-html="ICONS.refresh"
        ></button>
      </div>
    </header>

    <div class="saf-rail-wrap">
      <div v-if="loading && filteredWorkItems.length === 0" class="saf-status-pill">正在加载打标失败作品...</div>
      <div v-else-if="loadError && filteredWorkItems.length === 0" class="saf-status-pill error">
        <span>加载失败：{{ loadError }}</span>
        <button type="button" class="saf-retry-btn" @click="reload">重试</button>
      </div>
      <SpatialMasonryRail
        v-else
        :items="filteredWorkItems"
        density="active"
        :ambient-fade="false"
        :target-row-height="targetRowHeight"
        :enable-tooltips="enableTooltips"
        :select-mode="false"
        :initial-scroll-left="initialScrollLeft"
        :total-count="total"
        :loading-more="loadingMore"
        :paused="railPaused"
        empty-text="当前没有打标失败的作品"
        enable-blank-drag-scroll
        @open-work="onOpenWork"
        @reach-end="loadMore"
        @need-more-for-index="onNeedMore"
        @scroll-position-change="(left) => emit('scrollPositionChange', left, 'ai_failed')"
      >
        <template #card-fallback="{ item }">
          <div class="saf-fallback">
            <span
              class="saf-fallback-ico"
              v-html="item.cover_type === 'video' ? ICONS.vidPlay : ICONS.gallery"
            ></span>
            <span class="saf-fallback-src">{{ getPluginBadgeLabel(item.source) }}</span>
            <span class="saf-fallback-title">{{ itemDisplayTitle(item) }}</span>
          </div>
        </template>

        <template #card-top-left="{ item }">
          <div class="saf-card-badges">
            <span class="saf-src-badge" :class="`tone-${getPluginBadgeTone(item.source)}`">
              {{ getPluginBadgeLabel(item.source) }}
            </span>
            <span v-if="(item.ai_failed_media_count || 0) > 1" class="saf-fail-count">
              ×{{ item.ai_failed_media_count }}
            </span>
          </div>
        </template>
      </SpatialMasonryRail>
    </div>
  </div>
</template>

<style scoped>
.saf-root {
  display: flex;
  flex-direction: column;
  gap: 10px;
  width: 100%;
  height: 100%;
  min-width: 0;
  min-height: 0;
}

.saf-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: 46px;
  padding: 6px 12px;
  border-radius: 12px;
  flex-shrink: 0;
  background: var(--surface-transparent);
  border: none;
  box-shadow: none;
  flex-wrap: nowrap;
  position: relative;
  z-index: 20;
}

.saf-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex: 1 1 auto;
  overflow: hidden;
  white-space: nowrap;
}

.saf-right {
  display: flex;
  align-items: center;
  gap: 4px;
  flex: 0 0 auto;
  flex-wrap: nowrap;
}

.saf-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
  flex-shrink: 0;
}

.saf-count {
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

.saf-filters {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
  overflow-x: auto;
  scrollbar-width: none;
}

.saf-filters::-webkit-scrollbar {
  display: none;
}

.saf-filter-pill {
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
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease;
}

.saf-filter-pill:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.saf-filter-pill.active {
  background: var(--accent-soft);
  color: var(--accent);
  border-color: var(--accent-border);
}

.saf-filter-pill.active.tone-info {
  background: var(--status-info-bg);
  color: var(--status-info);
  border-color: var(--status-info-border);
}

.saf-filter-pill.active.tone-warning {
  background: var(--status-warning-bg);
  color: var(--status-warning);
  border-color: var(--status-warning-border);
}

.saf-filter-pill.active.tone-danger {
  background: var(--status-danger-bg);
  color: var(--status-danger);
  border-color: var(--status-danger-border);
}

.saf-filter-pill.active.tone-purple {
  background: var(--status-purple-bg);
  color: var(--status-purple);
  border-color: var(--status-purple-border);
}

.saf-icon-btn {
  width: 30px;
  height: 30px;
  padding: 0;
  border-radius: 8px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-secondary);
  cursor: pointer;
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease;
}

.saf-icon-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.saf-icon-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.saf-icon-btn :deep(svg) {
  width: 15px;
  height: 15px;
}

.saf-rail-wrap {
  position: relative;
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}

.saf-status-pill {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  padding: 8px 18px;
  border-radius: 999px;
  background: var(--surface-transparent);
  color: var(--text-muted);
  font-size: 13px;
}

.saf-status-pill.error {
  color: var(--status-danger);
  background: var(--status-danger-bg);
  border: 1px solid var(--status-danger-border);
}

.saf-retry-btn {
  padding: 2px 10px;
  border-radius: 999px;
  border: 1px solid var(--border-strong);
  background: var(--bg-elevated);
  color: var(--text-primary);
  font-size: 12px;
  cursor: pointer;
}

.saf-retry-btn:hover {
  background: var(--bg-hover);
  border-color: var(--accent);
}

.saf-card-badges {
  position: absolute;
  top: 7px;
  left: 7px;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  z-index: 4;
  pointer-events: none;
}

.saf-src-badge {
  padding: 1px 6px;
  border-radius: 5px;
  font-size: 10px;
  font-weight: 600;
  line-height: 1.35;
  color: var(--media-fg);
  background: var(--media-scrim-strong);
  border: 1px solid var(--border-strong);
}

.saf-src-badge.tone-accent {
  color: var(--accent);
  border-color: var(--accent-border);
}

.saf-src-badge.tone-info {
  color: var(--status-info);
  border-color: var(--status-info-border);
}

.saf-src-badge.tone-warning {
  color: var(--status-warning);
  border-color: var(--status-warning-border);
}

.saf-src-badge.tone-danger {
  color: var(--status-danger);
  border-color: var(--status-danger-border);
}

.saf-src-badge.tone-purple {
  color: var(--status-purple);
  border-color: var(--status-purple-border);
}

.saf-fail-count {
  padding: 1px 5px;
  border-radius: 5px;
  font-size: 10px;
  font-weight: 600;
  line-height: 1.35;
  color: var(--status-danger);
  background: var(--media-scrim-strong);
  border: 1px solid var(--status-danger-border);
}

.saf-fallback {
  position: absolute;
  inset: 0;
  padding: 10px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 5px;
  background: var(--bg-surface-subtle);
  border: 1px solid var(--status-danger-border);
  border-radius: inherit;
  color: var(--text-secondary);
}

.saf-fallback-ico {
  display: inline-flex;
  opacity: 0.78;
}

.saf-fallback-src {
  font-size: 10px;
  font-weight: 600;
  color: var(--text-muted);
}

.saf-fallback-title {
  max-width: 100%;
  font-size: 11px;
  text-align: center;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  color: var(--text-primary);
}
</style>
