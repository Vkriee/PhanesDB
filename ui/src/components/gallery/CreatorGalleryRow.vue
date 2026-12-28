<script setup lang="ts">
import { onBeforeUnmount, shallowRef } from 'vue'
import {
  avatarUrl,
  formatDuration,
  formatNumber,
  formatRelativeSync,
  formatRelativeUpdate,
  thumbUrl,
} from '../../api'
import { ICONS } from '../../icons'
import type { CreatorItem, WorkItem } from '../../types'
import { formatDouyinSecUid } from '../../utils/targetExtractor'
import { getPluginBadgeLabel, getPluginBadgeTone } from '../../utils/pluginRegistry'
import { openFolderContextMenu } from '../../composables/useFolderDelete'
import { isDouyinFavoritesCreator } from '../../utils/workUrls'
import FolderRoleBadgeBar from '../artist/FolderRoleBadgeBar.vue'

defineProps<{
  creator: CreatorItem
  bouncingIds: Set<number>
  sortBy?: string
}>()

const emit = defineEmits<{
  (e: 'openCreator'): void
  (e: 'openPreview', work: WorkItem, fallbackIdx: number): void
  (e: 'heartClick', work: WorkItem): void
  (e: 'cardHover', ev: MouseEvent, work: WorkItem): void
  (e: 'cardLeave'): void
}>()

function creatorHandleText(c: CreatorItem): string {
  if (c.source === 'ehentai') return ''
  if (c.source === 'douyin') {
    if (isDouyinFavoritesCreator(c)) return ''
    return formatDouyinSecUid(c.handle)
  }
  return c.handle ? `@${c.handle}` : ''
}

function creatorTimeTimestamp(c: CreatorItem, sortBy?: string): number {
  if (sortBy === 'published_desc') return c.latest_published_at || 0
  if (sortBy === 'crawled_desc') return c.latest_crawled_at || c.latest_updated_at || 0
  return c.latest_updated_at || c.latest_crawled_at || c.latest_published_at || 0
}

function workCaption(w: WorkItem): string {
  if (w.title) return w.title
  if (w.content_text) return w.content_text.split('\n')[0]
  return `${w.work_id}`
}

const THUMB_RETRY_DELAYS_MS = [1500, 4000] as const
const failedThumbs = shallowRef<Set<string>>(new Set())
const thumbRetryCounts = shallowRef<Record<string, number>>({})
const thumbRetryTimers = new Map<string, ReturnType<typeof setTimeout>>()

function thumbKey(w: WorkItem): string {
  return `${w.source}:${w.id}`
}

function workThumbSrc(w: WorkItem): string {
  const base = thumbUrl(w.id, 0, 420, w.source)
  const retry = thumbRetryCounts.value[thumbKey(w)] ?? 0
  return retry > 0 ? `${base}&_r=${retry}` : base
}

function onWorkThumbLoad(w: WorkItem): void {
  const key = thumbKey(w)
  const timer = thumbRetryTimers.get(key)
  if (timer !== undefined) {
    clearTimeout(timer)
    thumbRetryTimers.delete(key)
  }
  if (failedThumbs.value.has(key)) {
    const next = new Set(failedThumbs.value)
    next.delete(key)
    failedThumbs.value = next
  }
}

function onWorkThumbError(w: WorkItem): void {
  const key = thumbKey(w)
  if (!failedThumbs.value.has(key)) {
    const next = new Set(failedThumbs.value)
    next.add(key)
    failedThumbs.value = next
  }
  const attempt = thumbRetryCounts.value[key] ?? 0
  if (attempt >= THUMB_RETRY_DELAYS_MS.length || thumbRetryTimers.has(key)) return
  thumbRetryTimers.set(
    key,
    setTimeout(() => {
      thumbRetryTimers.delete(key)
      thumbRetryCounts.value = { ...thumbRetryCounts.value, [key]: attempt + 1 }
      if (failedThumbs.value.has(key)) {
        const next = new Set(failedThumbs.value)
        next.delete(key)
        failedThumbs.value = next
      }
    }, THUMB_RETRY_DELAYS_MS[attempt]),
  )
}

