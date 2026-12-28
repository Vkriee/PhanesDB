<!-- @role: 条漫舞台：占位盒列表、拖拽平移、章节栏 -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, toRef, watch } from 'vue'
import { useStripLazyLoad } from '../../composables/useStripLazyLoad'
import type { StripPageMeta } from '../../composables/stripLayout'
import {
  computeProgressFromScroll,
  computeScrollTopFromProgress,
  createStripProgressSaver,
  readStripProgress,
  type StripProgressEntry,
} from '../../composables/stripReadingProgress'
import type { MediaFileItem, WorkDetail, WorkItem } from '../../types'
import DetailStripPage from './DetailStripPage.vue'

interface ChapterRef {
  key: string
  title: string
}

const props = defineProps<{
  detail: WorkDetail
  items: WorkItem[]
  scrollEl: HTMLElement | null
  /** 宽度倍率（1 = 铺满面板宽度） */
  zoom: number
  initialPage: number
  preferSavedProgress?: boolean
  chapterKey?: string
  hasChapters: boolean
  prevChapter: ChapterRef | null
  nextChapter: ChapterRef | null
}>()

const emit = defineEmits<{
  (e: 'pageChange', idx: number): void
  (e: 'switchChapter', dir: -1 | 1): void
}>()

const containerW = ref(Math.max(240, props.scrollEl?.clientWidth || 1000))
let resizeObs: ResizeObserver | null = null
let headerObs: ResizeObserver | null = null

const mediaByIndex = computed(() => {
  const map = new Map<number, MediaFileItem>()
  for (const m of props.detail.media_files || []) map.set(m.media_index, m)
  return map
})

const medias = computed<Array<MediaFileItem | null>>(() =>
  props.items.map((it) => mediaByIndex.value.get(it.media_index ?? 0) ?? null),
)

const pageMetas = computed<StripPageMeta[]>(() =>
  medias.value.map((m, i) => ({
    width: m?.width || 0,
    height: m?.height || 0,
    type: m?.media_type || (props.items[i]?.cover_type as StripPageMeta['type']) || 'image',
  })),
)

// 条漫/漫画视图默认 100% 浏览基准比例系数（等价原 44% 宽度）
const DEFAULT_STRIP_SCALE = 0.44

const pageWidth = computed(() =>
  Math.max(120, Math.round(containerW.value * DEFAULT_STRIP_SCALE * (props.zoom || 1))),
)

// 顶部信息区高度：页列表整体下移，页偏移需扣除
const headerEl = ref<HTMLElement | null>(null)
const inset = ref(0)
let pendingRestoreEntry: StripProgressEntry | null = null
let boundProgressEl: HTMLElement | null = null
const mediaIndices = computed(() => props.items.map((it, i) => it.media_index ?? i))
const progressTarget = () => ({ source: props.detail.source, workId: props.detail.work_id, chapterKey: props.chapterKey })
const progressSaver = createStripProgressSaver({ getTarget: progressTarget })

function measureHeader() {
  inset.value = headerEl.value ? headerEl.value.offsetHeight : 0
  if (pendingRestoreEntry && progressSaver.isRestoring()) applyRestorePosition(pendingRestoreEntry)
}

const lazy = useStripLazyLoad({
  scrollEl: toRef(props, 'scrollEl'),
  pages: pageMetas,
  width: pageWidth,
  inset,
  deferInitialPump: true,
})

function applyRestorePosition(entry: StripProgressEntry) {
  if (!props.scrollEl) return
  const pos = computeScrollTopFromProgress({ offsets: lazy.offsets.value, inset: inset.value, entry, itemMediaIndices: mediaIndices.value })
  if (pos) props.scrollEl.scrollTo({ top: pos.scrollTop, behavior: 'auto' })
  lazy.refresh()
}

function captureCurrentProgress() {
  if (!props.scrollEl) return
  const pos = computeProgressFromScroll(lazy.offsets.value, props.scrollEl.scrollTop, inset.value)
  if (pos) progressSaver.record({ mediaIndex: mediaIndices.value[pos.pageIndex] ?? pos.pageIndex, pageOffsetRatio: pos.pageOffsetRatio })
}

function onUserScrollIntent() {
  pendingRestoreEntry = null
  progressSaver.unlockByUser()
}

function onProgressScroll() {
  if (!progressSaver.isRestoring()) captureCurrentProgress()
}

function syncProgressListeners(el: HTMLElement | null) {
  if (boundProgressEl === el) return
  boundProgressEl?.removeEventListener('scroll', onProgressScroll)
  boundProgressEl?.removeEventListener('wheel', onUserScrollIntent)
  boundProgressEl?.removeEventListener('touchmove', onUserScrollIntent)
  boundProgressEl = el
  boundProgressEl?.addEventListener('scroll', onProgressScroll, { passive: true })
  boundProgressEl?.addEventListener('wheel', onUserScrollIntent, { passive: true })
  boundProgressEl?.addEventListener('touchmove', onUserScrollIntent, { passive: true })
}

function flushProgress() {
  if (!progressSaver.isRestoring()) captureCurrentProgress()
  progressSaver.flush()
}

defineExpose({
  offsets: lazy.offsets,
  currentPage: lazy.currentPage,
  inset,
  scrollToPage: lazy.scrollToPage,
  flushProgress,
})

const pageHeights = computed(() => {
  const off = lazy.offsets.value
  const out: number[] = new Array(Math.max(0, off.length - 1))
  for (let i = 0; i < out.length; i++) out[i] = off[i + 1] - off[i]
  return out
})

watch(lazy.currentPage, (p) => emit('pageChange', p))

