<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { mediaUrl } from '../api'
import { DEFAULT_LONG_VIDEO_PREFS } from '../composables/useAppShellState'
import { useDetailAudioSlideshow } from '../composables/useDetailAudioSlideshow'
import { useDetailChapters, type DetailChapterSwitchPayload } from '../composables/useDetailChapters'
import { useDetailNavigation } from '../composables/useDetailNavigation'
import { useImageZoomPan } from '../composables/useImageZoomPan'
import { shouldUseLongVideoPlayer } from '../composables/detail/shouldUseLongVideoPlayer'
import { useWorkOnlineSync } from '../composables/detail/useWorkOnlineSync'
import { ICONS } from '../icons'
import type { DetailContext, LongVideoPreferences, MediaFileItem, WorkDetail, WorkItem } from '../types'
import { getPluginManifest } from '../utils/pluginRegistry'
import DetailImageStage from './detail/DetailImageStage.vue'
import DetailMediaSegments from './detail/DetailMediaSegments.vue'
import DetailMetaSection from './detail/DetailMetaSection.vue'
import DetailStripRuler from './detail/DetailStripRuler.vue'
import DetailStripStage from './detail/DetailStripStage.vue'
import DetailThumbStrip from './detail/DetailThumbStrip.vue'
import DetailVideoPlayer from './detail/DetailVideoPlayer.vue'
import DetailCommentsSection from './detail/longvideo/DetailCommentsSection.vue'
import DetailVideoPartsBar from './detail/longvideo/DetailVideoPartsBar.vue'
import LongVideoPlayer from './detail/longvideo/LongVideoPlayer.vue'

// 抖音所有作品在 100% 缩放比例下默认实际高度为其他插件的 114%
const DOUYIN_HEIGHT_MULTIPLIER = 1.14

const props = defineProps<{
  context: DetailContext
  zoom: number
  /** 偏好：条漫滚动阅读（仅图集模式生效） */
  stripPref?: boolean
  /** 沉浸空间模式：隐藏底部缩略图带并启用半透玻璃背景 */
  spatialMode?: boolean
  /** 顶层浮层或思维导图展开时暂停大图键盘快捷键 */
  shortcutsPaused?: boolean
  /** 长视频播放与弹幕/字幕偏好 */
  longVideoPrefs?: LongVideoPreferences
}>()

const emit = defineEmits<{
  (e: 'closeDetail'): void
  (e: 'update:zoom', val: number): void
  (e: 'changeIndex', newIndex: number, mediaIdx?: number): void
  (e: 'changeMediaIndex', mediaIdx: number): void
  (e: 'searchTag', tag: string): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'selectAuthor', payload: { handle: string; label: string; source: string; creatorId?: number | null }): void
  (e: 'toggleStrip', next: boolean): void
  (e: 'switchChapter', payload: DetailChapterSwitchPayload): void
  (e: 'updateLongVideoPref', patch: Partial<LongVideoPreferences>): void
  (e: 'notify', msg: string): void
}>()

const detail = ref<WorkDetail | null>(null)
const mediaPageIdx = ref(props.context.initialMediaIndex || 0)
const activeVideoProgressPct = ref(0)
const detailRootEl = ref<HTMLElement | null>(null)
const detailScrollEl = ref<HTMLElement | null>(null)
const stripStageRef = ref<InstanceType<typeof DetailStripStage> | null>(null)
const thumbStripRef = ref<InstanceType<typeof DetailThumbStrip> | null>(null)
const videoPlayerRef = ref<InstanceType<typeof DetailVideoPlayer> | null>(null)
const longVideoPlayerRef = ref<InstanceType<typeof LongVideoPlayer> | null>(null)

const zoom = computed({ get: () => props.zoom || 1, set: (v: number) => emit('update:zoom', v) })

const currentSummaryItem = computed<WorkItem | undefined>(() => props.context.items[props.context.currentIndex])

const currentMedia = computed<MediaFileItem | undefined>(() => {
  const list = detail.value?.media_files || []
  return list[mediaPageIdx.value] || list[0]
})

