<!-- @role: 沉浸空间回收站文件夹透明保比例多图聚簇卡片 -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { formatBytes, formatNumber, thumbUrl } from '../../api'
import {
  buildIntraClusterLayout,
  type ClusterPreviewInput,
  type ClusterTileBox,
} from '../../composables/spatial/folderClusterIntraPack'
import { ICONS } from '../../icons'
import type { TrashFolderItem, TrashFolderPreviewWork } from '../../types'
import { getPluginBadgeLabel, getPluginBadgeTone } from '../../utils/pluginRegistry'

const SINGLE_MAX_W = 224
const SINGLE_MAX_H = 184
const SINGLE_MIN_EDGE = 72
const EMPTY_W = 168
const EMPTY_H = 114
const CLUSTER_MAX_W = 284
const CLUSTER_INTRA_GAP = 4

const props = defineProps<{
  item: TrashFolderItem
  busy?: boolean
  pendingAction?: 'purging' | 'restoring' | null
}>()

const emit = defineEmits<{
  (e: 'open', item: TrashFolderItem): void
  (e: 'restore', item: TrashFolderItem): void
  (e: 'purge', item: TrashFolderItem): void
}>()

const failedKeys = ref<Set<string>>(new Set())

const folderIdentityKey = computed(
  () => `${props.item.source}:${props.item.id}:${props.item.cover_work_row_id || 0}:${(props.item.preview_works || []).map((w) => w.id).join(',')}`,
)

watch(folderIdentityKey, () => {
  if (failedKeys.value.size > 0) failedKeys.value = new Set()
})

function isPreviewVideo(w: TrashFolderPreviewWork): boolean {
  return Boolean(
    w.is_video ||
      w.has_video ||
      w.cover_type === 'video' ||
      w.media_type === 'video',
  )
}

const previewInputs = computed<ClusterPreviewInput[]>(() => {
  const works = props.item.preview_works
  if (Array.isArray(works) && works.length > 0) {
    return works.slice(0, 6).map((w) => ({
      id: w.id,
      source: w.source || props.item.source,
      width: Number(w.width || w.cover_width || 0),
      height: Number(w.height || w.cover_height || 0),
      isVideo: isPreviewVideo(w),
    }))
  }
  const fallbackId = Number(props.item.cover_work_row_id || 0)
  if (fallbackId > 0) {
    return [{ id: fallbackId, source: props.item.source, width: 0, height: 0, isVideo: false }]
  }
  return []
})

function computeSingleTileBox(preview: ClusterPreviewInput): {
  tiles: ClusterTileBox[]
  mediaWidth: number
  mediaHeight: number
} {
  const rawW = Number(preview.width || 0)
  const rawH = Number(preview.height || 0)
  let w = 168
  let h = 126
  if (Number.isFinite(rawW) && Number.isFinite(rawH) && rawW > 0 && rawH > 0) {
    const scale = Math.min(SINGLE_MAX_W / rawW, SINGLE_MAX_H / rawH)
    w = Math.round(rawW * scale)
    h = Math.round(rawH * scale)
    if (w < SINGLE_MIN_EDGE) {
      w = SINGLE_MIN_EDGE
      h = Math.min(SINGLE_MAX_H, Math.max(SINGLE_MIN_EDGE, h))
    }
    if (h < SINGLE_MIN_EDGE) {
      h = SINGLE_MIN_EDGE
      w = Math.min(SINGLE_MAX_W, Math.max(SINGLE_MIN_EDGE, w))
    }
  }
  return {
    tiles: [
      {
        previewIndex: 0,
        id: preview.id,
        source: preview.source,
        x: 0,
        y: 0,
        width: w,
        height: h,
        aspect: w / Math.max(1, h),
        isVideo: Boolean(preview.isVideo),
      },
    ],
    mediaWidth: w,
    mediaHeight: h,
  }
}

const layout = computed(() => {
  const list = previewInputs.value
  if (list.length === 0) {
    return { tiles: [] as ClusterTileBox[], mediaWidth: EMPTY_W, mediaHeight: EMPTY_H }
  }
  if (list.length === 1) {
    return computeSingleTileBox(list[0])
  }
  return buildIntraClusterLayout(list, {
    seedKey: `${props.item.source}:${props.item.id}`,
    intraGap: CLUSTER_INTRA_GAP,
    maxClusterWidth: CLUSTER_MAX_W,
    maxPreviews: 6,
  })
})

const displayName = computed(
  () => props.item.display_name || props.item.handle || props.item.folder_rel_path || `#${props.item.creator_id}`,
)
const badgeLabel = computed(() => getPluginBadgeLabel(props.item.source))
const badgeTone = computed(() => getPluginBadgeTone(props.item.source))
const remainingText = computed(() =>
  props.item.remaining_days <= 0 ? '即将清除' : `${props.item.remaining_days} 天后清除`,
)
const remainingUrgent = computed(() => props.item.remaining_days <= 3)

const metaPrefixText = computed(() => {
  const parts = [`${formatNumber(props.item.work_count)} 作品`]
  if (props.item.total_bytes > 0) parts.push(formatBytes(props.item.total_bytes))
  return parts.join(' · ')
})

