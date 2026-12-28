<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, triggerRef, watch } from 'vue'
import { api, formatNumber } from '../api'
import { addLocalFolder, pickLocalFolder } from '../api/localFolders'
import { useWorkActionBus } from '../composables/workActionBus'
import { ICONS } from '../icons'
import type { CreatorItem, FavoriteSyncEvent, GallerySortBy, GalleryViewCache, SummaryCounts, WorkItem } from '../types'
import { getLocalFolderSourceKey, getSourceMeta } from '../utils/pluginRegistry'
import FluentSelect from './FluentSelect.vue'
import CreatorGalleryRow from './gallery/CreatorGalleryRow.vue'
import GridHoverPreview, { hasHoverPreviewContent, type HoverAnchorRect } from './grid/GridHoverPreview.vue'

const props = defineProps<{
  summary: SummaryCounts
  sortBy: GallerySortBy
  enableTooltips: boolean
  refreshTick: number
  cachedState?: GalleryViewCache | null
  favoriteSync?: FavoriteSyncEvent | null
}>()

const emit = defineEmits<{
  (e: 'update:sortBy', val: GallerySortBy): void
  (e: 'update:cachedState', state: GalleryViewCache): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (
    e: 'openWorkInList',
    payload: {
      listTitle: string
      items: WorkItem[]
      index: number
      asyncLoadFull?: {
        creatorId: number
        source: string
        sortBy: string
        clickedId: number
      }
    },
  ): void
  (e: 'searchTag', tag: string): void
}>()

const workActions = useWorkActionBus()

const gallerySortOptions: Array<{ label: string; value: GallerySortBy }> = [
  { label: '按最近更新排序', value: 'published_desc' },
  { label: '按最近入库排序', value: 'crawled_desc' },
  { label: '按收录作品数排序', value: 'works_desc' },
  { label: '按画师名称 A-Z', value: 'name_asc' },
]

const INITIAL_GALLERY_PAGE = 20
const MORE_GALLERY_PAGE = 30

const creators = shallowRef<CreatorItem[]>([])
const total = ref(0)
const loading = ref(false)
const addingLocalFolder = ref(false)
const filterText = ref('')
const bouncingIds = ref<Set<number>>(new Set())

const localFolderLabel = computed(() => {
  const key = getLocalFolderSourceKey()
  return (key ? getSourceMeta(key)?.label : '') || '本地文件夹'
})

async function onAddLocalFolder() {
  if (addingLocalFolder.value) return
  addingLocalFolder.value = true
  try {
    const picked = await pickLocalFolder(undefined, `选择要添加到图库的${localFolderLabel.value}`)
    if (picked.cancelled || !picked.path) return
    await addLocalFolder(picked.path)
    await loadGallery(true)
    workActions.notify(`已添加${localFolderLabel.value}并完成扫描`)
  } catch (err: unknown) {
    workActions.notify(`添加${localFolderLabel.value}失败: ${err instanceof Error ? err.message : String(err)}`)
  } finally {
    addingLocalFolder.value = false
  }
}

const listScrollEl = ref<HTMLElement | null>(null)
const hoverWork = ref<WorkItem | null>(null)
const hoverAnchorRect = ref<HoverAnchorRect | null>(null)
let hoverTimer: ReturnType<typeof setTimeout> | null = null
let filterDebounceTimer: ReturnType<typeof setTimeout> | null = null
let currentScrollTop = 0
let scrollSaveRafId: number | null = null
let pendingRestoreScrollTop: number | null = null
let restoreScrollRafId: number | null = null
let restoreScrollGen = 0
let galleryLoadSeq = 0
let galleryAbortCtrl: AbortController | null = null
let pendingGalleryReset: { preserveCount: number; preserveScrollTop: number | null; silent: boolean } | null = null

