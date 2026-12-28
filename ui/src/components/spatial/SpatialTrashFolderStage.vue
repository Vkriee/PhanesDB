<!-- @role: 沉浸空间回收站横向舞台（工具栏 + 复用横向瀑布流网格） -->
<script setup lang="ts">
import { computed, inject, ref, toRef, watch } from 'vue'
import { SPATIAL_STAGE_STATE_KEY } from '../../composables/spatial/spatialStageState'
import { normalizeSpatialRailPrefs, SPATIAL_RAIL_PREFS_KEY } from '../../composables/spatial/useSpatialRailLayout'
import {
  adaptTrashItemsForRail,
  collectSelectedTrashRefs,
  computeTrashStats,
  extractTrashCardMeta,
  getTrashEmptyText,
  isAllTrashSelected,
  pruneSelectedTrashKeys,
  toggleTrashSelection,
  toTrashRef,
  type TrashItemRef,
  type TrashSortKey,
} from '../../composables/spatial/trashRailAdapter'
import { ESCAPE_PRIORITY, useEscapeHandler } from '../../composables/useEscapeStack'
import { useTrashLoader } from '../../composables/useTrashLoader'
import { useWorkActionBus } from '../../composables/workActionBus'
import { ICONS } from '../../icons'
import type { TrashActionFilter, WorkItem } from '../../types'
import { getPluginBadgeLabel, getPluginBadgeTone } from '../../utils/pluginRegistry'
import FluentConfirmModal from '../FluentConfirmModal.vue'
import TrashFolderCard from '../trash/TrashFolderCard.vue'
import SpatialMasonryRail from './SpatialMasonryRail.vue'
import SpatialTrashToolbar from './SpatialTrashToolbar.vue'

const EMPTY_IDS = new Set<number>()

const props = defineProps<{
  targetRowHeight: number
  enableTooltips: boolean
  refreshTick: number
  busy?: boolean
  initialScrollLeft?: number
  paused?: boolean
}>()

const emit = defineEmits<{
  (e: 'back'): void
  (e: 'update:targetRowHeight', val: number): void
  (e: 'openWorkInList', payload: { listTitle: string; items: WorkItem[]; index: number }): void
  (e: 'restoreItems', items: TrashItemRef[]): void
  (e: 'requestPurgeItems', items: TrashItemRef[]): void
  (e: 'requestEmptyTrash'): void
  (e: 'scrollPositionChange', left: number): void
}>()

const actionFilter = ref<TrashActionFilter>('all')
const stageState = inject(SPATIAL_STAGE_STATE_KEY, undefined)
const injectedRailPrefs = inject(SPATIAL_RAIL_PREFS_KEY, undefined)
const folderStripStyle = computed(() => {
  const railPrefs = normalizeSpatialRailPrefs(injectedRailPrefs?.value)
  return {
    paddingLeft: `${Math.max(28, Math.round(railPrefs.padding_left))}px`,
    paddingRight: `${Math.max(28, Math.round(railPrefs.padding_right))}px`,
  }
})
const workActions = useWorkActionBus()
const railPaused = computed(() => Boolean(props.paused || stageState?.detailOpen.value))
const sortBy = ref<TrashSortKey>('trashed_desc')
const selectMode = ref(false)
const selectedKeys = ref<Set<string>>(new Set())

const {
  items, folders, total, folderCount, trashCount, loading, loadError,
  getFolderPendingAction,
  activeFolder, activeFolderItems, activeFolderTotal, activeFolderHasMore,
  activeFolderLoading, activeFolderLoadingMore, activeFolderError,
  openFolder, loadMoreActiveFolder, retryActiveFolder, closeActiveFolder,
  pendingPurgeFolder, purgeRetryForceLocal, purgeRetryMessage,
  requestPurgeFolder, cancelPurgeFolder, restoreFolder, confirmPurgeFolder, reload,
} = useTrashLoader({
  actionFilter,
  refreshTick: toRef(props, 'refreshTick'),
})

useEscapeHandler({
  priority: ESCAPE_PRIORITY.MINDMAP,
  enabled: () => Boolean(activeFolder.value && !railPaused.value && !pendingPurgeFolder.value),
  onEscape: () => {
    closeActiveFolder()
  },
})

function exitActiveFolder(): boolean {
  if (!activeFolder.value) return false
  closeActiveFolder()
  return true
}

