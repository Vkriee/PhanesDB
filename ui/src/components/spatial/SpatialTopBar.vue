<!-- @role: 沉浸空间极简顶栏（历史导航、分组导图、聚簇图库、壁纸回收站与窗控） -->
<script setup lang="ts">
import { computed } from 'vue'
import { postHostMessage } from '../../api'
import { selectRunningCrawlerPills } from '../../composables/spatial/pluginOrbsCore'
import { ICONS } from '../../icons'
import type { PluginItem, UpdateStatus } from '../../types'

const props = defineProps<{
  canGoBack: boolean
  canGoForward: boolean
  mindMapOpen: boolean
  clusterOpen?: boolean
  inFolderMode?: boolean
  activeFolderOrigin?: string | null
  detailOpen?: boolean
  wallpaperPopoverOpen?: boolean
  trashOpen?: boolean
  trashCount?: number
  settingsOpen?: boolean
  updateStatus?: UpdateStatus | null
  plugins?: PluginItem[]
  anyHunterRunning?: boolean
  enableAnimations?: boolean
}>()

const emit = defineEmits<{
  (e: 'goHome'): void
  (e: 'goBack'): void
  (e: 'goForward'): void
  (e: 'toggleMindMap'): void
  (e: 'toggleCluster'): void
  (e: 'toggleWallpaperPopover'): void
  (e: 'openTrash'): void
  (e: 'newWindow'): void
  (e: 'openSettings'): void
  (e: 'applyUpdate'): void
  (e: 'selectRunningPlugin', pluginId: string): void
}>()

const runningCrawlerPills = computed(() =>
  selectRunningCrawlerPills(props.plugins ?? [], Boolean(props.anyHunterRunning)),
)

const updateTooltip = computed(() => {
  const status = props.updateStatus
  if (!status?.has_update) return ''
  const countPart = status.behind_count > 0 ? `落后 ${status.behind_count} 个提交` : '有可用更新'
  const subjectPart = status.latest_subject ? `：${status.latest_subject}` : ''
  return `${countPart}${subjectPart}`
})

const trashBadgeText = computed(() => {
  const count = props.trashCount ?? 0
  if (count <= 0) return ''
  return count > 99 ? '99+' : String(count)
})

const groupsActive = computed(() =>
  Boolean((props.mindMapOpen || (props.inFolderMode && props.activeFolderOrigin !== 'cluster')) && !props.trashOpen),
)
const clusterActive = computed(() =>
  Boolean((props.clusterOpen || (props.inFolderMode && props.activeFolderOrigin === 'cluster')) && !props.trashOpen),
)

function onMinimize(): void {
  postHostMessage('minimize')
}

function onClose(): void {
  postHostMessage('close')
}
</script>

