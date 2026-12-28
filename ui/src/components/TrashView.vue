<script setup lang="ts">
import { computed, ref, toRef, watch } from 'vue'
import { formatBytes, formatNumber } from '../api'
import { useTrashLoader } from '../composables/useTrashLoader'
import { useWorkActionBus } from '../composables/workActionBus'
import { ICONS } from '../icons'
import type { TrashActionFilter, TrashActionType, TrashItem, WorkItem } from '../types'
import FluentConfirmModal from './FluentConfirmModal.vue'
import FluentSelect from './FluentSelect.vue'
import JustifiedGrid from './JustifiedGrid.vue'
import TrashFolderCard from './trash/TrashFolderCard.vue'

const props = defineProps<{
  targetRowHeight: number
  enableTooltips: boolean
  refreshTick: number
  busy?: boolean
  initialScrollTop?: number
  paused?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:targetRowHeight', val: number): void
  (e: 'openWorkInList', payload: { listTitle: string; items: WorkItem[]; index: number }): void
  (e: 'restoreItems', items: Array<{ id: number; source: string }>): void
  (e: 'requestPurgeItems', items: Array<{ id: number; source: string }>): void
  (e: 'requestEmptyTrash'): void
  (e: 'scrollPositionChange', top: number): void
}>()

type TrashSortKey =
  | 'trashed_desc'
  | 'trashed_asc'
  | 'expires_asc'
  | 'published_desc'
  | 'published_asc'
  | 'likes_desc'

const EMPTY_IDS = new Set<number>()
const EMPTY_TIMELINE: [] = []

const actionFilter = ref<TrashActionFilter>('all')
const workActions = useWorkActionBus()
const sortBy = ref<TrashSortKey>('trashed_desc')
const selectMode = ref(false)
const selectedKeys = ref<Set<string>>(new Set())

const {
  items, folders, total, folderCount, trashCount, loading, loadError, getFolderPendingAction,
  activeFolder, activeFolderItems, activeFolderTotal, activeFolderHasMore, activeFolderLoading, activeFolderLoadingMore, activeFolderError,
  openFolder, loadMoreActiveFolder, retryActiveFolder, closeActiveFolder,
  pendingPurgeFolder, purgeRetryForceLocal, purgeRetryMessage, requestPurgeFolder, cancelPurgeFolder, restoreFolder, confirmPurgeFolder, reload,
} = useTrashLoader({ actionFilter, refreshTick: toRef(props, 'refreshTick') })
const showFolders = computed(() => (actionFilter.value === 'all' || actionFilter.value === 'folder') && folders.value.length > 0)
const showWorks = computed(() => actionFilter.value !== 'folder' && !(actionFilter.value === 'all' && folders.value.length > 0 && sortedItems.value.length === 0))

const sortOptions = [
  { label: '移入最新', value: 'trashed_desc' },
  { label: '移入最早', value: 'trashed_asc' },
  { label: '即将清除', value: 'expires_asc' },
  { label: '发布最新', value: 'published_desc' },
  { label: '发布最早', value: 'published_asc' },
  { label: '最高点赞', value: 'likes_desc' },
]

const actionFilterOptions = computed(() => [
  { label: '全部', value: 'all' },
  { label: folderCount.value > 0 ? `文件夹 (${folderCount.value})` : '文件夹', value: 'folder' },
  { label: '删除', value: 'delete' },
  { label: '取消收藏', value: 'unfavorite' },
  { label: '黑名单', value: 'blacklist' },
])

const rowHeightOptions = [
  { label: '紧凑视图', value: 170 },
  { label: '标准视图', value: 247 },
  { label: '大图视图', value: 344 },
]

const normalizedRowHeight = computed(() => {
  const sizes = [170, 247, 344]
  return sizes.reduce(
    (best, val) => (Math.abs(val - props.targetRowHeight) < Math.abs(best - props.targetRowHeight) ? val : best),
    247,
  )
})

function itemKey(item: Pick<WorkItem, 'id' | 'source'>): string {
  return `${item.source}:${item.id}`
}

function asTrash(item: WorkItem): TrashItem {
  return item as TrashItem
}