defineExpose({ exitActiveFolder })

const railItems = computed(() => adaptTrashItemsForRail(items.value, sortBy.value))
const stats = computed(() => computeTrashStats(items.value))
const emptyText = computed(() =>
  actionFilter.value === 'folder' ? '暂无已移入回收站的文件夹' : getTrashEmptyText(actionFilter.value),
)
const showFolderSection = computed(
  () => !activeFolder.value && (actionFilter.value === 'all' || actionFilter.value === 'folder') && folders.value.length > 0,
)
const showWorkRail = computed(
  () =>
    !activeFolder.value &&
    actionFilter.value !== 'folder' &&
    !(actionFilter.value === 'all' && folders.value.length > 0 && railItems.value.length === 0),
)
const isAnyBusy = computed(() => Boolean(props.busy))
const selectedRefs = computed(() => collectSelectedTrashRefs(railItems.value, selectedKeys.value))
const allSelected = computed(() => isAllTrashSelected(railItems.value, selectedKeys.value))

watch(actionFilter, () => {
  selectedKeys.value = new Set()
  selectMode.value = false
})

watch(items, (list) => {
  if (selectedKeys.value.size === 0) return
  const next = pruneSelectedTrashKeys(list, selectedKeys.value)
  if (next.size !== selectedKeys.value.size) selectedKeys.value = next
})

function toggleSelectMode(): void {
  selectMode.value = !selectMode.value
  if (!selectMode.value) selectedKeys.value = new Set()
}

function toggleSelectAll(): void {
  if (!selectMode.value || railItems.value.length === 0) return
  if (allSelected.value) {
    selectedKeys.value = new Set()
    return
  }
  const next = new Set<string>()
  for (const it of railItems.value) {
    next.add(extractTrashCardMeta(it).key)
  }
  selectedKeys.value = next
}

function onToggleSelectItem(item: WorkItem): void {
  selectedKeys.value = toggleTrashSelection(selectedKeys.value, item)
}

function onOpenWork(index: number): void {
  emit('openWorkInList', {
    listTitle: '回收站',
    items: railItems.value,
    index,
  })
}

function onOpenActiveFolderWork(index: number): void {
  const folder = activeFolder.value
  const label = folder ? folder.display_name || folder.handle || `#${folder.creator_id}` : ''
  emit('openWorkInList', {
    listTitle: label ? `回收站 / ${label}` : '回收站',
    items: activeFolderItems.value,
    index,
  })
}

function onNeedMoreActiveFolder(targetIndex: number): void {
  if (activeFolderHasMore.value && targetIndex >= activeFolderItems.value.length - 12) {
    loadMoreActiveFolder()
  }
}

function onBatchRestore(): void {
  if (selectedRefs.value.length === 0) return
  emit('restoreItems', selectedRefs.value)
  selectedKeys.value = new Set()
  selectMode.value = false
}

function onBatchPurge(): void {
  if (selectedRefs.value.length === 0) return
  emit('requestPurgeItems', selectedRefs.value)
  selectedKeys.value = new Set()
  selectMode.value = false
}

function cardMeta(item: WorkItem) {
  return extractTrashCardMeta(item)
}

function sourceBadgeLabel(source: string): string {
  return getPluginBadgeLabel(source)
}

function sourceBadgeTone(source: string): string {
  return getPluginBadgeTone(source)
}
</script>

