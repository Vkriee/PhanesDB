<!-- @role: 回收站文件夹条目卡片（经典条状零裁切预览 + 沉浸聚簇转发） -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { formatBytes, formatNumber, thumbUrl } from '../../api'
import { ICONS } from '../../icons'
import type { TrashFolderItem, TrashFolderPreviewWork } from '../../types'
import { getPluginBadgeLabel, getPluginBadgeTone } from '../../utils/pluginRegistry'
import TrashFolderClusterTile from './TrashFolderClusterTile.vue'

const CLASSIC_THUMB_H = 68
const CLASSIC_THUMB_MIN_W = 36
const CLASSIC_THUMB_MAX_W = 112

const props = defineProps<{
  item: TrashFolderItem
  busy?: boolean
  pendingAction?: 'purging' | 'restoring' | null
  variant?: 'classic' | 'spatial'
}>()

const emit = defineEmits<{
  (e: 'open', item: TrashFolderItem): void
  (e: 'restore', item: TrashFolderItem): void
  (e: 'purge', item: TrashFolderItem): void
}>()

const failedKeys = ref<Set<string>>(new Set())

const identityKey = computed(
  () => `${props.item.source}:${props.item.id}:${props.item.cover_work_row_id || 0}:${(props.item.preview_works || []).map((w) => w.id).join(',')}`,
)

watch(identityKey, () => {
  if (failedKeys.value.size > 0) failedKeys.value = new Set()
})

interface ClassicPreviewSlot {
  key: string
  id: number
  source: string
  width: number
  height: number
  isVideo: boolean
}

function isPreviewVideo(w: TrashFolderPreviewWork): boolean {
  return Boolean(w.is_video || w.has_video || w.cover_type === 'video' || w.media_type === 'video')
}

function calcClassicThumbWidth(rawW: number, rawH: number): number {
  if (!Number.isFinite(rawW) || !Number.isFinite(rawH) || rawW <= 0 || rawH <= 0) return CLASSIC_THUMB_H
  const scaled = Math.round((rawW / rawH) * CLASSIC_THUMB_H)
  return Math.max(CLASSIC_THUMB_MIN_W, Math.min(CLASSIC_THUMB_MAX_W, scaled))
}

const classicPreviews = computed<ClassicPreviewSlot[]>(() => {
  const works = props.item.preview_works
  if (Array.isArray(works) && works.length > 0) {
    return works.slice(0, 4).map((w) => {
      const src = w.source || props.item.source
      const rw = Number(w.width || w.cover_width || 0)
      const rh = Number(w.height || w.cover_height || 0)
      return {
        key: `${src}:${w.id}`,
        id: w.id,
        source: src,
        width: calcClassicThumbWidth(rw, rh),
        height: CLASSIC_THUMB_H,
        isVideo: isPreviewVideo(w),
      }
    })
  }
  const fallbackId = Number(props.item.cover_work_row_id || 0)
  if (fallbackId > 0) {
    return [
      {
        key: `${props.item.source}:${fallbackId}`,
        id: fallbackId,
        source: props.item.source,
        width: CLASSIC_THUMB_H,
        height: CLASSIC_THUMB_H,
        isVideo: false,
      },
    ]
  }
  return []
})

function markFailed(key: string): void {
  if (failedKeys.value.has(key)) return
  const next = new Set(failedKeys.value)
  next.add(key)
  failedKeys.value = next
}

const displayName = computed(
  () => props.item.display_name || props.item.handle || props.item.folder_rel_path || `#${props.item.creator_id}`,
)

const badgeLabel = computed(() => getPluginBadgeLabel(props.item.source))
const badgeTone = computed(() => getPluginBadgeTone(props.item.source))

const statsText = computed(() => {
  const parts = [`${formatNumber(props.item.work_count)} 作品`]
  if (props.item.media_count > 0) {
    parts.push(`${formatNumber(props.item.media_count)} 媒体`)
  }
  if (props.item.total_bytes > 0) {
    parts.push(formatBytes(props.item.total_bytes))
  }
  return parts.join(' · ')
})