const baseHeightMultiplier = computed(() => {
  const src = detail.value?.source || currentSummaryItem.value?.source || ''
  return src === 'douyin' ? DOUYIN_HEIGHT_MULTIPLIER : 1
})

const mediaCount = computed(() => detail.value?.media_files.length || 0)

const stripMode = computed(() => Boolean(props.context.workFolderMode && props.stripPref))
const stripPage = ref(props.context.currentIndex)
watch(
  () => props.context.currentIndex,
  (idx) => {
    stripPage.value = idx
  },
)

let zp!: ReturnType<typeof useImageZoomPan>
let audioSlideshow!: ReturnType<typeof useDetailAudioSlideshow>
let chapterNav!: ReturnType<typeof useDetailChapters>

const resolvedLongVideoPrefs = computed<LongVideoPreferences>(() => (
  props.longVideoPrefs ? { ...DEFAULT_LONG_VIDEO_PREFS, ...props.longVideoPrefs } : { ...DEFAULT_LONG_VIDEO_PREFS }
))
const currentManifest = computed(() => (detail.value ? getPluginManifest(detail.value.source) : null))
const isLongVideoMode = computed(() => shouldUseLongVideoPlayer(
  detail.value,
  currentMedia.value ?? null,
  currentManifest.value,
  Boolean(audioSlideshow?.hasAudio.value),
))

const nav = useDetailNavigation({
  context: computed(() => props.context),
  detail,
  mediaPageIdx,
  activeVideoProgressPct,
  detailScrollEl,
  currentSummaryItem,
  currentMedia,
  hasAudio: computed(() => Boolean(audioSlideshow?.hasAudio.value)),
  onResetPanAndExpand: () => zp?.resetPanAndExpand(),
  onNotifyManualPageChange: () => audioSlideshow?.notifyManualPageChange(),
  onToggleAudioPause: () => audioSlideshow?.togglePause(),
  onToggleVideoPlay: () => videoPlayerRef.value?.togglePlay(),
  onScrollThumbStrip: (smooth) => {
    if (!props.spatialMode) thumbStripRef.value?.scrollActiveThumbIntoStrip(smooth)
  },
  onEmitClose: () => emit('closeDetail'),
  onEmitChangeIndex: (idx, mIdx) => emit('changeIndex', idx, mIdx),
  onEmitChangeMediaIndex: (mIdx) => emit('changeMediaIndex', mIdx),
  stripMode,
  onStripChapter: (dir) => chapterNav.switchChapter(dir),
  hasPrevChapter: computed(() => Boolean(chapterNav?.prevChapter.value)),
  hasNextChapter: computed(() => Boolean(chapterNav?.nextChapter.value)),
  shortcutsPaused: computed(() => Boolean(props.shortcutsPaused)),
  isLongVideoMode,
  longVideoActions: {
    togglePlay: () => longVideoPlayerRef.value?.togglePlay(),
    seekBy: (deltaSec) => longVideoPlayerRef.value?.seekBy(deltaSec),
    adjustVolume: (delta) => longVideoPlayerRef.value?.adjustVolume(delta),
    toggleMute: () => longVideoPlayerRef.value?.toggleMute(),
    toggleFullscreen: () => longVideoPlayerRef.value?.toggleFullscreen(),
    toggleDanmaku: () => longVideoPlayerRef.value?.toggleDanmaku(),
    toggleSubtitle: () => longVideoPlayerRef.value?.toggleSubtitle(),
  },
})

const { isWorkFolderMode, canGoPrev, canGoNext, goNext, goPrev, selectMediaSubPage } = nav

function onSwitchChapter(p: DetailChapterSwitchPayload) {
  stripStageRef.value?.flushProgress()
  emit('switchChapter', p)
}

chapterNav = useDetailChapters({ detail, context: computed(() => props.context), onSwitch: onSwitchChapter,
  onNotify: (msg) => emit('notify', msg) })