<template>
  <section class="spatial-trash-stage" aria-label="沉浸空间回收站舞台">
    <SpatialTrashToolbar
      :total="total"
      :folder-count="folderCount"
      :trash-count="trashCount"
      :stats="stats"
      :action-filter="actionFilter"
      :sort-by="sortBy"
      :target-row-height="targetRowHeight"
      :select-mode="selectMode"
      :selected-count="selectedRefs.length"
      :is-all-selected="allSelected"
      :busy="isAnyBusy"
      :has-items="actionFilter !== 'folder' && railItems.length > 0"
      :active-folder="activeFolder"
      :active-folder-total="activeFolderTotal"
      @back="emit('back')"
      @exit-folder="closeActiveFolder"
      @restore-active-folder="activeFolder && restoreFolder(activeFolder, workActions.notify)"
      @purge-active-folder="activeFolder && requestPurgeFolder(activeFolder)"
      @update:action-filter="actionFilter = $event"
      @update:sort-by="sortBy = $event"
      @update:target-row-height="emit('update:targetRowHeight', $event)"
      @toggle-select-mode="toggleSelectMode"
      @toggle-select-all="toggleSelectAll"
      @batch-restore="onBatchRestore"
      @batch-purge="onBatchPurge"
      @request-empty-trash="emit('requestEmptyTrash')"
    />

    <template v-if="activeFolder">
      <div v-if="activeFolderLoading && activeFolderItems.length === 0" class="sts-rail-wrap">
        <div class="sts-status-pill"><span class="sts-spinner" aria-hidden="true"></span><span>正在加载文件夹作品...</span></div>
      </div>
      <div v-else-if="activeFolderError && activeFolderItems.length === 0" class="sts-rail-wrap">
        <div class="sts-status-pill error">
          <span>{{ activeFolderError }}</span>
          <button type="button" class="sts-retry-btn" @click="retryActiveFolder">重试</button>
        </div>
      </div>
      <div v-else class="sts-rail-wrap">
        <SpatialMasonryRail
          :items="activeFolderItems"
          density="active"
          :ambient-fade="false"
          :target-row-height="targetRowHeight"
          :enable-tooltips="enableTooltips"
          :select-mode="false"
          :selected-ids="EMPTY_IDS"
          :total-count="activeFolderTotal"
          :loading-more="activeFolderLoadingMore"
          :paused="railPaused"
          :show-heart="false"
          disable-context-menu
          enable-blank-drag-scroll
          empty-text="该文件夹内暂无可显示作品"
          @open-work="onOpenActiveFolderWork"
          @reach-end="loadMoreActiveFolder"
          @need-more-for-index="onNeedMoreActiveFolder"
        />
      </div>
    </template>

    <template v-else>
    <div v-if="showFolderSection" class="sts-folder-strip" :class="{ 'is-solo': !showWorkRail }" :style="folderStripStyle" aria-label="已移入回收站的文件夹">
      <TrashFolderCard
        v-for="folder in folders"
        :key="`${folder.source}:${folder.id}`"
        :item="folder"
        :busy="Boolean(props.busy)"
        :pending-action="getFolderPendingAction(folder.source, folder.id)"
        variant="spatial"
        @open="openFolder($event, workActions.notify)"
        @restore="restoreFolder($event, workActions.notify)"
        @purge="requestPurgeFolder"
      />
    </div>

    <div v-if="loading && railItems.length === 0 && folders.length === 0" class="sts-rail-wrap">
      <div class="sts-status-pill">
        <span class="sts-spinner" aria-hidden="true"></span>
        <span>正在加载回收站...</span>
      </div>
    </div>
    <div v-else-if="loadError && railItems.length === 0 && folders.length === 0" class="sts-rail-wrap">
      <div class="sts-status-pill error">
        <span>{{ loadError }}</span>
        <button type="button" class="sts-retry-btn" @click="reload">重试</button>
      </div>
    </div>
    <div v-else-if="actionFilter === 'folder' && folders.length === 0" class="sts-rail-wrap">
      <div class="sts-status-pill"><span>暂无已移入回收站的文件夹</span></div>
    </div>
    <div v-else-if="showWorkRail" class="sts-rail-wrap">
      <SpatialMasonryRail
        :items="railItems"
        density="active"
        :ambient-fade="false"
        :target-row-height="targetRowHeight"
        :enable-tooltips="enableTooltips"
        :select-mode="selectMode"
        :selected-ids="EMPTY_IDS"
        :selected-keys="selectedKeys"
        :initial-scroll-left="initialScrollLeft || 0"
        :total-count="total"
        :paused="railPaused"
        :show-heart="false"
        disable-context-menu
        enable-blank-drag-scroll
        :empty-text="emptyText"
        @open-work="onOpenWork"
        @toggle-select-item="onToggleSelectItem"
        @scroll-position-change="emit('scrollPositionChange', $event)"
      >
        <template #card-fallback="{ item }">
          <div class="sts-fallback">
            <span class="sts-fallback-glyph">{{ cardMeta(item).fallbackInitial }}</span>
            <span class="sts-fallback-hint">无缩略图</span>
          </div>
        </template>

        <template #card-top-left="{ item, selectMode: inSelect }">
          <div class="sts-top-left" :class="{ 'in-select': inSelect }">
            <span class="sts-source-badge" :class="`tone-${sourceBadgeTone(item.source)}`">
              {{ sourceBadgeLabel(item.source) }}
            </span>
            <span
              v-if="cardMeta(item).linkedCount > 1"
              class="sts-meta-badge linked"
              :data-tip="cardMeta(item).linkedFolders.join(' / ')"
            >
              ×{{ cardMeta(item).linkedCount }}
            </span>
            <span
              v-if="cardMeta(item).lastError"
              class="sts-meta-badge warn"
              :data-tip="cardMeta(item).lastError"
            >
              待重试
            </span>
          </div>
        </template>

        <template #card-top-right="{ item, selectMode: inSelect }">
          <div v-if="!inSelect" class="sts-top-right" @click.stop>
            <button
              type="button"
              class="sts-act-btn restore"
              data-tip="还原"
              aria-label="还原"
              :disabled="busy"
              @click="emit('restoreItems', [toTrashRef(item)])"
              v-html="ICONS.restore"
            ></button>
            <button
              type="button"
              class="sts-act-btn purge"
              data-tip="彻底删除"
              aria-label="彻底删除"
              :disabled="busy"
              @click="emit('requestPurgeItems', [toTrashRef(item)])"
              v-html="ICONS.trash"
            ></button>
          </div>
        </template>

        <template #card-bottom="{ item }">
          <div class="sts-caption">
            <span class="sts-caption-title">{{ cardMeta(item).title }}</span>
            <div class="sts-caption-meta">
              <span class="sts-action-pill" :class="`act-${cardMeta(item).actionType}`">
                {{ cardMeta(item).actionLabel }}
              </span>
              <span class="sts-remain" :class="{ urgent: cardMeta(item).remainingUrgent }">
                {{ cardMeta(item).remainingText }}
              </span>
            </div>
          </div>
        </template>
      </SpatialMasonryRail>
    </div>
    </template>

    <FluentConfirmModal
      :open="Boolean(pendingPurgeFolder)"
      :title="`彻底删除文件夹「${pendingPurgeFolder?.display_name || pendingPurgeFolder?.handle || ''}」？`"
      :confirm-text="purgeRetryForceLocal ? '仅彻底删除本地' : '确认彻底删除'"
      tone="danger"
      @cancel="cancelPurgeFolder"
      @confirm="confirmPurgeFolder(workActions.notify)"
    >
      <template v-if="purgeRetryMessage">{{ purgeRetryMessage }}</template>
      <template v-else>
        将永久删除该文件夹内的全部本地文件与数据库记录{{ pendingPurgeFolder?.online_unfavorite ? '，并同步取消对应的在线收藏' : '' }}，删除后无法恢复。
      </template>
    </FluentConfirmModal>
  </section>