const remainingText = computed(() =>
  props.item.remaining_days <= 0 ? '即将清除' : `${props.item.remaining_days} 天后清除`,
)

const remainingUrgent = computed(() => props.item.remaining_days <= 3)
const isPending = computed(() => Boolean(props.pendingAction))
const isRestoring = computed(() => props.pendingAction === 'restoring')
const isPurging = computed(() => props.pendingAction === 'purging')
const actionsDisabled = computed(() => Boolean(props.busy || isPending.value))

function onOpen(): void {
  if (isPending.value) return
  emit('open', props.item)
}
</script>

<template>
  <TrashFolderClusterTile
    v-if="variant === 'spatial'"
    :item="item"
    :busy="busy"
    :pending-action="pendingAction"
    @open="emit('open', $event)"
    @restore="emit('restore', $event)"
    @purge="emit('purge', $event)"
  />

  <article
    v-else
    class="tf-card"
    :class="{ 'is-pending': isPending }"
    role="button"
    :tabindex="isPending ? -1 : 0"
    :aria-busy="isPending ? 'true' : undefined"
    :aria-disabled="isPending ? 'true' : undefined"
    :aria-label="`已移入回收站的文件夹 ${displayName}`"
    @click="onOpen"
    @keydown.enter.prevent="onOpen"
    @keydown.space.prevent="onOpen"
  >
    <div class="tf-strip">
      <template v-if="classicPreviews.length > 0">
        <div
          v-for="slot in classicPreviews"
          :key="slot.key"
          class="tf-thumb"
          :style="{ width: `${slot.width}px`, height: `${slot.height}px` }"
        >
          <img
            v-if="!failedKeys.has(slot.key)"
            class="tf-thumb-img"
            :src="thumbUrl(slot.id, 0, 220, slot.source)"
            :alt="displayName"
            loading="lazy"
            decoding="async"
            draggable="false"
            @error="markFailed(slot.key)"
          />
          <div v-else class="tf-cover-fallback" v-html="ICONS.folder"></div>
          <span v-if="slot.isVideo" class="tf-vid-dot" aria-hidden="true">
            <span class="tf-vid-ico" v-html="ICONS.vidPlay"></span>
          </span>
        </div>
      </template>
      <div v-else class="tf-thumb tf-thumb-empty">
        <div class="tf-cover-fallback" v-html="ICONS.folder"></div>
      </div>
    </div>

    <div class="tf-body">
      <div class="tf-title-row">
        <span class="tf-source-badge" :class="`tone-${badgeTone}`">{{ badgeLabel }}</span>
        <span class="tf-kind-chip">文件夹</span>
        <span class="tf-name" :title="displayName">{{ displayName }}</span>
      </div>

      <div class="tf-stats">{{ statsText }}</div>

      <div class="tf-meta-row">
        <span class="tf-remain" :class="{ urgent: remainingUrgent }">{{ remainingText }}</span>
        <span v-if="item.has_config_restore" class="tf-tag info">
          已关联目标列表（还原自动恢复）
        </span>
        <span v-if="item.online_unfavorite" class="tf-tag warning">
          彻底清除时取消在线收藏
        </span>
      </div>
    </div>

    <div class="tf-actions" @click.stop>
      <button
        type="button"
        class="tf-btn restore"
        :disabled="actionsDisabled"
        @click="emit('restore', item)"
      >
        <span v-if="isRestoring" class="tf-btn-spinner" aria-hidden="true"></span>
        <span v-else class="tf-btn-ico" v-html="ICONS.restore"></span>
        <span>{{ isRestoring ? '还原中…' : '还原' }}</span>
      </button>
      <button
        type="button"
        class="tf-btn purge"
        :disabled="actionsDisabled"
        @click="emit('purge', item)"
      >
        <span v-if="isPurging" class="tf-btn-spinner danger" aria-hidden="true"></span>
        <span v-else class="tf-btn-ico" v-html="ICONS.trash"></span>
        <span>{{ isPurging ? '删除中…' : '彻底删除' }}</span>
      </button>
    </div>
  </article>
</template>

<style scoped>
.tf-card {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  min-width: 0;
  cursor: pointer;
  outline: none;
  transition: border-color 0.14s ease, background-color 0.14s ease;
}