<template>
  <header
    class="spatial-topbar"
    :class="{
      'is-detail-open': Boolean(detailOpen),
      'is-mindmap-open': Boolean(mindMapOpen),
      'is-cluster-open': Boolean(clusterOpen),
    }"
  >
    <div class="st-group st-left">
      <button
        type="button"
        class="st-icon-btn st-brand-btn"
        data-tip="主页收藏"
        aria-label="主页收藏"
        @click="emit('goHome')"
      >
        <img class="brand-ico-img" :src="'/api/app-icon'" alt="PhanesDB" />
      </button>

      <div class="st-nav-pair">
        <button
          type="button"
          class="st-icon-btn st-nav-btn"
          :disabled="!canGoBack"
          data-tip="后退"
          aria-label="后退"
          @click="emit('goBack')"
        >
          <span class="st-ico" v-html="ICONS.arrowLeft"></span>
        </button>
        <button
          type="button"
          class="st-icon-btn st-nav-btn"
          :disabled="!canGoForward"
          data-tip="前进"
          aria-label="前进"
          @click="emit('goForward')"
        >
          <span class="st-ico st-flip-x" v-html="ICONS.arrowLeft"></span>
        </button>
      </div>

      <button
        type="button"
        class="st-pill-btn st-groups-btn"
        :class="{ 'is-active': groupsActive }"
        :aria-pressed="groupsActive"
        data-tip="分组"
        aria-label="分组"
        @click="emit('toggleMindMap')"
      >
        <span class="st-ico" v-html="ICONS.groups"></span>
        <span>分组</span>
      </button>

      <button
        type="button"
        class="st-pill-btn st-gallery-btn"
        :class="{ 'is-active': clusterActive }"
        :aria-pressed="clusterActive"
        data-tip="图库"
        aria-label="图库"
        @click="emit('toggleCluster')"
      >
        <span class="st-ico" v-html="ICONS.gallery"></span>
        <span>图库</span>
      </button>
    </div>

    <div class="st-group st-right">
      <div
        v-if="runningCrawlerPills.length"
        class="st-running-crawlers"
        :class="{ 'is-no-motion': enableAnimations === false }"
        aria-label="运行中的爬虫"
      >
        <button
          v-for="pill in runningCrawlerPills"
          :key="pill.id"
          type="button"
          class="st-crawler-pill"
          :data-tone="pill.tone"
          data-no-drag
          :data-tip="pill.tooltip"
          :aria-label="pill.ariaLabel"
          @click="emit('selectRunningPlugin', pill.id)"
        >
          <span class="st-crawler-dot" aria-hidden="true"></span>
          <span class="st-crawler-name">{{ pill.name }}</span>
          <span class="st-crawler-meta">{{ pill.meta }}</span>
        </button>
      </div>

      <button
        v-if="updateStatus?.has_update"
        type="button"
        class="st-update-pill"
        :data-tip="updateTooltip"
        @click="emit('applyUpdate')"
      >
        <span class="st-update-dot"></span>
        <span>更新</span>
      </button>

      <button
        type="button"
        class="st-icon-btn"
        :class="{ 'is-active': wallpaperPopoverOpen }"
        data-tip="动态壁纸"
        aria-label="动态壁纸"
        @click="emit('toggleWallpaperPopover')"
      >
        <span class="st-ico" v-html="ICONS.palette"></span>
      </button>

      <button
        type="button"
        class="st-icon-btn st-trash-btn"
        :class="{ 'is-active': trashOpen }"
        :aria-pressed="Boolean(trashOpen)"
        data-tip="回收站"
        aria-label="回收站"
        @click="emit('openTrash')"
      >
        <span class="st-ico" v-html="ICONS.trash"></span>
        <span v-if="trashBadgeText" class="st-badge">{{ trashBadgeText }}</span>
      </button>

      <button
        type="button"
        class="st-icon-btn"
        data-tip="新建窗口 (Ctrl+N)"
        aria-label="新建窗口"
        @click="emit('newWindow')"
      >
        <span class="st-ico" v-html="ICONS.newWindow"></span>
      </button>

      <button
        type="button"
        class="st-icon-btn"
        :class="{ 'is-active': settingsOpen }"
        data-tip="设置"
        aria-label="设置"
        @click="emit('openSettings')"
      >
        <span class="st-ico" v-html="ICONS.gear"></span>
      </button>

      <div class="st-divider" aria-hidden="true"></div>

      <div class="st-win-controls">
        <button
          type="button"
          class="st-win-btn"
          data-tip="最小化"
          aria-label="最小化"
          @click="onMinimize"
        >
          <span class="st-ico" v-html="ICONS.winMin"></span>
        </button>
        <button
          type="button"
          class="st-win-btn st-win-close"
          data-tip="关闭"
          aria-label="关闭"
          @click="onClose"
        >
          <span class="st-ico" v-html="ICONS.winClose"></span>
        </button>
      </div>
    </div>
  </header>
</template>

<style scoped>
.spatial-topbar {
  height: 44px;
  width: 100%;
  padding: 0 6px 0 12px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  background: var(--surface-transparent);
  border-bottom: none;
  position: relative;
  z-index: 60;
  flex-shrink: 0;
  transition: border-color 0.18s ease;
}

.spatial-topbar.is-detail-open,
.spatial-topbar.is-mindmap-open,
.spatial-topbar.is-cluster-open {
  background: var(--surface-transparent);
  border-bottom-color: var(--border-transparent);
}

.spatial-topbar.is-detail-open .st-nav-pair,
.spatial-topbar.is-detail-open .st-pill-btn:not(.is-active) {
  background: var(--surface-transparent);
  border-color: var(--border-transparent);
  box-shadow: none;
}

.spatial-topbar.is-detail-open .st-pill-btn:not(.is-active):hover {
  background: var(--bg-hover);
  border-color: var(--border-transparent);
  color: var(--text-primary);
}

.st-group {
  display: flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
}

.st-right {
  min-width: 0;
}

.st-right > .st-icon-btn,
.st-right > .st-update-pill,
.st-right > .st-divider,
.st-right > .st-win-controls {
  flex-shrink: 0;
}

.st-running-crawlers {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  min-width: 0;
  max-width: min(46vw, 480px);
  overflow-x: auto;
  overflow-y: hidden;
  scrollbar-width: none;
  margin-right: 2px;
}

.st-running-crawlers::-webkit-scrollbar {
  display: none;
}

.st-crawler-pill {
  --crawler-tone: var(--accent);
  height: 26px;
  max-width: 148px;
  padding: 0 8px;
  border-radius: 999px;
  border: none;
  box-shadow: none;
  backdrop-filter: none;
  background: var(--surface-transparent);
  color: var(--text-primary);
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
  font-size: calc(11.5px * var(--font-scale));
  font-weight: 500;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  flex: 0 1 auto;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 0.16s ease;
}