</template>

<style scoped>
.spatial-trash-stage {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 0;
  width: 100%;
  height: 100%;
  min-width: 0;
  min-height: 0;
  padding: 0;
  overflow: hidden;
}

.sts-rail-wrap {
  position: relative;
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}

.sts-folder-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 22px 26px;
  max-height: 340px;
  overflow-y: auto;
  flex-shrink: 0;
  padding-top: 14px;
  padding-bottom: 18px;
}
.sts-folder-strip.is-solo {
  flex: 1;
  max-height: none;
  align-content: flex-start;
  padding-top: 24px;
  padding-bottom: 48px;
}

.sts-status-pill {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  margin: 0 28px;
  max-width: calc(100% - 56px);
  padding: 8px 18px;
  border-radius: 999px;
  background: var(--surface-transparent);
  border: none;
  color: var(--text-muted);
  font-size: 13px;
}
.sts-status-pill.error {
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}

@keyframes stsSpin {
  to {
    transform: rotate(360deg);
  }
}
.sts-spinner {
  width: 14px;
  height: 14px;
  border-radius: 50%;
  border: 2px solid var(--border-strong);
  border-top-color: var(--accent);
  animation: stsSpin 0.8s linear infinite;
}

.sts-retry-btn {
  padding: 2px 10px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--surface-transparent);
  color: var(--text-primary);
  font-size: 12px;
  cursor: pointer;
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
}
.sts-retry-btn:hover {
  background: var(--bg-hover);
  border-color: var(--accent);
}