function areCreatorListsEquivalent(prev: CreatorItem[], next: CreatorItem[]): boolean {
  if (prev.length !== next.length) return false
  for (let i = 0; i < prev.length; i++) {
    const a = prev[i]
    const b = next[i]
    if (
      a.id !== b.id ||
      a.source !== b.source ||
      a.handle !== b.handle ||
      a.display_name !== b.display_name ||
      a.work_count !== b.work_count ||
      a.media_count !== b.media_count ||
      a.photo_count !== b.photo_count ||
      a.video_count !== b.video_count ||
      a.total_bytes !== b.total_bytes ||
      a.updated_at !== b.updated_at ||
      (a.latest_published_at || 0) !== (b.latest_published_at || 0) ||
      (a.latest_crawled_at || 0) !== (b.latest_crawled_at || 0) ||
      (a.latest_updated_at || 0) !== (b.latest_updated_at || 0) ||
      a.avatar_url !== b.avatar_url ||
      a.avatar_rel_path !== b.avatar_rel_path ||
      Boolean(a.is_likes_folder) !== Boolean(b.is_likes_folder) ||
      Boolean(a.can_move_favorite) !== Boolean(b.can_move_favorite)
    ) {
      return false
    }
    const pa = Array.isArray(a.preview_works) ? a.preview_works : []
    const pb = Array.isArray(b.preview_works) ? b.preview_works : []
    if (pa.length !== pb.length) return false
    for (let j = 0; j < pa.length; j++) {
      const wa = pa[j]
      const wb = pb[j]
      if (
        wa.id !== wb.id ||
        wa.source !== wb.source ||
        wa.work_id !== wb.work_id ||
        wa.title !== wb.title ||
        wa.cover_rel_path !== wb.cover_rel_path ||
        wa.cover_type !== wb.cover_type ||
        wa.cover_width !== wb.cover_width ||
        wa.cover_height !== wb.cover_height ||
        wa.cover_duration_ms !== wb.cover_duration_ms ||
        wa.media_count !== wb.media_count ||
        Boolean(wa.has_video) !== Boolean(wb.has_video) ||
        Boolean(wa.is_favorite) !== Boolean(wb.is_favorite) ||
        (wa.rating_level || '') !== (wb.rating_level || '') ||
        (wa.series_id ?? 0) !== (wb.series_id ?? 0) ||
        (wa.series_title || '') !== (wb.series_title || '')
      ) {
        return false
      }
    }
  }
  return true
}

function emitCacheSnapshot() {
  emit('update:cachedState', {
    creators: creators.value,
    total: total.value,
    filterText: filterText.value,
    sortBy: props.sortBy,
    scrollTop: currentScrollTop,
    refreshTick: props.refreshTick,
  })
}

function cancelPendingRestore() {
  restoreScrollGen += 1
  if (restoreScrollRafId !== null) {
    cancelAnimationFrame(restoreScrollRafId)
    restoreScrollRafId = null
  }
  pendingRestoreScrollTop = null
}

function onUserScrollIntent() {
  if (pendingRestoreScrollTop !== null) {
    cancelPendingRestore()
    if (listScrollEl.value) {
      currentScrollTop = listScrollEl.value.scrollTop
    }
  }
}

function restoreScrollPosition(top: number) {
  const target = Math.max(0, top)
  currentScrollTop = target
  const gen = ++restoreScrollGen
  if (restoreScrollRafId !== null) {
    cancelAnimationFrame(restoreScrollRafId)
    restoreScrollRafId = null
  }
  pendingRestoreScrollTop = target > 0 ? target : null
  nextTick(() => {
    if (gen !== restoreScrollGen) return
    restoreScrollRafId = requestAnimationFrame(() => {
      restoreScrollRafId = null
      if (gen !== restoreScrollGen) return
      const el = listScrollEl.value
      if (!el) return
      const clamped = Math.min(target, Math.max(0, el.scrollHeight - el.clientHeight))
      el.scrollTop = clamped
      if (target <= 0) {
        pendingRestoreScrollTop = null
        return
      }
      restoreScrollRafId = requestAnimationFrame(() => {
        restoreScrollRafId = null
        if (gen !== restoreScrollGen) return
        const curEl = listScrollEl.value
        if (curEl && pendingRestoreScrollTop !== null) {
          const finalTarget = Math.min(pendingRestoreScrollTop, Math.max(0, curEl.scrollHeight - curEl.clientHeight))
          if (Math.abs(curEl.scrollTop - finalTarget) > 2) {
            curEl.scrollTop = finalTarget
          }
          currentScrollTop = curEl.scrollTop
        }
        pendingRestoreScrollTop = null
      })
    })
  })
}

