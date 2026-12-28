<!-- @role: 插件文件夹移入回收站确认弹窗 -->
<script setup lang="ts">
import { computed } from 'vue'
import { formatBytes, formatNumber } from '../api'
import { ESCAPE_PRIORITY, useEscapeHandler } from '../composables/useEscapeStack'
import { useFolderDelete } from '../composables/useFolderDelete'
import { useWorkActionBus } from '../composables/workActionBus'
import { ICONS } from '../icons'
import { getPluginBadgeLabel, getPluginBadgeTone } from '../utils/pluginRegistry'

const {
  deleteModalState,
  isFolderDeletePending,
  closeDeleteModal,
  triggerOnlyRemoveTarget,
  confirmDeleteFolder,
} = useFolderDelete()

const workActions = useWorkActionBus()

const isRemoveTargetMode = computed(() => deleteModalState.mode === 'remove_target')
const effectiveName = computed(
  () =>
    deleteModalState.displayName ||
    deleteModalState.preview?.display_name ||
    deleteModalState.preview?.handle ||
    `#${deleteModalState.creatorId}`,
)
const modalTitle = computed(() =>
  isRemoveTargetMode.value
    ? `移出目标「${effectiveName.value}」`
    : `将「${effectiveName.value}」移入回收站？`,
)
const showOnlineUnfavOption = computed(() =>
  Boolean(
    deleteModalState.preview?.is_likes_folder &&
      deleteModalState.preview?.supports_online_unfavorite,
  ),
)
const isPendingDuplicate = computed(() =>
  deleteModalState.open && isFolderDeletePending(deleteModalState.source, deleteModalState.creatorId),
)
const canConfirmDelete = computed(() =>
  Boolean(
    !deleteModalState.loading &&
      !deleteModalState.submitting &&
      !isPendingDuplicate.value &&
      deleteModalState.preview &&
      !deleteModalState.preview.crawler_running &&
      !deleteModalState.preview.is_local_source,
  ),
)
const badgeLabel = computed(() =>
  getPluginBadgeLabel(deleteModalState.preview?.source || deleteModalState.source),
)
const badgeTone = computed(() =>
  getPluginBadgeTone(deleteModalState.preview?.source || deleteModalState.source),
)

useEscapeHandler({
  priority: ESCAPE_PRIORITY.CONFIRM,
  enabled: () => deleteModalState.open && !deleteModalState.submitting,
  onEscape: () => {
    closeDeleteModal()
  },
})

function onConfirmDelete(): void {
  confirmDeleteFolder(workActions.notify)
}
</script>

<template>
  <Teleport to="body">
    <Transition name="pane-fade">
      <div
        v-if="deleteModalState.open"
        class="modal-backdrop fd-backdrop"
        @click.self="!deleteModalState.submitting && closeDeleteModal()"
      >
        <div
          class="modal-card fd-card"
          role="dialog"
          aria-modal="true"
          :aria-label="modalTitle"
        >
          <div class="modal-title fd-title">
            <span class="fd-title-ico" v-html="ICONS.trash"></span>
            <span class="fd-title-text">{{ modalTitle }}</span>
          </div>

          <div class="fd-body">
            <div v-if="deleteModalState.loading" class="fd-loading">
              <span class="fd-spinner" aria-hidden="true"></span>
              <span>正在读取文件夹信息...</span>
            </div>

            <template v-else-if="deleteModalState.preview">
              <p v-if="isRemoveTargetMode" class="fd-lead">
                检测到本地已存在该目标对应的下载文件夹。你可以仅从目标列表中移出，或同时将本地文件夹移入回收站。
              </p>

              <div class="fd-summary-box">
                <div class="fd-summary-head">
                  <span class="fd-source-pill" :class="`tone-${badgeTone}`">{{ badgeLabel }}</span>
                  <span class="fd-folder-name">{{ effectiveName }}</span>
                </div>
                <div class="fd-stats-row">
                  <span>{{ formatNumber(deleteModalState.preview.work_count) }} 作品</span>
                  <span class="fd-dot">·</span>
                  <span>{{ formatNumber(deleteModalState.preview.media_count) }} 媒体</span>
                  <span v-if="deleteModalState.preview.total_bytes > 0" class="fd-dot">·</span>
                  <span v-if="deleteModalState.preview.total_bytes > 0">
                    {{ formatBytes(deleteModalState.preview.total_bytes) }}
                  </span>
                </div>
                <div v-if="deleteModalState.preview.folder_rel_path" class="fd-path" :title="deleteModalState.preview.folder_rel_path">
                  {{ deleteModalState.preview.folder_rel_path }}
                </div>
              </div>

              <div v-if="isPendingDuplicate" class="fd-notice info">
                该文件夹正在后台移入回收站，请稍候，无需重复提交。
              </div>

              <div v-if="deleteModalState.preview.crawler_running" class="fd-notice danger">
                当前站点爬虫正在运行，请先停止爬虫任务后再删除本地文件夹。
              </div>

              <div v-if="deleteModalState.preview.in_target_list && deleteModalState.preview.target_summary" class="fd-notice info">
                <span>{{ deleteModalState.preview.target_summary }}。</span>
                <span>之后在回收站「还原」时会自动加回原列表/恢复勾选。</span>
              </div>

              <div v-if="deleteModalState.preview.local_favorite_count > 0" class="fd-notice warning">
                内含 {{ formatNumber(deleteModalState.preview.local_favorite_count) }} 件本地收藏作品，移入回收站后暂不可见；彻底清除时将一并取消收藏。
              </div>

              <label v-if="showOnlineUnfavOption" class="fd-checkbox-row">
                <input
                  v-model="deleteModalState.onlineUnfavorite"
                  type="checkbox"
                  :disabled="deleteModalState.submitting || deleteModalState.preview.crawler_running"
                />
                <span>彻底清除时同步取消在线收藏</span>
              </label>

              <p class="fd-hint">
                文件夹将被物理隔离至回收站并保留 30 天，期间可随时无损还原。
              </p>
            </template>

            <div v-if="deleteModalState.error" class="fd-notice danger">
              {{ deleteModalState.error }}
            </div>
          </div>

          <div class="modal-footer fd-footer">
            <button
              type="button"
              class="tb-pill"
              :disabled="deleteModalState.submitting"
              @click="closeDeleteModal"
            >
              取消
            </button>

            <button
              v-if="isRemoveTargetMode"
              type="button"
              class="tb-pill"
              :disabled="deleteModalState.submitting"
              @click="triggerOnlyRemoveTarget"
            >
              仅移除目标
            </button>

            <button
              type="button"
              class="tb-danger"
              :disabled="!canConfirmDelete"
              @click="onConfirmDelete"
            >
              {{
                deleteModalState.submitting
                  ? '处理中...'
                  : isRemoveTargetMode
                    ? '同时将本地文件夹移入回收站'
                    : '移入回收站'
              }}
            </button>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.fd-backdrop {
  z-index: 270;
}

