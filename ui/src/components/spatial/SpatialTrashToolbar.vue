<!-- @role: 沉浸空间回收站横向舞台顶部单行悬浮工具栏 -->
<script setup lang="ts">
import { computed } from 'vue'
import { formatBytes, formatNumber } from '../../api'
import { useSpatialDensity } from '../../composables/spatial/spatialDensity'
import {
  TRASH_ACTION_FILTER_OPTIONS,
  TRASH_SORT_OPTIONS,
  type TrashActionFilter,
  type TrashSortKey,
  type TrashStageStats,
} from '../../composables/spatial/trashRailAdapter'
import { ICONS } from '../../icons'
import FluentSelect from '../FluentSelect.vue'

const props = defineProps<{
  total: number
  stats: TrashStageStats
  actionFilter: TrashActionFilter
  sortBy: TrashSortKey
  targetRowHeight: number
  selectMode: boolean
  selectedCount: number
  isAllSelected: boolean
  busy?: boolean
  hasItems: boolean
}>()

const emit = defineEmits<{
  (e: 'back'): void
  (e: 'update:actionFilter', val: TrashActionFilter): void
  (e: 'update:sortBy', val: TrashSortKey): void
  (e: 'update:targetRowHeight', val: number): void
  (e: 'toggleSelectMode'): void
  (e: 'toggleSelectAll'): void
  (e: 'batchRestore'): void
  (e: 'batchPurge'): void
  (e: 'requestEmptyTrash'): void
}>()

const { densityLabel, densityTitle, cycleDensity } = useSpatialDensity()

const actionFilterOptions = computed(() =>
  TRASH_ACTION_FILTER_OPTIONS.map((opt) => ({ label: opt.label, value: opt.value })),
)

const sortOptions = computed(() =>
  TRASH_SORT_OPTIONS.map((opt) => ({ label: opt.label, value: opt.value })),
)

const statsText = computed(() => {
  const parts: string[] = []
  if (props.stats.photos > 0 || props.stats.videos > 0) {
    parts.push(`${formatNumber(props.stats.photos)} 图 / ${formatNumber(props.stats.videos)} 视频`)
  }
  if (props.stats.bytes > 0) {
    parts.push(`占用 ${formatBytes(props.stats.bytes)}`)
  }
  parts.push('保留 30 天')
  return parts.join(' · ')
})
</script>

<template>
  <header class="stt-bar" aria-label="回收站工具栏">
    <div class="stt-left">
      <button
        type="button"
        class="stt-icon-btn"
        data-tip="返回"
        aria-label="返回"
        @click="emit('back')"
      >
        <span class="stt-ico" v-html="ICONS.arrowLeft"></span>
      </button>

      <div class="stt-avatar" aria-hidden="true" v-html="ICONS.trash"></div>

      <div class="stt-identity">
        <span class="stt-title">回收站 · {{ formatNumber(total) }}</span>
        <span class="stt-stats">{{ statsText }}</span>
        <span v-if="stats.retryCount > 0" class="stt-badge warning">
          {{ formatNumber(stats.retryCount) }} 项待重试
        </span>
      </div>
    </div>

    <div class="stt-right">
      <div v-if="selectMode" class="stt-batch-group">
        <button
          type="button"
          class="stt-pill"
          :disabled="!hasItems"
          :data-tip="isAllSelected ? '取消全选' : '全选已载入'"
          @click="emit('toggleSelectAll')"
        >
          <span class="stt-ico" v-html="ICONS.tbSelectAll"></span>
          <span>{{ isAllSelected ? '全不选' : '全选' }}</span>
        </button>

        <button
          type="button"
          class="stt-pill restore"
          :disabled="selectedCount === 0 || busy"
          data-tip="批量无损还原"
          @click="emit('batchRestore')"
        >
          <span class="stt-ico" v-html="ICONS.restore"></span>
          <span>还原({{ selectedCount }})</span>
        </button>

        <button
          type="button"
          class="stt-pill danger"
          :disabled="selectedCount === 0 || busy"
          data-tip="批量彻底删除"
          @click="emit('batchPurge')"
        >
          <span class="stt-ico" v-html="ICONS.trash"></span>
          <span>彻底删除({{ selectedCount }})</span>
        </button>
      </div>

      <span v-if="selectMode" class="stt-sep" aria-hidden="true"></span>

      <div class="stt-controls">
        <div class="stt-filter-pills" role="group" aria-label="类型筛选">
          <button
            v-for="opt in actionFilterOptions"
            :key="opt.value"
            type="button"
            class="stt-filter-chip"
            :class="{ active: actionFilter === opt.value }"
            :aria-pressed="actionFilter === opt.value"
            @click="emit('update:actionFilter', opt.value as TrashActionFilter)"
          >
            {{ opt.label }}
          </button>
        </div>

        <FluentSelect
          :model-value="sortBy"
          :options="sortOptions"
          :icon="ICONS.tbSort"
          icon-only
          tip="排序方式"
          @update:model-value="emit('update:sortBy', $event as TrashSortKey)"
        />

        <button
          type="button"
          class="stt-icon-btn"
          :data-tip="densityTitle"
          :aria-label="`切换视图密度（当前：${densityLabel}）`"
          @click="cycleDensity"
          v-html="ICONS.tbGrid"
        ></button>

        <button
          type="button"
          class="stt-icon-btn"
          :class="{ active: selectMode }"
          :disabled="!hasItems && !selectMode"
          :data-tip="selectMode ? '退出多选' : '批量选择'"
          aria-label="批量选择"
          @click="emit('toggleSelectMode')"
          v-html="ICONS.tbSelect"
        ></button>

        <button
          type="button"
          class="stt-pill danger"
          :disabled="total === 0 || busy"
          data-tip="清空回收站"
          @click="emit('requestEmptyTrash')"
        >
          <span class="stt-ico" v-html="ICONS.trash"></span>
          <span>清空</span>
        </button>
      </div>
    </div>
  </header>