onBeforeUnmount(() => {
  for (const timer of thumbRetryTimers.values()) clearTimeout(timer)
  thumbRetryTimers.clear()
})

function onRowClick() {
  const selectedText = window.getSelection()?.toString().trim()
  if (selectedText) return
  emit('openCreator')
}
</script>

<template>
  <div
    class="creator-row"
    @click="onRowClick"
    @contextmenu="openFolderContextMenu($event, { source: creator.source, creatorId: creator.id, displayName: creator.display_name || creator.handle, fullFolderPath: creator.full_folder_path || creator.folder_rel_path })"
  >
    <!-- 左 33% 创作者名片 -->
    <div class="creator-info">
      <img
        class="avatar"
        :src="avatarUrl(creator.id, creator.source)"
        loading="lazy"
        decoding="async"
        @click.stop="emit('openCreator')"
        @error="($event.target as HTMLImageElement).style.opacity = '0.25'"
      />
      <div class="c-meta">
        <div class="c-name-line">
          <span class="c-name" @click.stop="emit('openCreator')">
            {{ creator.display_name || creator.handle }}
          </span>
          <span v-if="creatorHandleText(creator)" class="c-handle">
            {{ creatorHandleText(creator) }}
          </span>
          <span class="site-pill" :class="`tone-${getPluginBadgeTone(creator.source)}`">
            {{ getPluginBadgeLabel(creator.source) }}
          </span>
          <FolderRoleBadgeBar
            :folder-role="creator.folder_role"
            :folder-role-label="creator.folder_role_label"
            compact
            :show-link-button="false"
          />
        </div>

        <!-- 仅当存在真实个人简介时展示 -->
        <div v-if="creator.bio" class="c-bio selectable-text">
          {{ creator.bio }}
        </div>

        <div class="c-stats">
          <template v-if="creator.source === 'ehentai'">
            {{ formatNumber(creator.work_count) }} 本图集 ({{ formatNumber(creator.photo_count) }} 页)
          </template>
          <template v-else>
            {{ formatNumber(creator.work_count) }} 条作品 ({{ formatNumber(creator.photo_count) }} 图
            <template v-if="creator.video_count > 0"> / {{ formatNumber(creator.video_count) }} 视频</template>)
          </template>
          <template v-if="creatorTimeTimestamp(creator, sortBy) > 0">
            · {{ formatRelativeUpdate(creatorTimeTimestamp(creator, sortBy)) }}
          </template>
          <template v-else-if="creator.updated_at > 0">
            · {{ formatRelativeSync(creator.updated_at) }}
          </template>
        </div>
      </div>
    </div>

    <!-- 右 67% 创作者作品预览（单击进入该画师全部图片列表大图模式） -->
    <div class="creator-works">
      <div
        v-for="(w, wIdx) in creator.preview_works || []"
        :key="`${w.source}:${w.id}`"
        class="work-card"
        @click.stop="emit('openPreview', w, wIdx)"
        @mouseenter="emit('cardHover', $event, w)"
        @mouseleave="emit('cardLeave')"
      >
        <div class="work-thumb-wrap">
          <img
            v-if="!failedThumbs.has(thumbKey(w))"
            class="work-thumb"
            :src="workThumbSrc(w)"
            loading="lazy"
            decoding="async"
            :alt="w.work_id"
            @load="onWorkThumbLoad(w)"
            @error="onWorkThumbError(w)"
          />
          <div v-if="w.series_id" class="media-badge series-badge" :data-tip="w.series_title">
            <span>系列 · {{ w.series_work_count || 0 }} 话</span>
            <span v-if="w.media_count > 0">/ {{ w.media_count }} 页</span>
          </div>
          <div v-else-if="w.has_video" class="media-badge">
            <span>▶</span>
            <span>{{ formatDuration(w.cover_duration_ms) }}</span>
          </div>
          <div v-else-if="w.media_count > 1" class="media-badge">
            <span>▣</span>
            <span>{{ w.media_count }}</span>
            <span v-if="w.has_audio">· ♪</span>
          </div>
          <div v-else-if="w.has_audio" class="media-badge">
            <span>♪</span>
          </div>

          <button
            type="button"
            class="heart-btn"
            :class="{
              liked: w.is_favorite,
              bouncing: bouncingIds.has(w.id),
            }"
            :data-tip="w.is_favorite ? '取消整条推文收藏' : '收藏整条推文'"
            @click.stop="emit('heartClick', w)"
            v-html="w.is_favorite ? ICONS.heartFill : ICONS.heartOutline"
          ></button>
        </div>
        <div class="work-caption" :data-tip="workCaption(w)">{{ workCaption(w) }}</div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.creator-row {
  display: flex;
  padding: 17px 10px;
  margin: 0 -10px;
  border-radius: 8px;
  border-bottom: 1px solid var(--border-subtle);
  gap: 24px;
  align-items: flex-start;
  cursor: pointer;
  transition: background-color 0.16s ease;
  content-visibility: auto;
  contain-intrinsic-size: auto 210px;
}
.creator-row:hover {
  background: var(--bg-surface-subtle);
}
.creator-row:first-child {
  padding-top: 8px;
}