function onFilterInput() {
  if (filterDebounceTimer) clearTimeout(filterDebounceTimer)
  filterDebounceTimer = setTimeout(() => {
    loadGallery(true)
  }, 180)
}

async function loadGallery(
  reset = true,
  preserveCount = 0,
  preserveScrollTop: number | null = null,
  silent = false,
) {
  const isSilent = reset && silent
  if (loading.value) {
    if (reset) {
      pendingGalleryReset = {
        preserveCount,
        preserveScrollTop,
        silent: pendingGalleryReset ? pendingGalleryReset.silent && isSilent : isSilent,
      }
    }
    return
  }
  if (reset && galleryAbortCtrl) {
    galleryAbortCtrl.abort()
    galleryAbortCtrl = null
  }
  const seq = ++galleryLoadSeq
  const ctrl = new AbortController()
  galleryAbortCtrl = ctrl
  if (!isSilent) {
    loading.value = true
  }
  try {
    if (reset) {
      const targetTotal = Math.max(INITIAL_GALLERY_PAGE, preserveCount || 0)
      const collected: CreatorItem[] = []
      const seen = new Set<string>()
      let totalCount = 0
      let rawOffset = 0
      while (true) {
        const pageLimit = Math.min(200, Math.max(INITIAL_GALLERY_PAGE, targetTotal - collected.length))
        const res = await api.gallery(
          {
            offset: rawOffset,
            limit: pageLimit,
            search: filterText.value.trim(),
            sort_by: props.sortBy,
          },
          ctrl.signal,
        )
        if (seq !== galleryLoadSeq || ctrl.signal.aborted) return
        totalCount = res.total
        for (const it of res.items) {
          const key = `${it.source}:${it.id}`
          if (!seen.has(key)) {
            seen.add(key)
            collected.push(it)
          }
        }
        rawOffset += res.items.length
        if (collected.length >= targetTotal || rawOffset >= totalCount || res.items.length === 0) {
          break
        }
      }
      if (seq !== galleryLoadSeq || ctrl.signal.aborted) return
      if (!isSilent || !areCreatorListsEquivalent(creators.value, collected) || total.value !== totalCount) {
        total.value = totalCount
        creators.value = collected
      }
      if (!isSilent) {
        if (preserveScrollTop !== null) {
          restoreScrollPosition(preserveScrollTop)
        } else {
          restoreScrollPosition(0)
        }
      }
    } else {
      const offset = creators.value.length
      const res = await api.gallery(
        {
          offset,
          limit: MORE_GALLERY_PAGE,
          search: filterText.value.trim(),
          sort_by: props.sortBy,
        },
        ctrl.signal,
      )
      if (seq !== galleryLoadSeq || ctrl.signal.aborted) return
      total.value = res.total
      if (res.items.length > 0) {
        creators.value = creators.value.concat(res.items)
      }
    }
    emitCacheSnapshot()
  } catch (err: unknown) {
    if (err instanceof DOMException && err.name === 'AbortError') return
    if ((err as { name?: string } | null)?.name === 'AbortError') return
    if (!isSilent) throw err
  } finally {
    if (galleryAbortCtrl === ctrl) galleryAbortCtrl = null
    if (!isSilent && seq === galleryLoadSeq) {
      loading.value = false
    }
    if (seq === galleryLoadSeq && pendingGalleryReset) {
      const next = pendingGalleryReset
      pendingGalleryReset = null
      const keepCount = next.silent
        ? Math.max(INITIAL_GALLERY_PAGE, next.preserveCount, creators.value.length)
        : next.preserveCount
      void loadGallery(true, keepCount, next.preserveScrollTop, next.silent)
    }
  }
}