.sts-fallback {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  background: var(--bg-surface-subtle);
  color: var(--text-muted);
  pointer-events: none;
}
.sts-fallback-glyph {
  font-size: 24px;
  font-weight: 700;
  color: var(--text-secondary);
}
.sts-fallback-hint {
  font-size: 11px;
}

.sts-top-left {
  position: absolute;
  left: 7px;
  top: 7px;
  display: flex;
  align-items: center;
  gap: 4px;
  max-width: calc(100% - 72px);
  flex-wrap: wrap;
  z-index: 4;
  pointer-events: none;
}
.sts-top-left.in-select {
  left: 32px;
  max-width: calc(100% - 40px);
}

.sts-source-badge,
.sts-meta-badge {
  padding: 2px 6px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 600;
  line-height: 1.25;
  border: none;
  text-shadow: var(--shadow-media);
  white-space: nowrap;
  pointer-events: auto;
}
.sts-source-badge {
  background: var(--media-scrim);
  color: var(--media-fg);
  border-color: var(--media-track);
}
.sts-source-badge.tone-info {
  background: var(--status-info-bg);
  color: var(--status-info);
  border-color: var(--status-info-border);
}
.sts-source-badge.tone-warning {
  background: var(--status-warning-bg);
  color: var(--status-warning);
  border-color: var(--status-warning-border);
}
.sts-source-badge.tone-danger {
  background: var(--status-danger-bg);
  color: var(--status-danger);
  border-color: var(--status-danger-border);
}
.sts-source-badge.tone-purple {
  background: var(--status-purple-bg);
  color: var(--status-purple);
  border-color: var(--status-purple-border);
}

.sts-meta-badge.linked {
  background: var(--media-scrim);
  color: var(--media-fg);
}
.sts-meta-badge.warn {
  background: var(--status-warning-bg);
  color: var(--status-warning);
  border-color: var(--status-warning-border);
}

.sts-top-right {
  position: absolute;
  right: 7px;
  top: 7px;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  z-index: 6;
  opacity: 0;
  transform: translateY(-2px);
  transition: opacity 0.16s ease, transform 0.16s ease;
}
:deep(.rail-card:hover) .sts-top-right,
:deep(.rail-card:focus-within) .sts-top-right {
  opacity: 1;
  transform: translateY(0);
}

.sts-act-btn {
  width: 26px;
  height: 26px;
  padding: 0;
  border-radius: 6px;
  border: none;
  background: var(--media-scrim-strong);
  color: var(--media-fg);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: background-color 140ms ease, color 140ms ease;
}
.sts-act-btn :deep(svg) {
  width: 13px;
  height: 13px;
}
.sts-act-btn.restore:hover:not(:disabled) {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--text-on-accent);
}
.sts-act-btn.purge:hover:not(:disabled) {
  background: var(--status-danger);
  border-color: var(--status-danger);
  color: var(--media-fg);
}
.sts-act-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.sts-caption {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 22px 8px 7px;
  background: linear-gradient(to top, var(--media-scrim-strong) 0%, var(--media-scrim) 68%, transparent 100%);
  display: flex;
  flex-direction: column;
  gap: 3px;
  pointer-events: none;
  z-index: 3;
}
.sts-caption-title {
  font-size: 11.5px;
  font-weight: 600;
  line-height: 1.3;
  color: var(--media-fg);
  text-shadow: var(--shadow-media);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sts-caption-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}
.sts-action-pill {
  font-size: 10px;
  font-weight: 600;
  padding: 1px 5px;
  border-radius: 4px;
  background: var(--media-scrim);
  color: var(--media-fg);
  border: 1px solid var(--media-track);
  flex-shrink: 0;
}
.sts-action-pill.act-blacklist {
  background: var(--status-danger-bg);
  color: var(--status-danger);
  border-color: var(--status-danger-border);
}
.sts-action-pill.act-unfavorite {
  background: var(--status-warning-bg);
  color: var(--status-warning);
  border-color: var(--status-warning-border);
}
.sts-remain {
  font-size: 10px;
  color: var(--media-fg);
  opacity: 0.88;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.sts-remain.urgent {
  color: var(--status-danger);
  font-weight: 600;
  opacity: 1;
}
</style>
