<script setup lang="ts">
import { computed, onBeforeUnmount, watch } from 'vue'
import { formatNumber } from '../api'
import { ICONS } from '../icons'
import type { FavoriteFolderOption } from '../types'

const props = defineProps<{
  open: boolean
  itemCount: number
  currentCreatorId?: number | null
  folders: FavoriteFolderOption[]
  loading?: boolean
  busy?: boolean
}>()

const emit = defineEmits<{
  (e: 'cancel'): void
  (e: 'select', folder: FavoriteFolderOption): void
}>()

const selectableFolders = computed(() =>
  props.folders.filter((f) => f.can_be_target !== false),
)

function isCurrentFolder(folder: FavoriteFolderOption): boolean {
  return Boolean(
    props.currentCreatorId &&
      folder.creator_id &&
      Number(folder.creator_id) === Number(props.currentCreatorId),
  )
}

function onKeyDown(ev: KeyboardEvent) {
  if (!props.open) return
  if (ev.key === 'Escape') {
    ev.preventDefault()
    emit('cancel')
  }
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) window.addEventListener('keydown', onKeyDown)
    else window.removeEventListener('keydown', onKeyDown)
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeyDown)
})
</script>

<template>
  <Teleport to="body">
    <Transition name="modal-fade">
      <div
        v-if="open"
        class="modal-backdrop move-fav-backdrop"
        @click.self="emit('cancel')"
      >
        <div class="modal-card move-fav-card">
          <div class="move-fav-head">
            <span class="move-fav-title">移动到收藏夹</span>
            <span v-if="itemCount > 1" class="move-fav-count">{{ itemCount }} 项</span>
          </div>

          <div v-if="loading" class="move-fav-state">正在加载收藏夹...</div>
          <div v-else-if="selectableFolders.length === 0" class="move-fav-state">
            暂无可移动的收藏夹分组
          </div>
          <div v-else class="move-fav-list">
            <button
              v-for="folder in selectableFolders"
              :key="folder.folder_id"
              type="button"
              class="move-fav-row"
              :class="{ current: isCurrentFolder(folder) }"
              :disabled="isCurrentFolder(folder)"
              @click="emit('select', folder)"
            >
              <span class="move-fav-ico" v-html="ICONS.folder"></span>
              <span class="move-fav-name">{{ folder.name }}</span>
              <span v-if="isCurrentFolder(folder)" class="move-fav-badge">当前</span>
              <span v-else-if="folder.work_count > 0" class="move-fav-meta">
                {{ formatNumber(folder.work_count) }}
              </span>
            </button>
          </div>

          <div class="modal-footer">
            <button
              type="button"
              class="tb-pill"
              @click="emit('cancel')"
            >
              取消
            </button>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.move-fav-backdrop {
  z-index: 265;
}
.move-fav-card {
  width: 360px;
  max-width: 92vw;
  background: var(--bg-modal);
  border: 1px solid var(--border-strong);
}
.move-fav-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.move-fav-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.move-fav-count {
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--bg-hover);
  color: var(--text-secondary);
}
.move-fav-state {
  padding: 22px 8px;
  text-align: center;
  font-size: 13px;
  color: var(--text-muted);
}
.move-fav-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 320px;
  overflow-y: auto;
  padding: 2px 0;
}
.move-fav-row {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 9px 11px;
  border-radius: 7px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-primary);
  font-size: 13px;
  text-align: left;
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease, transform 0.12s ease;
}
.move-fav-row:hover:not(:disabled) {
  background: var(--bg-hover);
  border-color: var(--border-subtle);
}
.move-fav-row:active:not(:disabled) {
  transform: scale(0.99);
}
.move-fav-row.current,
.move-fav-row:disabled {
  opacity: 0.52;
  cursor: default;
}
.move-fav-ico {
  width: 16px;
  height: 16px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--text-secondary);
  flex-shrink: 0;
}
.move-fav-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.move-fav-meta {
  font-size: 12px;
  color: var(--text-muted);
  flex-shrink: 0;
}
.move-fav-badge {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--bg-hover);
  color: var(--text-muted);
  flex-shrink: 0;
}
</style>
