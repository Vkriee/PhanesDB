<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { avatarUrl, formatNumber, thumbUrl } from '../../api'
import type { CreatorItem, WorkItem } from '../../types'
import { getPluginManifest } from '../../utils/pluginRegistry'

const props = withDefaults(
  defineProps<{
    source: string
    title: string
    subtitle?: string
    badgeText?: string
    creator?: CreatorItem | null
    selected?: boolean
    selectable?: boolean
    thumbHeight?: number
    emptyHint?: string
  }>(),
  {
    subtitle: '',
    badgeText: '',
    creator: null,
    selected: false,
    selectable: false,
    thumbHeight: 68,
    emptyHint: '',
  },
)

const emit = defineEmits<{
  (e: 'rowClick'): void
  (e: 'openCreator', creator: CreatorItem): void
}>()

const avatarBroken = ref(false)
watch(
  () => `${props.creator?.source || ''}:${props.creator?.id || 0}`,
  () => {
    avatarBroken.value = false
  },
)

const previews = computed<WorkItem[]>(() => props.creator?.preview_works || [])

const initialGlyph = computed(() => {
  const raw = (props.title || props.subtitle || '?').replace(/^@/, '').trim()
  return raw ? raw.slice(0, 1).toUpperCase() : '?'
})

const statsText = computed(() => {
  const c = props.creator
  if (!c || (c.work_count <= 0 && !c.folder_rel_path)) {
    return props.emptyHint || ''
  }
  if (getPluginManifest(props.source)?.work_as_folder) {
    return `${formatNumber(c.work_count)} 图集 · ${formatNumber(c.photo_count)} 页`
  }
  const parts = [`${formatNumber(c.work_count)} 作品`]
  if (c.photo_count > 0 || c.video_count > 0) {
    const mediaBits = [`${formatNumber(c.photo_count)} 图`]
    if (c.video_count > 0) mediaBits.push(`${formatNumber(c.video_count)} 视频`)
    parts.push(mediaBits.join(' / '))
  }
  return parts.join(' · ')
})

function thumbWidthPx(w: WorkItem): number {
  const h = props.thumbHeight
  const cw = Number(w.cover_width || 0)
  const ch = Number(w.cover_height || 0)
  const ratio = cw > 0 && ch > 0 ? cw / ch : 1
  const clamped = Math.max(0.56, Math.min(2.05, ratio))
  return Math.round(h * clamped)
}

function onPrimaryClick() {
  const selectedText = window.getSelection()?.toString().trim()
  if (selectedText) return
  if (props.selectable) {
    emit('rowClick')
    return
  }
  if (props.creator) {
    emit('openCreator', props.creator)
    return
  }
  emit('rowClick')
}

function onThumbClick() {
  if (props.creator) {
    emit('openCreator', props.creator)
  } else {
    emit('rowClick')
  }
}
</script>

<template>
  <div
    class="tg-row"
    :class="{
      selectable,
      selected: selectable && selected,
      unselected: selectable && !selected,
      clickable: selectable || Boolean(creator),
    }"
    @click="onPrimaryClick"
  >
    <!-- 左侧信息列 -->
    <div class="tg-info">
      <slot name="leading"></slot>

      <div class="tg-avatar-wrap" :class="{ muted: !creator }">
        <img
          v-if="creator && !avatarBroken"
          class="tg-avatar"
          :src="avatarUrl(creator.id, creator.source)"
          loading="lazy"
          decoding="async"
          @error="avatarBroken = true"
        />
        <span v-else class="tg-avatar-fallback">{{ initialGlyph }}</span>
      </div>

      <div class="tg-meta">
        <div class="tg-name-line">
          <span class="tg-title" :title="title">{{ title }}</span>
          <span v-if="badgeText" class="tg-badge">{{ badgeText }}</span>
        </div>
        <div class="tg-sub-line">
          <span v-if="subtitle" class="tg-sub" :title="subtitle">{{ subtitle }}</span>
          <span v-if="subtitle && statsText" class="tg-dot">·</span>
          <span v-if="statsText" class="tg-stats">{{ statsText }}</span>
        </div>
      </div>
    </div>

    <!-- 右侧等高缩略图横排条 -->
    <div class="tg-thumbs" :style="{ height: `${thumbHeight}px` }">
      <div
        v-for="w in previews"
        :key="`${w.source}:${w.id}`"
        class="tg-thumb-item"
        :style="{ width: `${thumbWidthPx(w)}px`, height: `${thumbHeight}px` }"
        @click.stop="onThumbClick"
      >
        <img
          class="tg-thumb-img"
          :src="thumbUrl(w.id, 0, thumbHeight > 80 ? 360 : 240, w.source)"
          loading="lazy"
          decoding="async"
          :alt="w.work_id"
        />
        <span v-if="w.has_video" class="tg-media-dot">▶</span>
        <span v-else-if="w.media_count > 1" class="tg-media-dot">
          {{ w.media_count }}<template v-if="w.has_audio"> · ♪</template>
        </span>
        <span v-else-if="w.has_audio" class="tg-media-dot">♪</span>
      </div>
    </div>

    <!-- 最右侧操作槽 -->
    <div v-if="$slots.actions" class="tg-actions" @click.stop>
      <slot name="actions"></slot>
    </div>
  </div>
