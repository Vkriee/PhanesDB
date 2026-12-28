<!-- @role: 沉浸空间搜索结果页右上角独立工具栏 -->
<script setup lang="ts">
import { computed } from 'vue'
import { useSpatialDensity } from '../../composables/spatial/spatialDensity'
import { ICONS } from '../../icons'
import FluentSelect from '../FluentSelect.vue'

export type SearchMediaFilter = 'all' | 'image' | 'video'

const props = withDefaults(
  defineProps<{
    sortBy: string
    mediaType: SearchMediaFilter
    selectMode: boolean
    selectedCount: number
    totalLoadedCount: number
    disabled?: boolean
  }>(),
  {
    disabled: false,
  },
)

const emit = defineEmits<{
  'update:sortBy': [val: string]
  'update:mediaType': [val: SearchMediaFilter]
  toggleSelectMode: []
  selectAll: []
  clearSelection: []
  batchBlacklist: []
  batchDelete: []
}>()

const SEARCH_SORT_OPTIONS = [
  { label: '最新发布', value: 'published_desc' },
  { label: '最早发布', value: 'published_asc' },
  { label: '最高点赞', value: 'likes_desc' },
  { label: '最近入库', value: 'crawled_desc' },
]

const MEDIA_FILTER_OPTIONS = [
  { label: '全部', value: 'all' },
  { label: '图片', value: 'image' },
  { label: '视频', value: 'video' },
]

const { densityLabel, densityTitle, cycleDensity } = useSpatialDensity()

const isAllSelected = computed(
  () => props.totalLoadedCount > 0 && props.selectedCount >= props.totalLoadedCount,
)

function onSortChange(val: string): void {
  if (props.disabled) return
  emit('update:sortBy', val)
}

function onMediaTypeChange(val: SearchMediaFilter): void {
  if (props.disabled) return
  emit('update:mediaType', val)
}

function onCycleDensity(): void {
  if (props.disabled) return
  cycleDensity()
}
</script>

<template>
  <div class="sst-toolbar" role="toolbar" aria-label="搜索结果工具栏">
    <div v-if="selectMode" class="sst-batch-group">
      <span class="sst-count-badge" aria-live="polite">
        已选 {{ selectedCount }} 项
      </span>

      <button
        type="button"
        class="sst-pill"
        :disabled="disabled || totalLoadedCount === 0 || isAllSelected"
        data-tip="全选已载入"
        @click="emit('selectAll')"
      >
        <span class="sst-ico" v-html="ICONS.tbSelectAll"></span>
        <span>全选</span>
      </button>

      <button
        type="button"
        class="sst-pill"
        :disabled="disabled || selectedCount === 0"
        data-tip="清空选择"
        @click="emit('clearSelection')"
      >
        <span class="sst-ico" v-html="ICONS.clear"></span>
        <span>清空</span>
      </button>

      <button
        type="button"
        class="sst-pill"
        :disabled="disabled || selectedCount === 0"
        data-tip="加入黑名单"
        @click="emit('batchBlacklist')"
      >
        <span class="sst-ico" v-html="ICONS.ban"></span>
        <span>拉黑</span>
      </button>

      <button
        type="button"
        class="sst-pill danger"
        :disabled="disabled || selectedCount === 0"
        data-tip="移入回收站"
        @click="emit('batchDelete')"
      >
        <span class="sst-ico" v-html="ICONS.trash"></span>
        <span>删除</span>
      </button>
    </div>

    <span v-if="selectMode" class="sst-sep" aria-hidden="true"></span>

    <div class="sst-controls">
      <div class="sst-select-wrap" :class="{ 'is-disabled': disabled }" :inert="disabled || undefined">
        <FluentSelect
          :model-value="sortBy"
          :options="SEARCH_SORT_OPTIONS"
          :icon="ICONS.tbSort"
          icon-only
          tip="排序方式"
          @update:model-value="onSortChange"
        />
      </div>

      <div class="sst-select-wrap" :class="{ 'is-disabled': disabled }" :inert="disabled || undefined">
        <FluentSelect
          :model-value="mediaType"
          :options="MEDIA_FILTER_OPTIONS"
          :icon="ICONS.tbFilter"
          icon-only
          tip="媒体筛选"
          @update:model-value="onMediaTypeChange"
        />
      </div>

      <button
        type="button"
        class="sst-density-btn"
        :disabled="disabled"
        :data-tip="densityTitle"
        :aria-label="densityTitle"
        @click="onCycleDensity"
      >
        <span class="sst-ico" v-html="ICONS.tbGrid"></span>
        <span class="sst-density-label">{{ densityLabel }}</span>
      </button>

      <button
        type="button"
        class="sst-icon-btn"
        :class="{ active: selectMode }"
        :disabled="disabled && !selectMode"
        :aria-pressed="selectMode"
        :data-tip="selectMode ? '退出批量选择' : '批量选择'"
        aria-label="批量选择"
        @click="emit('toggleSelectMode')"
        v-html="ICONS.tbSelect"
      ></button>
    </div>
  </div>
</template>

<style scoped>
.sst-toolbar {
  display: inline-flex;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
  flex-shrink: 0;
  flex-wrap: nowrap;
  pointer-events: auto;
  min-width: 0;
  position: relative;
  z-index: 20;
}

.sst-batch-group,
.sst-controls {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
  flex-wrap: nowrap;
}

.sst-sep {
  width: 1px;
  height: 18px;
  background: var(--border-strong);
  margin: 0 2px;
  flex-shrink: 0;
}

.sst-select-wrap {
  display: inline-flex;
  align-items: center;
  flex-shrink: 0;
}

.sst-select-wrap.is-disabled {
  opacity: 0.45;
  pointer-events: none;
}

.sst-count-badge {
  height: 26px;
  padding: 0 8px;
  border-radius: 999px;
  background: var(--accent-soft);
  border: 1px solid var(--accent-border);
  color: var(--accent);
  font-size: 11.5px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  display: inline-flex;
  align-items: center;
  white-space: nowrap;
  flex-shrink: 0;
}

.sst-density-btn {
  height: 30px;
  padding: 0 8px;
  border-radius: 8px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-secondary);
  font-size: 11.5px;
  font-weight: 500;
  font-family: inherit;
  cursor: pointer;
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  white-space: nowrap;
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease;
}

.sst-density-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.sst-density-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.sst-density-label {
  line-height: 1;
}

.sst-icon-btn {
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

.sst-icon-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.sst-icon-btn.active {
  background: var(--accent-soft);
  color: var(--accent);
  border-color: var(--accent-border);
}

.sst-icon-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.sst-icon-btn :deep(svg),
.sst-ico :deep(svg) {
  width: 15px;
  height: 15px;
}

.sst-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.sst-pill {
  height: 28px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle);
  color: var(--text-primary);
  font-size: 11.5px;
  font-weight: 500;
  font-family: inherit;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}

.sst-pill:hover:not(:disabled) {
  background: var(--bg-hover);
  border-color: var(--border-strong);
}

.sst-pill.danger {
  color: var(--status-danger);
  border-color: var(--status-danger-border);
  background: var(--status-danger-bg);
}

.sst-pill.danger:hover:not(:disabled) {
  background: var(--status-danger-hover);
}

.sst-pill:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
</style>
