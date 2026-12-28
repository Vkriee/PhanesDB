<!-- @role: 设置页本地 AI 打标失败作品横向缩略图条（保比例、悬停原因 Tooltip 与点击跳文件夹） -->
<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { formatNumber, thumbUrl } from '../../api'
import { ICONS } from '../../icons'
import type { AiFailedWorkItem } from '../../types'

const props = withDefaults(
  defineProps<{
    items: AiFailedWorkItem[]
    total: number
    loading?: boolean
    hasMore?: boolean
    loadingMore?: boolean
  }>(),
  {
    loading: false,
    hasMore: false,
    loadingMore: false,
  },
)

const emit = defineEmits<{
  (e: 'openFailedFolder'): void
  (e: 'loadMore'): void
}>()

const STRIP_HEIGHT = 120
const TOOLTIP_WIDTH = 320
const TOOLTIP_EST_HEIGHT = 112
const VIEWPORT_MARGIN = 12

const brokenKeys = ref<Set<string>>(new Set())
const hoveredItem = ref<AiFailedWorkItem | null>(null)
const tooltipRef = ref<HTMLElement | null>(null)
const tooltipStyle = ref<Record<string, string>>({})

function itemKey(item: AiFailedWorkItem): string {
  return `${item.source}:${item.work_id}`
}

function cardStyle(item: AiFailedWorkItem): Record<string, string> {
  const w = Number(item.cover_width || 0)
  const h = Number(item.cover_height || 0)
  const ratio = w > 0 && h > 0 ? Math.min(2.4, Math.max(0.45, w / h)) : 1
  return {
    width: `${Math.round(STRIP_HEIGHT * ratio)}px`,
    height: `${STRIP_HEIGHT}px`,
  }
}

function itemThumb(item: AiFailedWorkItem): string {
  return thumbUrl(item.work_id, item.media_index || 0, 240, item.source)
}

function isBroken(item: AiFailedWorkItem): boolean {
  return brokenKeys.value.has(itemKey(item))
}

function onImgError(item: AiFailedWorkItem) {
  const next = new Set(brokenKeys.value)
  next.add(itemKey(item))
  brokenKeys.value = next
}

function itemDisplayTitle(item: AiFailedWorkItem): string {
  return item.title || item.work_external_id || `#${item.work_id}`
}

function updateTooltipPosition(el: HTMLElement, measuredHeight?: number) {
  const rect = el.getBoundingClientRect()
  const vw = window.innerWidth
  const vh = window.innerHeight
  const ttHeight = Math.min(measuredHeight || TOOLTIP_EST_HEIGHT, vh - VIEWPORT_MARGIN * 2)
  const spaceAbove = rect.top - 8 - VIEWPORT_MARGIN
  const spaceBelow = vh - rect.bottom - 8 - VIEWPORT_MARGIN
  const placeBelow = spaceAbove < ttHeight && spaceBelow >= spaceAbove
  const centerX = rect.left + rect.width / 2
  const maxLeft = Math.max(VIEWPORT_MARGIN, vw - TOOLTIP_WIDTH - VIEWPORT_MARGIN)
  const left = Math.min(maxLeft, Math.max(VIEWPORT_MARGIN, centerX - TOOLTIP_WIDTH / 2))
  if (placeBelow) {
    const top = Math.min(Math.max(VIEWPORT_MARGIN, vh - ttHeight - VIEWPORT_MARGIN), rect.bottom + 8)
    tooltipStyle.value = {
      left: `${Math.round(left)}px`,
      top: `${Math.round(top)}px`,
    }
  } else {
    const top = Math.max(VIEWPORT_MARGIN, rect.top - 8 - ttHeight)
    tooltipStyle.value = {
      left: `${Math.round(left)}px`,
      top: `${Math.round(top)}px`,
    }
  }
}

async function onEnter(item: AiFailedWorkItem, ev: MouseEvent | FocusEvent) {
  const target = ev.currentTarget as HTMLElement | null
  if (!target) return
  hoveredItem.value = item
  updateTooltipPosition(target)
  await nextTick()
  if (hoveredItem.value === item && tooltipRef.value) {
    updateTooltipPosition(target, tooltipRef.value.getBoundingClientRect().height)
  }
}