const sortedItems = computed<TrashItem[]>(() => {
  const list = items.value.slice()
  const key = sortBy.value
  if (key === 'trashed_desc') return list
  list.sort((a, b) => {
    if (key === 'trashed_asc') return (a.trashed_at || 0) - (b.trashed_at || 0) || a.trash_id - b.trash_id
    if (key === 'expires_asc') return (a.expires_at || 0) - (b.expires_at || 0) || (a.trashed_at || 0) - (b.trashed_at || 0)
    if (key === 'published_desc') return (b.published_at || 0) - (a.published_at || 0) || (b.trashed_at || 0) - (a.trashed_at || 0)
    if (key === 'published_asc') return (a.published_at || 0) - (b.published_at || 0) || (a.trashed_at || 0) - (b.trashed_at || 0)
    return (b.like_count || 0) - (a.like_count || 0) || (b.trashed_at || 0) - (a.trashed_at || 0)
  })
  return list
})

const stats = computed(() => {
  let photos = 0
  let videos = 0
  let bytes = 0
  let retryCount = 0
  let minTs = 0
  let maxTs = 0
  for (const it of items.value) {
    photos += Number(it.photo_count ?? 0)
    videos += Number(it.video_count ?? 0)
    bytes += Number(it.total_bytes ?? 0)
    if (it.last_error) retryCount += 1
    const ts = Number(it.trashed_at || 0)
    if (ts > 0) {
      if (minTs === 0 || ts < minTs) minTs = ts
      if (ts > maxTs) maxTs = ts
    }
  }
  return { photos, videos, bytes, retryCount, minTs, maxTs }
})