// 切回单页模式时保持当前页；切入条漫时以 context.currentIndex 为起点
function onToggleStrip() {
  const next = !stripMode.value
  if (!next) {
    stripStageRef.value?.flushProgress()
    const it = props.context.items[stripPage.value]
    if (it && stripPage.value !== props.context.currentIndex) {
      emit('changeIndex', stripPage.value, it.media_index)
    }
  }
  emit('toggleStrip', next)
}

const detailMatchesCurrent = computed(() => {
  const cur = currentSummaryItem.value
  return Boolean(detail.value && (!cur || (detail.value.id === cur.id && detail.value.source === cur.source)))
})

const stripKey = computed(() => {
  const items = props.context.items
  return `${detail.value?.source}-${detail.value?.id}-${items[0]?.id}-${items[0]?.media_index}-${items.length}`
})

const edgeNavEnabled = computed(() => !isLongVideoMode.value || Boolean(resolvedLongVideoPrefs.value.edge_nav_enabled))

zp = useImageZoomPan({ detailRootEl, detailScrollEl, currentMedia, zoom, baseHeightMultiplier, edgeNavEnabled,
  canGoPrev, canGoNext, onGoPrev: () => goPrev(), onGoNext: () => goNext() })

function advanceAutoSlidePage() {
  const mLen = detail.value?.media_files.length || 0
  if (mLen <= 1 || stripMode.value) return
  mediaPageIdx.value = (mediaPageIdx.value + 1) % mLen
  emit('changeMediaIndex', mediaPageIdx.value)
  zp.resetPanAndExpand()
}

audioSlideshow = useDetailAudioSlideshow({ detail, mediaCount, zoom, dragging: zp.dragging,
  onAutoAdvancePage: advanceAutoSlidePage })

function onSegmentSeek(ratio: number) {
  audioSlideshow.notifyManualPageChange()
  videoPlayerRef.value?.seekToRatio(ratio)
}

const { lastWorkOnlinePatch } = useWorkOnlineSync()
watch(lastWorkOnlinePatch, (patch) => {
  if (
    patch && detail.value && detail.value.id === patch.id && (!patch.source || detail.value.source === patch.source)) {
    if (Object.keys(patch.extraMetadata).length > 0) {
      detail.value.extra_metadata = { ...(detail.value.extra_metadata || {}), ...patch.extraMetadata }
    }
    if (patch.metrics) {
      const m = patch.metrics
      if (typeof m.like_count === 'number') detail.value.like_count = m.like_count
      if (typeof m.bookmark_count === 'number') detail.value.bookmark_count = m.bookmark_count
      if (typeof m.view_count === 'number') detail.value.view_count = m.view_count
      if (typeof m.reply_count === 'number') detail.value.reply_count = m.reply_count
      if (typeof m.retweet_count === 'number') detail.value.retweet_count = m.retweet_count
    }
  }
})

watch(
  () => currentSummaryItem.value?.is_favorite,
  (nextFav) => {
    if (detail.value && typeof nextFav === 'boolean' && detail.value.is_favorite !== nextFav) {
      detail.value.is_favorite = nextFav
    }
  },
)
</script>