.tf-card:hover {
  border-color: var(--border-strong);
  background: var(--bg-elevated);
}

.tf-card:focus-visible {
  border-color: var(--accent-border);
}

.tf-card.is-pending {
  border-color: var(--accent-border);
  opacity: 0.88;
  cursor: default;
}

@keyframes tfSpin {
  to {
    transform: rotate(360deg);
  }
}

.tf-btn-spinner {
  width: 12px;
  height: 12px;
  border-radius: 50%;
  border: 1.8px solid var(--border-strong);
  border-top-color: var(--accent);
  animation: tfSpin 0.75s linear infinite;
  flex-shrink: 0;
}

.tf-btn-spinner.danger {
  border-top-color: var(--status-danger);
}

.tf-strip {
  display: flex;
  align-items: center;
  gap: 4px;
  height: 68px;
  flex-shrink: 0;
  max-width: 340px;
  overflow: hidden;
}

.tf-thumb {
  position: relative;
  height: 68px;
  border-radius: 6px;
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle);
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}

.tf-thumb-empty {
  width: 56px;
  border-style: dashed;
}

.tf-thumb-img {
  width: 100%;
  height: 100%;
  object-fit: contain;
  display: block;
}

.tf-vid-dot {
  position: absolute;
  right: 3px;
  bottom: 3px;
  width: 15px;
  height: 15px;
  border-radius: 999px;
  background: var(--media-scrim);
  color: var(--media-fg);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  pointer-events: none;
}

.tf-vid-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  transform: translateX(0.5px);
}

.tf-vid-ico :deep(svg) {
  width: 8px;
  height: 8px;
}

.tf-cover-fallback {
  width: 24px;
  height: 24px;
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.tf-cover-fallback :deep(svg) {
  width: 20px;
  height: 20px;
}

.tf-body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.tf-title-row {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.tf-source-badge {
  padding: 1px 6px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 600;
  background: var(--accent-soft);
  color: var(--accent);
  border: 1px solid var(--accent-border);
  flex-shrink: 0;
}
.tf-source-badge.tone-info {
  background: var(--status-info-bg);
  color: var(--status-info);
  border-color: var(--status-info-border);
}
.tf-source-badge.tone-warning {
  background: var(--status-warning-bg);
  color: var(--status-warning);
  border-color: var(--status-warning-border);
}
.tf-source-badge.tone-danger {
  background: var(--status-danger-bg);
  color: var(--status-danger);
  border-color: var(--status-danger-border);
}
.tf-source-badge.tone-purple {
  background: var(--status-purple-bg);
  color: var(--status-purple);
  border-color: var(--status-purple-border);
}

.tf-kind-chip {
  padding: 1px 5px;
  border-radius: 4px;
  font-size: 9.5px;
  font-weight: 600;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  color: var(--text-secondary);
  flex-shrink: 0;
}

.tf-name {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.tf-stats {
  font-size: 12px;
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.tf-meta-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.tf-remain {
  font-size: 11px;
  color: var(--text-muted);
}

.tf-remain.urgent {
  color: var(--status-danger);
  font-weight: 600;
}

.tf-tag {
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 10.5px;
  border: 1px solid var(--border-subtle);
}

.tf-tag.info {
  background: var(--status-info-bg);
  border-color: var(--status-info-border);
  color: var(--status-info);
}

.tf-tag.warning {
  background: var(--status-warning-bg);
  border-color: var(--status-warning-border);
  color: var(--status-warning);
}

.tf-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.tf-btn {
  height: 30px;
  padding: 0 10px;
  border-radius: 7px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  color: var(--text-primary);
  font-size: 12px;
  font-weight: 500;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}

.tf-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.tf-btn.restore:hover:not(:disabled) {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}

.tf-btn.purge {
  color: var(--status-danger);
}

.tf-btn.purge:hover:not(:disabled) {
  background: var(--status-danger-bg);
  border-color: var(--status-danger-border);
}

.tf-btn-ico {
  width: 13px;
  height: 13px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.tf-btn-ico :deep(svg) {
  width: 13px;
  height: 13px;
}
</style>
