<!-- @role: 沉浸空间回收站横向舞台顶部单行悬浮工具栏 -->
<script setup lang="ts">
import { computed } from 'vue'
import { formatBytes, formatNumber } from '../../api'
import { useSpatialDensity } from '../../composables/spatial/spatialDensity'
import {
  TRASH_ACTION_FILTER_OPTIONS,
  TRASH_SORT_OPTIONS,
  type TrashSortKey,
  type TrashStageStats,
} from '../../composables/spatial/trashRailAdapter'
import type { TrashActionFilter, TrashFolderItem } from '../../types'
import { ICONS } from '../../icons'
import { getPluginBadgeLabel, getPluginBadgeTone } from '../../utils/pluginRegistry'
import FluentSelect from '../FluentSelect.vue'

const props = defineProps<{
  total: number
  folderCount?: number
  trashCount?: number
  stats: TrashStageStats
  actionFilter: TrashActionFilter
  sortBy: TrashSortKey
  targetRowHeight: number
  selectMode: boolean
  selectedCount: number
  isAllSelected: boolean
  busy?: boolean
  hasItems: boolean
  activeFolder?: TrashFolderItem | null
  activeFolderTotal?: number
}>()

const emit = defineEmits<{
  (e: 'back'): void
  (e: 'exitFolder'): void
  (e: 'restoreActiveFolder'): void
  (e: 'purgeActiveFolder'): void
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

const actionFilterOptions = computed(() => [
  ...TRASH_ACTION_FILTER_OPTIONS.map((opt) => ({ label: opt.label, value: opt.value as TrashActionFilter })),
  {
    label: props.folderCount && props.folderCount > 0 ? `文件夹 (${props.folderCount})` : '文件夹',
    value: 'folder' as TrashActionFilter,
  },
])

const effectiveTrashCount = computed(() =>
  typeof props.trashCount === 'number' ? props.trashCount : props.total + (props.folderCount || 0),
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

const activeFolderName = computed(() => {
  const f = props.activeFolder
  if (!f) return ''
  return f.display_name || f.handle || f.folder_rel_path || `#${f.creator_id}`
})
const activeFolderBadgeLabel = computed(() => (props.activeFolder ? getPluginBadgeLabel(props.activeFolder.source) : ''))
const activeFolderBadgeTone = computed(() => (props.activeFolder ? getPluginBadgeTone(props.activeFolder.source) : 'neutral'))
const activeFolderMeta = computed(() => {
  const f = props.activeFolder
  if (!f) return ''
  const count = typeof props.activeFolderTotal === 'number' && props.activeFolderTotal > 0 ? props.activeFolderTotal : f.work_count
  const parts = [`${formatNumber(count)} 作品`]
  if (f.total_bytes > 0) parts.push(formatBytes(f.total_bytes))
  parts.push(f.remaining_days <= 0 ? '即将清除' : `${f.remaining_days} 天后清除`)
  return parts.join(' · ')
})
const activeFolderUrgent = computed(() => Boolean(props.activeFolder && props.activeFolder.remaining_days <= 3))
</script>

<template>
  <header v-if="activeFolder" class="stt-bar" aria-label="回收站文件夹工具栏">
    <div class="stt-left">
      <button
        type="button"
        class="stt-pill"
        data-tip="返回回收站"
        aria-label="返回回收站"
        @click="emit('exitFolder')"
      >
        <span class="stt-ico" v-html="ICONS.arrowLeft"></span>
        <span>回收站</span>
      </button>

      <span class="stt-crumb-sep" aria-hidden="true">/</span>

      <span class="stt-source-badge" :class="`tone-${activeFolderBadgeTone}`">{{ activeFolderBadgeLabel }}</span>

      <div class="stt-identity">
        <span class="stt-title stt-folder-title" :data-tip="activeFolderName">{{ activeFolderName }}</span>
        <span class="stt-stats" :class="{ urgent: activeFolderUrgent }">{{ activeFolderMeta }}</span>
      </div>
    </div>

    <div class="stt-right">
      <div class="stt-controls">
        <button
          type="button"
          class="stt-pill restore"
          :disabled="busy"
          data-tip="还原文件夹"
          @click="emit('restoreActiveFolder')"
        >
          <span class="stt-ico" v-html="ICONS.restore"></span>
          <span>还原文件夹</span>
        </button>

        <button
          type="button"
          class="stt-pill danger"
          :disabled="busy"
          data-tip="彻底删除文件夹"
          @click="emit('purgeActiveFolder')"
        >
          <span class="stt-ico" v-html="ICONS.trash"></span>
          <span>彻底删除</span>
        </button>
      </div>
    </div>
  </header>

  <header v-else class="stt-bar" aria-label="回收站工具栏">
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
        <span class="stt-title">回收站 · {{ formatNumber(effectiveTrashCount) }}</span>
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
          :disabled="effectiveTrashCount === 0 || busy"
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
  padding: 14px 28px 8px;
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
  border: none;
  background: var(--surface-transparent);
  color: var(--text-secondary);
  filter: drop-shadow(0 1px 3px var(--spatial-legibility-halo));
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
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
}

.stt-folder-title {
  max-width: 320px;
  overflow: hidden;
  text-overflow: ellipsis;
}

.stt-crumb-sep {
  font-size: 12.5px;
  color: var(--text-muted);
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
  flex-shrink: 0;
}

.stt-source-badge {
  padding: 1px 6px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 600;
  line-height: 1.3;
  flex-shrink: 0;
  white-space: nowrap;
  background: var(--accent-soft);
  color: var(--accent);
}
.stt-source-badge.tone-info { background: var(--status-info-bg); color: var(--status-info); }
.stt-source-badge.tone-warning { background: var(--status-warning-bg); color: var(--status-warning); }
.stt-source-badge.tone-danger { background: var(--status-danger-bg); color: var(--status-danger); }
.stt-source-badge.tone-purple { background: var(--status-purple-bg); color: var(--status-purple); }

.stt-stats {
  font-size: 11.5px;
  color: var(--text-muted);
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
  overflow: hidden;
  text-overflow: ellipsis;
}
.stt-stats.urgent {
  color: var(--status-danger);
  font-weight: 600;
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
  background: var(--surface-transparent);
  border: none;
  margin-right: 4px;
}

.stt-filter-chip {
  position: relative;
  height: 24px;
  padding: 0 9px;
  border: none;
  border-radius: 999px;
  background: var(--surface-transparent);
  color: var(--text-secondary);
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
  transition: background-color 140ms ease, color 140ms ease;
}
.stt-filter-chip:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.stt-filter-chip.active {
  background: var(--surface-transparent);
  color: var(--accent);
  font-weight: 600;
}
.stt-filter-chip.active::after {
  content: '';
  position: absolute;
  left: 9px;
  right: 9px;
  bottom: 0;
  height: 2px;
  border-radius: 999px;
  background: var(--accent);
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
  border: 1px solid var(--border-transparent);
  background: var(--surface-transparent);
  color: var(--text-secondary);
  filter: drop-shadow(0 1px 3px var(--spatial-legibility-halo));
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
  border-color: var(--border-transparent);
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
  filter: drop-shadow(0 1px 3px var(--spatial-legibility-halo));
}

.stt-pill {
  height: 28px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px solid var(--border-transparent);
  background: var(--surface-transparent);
  color: var(--text-primary);
  font-size: 11.5px;
  font-weight: 500;
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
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
  border-color: var(--border-transparent);
}
.stt-pill.restore {
  color: var(--accent);
  background: var(--surface-transparent);
  border-color: var(--border-transparent);
}
.stt-pill.restore:hover:not(:disabled) {
  background: var(--accent-soft);
}
.stt-pill.danger {
  color: var(--status-danger);
  background: var(--surface-transparent);
  border-color: var(--border-transparent);
}
.stt-pill.danger:hover:not(:disabled) {
  background: var(--status-danger-bg);
}
.stt-pill:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
</style>