.creator-info {
  width: 33%;
  flex-shrink: 0;
  display: flex;
  gap: 14px;
  padding-right: 8px;
}

.avatar {
  width: 58px;
  height: 58px;
  border-radius: 50%;
  object-fit: cover;
  background: var(--bg-elevated);
  border: 2px solid var(--border-strong);
  flex-shrink: 0;
  cursor: pointer;
  transition: transform 0.16s ease, border-color 0.16s ease;
}
.avatar:hover {
  transform: scale(1.05);
  border-color: var(--accent);
}

.c-meta {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}
.c-name-line {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.c-name {
  font-size: 15.5px;
  font-weight: 600;
  color: var(--text-primary);
  cursor: pointer;
}
.c-name:hover {
  color: var(--accent);
}
.c-handle {
  font-size: 12px;
  color: var(--text-muted);
}
.site-pill {
  font-size: 10.5px;
  padding: 1px 7px;
  border-radius: 4px;
  background: var(--accent-soft);
  color: var(--accent);
  border: 1px solid var(--accent-border);
  font-weight: 600;
}
.site-pill.tone-info {
  background: var(--status-info-bg);
  color: var(--status-info);
  border-color: var(--status-info-border);
}
.site-pill.tone-warning {
  background: var(--status-warning-bg);
  color: var(--status-warning);
  border-color: var(--status-warning-border);
}
.site-pill.tone-danger {
  background: var(--status-danger-bg);
  color: var(--status-danger);
  border-color: var(--status-danger-border);
}
.site-pill.tone-purple {
  background: var(--status-purple-bg);
  color: var(--status-purple);
  border-color: var(--status-purple-border);
}
.group-type-pill {
  font-size: 10.5px;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--status-purple-bg);
  color: var(--status-purple);
  border: 1px solid var(--status-purple-border);
}
.c-bio {
  font-size: 12.5px;
  color: var(--text-secondary);
  line-height: 1.48;
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
  word-break: break-word;
}
.c-stats {
  font-size: 11.5px;
  color: var(--text-muted);
}

.creator-works {
  width: 67%;
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 14px;
}
.work-card {
  display: flex;
  flex-direction: column;
  gap: 7px;
  position: relative;
  cursor: pointer;
}
.work-thumb-wrap {
  width: 100%;
  aspect-ratio: 1 / 1;
  border-radius: 10px;
  overflow: hidden;
  position: relative;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  transition: transform 0.18s cubic-bezier(0.16, 1, 0.3, 1), box-shadow 0.18s ease, border-color 0.15s ease;
}
.work-card:hover .work-thumb-wrap {
  transform: translateY(-3px) scale(1.02);
  border-color: var(--border-strong);
  box-shadow: var(--shadow-card);
  z-index: 4;
}
.work-thumb {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.work-caption {
  font-size: 12px;
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  padding: 0 2px;
}
</style>