<template>
  <!-- 严格非全屏：直接渲染在主内容区 .main-pane 内，顶栏与左侧导航栏保持完整可见 -->
  <div ref="detailRootEl" class="detail-pane-root" :class="{ 'is-spatial': Boolean(spatialMode) }"
    @wheel="zp.onDetailWheel">
    <button type="button" class="floating-back-btn" data-tip="返回" @click="emit('closeDetail')" v-html="ICONS.arrowLeft"></button>

    <button v-if="isWorkFolderMode" type="button" class="floating-strip-btn" :class="{ active: stripMode }"
      :data-tip="stripMode ? '退出条漫滚动阅读' : '条漫滚动阅读'" @click="onToggleStrip" v-html="ICONS.stripReader"></button>

    <button type="button" class="floating-zoom-pill" data-tip="重置缩放为 100%" @click="zp.resetZoom">
      {{ Math.round(zoom * 100) }}%
    </button>

    <Transition name="spatial-fade">
    <DetailStripRuler v-if="stripMode && detail && stripStageRef" :scroll-el="detailScrollEl"
      :offsets="stripStageRef.offsets" :inset="stripStageRef.inset" :current-page="stripStageRef.currentPage" />
    </Transition>

    <div ref="detailScrollEl" class="detail-scroll"
      :class="{ 'page-edge-nav': !stripMode && zp.pageEdgeNavCursor.value, strip: stripMode }"
      @mousemove="!stripMode && zp.onPageMouseMove($event)" @mouseleave="zp.onPageMouseLeave"
      @click="!stripMode && zp.onPageClick($event)">
      <Transition name="spatial-fade" mode="out-in">
      <DetailStripStage v-if="stripMode && detail && detailMatchesCurrent" ref="stripStageRef" :key="stripKey"
        :detail="detail" :items="context.items" :scroll-el="detailScrollEl" :zoom="zoom"
        :initial-page="context.currentIndex" :prefer-saved-progress="Boolean(context.preferSavedStripProgress)"
        :chapter-key="chapterNav.activeChapterKey.value" :has-chapters="chapterNav.hasChapters.value"
        :prev-chapter="chapterNav.prevChapter.value" :next-chapter="chapterNav.nextChapter.value"
        @page-change="stripPage = $event" @switch-chapter="chapterNav.switchChapter">
        <template #header>
          <div class="strip-meta">
            <DetailMetaSection :detail="detail" :current-media="currentMedia"
              :direct-author-jump="Boolean(spatialMode)" @search-tag="emit('searchTag', $event)"
              @select-author="emit('selectAuthor', $event)" />
          </div>
        </template>
      </DetailStripStage>

      <div v-else-if="detail && currentMedia" key="detail-single" class="stage-fullwidth">
        <LongVideoPlayer v-if="isLongVideoMode" ref="longVideoPlayerRef"
          :detail="detail" :current-media="currentMedia"
          :media-key="`${detail.source}-${detail.id}-${currentMedia.media_index}`"
          :src="mediaUrl(detail.id, currentMedia.media_index, detail.source)"
          :media-page-idx="mediaPageIdx" :total-parts="detail.media_files.length"
          :long-video-prefs="resolvedLongVideoPrefs"
          :stage-cursor-class="zp.stageCursorClass.value" :stage-viewport-height="zp.stageViewportHeight.value"
          :pane-width="zp.paneWidth.value" :scaled-video-box="zp.scaledImageBox.value" :pan-x="zp.panX.value"
          :pan-y="zp.panY.value" :dragging="zp.dragging.value" :resolve-stage-click="zp.resolveStageClick"
          @stage-mouse-move="zp.onStageMouseMove" @video-mouse-down="zp.onImgMouseDown"
          @video-meta-load="zp.onVideoMetaLoad" @select-part="selectMediaSubPage"
          @update-long-video-pref="emit('updateLongVideoPref', $event)" />

        <DetailVideoPlayer v-else-if="currentMedia.media_type === 'video'" ref="videoPlayerRef"
          :media-key="`${detail.source}-${detail.id}-${currentMedia.media_index}`"
          :src="mediaUrl(detail.id, currentMedia.media_index, detail.source)"
          :fallback-duration-ms="currentMedia.duration_ms" :default-muted="audioSlideshow.hasAudio.value"
          :external-paused="audioSlideshow.hasAudio.value ? audioSlideshow.isPaused.value : undefined"
          :hide-progress-bar="!isWorkFolderMode && detail.media_files.length > 1"
          :stage-cursor-class="zp.stageCursorClass.value" :stage-viewport-height="zp.stageViewportHeight.value"
          :pane-width="zp.paneWidth.value" :scaled-video-box="zp.scaledImageBox.value" :pan-x="zp.panX.value"
          :pan-y="zp.panY.value" :dragging="zp.dragging.value" :resolve-stage-click="zp.resolveStageClick"
          @stage-mouse-move="zp.onStageMouseMove" @video-mouse-down="zp.onImgMouseDown"
          @video-meta-load="zp.onVideoMetaLoad" @toggle-external-pause="audioSlideshow.togglePause"
          @progress-change="activeVideoProgressPct = $event" />

        <DetailImageStage v-else :detail="detail" :current-media="currentMedia"
          :stage-cursor-class="zp.stageCursorClass.value" :has-companion-audio="audioSlideshow.hasAudio.value"
          :is-paused="audioSlideshow.isPaused.value" :stage-viewport-height="zp.stageViewportHeight.value"
          :scaled-image-box="zp.scaledImageBox.value" :pan-x="zp.panX.value" :pan-y="zp.panY.value"
          :dragging="zp.dragging.value" :resolve-stage-click="zp.resolveStageClick"
          @stage-mouse-move="zp.onStageMouseMove" @main-img-load="zp.onMainImgLoad" @img-mouse-down="zp.onImgMouseDown"
          @toggle-pause="audioSlideshow.togglePause" />

        <DetailMediaSegments v-if="!isWorkFolderMode && !isLongVideoMode && detail.media_files.length > 1"
          :count="detail.media_files.length" :active-index="mediaPageIdx" :media-width="zp.scaledImageBox.value.w"
          :pane-width="zp.paneWidth.value" :active-is-video="currentMedia.media_type === 'video'"
          :active-progress-pct="activeVideoProgressPct" @select="selectMediaSubPage" @seek="onSegmentSeek"
          @scrub-change="videoPlayerRef?.setExternalScrubbing($event)" />

        <div v-if="canGoPrev || canGoNext" class="stage-nav-overlay"
          :style="{
            height: `${zp.stageViewportHeight.value}px`,
            '--detail-pane-h': `${zp.paneHeight.value}px`,
          }">
          <div class="stage-nav-sticky">
            <Transition name="spatial-fade">
            <button v-if="canGoPrev" type="button" class="win-nav-rect prev" data-tip="上一张" @click.stop="goPrev"
              v-html="ICONS.winPhotosPrev"></button>
            </Transition>

            <Transition name="spatial-fade">
            <button v-if="canGoNext" type="button" class="win-nav-rect next" data-tip="下一张" @click.stop="goNext"
              v-html="ICONS.winPhotosNext"></button>
            </Transition>
          </div>
        </div>
      </div>
      </Transition>

      <Transition name="spatial-fade">
      <div v-if="detail && !stripMode" class="meta-container">
        <DetailVideoPartsBar v-if="isLongVideoMode && detail.media_files.length > 1"
          :detail="detail" :media-page-idx="mediaPageIdx" @select="selectMediaSubPage" />

        <DetailMetaSection :detail="detail" :current-media="currentMedia"
          :direct-author-jump="Boolean(spatialMode)" @search-tag="emit('searchTag', $event)"
          @select-author="emit('selectAuthor', $event)" />

        <DetailCommentsSection :detail="detail" />

        <DetailThumbStrip v-if="!spatialMode" ref="thumbStripRef" :detail="detail" :items="context.items"
          :current-index="context.currentIndex" :work-folder-mode="isWorkFolderMode"
          @change-index="(idx, mIdx) => emit('changeIndex', idx, mIdx)"
          @select-creator="(id, src) => emit('selectCreator', id, src)" />
      </div>
      </Transition>
    </div>
  </div>
