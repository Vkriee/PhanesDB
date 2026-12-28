<script setup lang="ts">
import { avatarUrl, formatNumber } from '../../api'
import { ICONS } from '../../icons'
import type { SearchSuggestionsResponse } from '../../types'
import { isFavoritesHandle } from '../../utils/workUrls'

type SuggestCreator = SearchSuggestionsResponse['creators'][number]
const OPAQUE_SEC_UID_RE = /^MS4wLjAB[A-Za-z0-9_-]{16,}$/

function isOpaqueHandle(raw?: string | null): boolean {
  const h = String(raw || '').trim().replace(/^@+/, '')
  return Boolean(h && OPAQUE_SEC_UID_RE.test(h))
}

function creatorPrimaryLabel(c: SuggestCreator): string {
  const name = String(c.display_name || '').trim()
  if (name) return name
  const handle = String(c.handle || '').trim().replace(/^@+/, '')
  return isOpaqueHandle(handle) ? `${handle.slice(0, 12)}…` : handle
}

function showCreatorHandle(c: SuggestCreator): boolean {
  const handle = String(c.handle || '').trim().replace(/^@+/, '')
  return Boolean(handle && !isFavoritesHandle(handle) && !isOpaqueHandle(handle))
}

defineProps<{
  searchQuery: string
  suggestions: SearchSuggestionsResponse
  activeSuggestIdx: number
}>()

const emit = defineEmits<{
  (e: 'update:activeSuggestIdx', idx: number): void
  (e: 'submitToken', token: string, mediaType?: 'all' | 'image' | 'video'): void
  (e: 'selectCreator', creator: SearchSuggestionsResponse['creators'][number]): void
}>()
</script>

<template>
  <div class="search-suggest-pop" @mousedown.stop>
    <div class="ss-quick-row">
      <button
        type="button"
        class="ss-main-act"
        @click="emit('submitToken', searchQuery.trim(), 'all')"
      >
        <span v-html="ICONS.search"></span>
        <span>搜索 “{{ searchQuery.trim() }}”</span>
      </button>
      <button
        type="button"
        class="ss-type-chip"
        data-tip="仅搜索图片"
        @click="emit('submitToken', searchQuery.trim(), 'image')"
      >
        仅图片
      </button>
      <button
        type="button"
        class="ss-type-chip"
        data-tip="仅搜索视频"
        @click="emit('submitToken', searchQuery.trim(), 'video')"
      >
        仅视频
      </button>
    </div>

    <template v-if="suggestions.creators.length > 0">
      <div class="ss-sec-title">作者 / 画师</div>
      <div
        v-for="(c, cIdx) in suggestions.creators"
        :key="`${c.source}:${c.id}:${c.handle}`"
        class="ss-item"
        :class="{ 'is-active': activeSuggestIdx === cIdx }"
        :data-tip="c.has_folder ? '点击进入画师本地文件夹' : '无本地文件夹，点击查看该作者全部作品'"
        @mouseenter="emit('update:activeSuggestIdx', cIdx)"
        @click="emit('selectCreator', c)"
      >
        <img
          v-if="c.id > 0"
          class="ss-ava"
          :src="avatarUrl(c.id, c.source)"
          loading="lazy"
        />
        <span v-else class="ss-ava ss-ava-fallback">@</span>
        <div class="ss-item-main">
          <span class="ss-primary">{{ creatorPrimaryLabel(c) }}</span>
          <span v-if="showCreatorHandle(c)" class="ss-secondary">@{{ c.handle }}</span>
        </div>
        <span class="ss-count">
          {{ formatNumber(c.photo_count) }} 图
          <template v-if="c.video_count > 0"> · {{ formatNumber(c.video_count) }} 视频</template>
        </span>
        <span
          v-if="c.has_folder"
          class="ss-folder-flag"
          v-html="ICONS.folder"
        ></span>
      </div>
    </template>

    <template v-if="suggestions.tags.length > 0">
      <div class="ss-sec-title">标签</div>
      <button
        v-for="(tg, tIdx) in suggestions.tags"
        :key="tg.name"
        type="button"
        class="ss-item ss-btn"
        :class="{ 'is-active': activeSuggestIdx === suggestions.creators.length + tIdx }"
        @mouseenter="emit('update:activeSuggestIdx', suggestions.creators.length + tIdx)"
        @click="emit('submitToken', tg.name)"
      >
        <span class="ss-hash">#{{ tg.name }}</span>
        <span v-if="tg.translated_name" class="ss-secondary">{{ tg.translated_name }}</span>
        <span class="ss-count" style="margin-left: auto">{{ formatNumber(tg.work_count) }} 项</span>
      </button>
    </template>
  </div>
</template>

<style scoped>
/* 即时模糊搜索联想弹窗 */
.search-suggest-pop {
  position: absolute;
  left: 0;
  right: 0;
  top: calc(100% + 6px);
  background: var(--bg-menu);
  backdrop-filter: blur(22px) saturate(140%);
  border: 1px solid var(--border-menu);
  border-radius: 7px;
  padding: 6px;
  box-shadow: var(--shadow-menu);
  display: flex;
  flex-direction: column;
  gap: 3px;
  z-index: 500;
  cursor: default;
}
.ss-quick-row {
  display: flex;
  align-items: center;
  gap: 5px;
}
.ss-main-act {
  flex: 1;
  min-width: 0;
  height: 31px;
  padding: 0 10px;
  border-radius: 5px;
  border: none;
  background: var(--bg-hover);
  color: var(--text-primary);
  font-size: 12.5px;
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  text-align: left;
}
.ss-main-act span:last-child {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ss-main-act:hover {
  background: var(--bg-active);
}
.ss-type-chip {
  height: 31px;
  padding: 0 9px;
  border-radius: 5px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  color: var(--text-secondary);
  font-size: 11.5px;
  cursor: pointer;
  flex-shrink: 0;
}
.ss-type-chip:hover {
  background: var(--bg-active);
  color: var(--text-primary);
}
.ss-sec-title {
  font-size: 11px;
  color: var(--text-muted);
  padding: 5px 8px 2px 8px;
}
.ss-item {
  height: 34px;
  padding: 0 9px;
  border-radius: 5px;
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  color: var(--text-primary);
  font-size: 12.5px;
  border: none;
  background: transparent;
  width: 100%;
  text-align: left;
}
.ss-item:hover,
.ss-item.is-active {
  background: var(--bg-hover);
}
.ss-ava {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  object-fit: cover;
  background: var(--bg-hover);
  flex-shrink: 0;
}
.ss-item-main {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex: 1;
}
.ss-primary {
  font-weight: 500;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.ss-secondary {
  color: var(--text-muted);
  font-size: 11.5px;
  white-space: nowrap;
}
.ss-hash {
  color: var(--text-link);
  font-weight: 500;
}
.ss-count {
  font-size: 11px;
  color: var(--text-muted);
  flex-shrink: 0;
}
.ss-ava-fallback {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
}
.ss-folder-flag {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--text-link);
  flex-shrink: 0;
}
</style>