</template>

<style scoped>
.stt-bar {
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

.stt-left {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  flex: 0 1 auto;
}

.stt-avatar {
  width: 30px;
  height: 30px;
  border-radius: 50%;
  border: 1px solid var(--border-strong);
  background: var(--bg-elevated);
  color: var(--text-secondary);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.stt-avatar :deep(svg) { width: 15px; height: 15px; }

.stt-identity {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  white-space: nowrap;
}

.stt-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
}

.stt-stats {
  font-size: 11.5px;
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
}

.stt-badge {
  font-size: 10.5px;
  font-weight: 600;
  padding: 1px 7px;
  border-radius: 999px;
  flex-shrink: 0;
}
.stt-badge.warning {
  background: var(--status-warning-bg);
  color: var(--status-warning);
  border: 1px solid var(--status-warning-border);
}

.stt-right {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: 1 1 auto;
  justify-content: flex-end;
  min-width: 0;
  flex-wrap: nowrap;
}

.stt-batch-group,
.stt-controls {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: nowrap;
}

.stt-filter-pills {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: 999px;
  background: var(--bg-surface-subtle);
  border: 1px solid var(--border-subtle);
  margin-right: 4px;
}

.stt-filter-chip {
  height: 24px;
  padding: 0 9px;
  border: none;
  border-radius: 999px;
  background: transparent;
  color: var(--text-secondary);
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 140ms ease, color 140ms ease;
}
.stt-filter-chip:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.stt-filter-chip.active {
  background: var(--accent-soft);
  color: var(--accent);
}

.stt-sep {
  width: 1px;
  height: 18px;
  background: var(--border-strong);
  margin: 0 2px;
  flex-shrink: 0;
}

.stt-icon-btn {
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
.stt-icon-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.stt-icon-btn.active {
  background: var(--accent-soft);
  color: var(--accent);
  border-color: var(--accent-border);
}
.stt-icon-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.stt-icon-btn :deep(svg),
.stt-ico :deep(svg) {
  width: 15px;
  height: 15px;
}
.stt-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.stt-pill {
  height: 28px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle);
  color: var(--text-primary);
  font-size: 11.5px;
  font-weight: 500;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}
.stt-pill:hover:not(:disabled) {
  background: var(--bg-hover);
  border-color: var(--border-strong);
}
.stt-pill.restore {
  color: var(--accent);
  border-color: var(--accent-border);
  background: var(--accent-soft);
}
.stt-pill.danger {
  color: var(--status-danger);
  border-color: var(--status-danger-border);
  background: var(--status-danger-bg);
}
.stt-pill.danger:hover:not(:disabled) {
  background: var(--status-danger-hover);
}
.stt-pill:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
</style>