function onListScroll(ev: Event) {
  const el = ev.target as HTMLElement
  if (hoverTimer) {
    clearTimeout(hoverTimer)
    hoverTimer = null
  }
  if (hoverWork.value) hoverWork.value = null
  if (hoverAnchorRect.value) hoverAnchorRect.value = null
  // 滚动恢复完成前禁止首帧 scrollTop=0 覆写待恢复位置与缓存快照
  if (pendingRestoreScrollTop !== null) return
  currentScrollTop = el.scrollTop
  if (scrollSaveRafId === null) {
    scrollSaveRafId = requestAnimationFrame(() => {
      scrollSaveRafId = null
      emitCacheSnapshot()
    })
  }
  if (
    !loading.value &&
    creators.value.length < total.value &&
    el.scrollTop + el.clientHeight >= el.scrollHeight - 420
  ) {
    loadGallery(false)
  }
}

function onHeartClick(work: WorkItem) {
  bouncingIds.value.add(work.id)
  setTimeout(() => bouncingIds.value.delete(work.id), 350)
  void workActions.toggleFavorite(work)
}

// 点击预览图立即用已有预览秒开大图，后台异步拉取该画师/图集全量列表并无感合并，彻底消除万级文件夹点击卡顿
function onOpenPreview(creator: CreatorItem, clickedWork: WorkItem, fallbackIdx: number) {
  if (hoverTimer) clearTimeout(hoverTimer)
  hoverWork.value = null
  hoverAnchorRect.value = null
  emitCacheSnapshot()
  const targetCreatorId = clickedWork.creator_id || creator.id
  const listTitle = creator.display_name || creator.handle
  const initialList =
    creator.preview_works && creator.preview_works.length > 0
      ? creator.preview_works
      : [clickedWork]
  const matchIdx = initialList.findIndex((x) => x.id === clickedWork.id)
  emit('openWorkInList', {
    listTitle,
    items: initialList,
    index: matchIdx >= 0 ? matchIdx : Math.min(fallbackIdx, Math.max(0, initialList.length - 1)),
    asyncLoadFull: {
      creatorId: targetCreatorId,
      source: creator.source,
      sortBy: 'published_desc',
      clickedId: clickedWork.id,
    },
  })
}

function onOpenLeftCreator(c: CreatorItem) {
  emitCacheSnapshot()
  emit('selectCreator', c.id, c.source)
}

function onCardHover(ev: MouseEvent, w: WorkItem) {
  if (!props.enableTooltips) return
  if (!hasHoverPreviewContent(w)) return
  if (hoverTimer) clearTimeout(hoverTimer)
  const targetEl = ev.currentTarget as HTMLElement
  hoverTimer = setTimeout(() => {
    if (!targetEl.isConnected) return
    const rect = targetEl.getBoundingClientRect()
    hoverAnchorRect.value = {
      left: rect.left,
      top: rect.top,
      right: rect.right,
      bottom: rect.bottom,
      width: rect.width,
      height: rect.height,
    }
    hoverWork.value = w
  }, 340)
}

function onCardLeave() {
  if (hoverTimer) clearTimeout(hoverTimer)
  hoverWork.value = null
  hoverAnchorRect.value = null
}

watch(() => props.sortBy, () => loadGallery(true))

watch(
  () => props.refreshTick,
  () => {
    const keepCount = Math.max(INITIAL_GALLERY_PAGE, creators.value.length)
    loadGallery(true, keepCount, null, true)
  },
)

watch(
  () => props.favoriteSync?.seq,
  () => {
    const ev = props.favoriteSync
    if (!ev) return
    let changed = false
    for (const c of creators.value) {
      if (!c.preview_works) continue
      for (const w of c.preview_works) {
        if (w.source === ev.source && w.work_id === ev.work_id) {
          w.is_favorite = ev.is_favorite
          changed = true
        }
      }
    }
    if (changed) triggerRef(creators)
  },
)

onMounted(() => {
  listScrollEl.value?.addEventListener('wheel', onUserScrollIntent, { passive: true })
  listScrollEl.value?.addEventListener('pointerdown', onUserScrollIntent, { passive: true })
  listScrollEl.value?.addEventListener('touchstart', onUserScrollIntent, { passive: true })
  const cached = props.cachedState
  if (cached && cached.sortBy === props.sortBy && cached.creators.length > 0) {
    creators.value = cached.creators
    total.value = cached.total
    filterText.value = cached.filterText
    restoreScrollPosition(cached.scrollTop)
    if (cached.refreshTick !== props.refreshTick) {
      loadGallery(true, cached.creators.length, null, true)
    }
  } else {
    loadGallery(true)
  }
})