</template>

<style scoped>
.tg-row {
  position: relative;
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border-subtle);
  transition: background-color 0.14s ease, opacity 0.14s ease, border-color 0.14s ease;
  content-visibility: auto;
  contain-intrinsic-size: auto 86px;
}
.tg-row:last-child {
  border-bottom: none;
}
.tg-row.clickable {
  cursor: pointer;
}
.tg-row:hover {
  background: var(--bg-hover);
}
.tg-row.selectable.selected {
  background: color-mix(in srgb, var(--accent) 6%, transparent);
}
.tg-row.selectable.selected:hover {
  background: color-mix(in srgb, var(--accent) 11%, transparent);
}
.tg-row.selectable.selected::before {
  content: '';
  position: absolute;
  left: 0;
  top: 6px;
  bottom: 6px;
  width: 2.5px;
  border-radius: 0 2px 2px 0;
  background: var(--accent);
}
.tg-row.selectable.unselected {
  opacity: 0.68;
}
.tg-row.selectable.unselected:hover {
  opacity: 0.92;
}

.tg-info {
  flex: 0 0 250px;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 10px;
}

.tg-avatar-wrap {
  width: 36px;
  height: 36px;
  border-radius: 50%;
  overflow: hidden;
  flex-shrink: 0;
  background: var(--bg-elevated);
  border: 1px solid var(--border-strong);
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.tg-avatar-wrap.muted {
  border-color: var(--border-subtle);
  background: var(--bg-input);
}

.tg-avatar {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.tg-avatar-fallback {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-muted);
  user-select: none;
}

.tg-meta {
  min-width: 0;
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.tg-name-line {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.tg-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.tg-badge {
  flex-shrink: 0;
  font-size: 10.5px;
  padding: 0 6px;
  height: 17px;
  line-height: 17px;
  border-radius: 999px;
  background: var(--bg-input);
  border: 1px solid var(--border-subtle);
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}

.tg-sub-line {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  font-size: 11.5px;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
}

.tg-sub {
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 130px;
}

.tg-dot {
  opacity: 0.55;
  flex-shrink: 0;
}

.tg-stats {
  overflow: hidden;
  text-overflow: ellipsis;
  font-variant-numeric: tabular-nums;
}

.tg-thumbs {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 6px;
  overflow: hidden;
}

.tg-thumb-item {
  position: relative;
  flex-shrink: 0;
  border-radius: 6px;
  overflow: hidden;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  cursor: pointer;
  transition: transform 0.16s cubic-bezier(0.16, 1, 0.3, 1), border-color 0.14s ease;
}
.tg-thumb-item:hover {
  transform: translateY(-1.5px);
  border-color: var(--border-strong);
}

.tg-thumb-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.tg-media-dot {
  position: absolute;
  right: 4px;
  bottom: 4px;
  font-size: 9.5px;
  line-height: 1;
  padding: 2px 4px;
  border-radius: 4px;
  background: var(--media-scrim);
  color: var(--media-fg);
  font-variant-numeric: tabular-nums;
  pointer-events: none;
}

.tg-actions {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

@media (max-width: 720px) {
  .tg-info {
    flex: 0 0 180px;
  }
}
</style>
