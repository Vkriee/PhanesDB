<script setup lang="ts">
import { computed, onBeforeUnmount } from 'vue'
import { postHostMessage } from '../api'
import { ICONS } from '../icons'
import type { UpdateStatus } from '../types'
import SearchCommandBox from './topbar/SearchCommandBox.vue'
import WindowControls from './topbar/WindowControls.vue'

const props = defineProps<{
  searchQuery: string
  placeholder: string
  settingsActive: boolean
  updateStatus?: UpdateStatus | null
  aiSearchMode?: boolean
  aiSearchLoading?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:searchQuery', val: string): void
  (e: 'submitSearch', val: string, mediaType?: 'all' | 'image' | 'video'): void
  (e: 'searchAuthor', handle: string, displayLabel: string): void
  (e: 'clearSearch'): void
  (e: 'toggleSettings'): void
  (e: 'newWindow'): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'applyUpdate'): void
  (e: 'toggleAiSearchMode'): void
}>()

const updateTooltip = computed(() => {
  const st = props.updateStatus
  if (!st || !st.has_update) return ''
  const cnt = st.behind_count || 1
  const subj = st.latest_subject ? `：${st.latest_subject}` : ''
  return `发现 ${cnt} 个新提交${subj}（点击一键更新并重启）`
})

const DRAG_THRESHOLD_SQ = 16 // 4px 位移阈值：单击或原地按住顶栏不触发系统拖拽循环
let pendingDragCleanup: (() => void) | null = null

function cleanupPendingDrag() {
  if (pendingDragCleanup) {
    pendingDragCleanup()
    pendingDragCleanup = null
  }
}

function onTopbarMousedown(ev: MouseEvent) {
  if (ev.button !== 0) return
  const target = ev.target as HTMLElement
  if (target.closest('.no-drag')) return
  cleanupPendingDrag()
  if (ev.detail === 2) {
    postHostMessage('toggle_maximize')
    return
  }

  const startX = ev.screenX
  const startY = ev.screenY

  const onMove = (moveEv: MouseEvent) => {
    if ((moveEv.buttons & 1) === 0) {
      cleanupPendingDrag()
      return
    }
    const dx = moveEv.screenX - startX
    const dy = moveEv.screenY - startY
    if (dx * dx + dy * dy >= DRAG_THRESHOLD_SQ) {
      cleanupPendingDrag()
      postHostMessage('drag_window')
    }
  }

  const onEnd = () => {
    cleanupPendingDrag()
  }

  window.addEventListener('mousemove', onMove)
  window.addEventListener('mouseup', onEnd)
  window.addEventListener('blur', onEnd)

  pendingDragCleanup = () => {
    window.removeEventListener('mousemove', onMove)
    window.removeEventListener('mouseup', onEnd)
    window.removeEventListener('blur', onEnd)
  }
}

onBeforeUnmount(() => {
  cleanupPendingDrag()
})
</script>

<template>
  <header class="topbar" @mousedown="onTopbarMousedown">
    <!-- 左栏：软件图标与标题（窄窗口时右侧列先触底，左栏弹性收缩使搜索框自然靠拢软件标题） -->
    <div class="brand-cell">
      <div class="brand">
        <img class="brand-ico-img" :src="'/api/app-icon'" alt="PhanesDB" />
        <span class="brand-title">PhanesDB</span>
      </div>
    </div>

    <!-- 中栏：宽度充足时严格处于顶栏几何正中，宽度不足时平滑向软件标题靠拢 -->
    <div class="search-wrap">
      <SearchCommandBox
        :search-query="searchQuery"
        :placeholder="placeholder"
        :ai-mode="aiSearchMode"
        :ai-loading="aiSearchLoading"
        @update:search-query="(val) => emit('update:searchQuery', val)"
        @submit-search="(val, mt) => emit('submitSearch', val, mt)"
        @search-author="(h, l) => emit('searchAuthor', h, l)"
        @clear-search="emit('clearSearch')"
        @select-creator="(id, src) => emit('selectCreator', id, src)"
        @toggle-ai-mode="emit('toggleAiSearchMode')"
      />

      <Transition name="update-pop">
        <button
          v-if="updateStatus?.has_update"
          type="button"
          class="update-pill-btn no-drag"
          :data-tip="updateTooltip"
          @click.stop="emit('applyUpdate')"
        >
          <span class="update-dot"></span>
          <span>更新</span>
        </button>
      </Transition>
    </div>

    <!-- 右栏：新建互通窗口 + 全局设置齿轮 + 窗口控制三键（前端统一渲染以无缝继承主题与透明背景） -->
    <div class="top-actions no-drag">
      <button
        type="button"
        class="gear-btn"
        data-tip="新建窗口 (Ctrl+N)"
        @click="emit('newWindow')"
        v-html="ICONS.newWindow"
      ></button>

      <button
        type="button"
        class="gear-btn"
        :class="{ active: settingsActive }"
        data-tip="设置"
        @click="emit('toggleSettings')"
        v-html="ICONS.gear"
      ></button>

      <WindowControls />
    </div>
  </header>
</template>

<style scoped>
.topbar {
  height: 46px;
  display: grid;
  /*
   * 响应式三列几何居中布局：
   * - 宽屏时左右两列同为 1fr，中间搜索框严格处于顶栏水平正中心；
   * - 窄屏时右侧列 (186px) 先触及 max-content 下限，左侧列可继续收缩至软件标题宽度 (~140px)，搜索框自动向软件标题靠拢。
   */
  grid-template-columns: minmax(max-content, 1fr) minmax(180px, 580px) minmax(max-content, 1fr);
  align-items: center;
  padding: 0 0 0 16px;
  background: var(--surface-transparent);
  flex-shrink: 0;
  position: relative;
  z-index: 60;
}
.brand-cell {
  display: flex;
  align-items: center;
  padding-right: 12px;
}
.brand {
  display: inline-flex;
  align-items: center;
  gap: 9px;
  flex-shrink: 0;
}
.brand-ico-img {
  width: 26px;
  height: 26px;
  object-fit: contain;
  display: block;
  border-radius: 5px;
}
.brand-title {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-primary);
  letter-spacing: 0.2px;
  white-space: nowrap;
}

.search-wrap {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-width: 0;
}
.update-pill-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 30px;
  padding: 0 11px;
  border-radius: 5px;
  border: 1px solid var(--accent);
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  flex-shrink: 0;
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease, transform 0.15s ease;
}
.update-pill-btn:hover {
  filter: brightness(1.1);
}
.update-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--accent);
  box-shadow: 0 0 6px var(--accent);
}
.update-pop-enter-active,
.update-pop-leave-active {
  transition: opacity 0.2s ease, transform 0.2s ease;
}
.update-pop-enter-from,
.update-pop-leave-to {
  opacity: 0;
  transform: translateX(-6px) scale(0.95);
}

.top-actions {
  display: flex;
  align-items: center;
  justify-self: end;
  padding-left: 12px;
  height: 100%;
  flex-shrink: 0;
}
.gear-btn {
  width: 36px;
  height: 32px;
  border-radius: 4px;
  background: transparent;
  border: none;
  display: flex;
  align-items: center;
  justify-content: center;
  margin-right: 6px;
  color: var(--text-primary);
  opacity: 0.85;
  cursor: pointer;
  transition: background 0.15s ease, color 0.15s ease, opacity 0.15s ease;
}
.gear-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
  opacity: 1;
}
.gear-btn.active {
  background: var(--bg-active);
  color: var(--accent);
  opacity: 1;
  box-shadow: inset 0 0 0 1px var(--accent-border);
}
</style>