function clearHover() {
  hoveredItem.value = null
}

function onOpen() {
  clearHover()
  emit('openFailedFolder')
}

watch(
  () => props.items,
  (list) => {
    if (brokenKeys.value.size === 0) return
    const alive = new Set(list.map(itemKey))
    let changed = false
    const next = new Set<string>()
    for (const k of brokenKeys.value) {
      if (alive.has(k)) next.add(k)
      else changed = true
    }
    if (changed) brokenKeys.value = next
  },
)

onMounted(() => {
  window.addEventListener('scroll', clearHover, true)
  window.addEventListener('resize', clearHover)
})

onBeforeUnmount(() => {
  window.removeEventListener('scroll', clearHover, true)
  window.removeEventListener('resize', clearHover)
})
</script>

<template>
  <section class="ai-failed-section" aria-label="打标失败作品">
    <div class="ai-failed-head">
      <div class="ai-failed-title">
        <span>打标失败作品</span>
        <span class="ai-failed-count">{{ formatNumber(total) }}</span>
      </div>
      <div class="ai-failed-actions">
        <span class="ai-failed-hint info-detail-only">悬停查看失败原因 · 点击打开失败作品文件夹</span>
        <button
          type="button"
          class="ai-failed-open-btn"
          @click="onOpen"
        >
          打开文件夹视图
        </button>
      </div>
    </div>

    <div class="ai-failed-strip" @scroll="clearHover">
      <button
        v-for="item in props.items"
        :key="itemKey(item)"
        type="button"
        class="ai-failed-card"
        :style="cardStyle(item)"
        :aria-label="`${itemDisplayTitle(item)}：${item.error_message}`"
        @mouseenter="onEnter(item, $event)"
        @focusin="onEnter(item, $event)"
        @mouseleave="clearHover"
        @focusout="clearHover"
        @click="onOpen"
      >
        <img
          v-if="!isBroken(item)"
          class="ai-failed-img"
          :src="itemThumb(item)"
          :alt="itemDisplayTitle(item)"
          loading="lazy"
          decoding="async"
          @error="onImgError(item)"
        />
        <div v-else class="ai-failed-fallback">
          <span
            class="ai-failed-fallback-ico"
            v-html="item.cover_type === 'video' ? ICONS.vidPlay : ICONS.gallery"
          ></span>
          <span class="ai-failed-fallback-src">{{ item.source }}</span>
          <span class="ai-failed-fallback-title">{{ itemDisplayTitle(item) }}</span>
        </div>

        <span v-if="item.cover_type === 'video'" class="ai-failed-badge is-video" v-html="ICONS.vidPlay"></span>
        <span v-if="item.failed_media_count > 1" class="ai-failed-badge is-count">
          ×{{ item.failed_media_count }}
        </span>
      </button>

      <button
        v-if="props.hasMore"
        type="button"
        class="ai-failed-more"
        :disabled="props.loadingMore"
        @click="emit('loadMore')"
      >
        {{ props.loadingMore ? '加载中…' : '加载更多' }}
      </button>
    </div>

    <Teleport to="body">
      <div
        v-if="hoveredItem"
        ref="tooltipRef"
        class="ai-failed-tooltip"
        role="tooltip"
        :style="tooltipStyle"
      >
        <div class="ai-failed-tt-meta">
          <span class="ai-failed-tt-source">{{ hoveredItem.source }}</span>
          <span v-if="hoveredItem.creator_name" class="ai-failed-tt-creator">
            {{ hoveredItem.creator_name }}
          </span>
        </div>
        <div class="ai-failed-tt-title">{{ itemDisplayTitle(hoveredItem) }}</div>
        <div class="ai-failed-tt-reason">
          <span class="ai-failed-tt-label">失败原因：</span>{{ hoveredItem.error_message }}
        </div>
        <div class="ai-failed-tt-foot">
          <span v-if="hoveredItem.failed_media_count > 1">
            共 {{ hoveredItem.failed_media_count }} 个媒体失败 ·
          </span>
          点击打开文件夹视图
        </div>
      </div>
    </Teleport>
  </section>