const tipText = computed(() => {
  const parts = [displayName.value, metaPrefixText.value, remainingText.value]
  if (props.item.has_config_restore) parts.push('已关联目标列表（还原自动恢复）')
  if (props.item.online_unfavorite) parts.push('彻底清除时取消在线收藏')
  return parts.join(' · ')
})

const captionMaxWidth = computed(() => Math.max(layout.value.mediaWidth, 188))
const isPending = computed(() => Boolean(props.pendingAction))
const isPurging = computed(() => props.pendingAction === 'purging')
const actionsDisabled = computed(() => Boolean(props.busy || isPending.value))

function tileKey(tile: ClusterTileBox): string {
  return `${tile.source}:${tile.id}`
}

function tileSrc(tile: ClusterTileBox): string {
  return thumbUrl(Number(tile.id), 0, 360, tile.source)
}

function markTileFailed(tile: ClusterTileBox): void {
  const k = tileKey(tile)
  if (failedKeys.value.has(k)) return
  const next = new Set(failedKeys.value)
  next.add(k)
  failedKeys.value = next
}

function onOpen(): void {
  if (isPending.value) return
  emit('open', props.item)
}
</script>

<template>
  <article
    class="tfct-card"
    :class="{ 'is-pending': isPending }"
    role="button"
    :tabindex="isPending ? -1 : 0"
    :aria-busy="isPending ? 'true' : undefined"
    :aria-disabled="isPending ? 'true' : undefined"
    :aria-label="`已移入回收站的文件夹 ${displayName}`"
    :data-tip="tipText"
    :style="{ width: `${captionMaxWidth}px` }"
    @click="onOpen"
    @keydown.enter.prevent="onOpen"
    @keydown.space.prevent="onOpen"
  >
    <div
      class="tfct-media"
      :style="{ width: `${layout.mediaWidth}px`, height: `${layout.mediaHeight}px` }"
    >
      <template v-if="layout.tiles.length > 0">
        <div
          v-for="tile in layout.tiles"
          :key="tileKey(tile)"
          class="tfct-tile"
          :style="{
            left: `${tile.x}px`,
            top: `${tile.y}px`,
            width: `${tile.width}px`,
            height: `${tile.height}px`,
          }"
        >
          <img
            v-if="!failedKeys.has(tileKey(tile))"
            class="tfct-tile-img"
            :src="tileSrc(tile)"
            :alt="displayName"
            loading="lazy"
            decoding="async"
            draggable="false"
            @error="markTileFailed(tile)"
          />
          <div v-else class="tfct-tile-fallback" aria-hidden="true" v-html="ICONS.folder"></div>
          <span v-if="tile.isVideo" class="tfct-video-badge" aria-hidden="true">
            <span class="tfct-video-ico" v-html="ICONS.vidPlay"></span>
          </span>
        </div>
      </template>

      <div v-else class="tfct-empty-tile" aria-hidden="true">
        <span class="tfct-empty-ico" v-html="ICONS.folder"></span>
      </div>

      <div class="tfct-actions" @click.stop>
        <template v-if="isPending">
          <button type="button" class="tfct-act-btn is-busy" :class="{ purge: isPurging }" disabled>
            <span class="tfct-spinner" :class="{ danger: isPurging }" aria-hidden="true"></span>
            <span>{{ isPurging ? '删除中…' : '还原中…' }}</span>
          </button>
        </template>
        <template v-else>
          <button
            type="button"
            class="tfct-act-btn restore"
            data-tip="还原文件夹"
            aria-label="还原文件夹"
            :disabled="actionsDisabled"
            @click="emit('restore', item)"
            v-html="ICONS.restore"
          ></button>
          <button
            type="button"
            class="tfct-act-btn purge"
            data-tip="彻底删除文件夹"
            aria-label="彻底删除文件夹"
            :disabled="actionsDisabled"
            @click="emit('purge', item)"
            v-html="ICONS.trash"
          ></button>
        </template>
      </div>
    </div>

    <div class="tfct-caption">
      <div class="tfct-title-row">
        <span class="tfct-source-badge" :class="`tone-${badgeTone}`">{{ badgeLabel }}</span>
        <span class="tfct-name">{{ displayName }}</span>
      </div>
      <div class="tfct-meta-row">
        <span>{{ metaPrefixText }}</span>
        <span class="tfct-meta-dot" aria-hidden="true">·</span>
        <span class="tfct-remain" :class="{ urgent: remainingUrgent }">{{ remainingText }}</span>
      </div>
    </div>
  </article>
</template>

<style scoped>
.tfct-card {
  position: relative;
  display: inline-flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 7px;
  padding: 0;
  border: none;
  box-shadow: none;
  backdrop-filter: none;
  background: var(--surface-transparent);
  cursor: pointer;
  outline: none;
  user-select: none;
  vertical-align: bottom;
  transition: opacity 0.16s ease;
}

.tfct-card.is-pending {
  cursor: default;
  opacity: 0.9;
}

.tfct-media {
  position: relative;
  flex-shrink: 0;
  background: var(--surface-transparent);
  transition: transform 0.2s cubic-bezier(0.22, 1, 0.36, 1);
}

