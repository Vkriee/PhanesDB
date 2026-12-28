<script setup lang="ts">
import { computed, toRef } from 'vue'
import { avatarUrl, formatDuration, thumbUrl } from '../../api'
import { useDetailThumbStrip } from '../../composables/useDetailThumbStrip'
import { useWorkActionBus } from '../../composables/workActionBus'
import { ICONS } from '../../icons'
import type { WorkDetail, WorkItem } from '../../types'
import { isFavoritesHandle } from '../../utils/workUrls'

const OPAQUE_SEC_UID_RE = /^MS4wLjAB[A-Za-z0-9_-]{16,}$/

const props = defineProps<{
  detail: WorkDetail
  items: WorkItem[]
  currentIndex: number
  workFolderMode?: boolean
}>()

const emit = defineEmits<{
  (e: 'changeIndex', newIndex: number, mediaIdx?: number): void
  (e: 'selectCreator', creatorId: number, source: string): void
}>()

const workActions = useWorkActionBus()

const {
  stripScrollEl,
  totalStripWidth,
  canScrollLeft,
  canScrollRight,
  visibleStripEntries,
  scrollStripBy,
  shouldLoadStripImg,
  onStripImgLoad,
  scrollActiveThumbIntoStrip,
  onStripScroll,
  onStripWheel,
} = useDetailThumbStrip({
  items: toRef(props, 'items'),
  currentIndex: toRef(props, 'currentIndex'),
})

const stripCreatorLabel = computed(() => {
  const d = props.detail
  const display = String(d.creator_display_name || d.author_name || '').trim()
  const handle = String(d.creator_handle || '').trim().replace(/^@+/, '')
  const isOpaque = Boolean(handle && OPAQUE_SEC_UID_RE.test(handle))
  const hideHandle = !handle || isFavoritesHandle(handle) || isOpaque
  if (display) return hideHandle ? display : `${display} (@${handle})`
  if (isOpaque) return `${handle.slice(0, 12)}…`
  return handle ? `@${handle}` : ''
})

defineExpose({ scrollActiveThumbIntoStrip })
</script>

<template>
  <div class="strip-section">
    <div class="strip-head">
      <div class="sh-left">
        <img
          class="sh-ava"
          :src="avatarUrl(detail.creator_id, detail.source)"
          @click="emit('selectCreator', detail.creator_id, detail.source)"
        />
        <span
          class="sh-name"
          @click="emit('selectCreator', detail.creator_id, detail.source)"
        >
          {{ stripCreatorLabel }}
        </span>
        <button
          type="button"
          class="sh-pill"
          data-tip="进入画师本地文件夹"
          @click="emit('selectCreator', detail.creator_id, detail.source)"
        >
          主页
        </button>
      </div>
    </div>

    <div class="thumb-strip-wrap">
      <button
        type="button"
        class="strip-nav-btn prev"
        :disabled="!canScrollLeft"
        data-tip="向左滚动"
        aria-label="向左滚动缩略图"
        @click.stop="scrollStripBy(-1)"
      >
        ‹
      </button>

      <div
        ref="stripScrollEl"
        class="thumb-strip-scroll"
        @scroll.passive="onStripScroll"
        @wheel="onStripWheel"
      >
        <div class="thumb-strip-track" :style="{ width: `${totalStripWidth}px` }">
          <div
            v-for="entry in visibleStripEntries"
            :key="`${entry.item.source}:${entry.item.id}:${entry.item.media_index ?? 0}`"
            class="ts-card"
            :class="{ current: entry.idx === currentIndex }"
            :style="{ transform: `translateX(${entry.left}px)`, width: `${entry.width}px` }"
            @click="emit('changeIndex', entry.idx, entry.item.media_index ?? 0)"
          >
            <img
              v-if="shouldLoadStripImg(entry.item)"
              :src="thumbUrl(entry.item.id, entry.item.media_index ?? 0, 420, entry.item.source)"
              decoding="async"
              @load="onStripImgLoad($event, entry.item)"
            />
            <div v-else class="ts-placeholder"></div>
            <div v-if="entry.idx === currentIndex" class="ts-now">正在查看</div>
            <div v-else-if="entry.item.has_video" class="media-badge">
              ▶ {{ formatDuration(entry.item.cover_duration_ms) }}
            </div>
            <div v-else-if="!workFolderMode && entry.item.media_count > 1" class="media-badge">
              ▣ {{ entry.item.media_count }}
            </div>
            <button
              v-if="!workFolderMode"
              type="button"
              class="heart-btn"
              :class="{ liked: entry.item.is_favorite }"
              :data-tip="entry.item.is_favorite ? '取消收藏' : '收藏'"
              @click.stop="workActions.toggleFavorite(entry.item)"
              v-html="entry.item.is_favorite ? ICONS.heartFill : ICONS.heartOutline"
            ></button>
          </div>
        </div>
      </div>

      <button
        type="button"
        class="strip-nav-btn next"
        :disabled="!canScrollRight"
        data-tip="向右滚动"
        aria-label="向右滚动缩略图"
        @click.stop="scrollStripBy(1)"
      >
        ›
      </button>
    </div>
  </div>
