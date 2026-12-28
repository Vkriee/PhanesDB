<!-- @role: 插件文件夹右键菜单（含删除本地文件夹） -->
<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '../api'
import { ESCAPE_PRIORITY, useEscapeHandler } from '../composables/useEscapeStack'
import { useFolderDelete } from '../composables/useFolderDelete'
import { useWorkActionBus } from '../composables/workActionBus'
import { ICONS } from '../icons'

const EDGE_MARGIN = 10

const {
  contextMenuState,
  closeFolderContextMenu,
  requestDeleteFolder,
} = useFolderDelete()

const workActions = useWorkActionBus()
const menuEl = ref<HTMLElement | null>(null)
const pos = ref({ x: 0, y: 0 })
const positioned = ref(false)
let layoutSeq = 0

function updatePosition(): void {
  const seq = ++layoutSeq
  const rawX = contextMenuState.x
  const rawY = contextMenuState.y
  positioned.value = false
  pos.value = { x: rawX, y: rawY }
  nextTick(() => {
    if (seq !== layoutSeq || !contextMenuState.open) return
    const el = menuEl.value
    if (!el) return
    const rect = el.getBoundingClientRect()
    const vw = window.innerWidth
    const vh = window.innerHeight
    let x = rawX
    let y = rawY
    if (x + rect.width + EDGE_MARGIN > vw) {
      x = Math.max(EDGE_MARGIN, vw - rect.width - EDGE_MARGIN)
    }
    if (y + rect.height + EDGE_MARGIN > vh) {
      y = Math.max(EDGE_MARGIN, vh - rect.height - EDGE_MARGIN)
    }
    pos.value = { x, y }
    positioned.value = true
  })
}

watch(
  () => [contextMenuState.open, contextMenuState.x, contextMenuState.y] as const,
  ([open]) => {
    if (open) updatePosition()
    else positioned.value = false
  },
  { immediate: true },
)

useEscapeHandler({
  priority: ESCAPE_PRIORITY.CONFIRM + 10,
  enabled: () => contextMenuState.open,
  onEscape: () => {
    closeFolderContextMenu()
  },
})

function onGlobalPointerDown(ev: PointerEvent): void {
  if (!contextMenuState.open) return
  const el = menuEl.value
  if (el && el.contains(ev.target as Node)) return
  closeFolderContextMenu()
}

function onGlobalDismiss(): void {
  if (contextMenuState.open) closeFolderContextMenu()
}

onMounted(() => {
  window.addEventListener('pointerdown', onGlobalPointerDown, true)
  window.addEventListener('resize', onGlobalDismiss)
  window.addEventListener('scroll', onGlobalDismiss, true)
})

onBeforeUnmount(() => {
  window.removeEventListener('pointerdown', onGlobalPointerDown, true)
  window.removeEventListener('resize', onGlobalDismiss)
  window.removeEventListener('scroll', onGlobalDismiss, true)
})

async function onOpenLocalFolder(): Promise<void> {
  const path = contextMenuState.fullFolderPath
  closeFolderContextMenu()
  if (!path) return
  try {
    await api.systemOpen('folder', path)
  } catch (err: any) {
    workActions.notify(`打开本地文件夹失败: ${err?.message || err}`)
  }
}

function onDeleteFolder(): void {
  const target = {
    source: contextMenuState.source,
    creatorId: contextMenuState.creatorId,
    displayName: contextMenuState.displayName,
    fullFolderPath: contextMenuState.fullFolderPath,
  }
  closeFolderContextMenu()
  requestDeleteFolder(target)
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="contextMenuState.open"
      ref="menuEl"
      class="folder-ctx-menu"
      role="menu"
      :aria-label="`${contextMenuState.displayName} 操作菜单`"
      :style="{
        left: `${pos.x}px`,
        top: `${pos.y}px`,
        visibility: positioned ? 'visible' : 'hidden',
      }"
      @contextmenu.prevent
    >
      <div class="fcm-title" :title="contextMenuState.displayName">
        {{ contextMenuState.displayName }}
      </div>

      <button
        v-if="contextMenuState.fullFolderPath"
        type="button"
        class="fcm-item"
        role="menuitem"
        @click="onOpenLocalFolder"
      >
        <span class="fcm-ico" v-html="ICONS.folderExplorer"></span>
        <span>打开本地文件夹</span>
      </button>

      <div class="fcm-sep"></div>

      <button
        type="button"
        class="fcm-item danger"
        role="menuitem"
        @click="onDeleteFolder"
      >
        <span class="fcm-ico" v-html="ICONS.trash"></span>
        <span>删除本地文件夹</span>
      </button>
    </div>
  </Teleport>
</template>

<style scoped>
.folder-ctx-menu {
  position: fixed;
  z-index: 9650;
  min-width: 178px;
  max-width: 260px;
  padding: 5px;
  border-radius: 8px;
  background: var(--bg-menu);
  border: 1px solid var(--border-menu);
  box-shadow: var(--shadow-menu);
  backdrop-filter: blur(26px) saturate(155%);
  display: flex;
  flex-direction: column;
  gap: 2px;
  user-select: none;
  animation: fcmIn 0.11s cubic-bezier(0.16, 1, 0.3, 1);
}

@keyframes fcmIn {
  from {
    opacity: 0;
    transform: translateY(-3px) scale(0.985);
  }
  to {
    opacity: 1;
    transform: translateY(0) scale(1);
  }
}

.fcm-title {
  padding: 4px 10px 5px;
  font-size: 11px;
  font-weight: 600;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.fcm-item {
  width: 100%;
  border: none;
  background: transparent;
  color: var(--text-primary);
  font-size: 12.5px;
  line-height: 1.3;
  padding: 7px 10px;
  border-radius: 5px;
  display: flex;
  align-items: center;
  gap: 9px;
  cursor: pointer;
  text-align: left;
  transition: background 0.12s ease, color 0.12s ease;
}

.fcm-item:hover {
  background: var(--bg-hover);
}

.fcm-item:active {
  background: var(--bg-active);
}

.fcm-item.danger {
  color: var(--status-danger);
}

.fcm-item.danger:hover {
  background: var(--status-danger-bg);
  color: var(--status-danger);
}

.fcm-ico {
  width: 15px;
  height: 15px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  opacity: 0.9;
}

.fcm-ico :deep(svg) {
  width: 14px;
  height: 14px;
}

.fcm-sep {
  height: 1px;
  margin: 3px 6px;
  background: var(--border-subtle);
}
</style>