</template>

<style scoped>
.detail-pane-root { position: relative; flex: 1; min-height: 0; display: flex; flex-direction: column; overflow: hidden;
  background: var(--detail-root-bg); }
.detail-scroll { flex: 1; min-height: 0; overflow-y: auto; overflow-x: hidden; display: flex; flex-direction: column; }
.detail-scroll.page-edge-nav { cursor: pointer; }
.detail-scroll.strip { overflow-x: auto; scrollbar-width: none; }
.detail-scroll.strip::-webkit-scrollbar { display: none; }
.strip-meta { display: flex; flex-direction: column; gap: 14px; }
.floating-strip-btn { position: absolute; right: 92px; top: 14px; width: 34px; height: 30px; border-radius: 6px;
  background: var(--surface-transparent); border: none; color: var(--text-primary); display: inline-flex; align-items: center;
  justify-content: center; cursor: pointer; z-index: 30; transition: background 0.14s ease; }
.floating-strip-btn:hover { background: var(--detail-float-hover); color: var(--text-primary); }
.floating-strip-btn.active { background: var(--accent); color: var(--text-on-accent); }
.floating-back-btn { position: absolute; left: 16px; top: 14px; width: 36px; height: 34px; border-radius: 6px;
  background: var(--surface-transparent); border: none; color: var(--text-primary); display: inline-flex; align-items: center;
  justify-content: center; cursor: pointer; z-index: 30; transition: background 0.14s ease, transform 0.12s ease; }