// —— 拖拽平移：视频/GIF 页与按钮除外 ——
const dragging = ref(false)
let dragX = 0
let dragY = 0

function onMouseDown(ev: MouseEvent) {
  if (ev.button !== 0 || !props.scrollEl) return
  const t = ev.target as Element | null
  if (t?.closest('.is-dynamic, button, .strip-chapter-bar, .strip-header')) return
  dragging.value = true
  onUserScrollIntent()
  dragX = ev.clientX
  dragY = ev.clientY
  ev.preventDefault()
}

function onWinMove(ev: MouseEvent) {
  if (!dragging.value || !props.scrollEl) return
  props.scrollEl.scrollLeft -= ev.clientX - dragX
  props.scrollEl.scrollTop -= ev.clientY - dragY
  dragX = ev.clientX
  dragY = ev.clientY
}

function onWinUp() {
  dragging.value = false
}

function measure() {
  if (props.scrollEl) containerW.value = Math.max(240, props.scrollEl.clientWidth)
}

onMounted(async () => {
  window.addEventListener('mousemove', onWinMove)
  window.addEventListener('mouseup', onWinUp)
  measureHeader()
  if (props.scrollEl) {
    resizeObs = new ResizeObserver(measure)
    resizeObs.observe(props.scrollEl)
  }
  if (headerEl.value) {
    headerObs = new ResizeObserver(measureHeader)
    headerObs.observe(headerEl.value)
  }
  await nextTick()
  measureHeader()
  syncProgressListeners(props.scrollEl)
  progressSaver.beginRestore()
  if (!props.preferSavedProgress && props.initialPage > 0) {
    lazy.scrollToPage(props.initialPage)
    lazy.refresh()
  } else {
    const saved = readStripProgress(progressTarget())
    if (saved) {
      pendingRestoreEntry = saved
      applyRestorePosition(saved)
    } else if (props.initialPage > 0) {
      lazy.scrollToPage(props.initialPage)
      lazy.refresh()
    } else {
      lazy.refresh()
    }
  }
  progressSaver.scheduleUnlock()
})

onBeforeUnmount(() => {
  progressSaver.flush()
  progressSaver.dispose()
  syncProgressListeners(null)
  window.removeEventListener('mousemove', onWinMove)
  window.removeEventListener('mouseup', onWinUp)
  resizeObs?.disconnect()
  headerObs?.disconnect()
})
</script>

<template>
  <div
    class="strip-stage"
    :class="{ dragging }"
    :style="{ width: `max(100%, ${pageWidth}px)` }"
    @mousedown="onMouseDown"
  >
    <div v-if="$slots.header" ref="headerEl" class="strip-header">
      <slot name="header" />
    </div>

    <DetailStripPage
      v-for="(m, i) in medias"
      :key="`${detail.source}-${detail.id}-${items[i].media_index}-${i}`"
      :work-row-id="detail.id"
      :source="detail.source"
      :media="m"
      :width="pageWidth"
      :height="pageHeights[i] || 1"
      :granted="lazy.granted.value.has(i)"
      :landed="lazy.landed.value.has(i)"
      :playing="lazy.playing.value.has(i)"
      @loaded="(w, h) => { lazy.reportNaturalSize(i, w, h); lazy.markDone(i) }"
      @failed="lazy.markFailed(i)"
      @retry="lazy.retry(i)"
    />

    <div v-if="hasChapters" class="strip-chapter-bar" :style="{ width: `${Math.min(pageWidth, containerW)}px` }">
      <button
        type="button"
        class="strip-chapter-btn"
        :class="{ disabled: !prevChapter }"
        :aria-disabled="!prevChapter"
        :data-tip="prevChapter ? undefined : '已是第一话'"
        @click="prevChapter && emit('switchChapter', -1)"
      >
        <span class="dir">上一话</span>
        <span class="ttl">{{ prevChapter ? prevChapter.title : '已是第一话' }}</span>
      </button>
      <button
        type="button"
        class="strip-chapter-btn"
        :class="{ disabled: !nextChapter }"
        :aria-disabled="!nextChapter"
        :data-tip="nextChapter ? undefined : '已是最后一话'"
        @click="nextChapter && emit('switchChapter', 1)"
      >
        <span class="dir">下一话</span>
        <span class="ttl">{{ nextChapter ? nextChapter.title : '已是最后一话' }}</span>
      </button>
    </div>
  </div>
</template>

<style scoped>
.strip-stage {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  margin: 0 auto;
  flex-shrink: 0;
  background: var(--detail-stage-bg);
}
.strip-stage.dragging { cursor: grabbing; }
.strip-header {
  width: min(1160px, 95%);
  flex-shrink: 0;
  box-sizing: border-box;
  padding: 56px 22px 18px;
  cursor: auto;
}
.strip-chapter-bar {
  display: flex;
  gap: 12px;
  max-width: 100%;
  padding: 28px 16px 44px;
  box-sizing: border-box;
}
.strip-chapter-btn {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
  align-items: center;
  padding: 14px 12px;
  border-radius: 8px;
  border: 1px solid var(--border-strong);
  background: var(--detail-float-bg);
  color: var(--text-primary);
  cursor: pointer;
  transition: background 0.14s ease;
}
.strip-chapter-btn:hover { background: var(--detail-float-hover); }
.strip-chapter-btn.disabled { opacity: 0.4; cursor: not-allowed; }
.strip-chapter-btn.disabled:hover { background: var(--detail-float-bg); }
.strip-chapter-btn .dir { font-size: 12px; color: var(--text-secondary); }
.strip-chapter-btn .ttl {
  font-size: 14px;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