</template>

<style scoped>
.strip-section {
  margin-top: 10px;
  padding-top: 16px;
  border-top: 1px solid var(--border-subtle);
  display: flex;
  flex-direction: column;
  gap: 13px;
}
.strip-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
}
.sh-left {
  display: flex;
  align-items: center;
  gap: 12px;
}
.sh-ava {
  width: 44px;
  height: 44px;
  border-radius: 50%;
  object-fit: cover;
  cursor: pointer;
}
.sh-name {
  font-size: 17px;
  font-weight: 600;
  color: var(--text-primary);
  cursor: pointer;
}
.sh-name:hover {
  color: var(--accent);
}
.sh-pill {
  font-size: 14px;
  padding: 5px 14px;
  border-radius: 15px;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  color: var(--text-primary);
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease;
}
.sh-pill:hover {
  background: var(--bg-hover);
}

.thumb-strip-wrap {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  width: 100%;
}
.strip-nav-btn {
  width: 32px;
  height: 200px;
  flex-shrink: 0;
  border-radius: 8px;
  background: var(--surface-transparent);
  border: none;
  color: var(--text-primary);
  font-size: 24px;
  line-height: 1;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  user-select: none;
  transition: background 0.14s ease, color 0.14s ease, border-color 0.14s ease, opacity 0.14s ease, transform 0.12s ease;
}
.strip-nav-btn:hover:not(:disabled) {
  background: var(--detail-float-hover);
  border-color: var(--border-strong);
  color: var(--text-primary);
}
.strip-nav-btn:active:not(:disabled) {
  transform: scale(0.96);
}
.strip-nav-btn:disabled {
  opacity: 0.32;
  color: var(--text-muted);
  cursor: not-allowed;
}

.thumb-strip-scroll {
  flex: 1;
  min-width: 0;
  overflow-x: scroll;
  overflow-y: hidden;
  padding-bottom: 8px;
}
.thumb-strip-scroll::-webkit-scrollbar {
  height: 9px;
}
.thumb-strip-scroll::-webkit-scrollbar-track {
  background: var(--bg-surface-subtle);
  border-radius: 5px;
}
.thumb-strip-scroll::-webkit-scrollbar-thumb {
  background: var(--scrollbar-thumb);
  border-radius: 5px;
}
.thumb-strip-scroll::-webkit-scrollbar-thumb:hover {
  background: var(--scrollbar-thumb-hover);
}

.thumb-strip-track {
  position: relative;
  height: 200px;
  min-width: 100%;
}

.ts-card {
  position: absolute;
  top: 0;
  left: 0;
  height: 200px;
  border-radius: 8px;
  overflow: hidden;
  background: var(--bg-card);
  cursor: pointer;
  transition: box-shadow 0.14s ease;
}
.ts-card:hover {
  box-shadow: var(--shadow-card);
  outline: 1.5px solid var(--border-control);
  outline-offset: -1.5px;
}
.ts-card img {
  width: 100%;
  height: 100%;
  object-fit: contain;
  display: block;
}
.ts-placeholder {
  width: 100%;
  height: 100%;
  background: linear-gradient(
    90deg,
    var(--skeleton-base) 25%,
    var(--skeleton-highlight) 50%,
    var(--skeleton-base) 75%
  );
  background-size: 200% 100%;
}
.ts-card.current {
  outline: 2.5px solid var(--accent);
  outline-offset: -2.5px;
}
.ts-card.current img {
  opacity: 0.45;
}
.ts-now {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 14px;
  font-weight: 600;
  color: var(--media-fg);
  text-shadow: var(--shadow-media);
  pointer-events: none;
}
</style>