function formatCnDate(ts: number): string {
  const d = new Date(ts * 1000)
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}年${m}月${day}日`
}

const dateRangeLabel = computed(() => {
  const prefix = actionFilter.value === 'all' ? '' : `${actionFilter.value === 'folder' ? '文件夹' : actionLabel(actionFilter.value)} · `
  const { minTs, maxTs } = stats.value
  if (minTs <= 0 || maxTs <= 0) {
    return prefix ? `${prefix}全部条目` : '全部已移入条目'
  }
  const start = formatCnDate(minTs)
  const end = formatCnDate(maxTs)
  const range = start === end ? start : `${start} - ${end}`
  return `${prefix}${range}`
})

const selectedTargets = computed(() => {
  const out: Array<{ id: number; source: string }> = []
  for (const it of sortedItems.value) {
    if (selectedKeys.value.has(itemKey(it))) {
      out.push({ id: it.id, source: it.source })
    }
  }
  return out
})

const isAllSelected = computed(
  () => sortedItems.value.length > 0 && selectedTargets.value.length === sortedItems.value.length,
)

watch(actionFilter, () => {
  selectedKeys.value = new Set()
  selectMode.value = false
})

watch(items, (list) => {
  if (selectedKeys.value.size === 0) return
  const valid = new Set(list.map(itemKey))
  const next = new Set<string>()
  for (const k of selectedKeys.value) {
    if (valid.has(k)) next.add(k)
  }
  if (next.size !== selectedKeys.value.size) selectedKeys.value = next
})

function toggleSelectMode() {
  selectMode.value = !selectMode.value
  if (!selectMode.value) selectedKeys.value = new Set()
}

function toggleSelectItem(item: WorkItem) {
  const k = itemKey(item)
  const next = new Set(selectedKeys.value)
  if (next.has(k)) next.delete(k)
  else next.add(k)
  selectedKeys.value = next
}

function toggleSelectAll() {
  if (!selectMode.value || sortedItems.value.length === 0) return
  if (isAllSelected.value) {
    selectedKeys.value = new Set()
  } else {
    selectedKeys.value = new Set(sortedItems.value.map(itemKey))
  }
}

function onOpenWork(index: number) {
  emit('openWorkInList', {
    listTitle: '回收站',
    items: sortedItems.value,
    index,
  })
}

function onOpenFolderWork(index: number) { const f = activeFolder.value; emit('openWorkInList', { listTitle: f ? `回收站 / ${f.display_name || f.handle}` : '回收站', items: activeFolderItems.value, index }) }
function onNeedMoreFolder(idx: number) { if (activeFolderHasMore.value && idx >= activeFolderItems.value.length - 12) loadMoreActiveFolder() }

function onBatchRestore() {
  if (selectedTargets.value.length === 0) return
  emit('restoreItems', selectedTargets.value)
  selectedKeys.value = new Set()
  selectMode.value = false
}

function onBatchPurge() {
  if (selectedTargets.value.length === 0) return
  emit('requestPurgeItems', selectedTargets.value)
  selectedKeys.value = new Set()
  selectMode.value = false
}

function actionLabel(t: TrashActionType): string {
  if (t === 'blacklist') return '黑名单'
  if (t === 'unfavorite') return '取消收藏'
  return '删除'
}

function formatRemaining(days: number): string {
  if (days <= 0) return '即将清除'
  return `${days} 天后清除`
}

const emptyText = computed(() =>
  actionFilter.value === 'all' ? '回收站为空' : actionFilter.value === 'folder' ? '暂无已移入回收站的文件夹' : '当前筛选下暂无作品',
)
</script>

<template>
  <div class="pane-padded trash-view">
    <div class="pinned-artist-header">
      <div v-if="activeFolder" class="pa-left">
        <button type="button" class="tb-pill" data-tip="返回回收站" @click="closeActiveFolder"><span class="tb-ico-svg" v-html="ICONS.arrowLeft"></span><span>返回回收站</span></button>
        <div class="pa-info"><div class="pa-name-row"><span class="pa-name">{{ activeFolder.display_name || activeFolder.handle || `#${activeFolder.creator_id}` }}</span></div><div class="pa-stats"><span>{{ formatNumber(activeFolderTotal || activeFolder.work_count) }} 件作品</span><span v-if="activeFolder.total_bytes > 0">本地占用 {{ formatBytes(activeFolder.total_bytes) }}</span><span>{{ formatRemaining(activeFolder.remaining_days) }}</span></div></div>
      </div>
      <div v-else class="pa-left">
        <div class="trash-avatar" v-html="ICONS.trash"></div>
        <div class="pa-info">
          <div class="pa-name-row">
            <span class="pa-name">回收站</span>
          </div>
          <div class="pa-stats">
            <span>{{ formatNumber(total) }} 件作品<template v-if="folderCount > 0"> · {{ formatNumber(folderCount) }} 个文件夹</template></span>
            <span v-if="items.length > 0 || total === 0">
              {{ formatNumber(stats.photos) }} 张照片,
              {{ formatNumber(stats.videos) }} 个视频
            </span>
            <span v-if="stats.bytes > 0">本地占用 {{ formatBytes(stats.bytes) }}</span>
            <span v-if="stats.retryCount > 0" class="trash-retry-stat">
              {{ formatNumber(stats.retryCount) }} 项待重试
            </span>
          </div>
        </div>
      </div>

      <div v-if="activeFolder" class="pa-right"><div class="toolbar"><button type="button" class="tb-pill trash-restore-btn" :disabled="busy" @click="restoreFolder(activeFolder, workActions.notify)"><span class="tb-ico-svg" v-html="ICONS.restore"></span><span>还原文件夹</span></button><button type="button" class="tb-danger" :disabled="busy" @click="requestPurgeFolder(activeFolder)"><span class="tb-ico-svg" v-html="ICONS.trash"></span><span>彻底删除</span></button></div></div>
      <div v-else class="pa-right">
        <div class="toolbar">
          <button
            type="button"
            class="tb-icon"
            :class="{ active: selectMode }"
            :disabled="sortedItems.length === 0 && !selectMode"
            :data-tip="selectMode ? '退出多选' : '多选'"
            @click="toggleSelectMode"
          >
            <span class="tb-ico-svg" v-html="ICONS.tbSelect"></span>
            <span v-if="selectMode && selectedTargets.length > 0" class="select-count">
              {{ selectedTargets.length }}
            </span>
          </button>

          <button
            v-if="selectMode && sortedItems.length > 0"
            type="button"
            class="tb-icon"
            :class="{ active: isAllSelected }"
            :data-tip="isAllSelected ? '取消全选' : '全选'"
            @click="toggleSelectAll"
            v-html="ICONS.tbSelectAll"
          ></button>

          <template v-if="selectMode && selectedTargets.length > 0">
            <button
              type="button"
              class="tb-pill trash-restore-btn"
              :disabled="busy"
              @click="onBatchRestore"
            >
              <span class="tb-ico-svg" v-html="ICONS.restore"></span>
              <span>还原</span>
            </button>

            <button
              type="button"
              class="tb-danger"
              :disabled="busy"
              @click="onBatchPurge"
            >
              <span class="tb-ico-svg" v-html="ICONS.trash"></span>
              <span>彻底删除</span>
            </button>
          </template>

          <FluentSelect
            v-model="sortBy"
            :options="sortOptions"
            :icon="ICONS.tbSort"
            icon-only
            tip="排序方式"
          />

          <FluentSelect
            v-model="actionFilter"
            :options="actionFilterOptions"
            :icon="ICONS.tbFilter"
            icon-only
            tip="操作筛选"
          />

          <FluentSelect
            :model-value="normalizedRowHeight"
            :options="rowHeightOptions"
            :icon="ICONS.tbGrid"
            icon-only
            tip="视图尺寸"
            @update:model-value="emit('update:targetRowHeight', Number($event))"
          />

          <button
            type="button"
            class="tb-icon trash-empty-icon-btn"
            :disabled="trashCount === 0 || busy"
            data-tip="清空回收站"
            @click="emit('requestEmptyTrash')"
            v-html="ICONS.trash"
          ></button>
        </div>
      </div>
    </div>

    <div v-if="activeFolder" class="sub-date">
      <span>回收站 / {{ activeFolder.display_name || activeFolder.handle }}</span>
      <span class="sub-note">{{ activeFolderLoading ? '正在加载作品...' : activeFolderError ? '加载失败' : `共 ${formatNumber(activeFolderTotal)} 条作品（已载入 ${formatNumber(activeFolderItems.length)} 条）` }}<button v-if="activeFolderError" type="button" class="sub-retry-btn" @click="retryActiveFolder">重试</button></span>
    </div>
    <div v-else class="sub-date">
      <span>{{ dateRangeLabel }}</span>
      <span class="sub-note">
        <template v-if="loading && items.length === 0">正在加载作品...</template>
        <template v-else-if="loadError && items.length === 0">
          加载失败
          <button type="button" class="sub-retry-btn" @click="reload">重试</button>
        </template>
        <template v-else-if="total > items.length">
          共 {{ formatNumber(total) }} 条作品（已载入 {{ formatNumber(items.length) }} 条）
        </template>
        <template v-else>共 {{ formatNumber(total) }} 条作品</template>
      </span>
    </div>

    <template v-if="activeFolder">
      <div v-if="activeFolderLoading && activeFolderItems.length === 0" class="trash-state-wrap"><div class="trash-spinner"></div></div>
      <div v-else-if="activeFolderError && activeFolderItems.length === 0" class="trash-state-wrap"><span>{{ activeFolderError }}</span><button type="button" class="sub-retry-btn" @click="retryActiveFolder">重试</button></div>
      <JustifiedGrid v-else :items="activeFolderItems" :timeline="EMPTY_TIMELINE" :target-row-height="targetRowHeight" :enable-tooltips="enableTooltips" :select-mode="false" :selected-ids="EMPTY_IDS" :total-count="activeFolderTotal" :loading-more="activeFolderLoadingMore" :paused="paused" :show-heart="false" disable-context-menu empty-text="该文件夹内暂无可显示作品" @open-work="onOpenFolderWork" @need-more-for-index="onNeedMoreFolder" @reach-bottom="loadMoreActiveFolder" />
    </template>
    <div v-else-if="loading && items.length === 0 && folders.length === 0" class="trash-state-wrap">
      <div class="trash-spinner"></div>
    </div>
    <template v-else>
      <div v-if="showFolders" class="trash-folder-grid">
        <TrashFolderCard v-for="f in folders" :key="`${f.source}:${f.id}`" :item="f" :busy="busy" :pending-action="getFolderPendingAction(f.source, f.id)" @open="openFolder($event, workActions.notify)" @restore="restoreFolder($event, workActions.notify)" @purge="requestPurgeFolder" />
      </div>
      <div v-if="actionFilter === 'folder' && !loadError && folders.length === 0" class="trash-state-wrap">{{ emptyText }}</div>
      <JustifiedGrid
        v-else-if="showWorks"
      :items="sortedItems"
      :timeline="EMPTY_TIMELINE"
      :target-row-height="targetRowHeight"
      :enable-tooltips="enableTooltips"
      :select-mode="selectMode"
      :selected-ids="EMPTY_IDS"
      :selected-keys="selectedKeys"
      :initial-scroll-top="initialScrollTop || 0"
      :total-count="total"
      :paused="paused"
      :show-heart="false"
      disable-context-menu
      :empty-text="emptyText"
      @open-work="onOpenWork"
      @toggle-select-item="toggleSelectItem"
      @scroll-position-change="emit('scrollPositionChange', $event)"
    >
      <template #cell-top-left="{ item, selectMode: inSelect }">
        <div
          v-if="asTrash(item).linked_count > 1 || asTrash(item).last_error"
          class="trash-top-left"
          :class="{ 'in-select': inSelect }"
        >
          <span
            v-if="asTrash(item).linked_count > 1"
            class="trash-linked-badge"
            :data-tip="asTrash(item).linked_folders.join(' / ')"
          >
            ×{{ asTrash(item).linked_count }}
          </span>
          <span
            v-if="asTrash(item).last_error"
            class="trash-err-badge"
            :data-tip="asTrash(item).last_error"
          >
            待重试
          </span>
        </div>
      </template>

      <template #cell-top-right="{ item, selectMode: inSelect }">
        <div v-if="!inSelect" class="j-cell-actions trash-top-right-actions" @click.stop>
          <button
            type="button"
            class="trash-act-btn restore"
            data-tip="还原"
            :disabled="busy"
            @click="emit('restoreItems', [{ id: item.id, source: item.source }])"
            v-html="ICONS.restore"
          ></button>
          <button
            type="button"
            class="trash-act-btn purge"
            data-tip="彻底删除"
            :disabled="busy"
            @click="emit('requestPurgeItems', [{ id: item.id, source: item.source }])"
            v-html="ICONS.trash"
          ></button>
        </div>
      </template>

      <template #cell-bottom-left="{ item }">
        <span class="trash-remain-badge">
          {{ formatRemaining(asTrash(item).remaining_days) }}
        </span>
      </template>
      </JustifiedGrid>
    </template>
    <FluentConfirmModal :open="Boolean(pendingPurgeFolder)" :title="`彻底删除文件夹「${pendingPurgeFolder?.display_name || pendingPurgeFolder?.handle || ''}」？`" :confirm-text="purgeRetryForceLocal ? '仅彻底删除本地' : '确认彻底删除'" tone="danger" @cancel="cancelPurgeFolder" @confirm="confirmPurgeFolder(workActions.notify)">
      {{ purgeRetryMessage || `将永久删除该文件夹内的全部本地文件与记录${pendingPurgeFolder?.online_unfavorite ? '，并同步取消对应的在线收藏' : ''}，删除后无法恢复。` }}
    </FluentConfirmModal>
  </div>