</template>

<style scoped>
.ai-failed-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 10px;
  border-top: 1px solid var(--border-subtle);
}

.ai-failed-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.ai-failed-title {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}

.ai-failed-count {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  color: var(--status-danger);
  background: var(--status-danger-bg);
  border: 1px solid var(--status-danger-border);
}

.ai-failed-hint {
  font-size: 11px;
  color: var(--text-muted);
}

.ai-failed-actions {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.ai-failed-open-btn {
  height: 24px;
  padding: 0 9px;
  border-radius: 6px;
  border: 1px solid var(--status-danger-border);
  background: var(--status-danger-bg);
  color: var(--status-danger);
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 0.14s ease, border-color 0.14s ease;
}

.ai-failed-open-btn:hover {
  background: var(--status-danger-hover);
  border-color: var(--status-danger);
}

.ai-failed-strip {
  display: flex;
  flex-direction: row;
  align-items: stretch;
  gap: 10px;
  overflow-x: auto;
  overflow-y: hidden;
  padding: 4px 2px 8px;
}

.ai-failed-card {
  position: relative;
  flex: 0 0 auto;
  padding: 0;
  border-radius: 8px;
  overflow: hidden;
  border: 1px solid var(--status-danger-border);
  background: var(--bg-surface-subtle);
  cursor: pointer;
  transition: transform 0.14s ease, border-color 0.14s ease;
}

.ai-failed-card:hover,
.ai-failed-card:focus-visible {
  transform: translateY(-1px);
  border-color: var(--accent-border);
  outline: none;
}

.ai-failed-img {
  width: 100%;
  height: 100%;
  display: block;
  object-fit: cover;
}

.ai-failed-fallback {
  width: 100%;
  height: 100%;
  padding: 8px;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  color: var(--text-secondary);
}

.ai-failed-fallback-ico {
  display: inline-flex;
  opacity: 0.78;
}

.ai-failed-fallback-src {
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--text-muted);
}

.ai-failed-fallback-title {
  width: 100%;
  font-size: 10px;
  text-align: center;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  color: var(--text-primary);
}

.ai-failed-badge {
  position: absolute;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 2px 5px;
  border-radius: 5px;
  font-size: 10px;
  font-weight: 600;
  line-height: 1.2;
  color: var(--media-fg);
  background: var(--media-scrim-strong);
  pointer-events: none;
}

.ai-failed-badge.is-video {
  left: 5px;
  bottom: 5px;
}

.ai-failed-badge.is-video :deep(svg) {
  width: 11px;
  height: 11px;
}

.ai-failed-badge.is-count {
  right: 5px;
  top: 5px;
}

.ai-failed-more {
  flex: 0 0 auto;
  min-width: 72px;
  height: 120px;
  padding: 0 12px;
  border-radius: 8px;
  border: 1px dashed var(--border-strong);
  background: var(--bg-surface-subtle);
  color: var(--text-secondary);
  font-size: 12px;
  cursor: pointer;
}

.ai-failed-more:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
  border-color: var(--accent-border);
}

.ai-failed-more:disabled {
  opacity: 0.6;
  cursor: default;
}

.ai-failed-tooltip {
  position: fixed;
  z-index: 9999;
  width: min(320px, calc(100vw - 24px));
  max-height: min(260px, calc(100vh - 24px));
  overflow-y: auto;
  padding: 9px 11px;
  border-radius: 8px;
  background: var(--bg-menu);
  border: 1px solid var(--border-menu);
  box-shadow: var(--shadow-menu);
  color: var(--text-primary);
  pointer-events: none;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.ai-failed-tt-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: var(--text-muted);
}

.ai-failed-tt-source {
  text-transform: uppercase;
  font-weight: 600;
  color: var(--accent);
}

.ai-failed-tt-creator {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.ai-failed-tt-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.ai-failed-tt-reason {
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--status-danger);
  word-break: break-word;
}

.ai-failed-tt-label {
  color: var(--text-secondary);
}

.ai-failed-tt-foot {
  font-size: 10.5px;
  color: var(--text-muted);
}
</style>