.floating-back-btn:hover { background: var(--detail-float-hover); }
.floating-back-btn:active { transform: scale(0.95); }

.floating-zoom-pill { position: absolute; right: 22px; top: 14px; height: 30px; padding: 0 11px; border-radius: 6px;
  background: var(--surface-transparent); border: none; font-size: 12px; color: var(--text-primary); cursor: pointer; z-index: 30;
  transition: background 0.14s ease; }
.floating-zoom-pill:hover { background: var(--detail-float-hover); color: var(--text-primary); }

.stage-nav-overlay { position: absolute; top: 0; left: 0; right: 0; pointer-events: none; z-index: 28; }
.stage-nav-sticky { position: sticky; top: 0; width: 100%; height: min(100%, var(--detail-pane-h, 100vh)); pointer-events: none; }
.win-nav-rect { position: absolute; top: 50%; transform: translateY(-50%); width: 28px; height: 60px; border-radius: 6px;
  background: var(--surface-transparent); border: none; color: var(--text-secondary); display: flex; align-items: center;
  justify-content: center; cursor: pointer; pointer-events: auto; box-shadow: none;
  transition: background 0.14s ease, color 0.14s ease, opacity 0.16s ease; }
.win-nav-rect.prev { left: 14px; }
.win-nav-rect.next { right: 14px; }
.win-nav-rect:hover { background: var(--detail-float-hover); color: var(--text-primary); }
.win-nav-rect:active { transform: translateY(-50%) scale(0.96); }

.stage-fullwidth { position: relative; width: 100%; background: var(--detail-stage-bg); flex-shrink: 0;
  border-bottom: 1px solid var(--border-subtle); }

.meta-container { width: 1160px; max-width: 95%; margin: 0 auto; padding: 18px 22px 34px 22px; display: flex; flex-direction: column;
  gap: 14px; }

.detail-pane-root.is-spatial { width: 100%; height: 100%; background: var(--surface-transparent); }
.detail-pane-root.is-spatial .stage-fullwidth { background: var(--surface-transparent); border-bottom-color: var(--border-transparent); }
.detail-pane-root.is-spatial :deep(.stage-img-viewport),
.detail-pane-root.is-spatial :deep(.stage-video-viewport),
.detail-pane-root.is-spatial :deep(.strip-stage),
.detail-pane-root.is-spatial :deep(.strip-page) { background: var(--surface-transparent); }
.detail-pane-root.is-spatial .floating-back-btn,
.detail-pane-root.is-spatial .floating-strip-btn:not(.active),
.detail-pane-root.is-spatial .floating-zoom-pill,
.detail-pane-root.is-spatial .win-nav-rect { background: var(--surface-transparent); border: none; box-shadow: none; }
.detail-pane-root.is-spatial .floating-back-btn:hover,
.detail-pane-root.is-spatial .floating-strip-btn:not(.active):hover,
.detail-pane-root.is-spatial .floating-zoom-pill:hover,
.detail-pane-root.is-spatial .win-nav-rect:hover { background: var(--detail-float-hover); color: var(--text-primary); }
.detail-pane-root.is-spatial .meta-container { padding-bottom: 44px; }
</style>