onBeforeUnmount(() => {
  listScrollEl.value?.removeEventListener('wheel', onUserScrollIntent)
  listScrollEl.value?.removeEventListener('pointerdown', onUserScrollIntent)
  listScrollEl.value?.removeEventListener('touchstart', onUserScrollIntent)
  restoreScrollGen += 1
  if (restoreScrollRafId !== null) {
    cancelAnimationFrame(restoreScrollRafId)
    restoreScrollRafId = null
  }
  if (galleryAbortCtrl) {
    galleryAbortCtrl.abort()
    galleryAbortCtrl = null
  }
  if (hoverTimer) clearTimeout(hoverTimer)
  if (filterDebounceTimer) clearTimeout(filterDebounceTimer)
  if (scrollSaveRafId !== null) cancelAnimationFrame(scrollSaveRafId)
  if (creators.value.length > 0) {
    emitCacheSnapshot()
  }
})
</script>

<template>
  <div class="pane-padded">
    <div class="pane-header">
      <div>
        <div class="pane-title-row">
          <span v-html="ICONS.gallery"></span>
          <span class="pane-title">图库</span>
        </div>
        <div class="pane-sub">
          {{ formatNumber(summary.creator_count) }} 位创作者 ·
          {{ formatNumber(summary.photo_count) }} 张照片,
          {{ formatNumber(summary.video_count) }} 个视频
        </div>
      </div>

      <div class="toolbar">
        <input
          v-model="filterText"
          type="text"
          class="creator-quick-input"
          placeholder="筛选创作者名称或 @账号..."
          @keydown.enter="loadGallery(true)"
          @input="onFilterInput"
        />
        <FluentSelect
          :model-value="sortBy"
          :options="gallerySortOptions"
          min-width="154px"
          tip="创作者排序方式"
          @update:model-value="emit('update:sortBy', $event)"
        />
        <button
          type="button"
          class="add-local-folder-btn"
          :disabled="addingLocalFolder"
          :data-tip="`将磁盘目录添加到${localFolderLabel}`"
          @click="onAddLocalFolder"
        >
          <span class="add-local-folder-ico" v-html="ICONS.plus"></span>
          <span>添加{{ localFolderLabel }}</span>
        </button>
        <button class="tb-icon" data-tip="刷新图库" @click="loadGallery(true)" v-html="ICONS.refresh"></button>
      </div>
    </div>

    <div ref="listScrollEl" class="creator-scroll" @scroll.passive="onListScroll">
      <CreatorGalleryRow
        v-for="creator in creators"
        :key="`${creator.source}:${creator.id}`"
        :creator="creator"
        :sort-by="props.sortBy"
        :bouncing-ids="bouncingIds"
        @open-creator="onOpenLeftCreator(creator)"
        @open-preview="(w, idx) => onOpenPreview(creator, w, idx)"
        @heart-click="onHeartClick"
        @card-hover="onCardHover"
        @card-leave="onCardLeave"
      />

      <div v-if="loading" class="loading-more">正在加载创作者...</div>
    </div>

    <GridHoverPreview :item="hoverWork" :anchor-rect="hoverAnchorRect" />
  </div>
</template>

<style scoped>
.creator-quick-input {
  height: 32px;
  width: 210px;
  border-radius: 5px;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  padding: 0 11px;
  color: var(--text-primary);
  font-size: 12.5px;
  outline: none;
}
.creator-quick-input:focus {
  border-color: var(--accent);
}

.add-local-folder-btn {
  height: 32px;
  padding: 0 11px;
  border-radius: 5px;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  color: var(--text-primary);
  font-size: 12.5px;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}
.add-local-folder-btn:hover:not(:disabled) {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}
.add-local-folder-btn:disabled {
  opacity: 0.55;
  cursor: default;
}
.add-local-folder-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.creator-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  padding-right: 6px;
}

.loading-more {
  text-align: center;
  padding: 16px;
  color: var(--text-muted);
  font-size: 12.5px;
}
</style>