.fd-card {
  width: 480px;
  max-width: 92vw;
  background: var(--bg-modal);
  border: 1px solid var(--border-strong);
}

.fd-title {
  display: flex;
  align-items: center;
  gap: 8px;
}

.fd-title-ico {
  width: 18px;
  height: 18px;
  color: var(--status-danger);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.fd-title-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fd-body {
  display: flex;
  flex-direction: column;
  gap: 10px;
  font-size: 13px;
  color: var(--text-secondary);
  line-height: 1.55;
}

.fd-loading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 22px 0;
  color: var(--text-muted);
}

@keyframes fdSpin {
  to {
    transform: rotate(360deg);
  }
}

.fd-spinner {
  width: 15px;
  height: 15px;
  border-radius: 50%;
  border: 2px solid var(--border-strong);
  border-top-color: var(--accent);
  animation: fdSpin 0.8s linear infinite;
}

.fd-lead,
.fd-hint {
  margin: 0;
}

.fd-hint {
  font-size: 12px;
  color: var(--text-muted);
}

.fd-summary-box {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 10px 12px;
  border-radius: 9px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
}

.fd-summary-head {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.fd-source-pill {
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 600;
  background: var(--accent-soft);
  color: var(--accent);
  border: 1px solid var(--accent-border);
  flex-shrink: 0;
}
.fd-source-pill.tone-info {
  background: var(--status-info-bg);
  color: var(--status-info);
  border-color: var(--status-info-border);
}
.fd-source-pill.tone-warning {
  background: var(--status-warning-bg);
  color: var(--status-warning);
  border-color: var(--status-warning-border);
}
.fd-source-pill.tone-danger {
  background: var(--status-danger-bg);
  color: var(--status-danger);
  border-color: var(--status-danger-border);
}
.fd-source-pill.tone-purple {
  background: var(--status-purple-bg);
  color: var(--status-purple);
  border-color: var(--status-purple-border);
}

.fd-folder-name {
  font-weight: 600;
  color: var(--text-primary);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fd-stats-row {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-secondary);
}

.fd-dot {
  color: var(--text-muted);
}

.fd-path {
  font-size: 11.5px;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.fd-notice {
  padding: 8px 11px;
  border-radius: 8px;
  font-size: 12.2px;
  line-height: 1.5;
  border: 1px solid var(--border-subtle);
}

.fd-notice.info {
  background: var(--status-info-bg);
  border-color: var(--status-info-border);
  color: var(--status-info);
}

.fd-notice.warning {
  background: var(--status-warning-bg);
  border-color: var(--status-warning-border);
  color: var(--status-warning);
}

.fd-notice.danger {
  background: var(--status-danger-bg);
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}

.fd-checkbox-row {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 6px 2px;
  font-size: 12.5px;
  color: var(--text-primary);
  cursor: pointer;
  user-select: none;
}

.fd-checkbox-row input[type='checkbox'] {
  width: 15px;
  height: 15px;
  accent-color: var(--status-danger);
  cursor: pointer;
}

.fd-footer {
  flex-wrap: wrap;
}
</style>
