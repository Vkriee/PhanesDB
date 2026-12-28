<script setup lang="ts">
import type { FavoriteFolderOption, UpdateStatus } from '../types'
import FluentConfirmModal from './FluentConfirmModal.vue'
import FolderContextMenu from './FolderContextMenu.vue'
import FolderDeleteConfirmModal from './FolderDeleteConfirmModal.vue'
import MoveFavoriteModal from './MoveFavoriteModal.vue'
import SeriesActionDialogs from './SeriesActionDialogs.vue'

defineProps<{
  pendingTrashEmpty: boolean
  pendingMoveFavorite: { ids: number[]; seriesIds?: number[]; source: string; currentCreatorId?: number | null } | null
  moveFavoriteFolders: FavoriteFolderOption[]
  moveFavoriteLoading: boolean
  moveFavoriteBusy: boolean
  pendingUpdateConfirm: boolean
  updateStatus: UpdateStatus | null
}>()

const emit = defineEmits<{
  (e: 'cancelTrashEmpty'): void
  (e: 'confirmTrashEmpty'): void
  (e: 'cancelMoveFavorite'): void
  (e: 'selectMoveFavorite', folder: FavoriteFolderOption): void
  (e: 'cancelUpdate'): void
  (e: 'confirmUpdate'): void
}>()
</script>

<template>
  <SeriesActionDialogs />
  <FolderContextMenu />
  <FolderDeleteConfirmModal />

  <FluentConfirmModal
    :open="pendingTrashEmpty"
    title="清空回收站？"
    confirm-text="确认清空"
    tone="danger"
    @cancel="emit('cancelTrashEmpty')"
    @confirm="emit('confirmTrashEmpty')"
  >
    将彻底删除回收站里的所有本地文件和记录，并同步取消对应的在线收藏，删除后无法恢复。
  </FluentConfirmModal>

  <MoveFavoriteModal
    :open="Boolean(pendingMoveFavorite && (pendingMoveFavorite.ids.length > 0 || (pendingMoveFavorite.seriesIds?.length ?? 0) > 0))"
    :item-count="(pendingMoveFavorite?.ids.length || 0) + (pendingMoveFavorite?.seriesIds?.length || 0)"
    :current-creator-id="pendingMoveFavorite?.currentCreatorId ?? null"
    :folders="moveFavoriteFolders"
    :loading="moveFavoriteLoading"
    :busy="moveFavoriteBusy"
    @cancel="emit('cancelMoveFavorite')"
    @select="emit('selectMoveFavorite', $event)"
  />

  <FluentConfirmModal
    :open="pendingUpdateConfirm"
    title="确认更新 PhanesDB？"
    confirm-text="确定更新并重启"
    cancel-text="取消"
    tone="primary"
    width="460px"
    @cancel="emit('cancelUpdate')"
    @confirm="emit('confirmUpdate')"
  >
    确定要更新到最新版本吗？更新时会自动关闭窗口、下载更新并重启软件，你的本地作品、记录和设置都不会受影响。
    <div v-if="updateStatus?.latest_subject" style="margin-top: 8px; color: var(--status-info)">
      更新内容：{{ updateStatus.latest_subject }}
    </div>
    <div v-if="updateStatus?.dirty" style="margin-top: 8px; color: var(--status-warning)">
      提示：检测到本地程序文件有变动，点击确定将覆盖为官方最新版本。
    </div>
  </FluentConfirmModal>
</template>