</template>

<style scoped>
.pinned-artist-header {
  flex-shrink: 0;
  background: var(--bg-surface);
  border: 1px solid var(--border-subtle);
  border-radius: 8px;
  padding: 15px 18px;
  margin-bottom: 13px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
}

.pa-left {
  display: flex;
  align-items: center;
  gap: 15px;
  min-width: 0;
  flex: 1;
}

.trash-avatar {
  width: 66px;
  height: 66px;
  border-radius: 50%;
  background: var(--bg-elevated);
  border: 2px solid var(--border-strong);
  color: var(--text-secondary);
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.trash-avatar :deep(svg) {
  width: 26px;
  height: 26px;
}

.pa-info {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
}

.pa-name-row {
  display: flex;
  align-items: center;
  gap: 9px;
  flex-wrap: wrap;
}

.pa-name {
  font-size: 18.5px;
  font-weight: 600;
  color: var(--text-primary);
}

.pa-stats {
  font-size: 12px;
  color: var(--text-muted);
  display: flex;
  gap: 14px;
  flex-wrap: wrap;
}

.trash-retry-stat {
  color: var(--status-warning);
}

.pa-right {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-shrink: 0;
}

.tb-ico-svg {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.select-count {
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.tb-icon:disabled,
.tb-pill:disabled,
.tb-danger:disabled {
  opacity: 0.42;
  cursor: not-allowed;
}

.trash-restore-btn {
  color: var(--accent);
  border-color: var(--accent-border);
  background: var(--accent-soft);
}
.trash-restore-btn:hover:not(:disabled) {
  border-color: var(--accent);
}

.trash-empty-icon-btn:hover:not(:disabled) {
  background: var(--status-danger-bg);
  color: var(--status-danger);
}

.sub-date {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-primary);
  margin-bottom: 10px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 10px;
}

.sub-note {
  font-size: 11.5px;
  font-weight: 400;
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.sub-retry-btn {
  padding: 2px 9px;
  border-radius: 5px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  color: var(--text-primary);
  font-size: 11.5px;
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease;
}
.sub-retry-btn:hover {
  border-color: var(--accent);
}

.trash-state-wrap {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
}

.trash-spinner {
  width: 26px;
  height: 26px;
  border-radius: 50%;
  border: 2.5px solid var(--border-strong);
  border-top-color: var(--accent);
  animation: trash-spin 0.75s linear infinite;
}

@keyframes trash-spin {
  to {
    transform: rotate(360deg);
  }
}

.trash-top-left {
  position: absolute;
  top: 7px;
  left: 7px;
  display: flex;
  align-items: center;
  gap: 4px;
  pointer-events: auto;
  z-index: 4;
  transition: left 0.14s ease;
}
.trash-top-left.in-select {
  left: 33px;
}

.trash-linked-badge,
.trash-err-badge {
  font-size: 10.5px;
  font-weight: 600;
  padding: 2px 6px;
  border-radius: 4px;
  color: var(--media-fg);
  line-height: 1.3;
}

.trash-linked-badge {
  background: var(--media-scrim);
  color: var(--media-fg);
}

.trash-err-badge {
  background: color-mix(in srgb, var(--status-warning) 86%, var(--bg-window-solid));
  color: var(--media-fg);
}

.trash-top-right-actions {
  position: absolute;
  top: 7px;
  right: 7px;
  display: flex;
  align-items: center;
  gap: 5px;
  opacity: 0;
  transform: translateY(-2px);
  transition: opacity 0.15s ease, transform 0.15s ease;
  z-index: 5;
}

.trash-act-btn {
  width: 28px;
  height: 28px;
  border-radius: 6px;
  border: none;
  background: var(--media-scrim-strong);
  color: var(--media-fg);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease, transform 0.12s ease;
}
.trash-act-btn:hover:not(:disabled) {
  transform: scale(1.07);
}
.trash-act-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.trash-act-btn.restore:hover:not(:disabled) {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--text-on-accent);
}
.trash-act-btn.purge:hover:not(:disabled) {
  background: var(--status-danger);
  border-color: var(--status-danger);
  color: var(--media-fg);
}

.trash-remain-badge {
  position: absolute;
  left: 7px;
  bottom: 7px;
  padding: 2px 6px;
  border-radius: 4px;
  background: var(--surface-transparent);
  color: var(--media-fg);
  font-size: 10.5px;
  font-weight: 500;
  pointer-events: none;
  opacity: 0;
  transform: translateY(2px);
  transition: opacity 0.15s ease, transform 0.15s ease;
  z-index: 4;
}

.trash-view :deep(.j-item:hover .trash-top-right-actions) {
  opacity: 1;
  transform: translateY(0);
}
.trash-view :deep(.j-item:hover .trash-remain-badge) {
  opacity: 1;
  transform: translateY(0);
}
.trash-view :deep(.justified-wrap:not(.is-select-mode) .j-item:hover .media-badge) {
  opacity: 0;
}
.trash-view :deep(.media-badge) {
  transition: opacity 0.14s ease;
}
.trash-folder-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(360px, 1fr)); gap: 10px; margin-bottom: 12px; flex-shrink: 0; }
</style>