.st-crawler-pill[data-tone='info'] {
  --crawler-tone: var(--status-info);
}

.st-crawler-pill[data-tone='warning'] {
  --crawler-tone: var(--status-warning);
}

.st-crawler-pill[data-tone='danger'] {
  --crawler-tone: var(--status-danger);
}

.st-crawler-pill[data-tone='purple'] {
  --crawler-tone: var(--status-purple);
}

.st-crawler-pill:hover {
  background: var(--bg-hover);
}

.st-crawler-dot {
  width: 6px;
  height: 6px;
  flex-shrink: 0;
  border-radius: 50%;
  background: var(--crawler-tone);
  box-shadow: 0 0 8px var(--crawler-tone);
  animation: st-pulse 2s ease-in-out infinite;
}

.st-crawler-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.st-crawler-meta {
  flex-shrink: 0;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}

.st-running-crawlers.is-no-motion .st-crawler-pill {
  transition: none;
}

.st-running-crawlers.is-no-motion .st-crawler-dot {
  animation: none;
}

@media (prefers-reduced-motion: reduce) {
  .st-crawler-pill {
    transition: none;
  }

  .st-crawler-dot {
    animation: none;
  }
}

.st-left {
  gap: 6px;
  flex-shrink: 0;
}

.st-nav-pair {
  display: flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: 999px;
  background: var(--surface-transparent);
  border: none;
}

.st-icon-btn {
  position: relative;
  width: 30px;
  height: 30px;
  border: 1px solid transparent;
  border-radius: 8px;
  background: transparent;
  color: var(--text-secondary);
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: background-color 0.16s ease, color 0.16s ease, border-color 0.16s ease,
    opacity 0.16s ease;
}

.st-icon-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.st-icon-btn:active:not(:disabled) {
  background: var(--bg-active);
}

.st-icon-btn.is-active {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--text-primary);
}

.st-icon-btn:disabled {
  opacity: 0.32;
  cursor: default;
}

.st-nav-btn {
  width: 26px;
  height: 24px;
  border-radius: 999px;
}

.st-brand-btn {
  width: 30px;
  height: 30px;
  padding: 0;
  border-radius: 8px;
}

.brand-ico-img {
  width: 20px;
  height: 20px;
  border-radius: 5px;
  object-fit: cover;
  display: block;
}

.st-pill-btn {
  height: 30px;
  padding: 0 12px;
  border-radius: 999px;
  border: none;
  background: var(--surface-transparent);
  color: var(--text-secondary);
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
  font-size: calc(12.5px * var(--font-scale));
  font-weight: 500;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  transition: background-color 0.16s ease, color 0.16s ease;
}

.st-pill-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.st-pill-btn.is-active {
  background: var(--accent-soft);
  border-color: var(--border-transparent);
  color: var(--accent);
}

.theme-light .st-pill-btn,
.theme-light .st-pill-btn.is-active {
  color: var(--text-primary);
}

.st-update-pill {
  height: 26px;
  padding: 0 10px;
  margin-right: 4px;
  border-radius: 999px;
  border: none;
  background: var(--surface-transparent);
  color: var(--text-primary);
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
  font-size: calc(11.5px * var(--font-scale));
  font-weight: 500;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  transition: background-color 0.16s ease;
}

.st-update-pill:hover {
  background: var(--bg-hover);
}

.st-update-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--accent);
  box-shadow: 0 0 8px var(--accent);
  animation: st-pulse 2s ease-in-out infinite;
}

@keyframes st-pulse {
  0%,
  100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.65;
    transform: scale(0.85);
  }
}

.st-trash-btn {
  margin-right: 1px;
}

.st-badge {
  position: absolute;
  top: 2px;
  right: 1px;
  min-width: 14px;
  height: 14px;
  padding: 0 3.5px;
  border-radius: 999px;
  background: var(--status-danger);
  color: var(--media-fg);
  font-size: 9.5px;
  font-weight: 600;
  line-height: 14px;
  text-align: center;
  text-shadow: none;
  pointer-events: none;
  box-shadow: var(--shadow-sm);
}

.st-divider {
  width: 1px;
  height: 16px;
  margin: 0 4px;
  background: var(--border-subtle);
}

.st-win-controls {
  display: flex;
  align-items: center;
  height: 44px;
  margin: -1px -6px 0 0;
}

.st-win-btn {
  width: 40px;
  height: 32px;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: var(--text-secondary);
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: background-color 0.14s ease, color 0.14s ease;
}

.st-win-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.st-win-close:hover {
  background: var(--win-close-hover-bg);
  color: var(--media-fg);
}

.st-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  line-height: 0;
}

.st-ico :deep(svg) {
  display: block;
  filter: drop-shadow(0 1px 3px var(--spatial-legibility-halo));
}

.st-flip-x {
  transform: scaleX(-1);
}
</style>