.tfct-card:not(.is-pending):hover .tfct-media {
  transform: translateY(-2px);
}

.tfct-card:focus-visible .tfct-tile {
  border-color: var(--accent-border);
}

.tfct-card:focus-visible .tfct-name {
  color: var(--accent);
}

.tfct-tile {
  position: absolute;
  border-radius: 6px;
  overflow: hidden;
  background: var(--bg-surface-subtle);
  border: 1px solid var(--border-subtle);
  box-shadow: var(--shadow-sm);
  transition: border-color 0.18s ease, box-shadow 0.2s ease;
}

.tfct-card:not(.is-pending):hover .tfct-tile {
  border-color: color-mix(in srgb, var(--accent) 34%, var(--border-strong));
  box-shadow: var(--shadow-card);
}

.tfct-tile-img {
  width: 100%;
  height: 100%;
  object-fit: contain;
  display: block;
  pointer-events: none;
}

.tfct-tile-fallback {
  width: 100%;
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--text-muted);
}

.tfct-tile-fallback :deep(svg) {
  width: 20px;
  height: 20px;
}

.tfct-video-badge {
  position: absolute;
  right: 4px;
  bottom: 4px;
  width: 17px;
  height: 17px;
  border-radius: 999px;
  background: var(--media-scrim);
  color: var(--media-fg);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  pointer-events: none;
}

.tfct-video-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  transform: translateX(0.5px);
}

.tfct-video-ico :deep(svg) {
  width: 9px;
  height: 9px;
}

.tfct-empty-tile {
  width: 100%;
  height: 100%;
  border-radius: 8px;
  background: var(--bg-surface-subtle);
  border: 1px dashed var(--border-subtle);
  color: var(--text-muted);
  display: flex;
  align-items: center;
  justify-content: center;
  transition: border-color 0.18s ease, color 0.18s ease;
}

.tfct-card:not(.is-pending):hover .tfct-empty-tile {
  border-color: var(--accent-border);
  color: var(--text-secondary);
}

.tfct-empty-ico :deep(svg) {
  width: 24px;
  height: 24px;
}

.tfct-actions {
  position: absolute;
  right: 6px;
  top: 6px;
  z-index: 6;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  opacity: 0;
  transform: translateY(-2px);
  transition: opacity 0.16s ease, transform 0.16s ease;
}

.tfct-card:hover .tfct-actions,
.tfct-card:focus-within .tfct-actions,
.tfct-card.is-pending .tfct-actions {
  opacity: 1;
  transform: translateY(0);
}

.tfct-act-btn {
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

.tfct-act-btn :deep(svg) {
  width: 13px;
  height: 13px;
}

.tfct-act-btn.restore:hover:not(:disabled) {
  background: var(--accent);
  color: var(--text-on-accent);
}

.tfct-act-btn.purge:hover:not(:disabled) {
  background: var(--status-danger);
  color: var(--media-fg);
}

.tfct-act-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.tfct-act-btn.is-busy {
  width: auto;
  padding: 0 8px;
  gap: 5px;
  font-size: 10.5px;
  font-weight: 600;
  white-space: nowrap;
  opacity: 1;
  cursor: default;
}

@keyframes tfctSpin {
  to {
    transform: rotate(360deg);
  }
}

.tfct-spinner {
  width: 11px;
  height: 11px;
  border-radius: 50%;
  border: 1.8px solid var(--media-track);
  border-top-color: var(--accent);
  animation: tfctSpin 0.75s linear infinite;
  flex-shrink: 0;
}

.tfct-spinner.danger {
  border-top-color: var(--status-danger);
}

.tfct-caption {
  display: flex;
  flex-direction: column;
  gap: 2px;
  width: 100%;
  min-width: 0;
  background: var(--surface-transparent);
}

.tfct-title-row {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  width: 100%;
}

.tfct-source-badge {
  padding: 1px 5px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 600;
  line-height: 1.25;
  flex-shrink: 0;
  white-space: nowrap;
  background: var(--accent-soft);
  color: var(--accent);
}

.tfct-source-badge.tone-info {
  background: var(--status-info-bg);
  color: var(--status-info);
}

.tfct-source-badge.tone-warning {
  background: var(--status-warning-bg);
  color: var(--status-warning);
}

.tfct-source-badge.tone-danger {
  background: var(--status-danger-bg);
  color: var(--status-danger);
}

.tfct-source-badge.tone-purple {
  background: var(--status-purple-bg);
  color: var(--status-purple);
}

.tfct-name {
  min-width: 0;
  flex: 1;
  font-size: 12.5px;
  font-weight: 500;
  line-height: 1.3;
  color: var(--text-primary);
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  transition: color 0.16s ease;
}

.tfct-card:not(.is-pending):hover .tfct-name {
  color: var(--accent);
}

.tfct-meta-row {
  display: flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
  font-size: 10.5px;
  line-height: 1.25;
  color: var(--text-muted);
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.tfct-meta-dot {
  opacity: 0.7;
}

.tfct-remain.urgent {
  color: var(--status-danger);
  font-weight: 600;
}
</style>
