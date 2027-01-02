<!-- @role: 长视频无边界沉浸播放器（弹幕 Canvas、外挂字幕、进度续播、多P连播与全屏/画中画） -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { computeBufferedRanges, extractPartSubtitles, type BufferedRangePct } from '../../../composables/detail/longVideoFormat'
import { useDanmakuEngine } from '../../../composables/detail/useDanmakuEngine'
import { useSubtitleTrack } from '../../../composables/detail/useSubtitleTrack'
import { useVideoProgressStore } from '../../../composables/detail/useVideoProgressStore'
import type { StageClickOutcome } from '../../../composables/useImageZoomPan'
import { ICONS } from '../../../icons'
import type { LongVideoPreferences, MediaFileItem, WorkDetail } from '../../../types'
import DanmakuCanvasLayer from './DanmakuCanvasLayer.vue'
import LongVideoControlBar, { type ControlPopoverKind } from './LongVideoControlBar.vue'
import SubtitleOverlay from './SubtitleOverlay.vue'

const CONTROLS_IDLE_MS = 2800
const PROGRESS_SAVE_INTERVAL_MS = 3000

const props = defineProps<{
  detail: WorkDetail
  currentMedia: MediaFileItem
  src: string
  mediaKey: string
  mediaPageIdx: number
  totalParts: number
  longVideoPrefs: LongVideoPreferences
  stageCursorClass: string
  stageViewportHeight: number
  paneWidth: number
  scaledVideoBox: { w: number; h: number }
  panX: number
  panY: number
  dragging: boolean
  resolveStageClick: (ev: MouseEvent) => StageClickOutcome
}>()

const emit = defineEmits<{
  (e: 'stageMouseMove', ev: MouseEvent): void
  (e: 'videoMouseDown', ev: MouseEvent): void
  (e: 'videoMetaLoad', w: number, h: number): void
  (e: 'selectPart', index: number): void
  (e: 'updateLongVideoPref', patch: Partial<LongVideoPreferences>): void
}>()

const stageEl = ref<HTMLElement | null>(null)
const videoEl = ref<HTMLVideoElement | null>(null)
const danmakuCanvasEl = shallowRef<HTMLCanvasElement | null>(null)

const isPaused = ref(false)
const currentSec = ref(0)
const durationSec = ref(0)
const bufferedRanges = ref<BufferedRangePct[]>([])
const controlsAwake = ref(true)
const openPopover = ref<ControlPopoverKind>('none')
const isScrubbing = ref(false)
const isFullscreen = ref(false)
const isPipActive = ref(false)
const activeSubtitleText = ref('')

const pipSupported = computed(() =>
  typeof document !== 'undefined' && Boolean((document as Document & { pictureInPictureEnabled?: boolean }).pictureInPictureEnabled),
)

const prefsRef = computed(() => props.longVideoPrefs)
const playingRef = computed(() => !isPaused.value)
const danmakuEnabledRef = computed(() => Boolean(props.longVideoPrefs.danmaku_enabled))
const subtitleEnabledRef = computed(() => Boolean(props.longVideoPrefs.subtitle_enabled))
const preferredSubLanRef = computed(() => String(props.longVideoPrefs.subtitle_preferred_lan || ''))

const controlsVisible = computed(() => controlsAwake.value || isPaused.value || openPopover.value !== 'none' || isScrubbing.value)

const subtitleSafeBottomPx = computed(() => (controlsVisible.value ? 88 : activeSubtitleText.value ? 56 : 24))

const effectiveDurationSec = computed(() => {
  if (durationSec.value > 0 && Number.isFinite(durationSec.value)) return durationSec.value
  const ms = props.currentMedia.duration_ms || 0
  return ms > 0 ? ms / 1000 : 0
})

const controlBarWidthPx = computed(() => {
  if (isFullscreen.value) return undefined
  const maxByPane = Math.max(80, Math.round(props.paneWidth))
  const targetByMedia = Math.max(80, Math.round(props.scaledVideoBox.w))
  return Math.min(maxByPane, targetByMedia)
})

const videoStyle = computed(() => {
  if (isFullscreen.value) return { width: '100%', height: '100%' }
  return {
    width: `${props.scaledVideoBox.w}px`,
    height: `${props.scaledVideoBox.h}px`,
    transform: props.panX !== 0 || props.panY !== 0 ? `translate(${props.panX}px, ${props.panY}px)` : undefined,
  }
})

const progressStore = useVideoProgressStore()
const danmaku = useDanmakuEngine({
  canvasRef: danmakuCanvasEl,
  playing: playingRef,
  enabled: danmakuEnabledRef,
  getTimeMs: () => (videoEl.value?.currentTime ?? currentSec.value) * 1000,
  prefs: prefsRef,
  subtitleSafeBottomPx,
})
const subtitles = useSubtitleTrack({ enabled: subtitleEnabledRef, preferredLan: preferredSubLanRef })

let idleTimer: ReturnType<typeof setTimeout> | null = null
let singleClickPlayTimer: ReturnType<typeof setTimeout> | null = null
let pausedBeforeFirstClick = false
let didToggleForFirstClick = false
let rafId: number | null = null
let lastSaveAtMs = 0
let restoredMediaKey = ''
const makeTarget = () => ({ source: props.detail.source, workId: props.detail.id, mediaIndex: props.currentMedia.media_index, sec: 0, dur: 0 })
let activeTarget = makeTarget()

function clearTimers() {
  if (idleTimer) { clearTimeout(idleTimer); idleTimer = null }
  if (singleClickPlayTimer) { clearTimeout(singleClickPlayTimer); singleClickPlayTimer = null }
  didToggleForFirstClick = false
}

function stopRaf() { if (rafId !== null) { cancelAnimationFrame(rafId); rafId = null } }
function startRaf() { if (rafId === null) rafId = requestAnimationFrame(tickRaf) }
function refreshSubtitleText(sec: number) { activeSubtitleText.value = subtitles.getActiveText(Math.max(0, sec * 1000)) }
function updateBufferedRanges(v: HTMLVideoElement) { bufferedRanges.value = computeBufferedRanges(v.buffered, effectiveDurationSec.value) }

function saveProgress(force = false, target = activeTarget, fromLiveVideo = true) {
  const now = Date.now()
  if (!force && now - lastSaveAtMs < PROGRESS_SAVE_INTERVAL_MS) return
  if (fromLiveVideo && target === activeTarget && videoEl.value) {
    target.sec = videoEl.value.currentTime || target.sec
    if (durationSec.value > 0) target.dur = durationSec.value
    else if (target.dur <= 0) target.dur = effectiveDurationSec.value
  }
  if (target.sec <= 0) return
  lastSaveAtMs = now
  progressStore.set(target.source, target.workId, target.mediaIndex, target.sec, target.dur)
}

function tickRaf() {
  const v = videoEl.value
  if (!v || v.paused || v.ended || isScrubbing.value) { stopRaf(); return }
  currentSec.value = v.currentTime || 0
  activeTarget.sec = currentSec.value
  activeTarget.dur = effectiveDurationSec.value
  refreshSubtitleText(currentSec.value)
  saveProgress(false)
  rafId = requestAnimationFrame(tickRaf)
}

function bumpControlsActivity() {
  controlsAwake.value = true
  if (idleTimer) clearTimeout(idleTimer)
  idleTimer = setTimeout(() => {
    idleTimer = null
    if (!isPaused.value && openPopover.value === 'none' && !isScrubbing.value) {
      controlsAwake.value = false
    }
  }, CONTROLS_IDLE_MS)
}

function applyPlaybackPrefs() {
  const v = videoEl.value
  if (!v) return
  v.volume = Math.min(1, Math.max(0, Number(props.longVideoPrefs.volume ?? 0.85)))
  v.muted = Boolean(props.longVideoPrefs.muted)
  v.playbackRate = Math.min(2, Math.max(0.5, Number(props.longVideoPrefs.playback_rate ?? 1)))
  v.loop = Boolean(props.longVideoPrefs.loop)
}

function isActiveVideoEvent(ev: Event): HTMLVideoElement | null {
  const target = ev.currentTarget as HTMLVideoElement | null
  if (!target || target !== videoEl.value || !target.isConnected) return null
  if (target.dataset.mediaKey !== props.mediaKey) return null
  return target
}

function loadCurrentSidecars() {
  const { source, id } = props.detail
  const mIdx = props.currentMedia.media_index
  danmaku.load(id, mIdx, source)
  subtitles.setTracks(extractPartSubtitles(props.detail, mIdx), id, mIdx, source)
}

function onLoadedMetadata(ev: Event) {
  const v = isActiveVideoEvent(ev)
  if (!v) return
  applyPlaybackPrefs()
  durationSec.value = Number.isFinite(v.duration) ? v.duration : 0
  activeTarget.dur = effectiveDurationSec.value
  updateBufferedRanges(v)
  if (v.videoWidth > 0 && v.videoHeight > 0) emit('videoMetaLoad', v.videoWidth, v.videoHeight)
  if (restoredMediaKey !== props.mediaKey) {
    restoredMediaKey = props.mediaKey
    const saved = progressStore.get(props.detail.source, props.detail.id, props.currentMedia.media_index)
    if (saved && saved.sec >= 5 && (durationSec.value <= 0 || saved.sec / durationSec.value <= 0.95)) {
      const target = durationSec.value > 0 ? Math.min(saved.sec, Math.max(0, durationSec.value - 1)) : saved.sec
      v.currentTime = target
      currentSec.value = target
      danmaku.seekTo(target * 1000)
      refreshSubtitleText(target)
    }
  }
}

function onPlay(ev: Event) { if (isActiveVideoEvent(ev)) { isPaused.value = false; bumpControlsActivity(); startRaf() } }
function onPause(ev: Event) { if (isActiveVideoEvent(ev)) { isPaused.value = true; stopRaf(); saveProgress(true); bumpControlsActivity() } }

function onTimeUpdate(ev: Event) {
  const v = isActiveVideoEvent(ev)
  if (!v || isScrubbing.value) return
  currentSec.value = v.currentTime || 0
  activeTarget.sec = currentSec.value
  activeTarget.dur = effectiveDurationSec.value
  refreshSubtitleText(currentSec.value)
  updateBufferedRanges(v)
  saveProgress(false)
}

function onSeeked(ev: Event) {
  const v = isActiveVideoEvent(ev)
  if (!v) return
  currentSec.value = v.currentTime || 0
  danmaku.seekTo(currentSec.value * 1000)
  refreshSubtitleText(currentSec.value)
}

function onEnded(ev: Event) {
  if (!isActiveVideoEvent(ev)) return
  stopRaf()
  progressStore.remove(props.detail.source, props.detail.id, props.currentMedia.media_index)
  if (!props.longVideoPrefs.loop && props.mediaPageIdx < props.totalParts - 1) emit('selectPart', props.mediaPageIdx + 1)
  else { isPaused.value = true; bumpControlsActivity() }
}

function togglePlay() {
  const v = videoEl.value
  if (!v) return
  bumpControlsActivity()
  if (v.paused) v.play().catch(() => { isPaused.value = true })
  else v.pause()
}

function seekToTime(sec: number) {
  const v = videoEl.value
  if (!v) return
  const dur = effectiveDurationSec.value
  const target = Math.max(0, dur > 0 ? Math.min(dur, sec) : sec)
  v.currentTime = target; currentSec.value = target; activeTarget.sec = target
  danmaku.seekTo(target * 1000); refreshSubtitleText(target); bumpControlsActivity()
}

function seekToRatio(ratio: number) {
  if (effectiveDurationSec.value > 0) seekToTime(Math.min(1, Math.max(0, ratio)) * effectiveDurationSec.value)
}
function seekBy(deltaSec: number) { if (videoEl.value) seekToTime((videoEl.value.currentTime || 0) + deltaSec) }

function setVolume(vol: number) {
  const clamped = Math.min(1, Math.max(0, Number(vol.toFixed(2))))
  emit('updateLongVideoPref', { volume: clamped, muted: clamped <= 0.001 })
  bumpControlsActivity()
}
function adjustVolume(delta: number) { setVolume((props.longVideoPrefs.muted ? 0 : (props.longVideoPrefs.volume ?? 0.85)) + delta) }
function toggleMute() {
  emit('updateLongVideoPref', props.longVideoPrefs.muted
    ? { muted: false, volume: (props.longVideoPrefs.volume ?? 0) <= 0.01 ? 0.5 : props.longVideoPrefs.volume }
    : { muted: true })
  bumpControlsActivity()
}

async function toggleFullscreen() {
  if (!stageEl.value) return
  try {
    if (document.fullscreenElement) await document.exitFullscreen()
    else await stageEl.value.requestFullscreen?.()
  } catch { /* ignore denied fullscreen */ }
  bumpControlsActivity()
}

async function togglePip() {
  const v = videoEl.value as (HTMLVideoElement & { requestPictureInPicture?: () => Promise<unknown> }) | null
  if (!v) return
  try {
    if (document.pictureInPictureElement) await document.exitPictureInPicture?.()
    else await v.requestPictureInPicture?.()
  } catch { /* ignore PiP failure */ }
  bumpControlsActivity()
}

function toggleDanmaku() { emit('updateLongVideoPref', { danmaku_enabled: !props.longVideoPrefs.danmaku_enabled }); bumpControlsActivity() }
function toggleSubtitle() { emit('updateLongVideoPref', { subtitle_enabled: !props.longVideoPrefs.subtitle_enabled }); bumpControlsActivity() }

function onSelectSubtitleLan(lan: string) {
  emit('updateLongVideoPref', lan ? { subtitle_enabled: true, subtitle_preferred_lan: lan } : { subtitle_enabled: false })
  subtitles.selectTrack(props.detail.id, props.currentMedia.media_index, props.detail.source, lan)
  bumpControlsActivity()
}

function onScrubStateChange(active: boolean) {
  isScrubbing.value = active
  if (active) stopRaf()
  else if (videoEl.value && !videoEl.value.paused) startRaf()
  bumpControlsActivity()
}

function onStagePointerMove(ev: MouseEvent) { bumpControlsActivity(); emit('stageMouseMove', ev) }

function clearPlayTimer() { if (singleClickPlayTimer) { clearTimeout(singleClickPlayTimer); singleClickPlayTimer = null } }

function onViewportClick(ev: MouseEvent) {
  bumpControlsActivity()
  if (openPopover.value !== 'none') { openPopover.value = 'none'; return }
  const outcome = isFullscreen.value ? 'center' : props.resolveStageClick(ev)
  if (outcome === 'edge' || outcome === 'ignored') { clearPlayTimer(); return }
  if (outcome === 'dblclick') {
    const toggled = didToggleForFirstClick
    clearPlayTimer(); didToggleForFirstClick = false
    if (toggled && videoEl.value && isPaused.value !== pausedBeforeFirstClick) togglePlay()
    return
  }
  clearPlayTimer()
  pausedBeforeFirstClick = isPaused.value
  singleClickPlayTimer = setTimeout(() => { singleClickPlayTimer = null; togglePlay(); didToggleForFirstClick = true }, 220)
}

function onViewportDblClick() { if (isFullscreen.value) { clearPlayTimer(); toggleFullscreen() } }
function pauseForWindowHide() { clearTimers(); stopRaf(); saveProgress(true); isPaused.value = true; if (videoEl.value && !videoEl.value.paused) videoEl.value.pause() }
function onHostMessage(ev: MessageEvent) { if (ev.data === 'window_hidden') pauseForWindowHide() }
function onFullscreenChange() { isFullscreen.value = document.fullscreenElement === stageEl.value; bumpControlsActivity() }
function onEnterPip() { isPipActive.value = true }
function onLeavePip() { isPipActive.value = false }

watch(() => props.longVideoPrefs, () => applyPlaybackPrefs(), { deep: true })
watch(() => props.longVideoPrefs.subtitle_enabled, (on) => {
  if (!on) { activeSubtitleText.value = ''; return }
  subtitles.setTracks(extractPartSubtitles(props.detail, props.currentMedia.media_index), props.detail.id, props.currentMedia.media_index, props.detail.source)
})
watch(() => subtitles.cues.value, () => refreshSubtitleText(currentSec.value))

watch(
  [() => props.mediaKey, () => props.detail.source, () => props.detail.id, () => props.currentMedia.media_index],
  () => {
    saveProgress(true, activeTarget, false)
    activeTarget = makeTarget()
    clearTimers(); stopRaf(); restoredMediaKey = ''
    currentSec.value = 0; durationSec.value = 0; bufferedRanges.value = []
    activeSubtitleText.value = ''; openPopover.value = 'none'; isPaused.value = false; lastSaveAtMs = 0
    bumpControlsActivity(); loadCurrentSidecars()
  },
)

type WebViewBridge = { chrome?: { webview?: { addEventListener?: (t: string, fn: (e: MessageEvent) => void) => void; removeEventListener?: (t: string, fn: (e: MessageEvent) => void) => void } } }

onMounted(() => {
  ;(window as unknown as WebViewBridge).chrome?.webview?.addEventListener?.('message', onHostMessage)
  window.addEventListener('pagehide', pauseForWindowHide)
  document.addEventListener('fullscreenchange', onFullscreenChange)
  bumpControlsActivity()
  loadCurrentSidecars()
})

onBeforeUnmount(() => {
  saveProgress(true, activeTarget, false)
  ;(window as unknown as WebViewBridge).chrome?.webview?.removeEventListener?.('message', onHostMessage)
  window.removeEventListener('pagehide', pauseForWindowHide)
  document.removeEventListener('fullscreenchange', onFullscreenChange)
  clearTimers(); stopRaf(); danmaku.clear(); subtitles.clear()
})

defineExpose({ togglePlay, seekBy, adjustVolume, toggleMute, toggleFullscreen, toggleDanmaku, toggleSubtitle })
</script>

<template>
  <div ref="stageEl" class="long-video-stage"
    :class="[stageCursorClass, { fullscreen: isFullscreen, 'hide-cursor': isFullscreen && !controlsVisible }]"
    :style="{ height: isFullscreen ? '100%' : `${stageViewportHeight}px` }"
    @mousemove="onStagePointerMove" @click.stop="onViewportClick" @dblclick.prevent="onViewportDblClick">
    <video ref="videoEl" :key="mediaKey" :data-media-key="mediaKey" class="long-video-el" :class="{ dragging }"
      :src="src" :style="videoStyle" autoplay playsinline draggable="false"
      @mousedown="!isFullscreen && emit('videoMouseDown', $event)"
      @loadedmetadata="onLoadedMetadata" @play="onPlay" @pause="onPause"
      @timeupdate="onTimeUpdate" @seeked="onSeeked" @progress="videoEl && updateBufferedRanges(videoEl)"
      @ended="onEnded" @enterpictureinpicture="onEnterPip" @leavepictureinpicture="onLeavePip"></video>

    <DanmakuCanvasLayer @canvas-ready="danmakuCanvasEl = $event" />
    <SubtitleOverlay :text="activeSubtitleText" :controls-visible="controlsVisible" />

    <Transition name="lv-pause-pop">
      <div v-if="isPaused" class="lv-center-pause" aria-hidden="true">
        <span class="lv-center-pause-glyph" v-html="ICONS.vidPlay"></span>
      </div>
    </Transition>

    <LongVideoControlBar :visible="controlsVisible" :paused="isPaused" :width-px="controlBarWidthPx"
      :current-sec="currentSec" :duration-sec="effectiveDurationSec" :buffered-ranges="bufferedRanges"
      :media-page-idx="mediaPageIdx" :total-parts="totalParts" :prefs="longVideoPrefs"
      :danmaku-count="danmaku.count.value" :subtitle-tracks="subtitles.tracks.value"
      :active-subtitle-lan="subtitles.activeLan.value" :is-fullscreen="isFullscreen"
      :pip-supported="pipSupported" :is-pip-active="isPipActive" v-model:open-popover="openPopover"
      @toggle-play="togglePlay" @seek-to-ratio="seekToRatio" @scrub-state-change="onScrubStateChange"
      @select-part="emit('selectPart', $event)" @toggle-mute="toggleMute" @set-volume="setVolume"
      @toggle-loop="emit('updateLongVideoPref', { loop: !longVideoPrefs.loop })"
      @set-playback-rate="emit('updateLongVideoPref', { playback_rate: $event })"
      @toggle-danmaku="toggleDanmaku" @select-subtitle-lan="onSelectSubtitleLan"
      @update-long-video-pref="emit('updateLongVideoPref', $event)"
      @toggle-pip="togglePip" @toggle-fullscreen="toggleFullscreen" @user-interact="bumpControlsActivity" />
  </div>
</template>

<style scoped>
.long-video-stage { position: relative; width: 100%; overflow: hidden; display: flex; align-items: center; justify-content: center;
  background: var(--surface-transparent); cursor: pointer; user-select: none; transition: height 0.12s ease-out; }
.long-video-stage.zoomed { cursor: grab; }
.long-video-stage.dragging { cursor: grabbing; }
.long-video-stage.edge-nav { cursor: pointer; }
.long-video-stage.fullscreen { background: color-mix(in srgb, var(--media-scrim-strong) 94%, var(--media-scrim)); }
.long-video-stage.hide-cursor { cursor: none; }
.long-video-el { display: block; flex-shrink: 0; object-fit: contain; outline: none; user-select: none; -webkit-user-drag: none;
  transition: width 0.1s ease-out, height 0.1s ease-out; }
.long-video-el.dragging { transition: none; }
.lv-center-pause { position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%); width: 62px; height: 62px; border-radius: 50%;
  background: var(--media-scrim); box-shadow: var(--shadow-card); color: var(--media-fg); display: flex; align-items: center;
  justify-content: center; pointer-events: none; z-index: 22; }
.lv-center-pause-glyph { display: inline-flex; align-items: center; justify-content: center; transform: translateX(2px) scale(1.7); }
.lv-pause-pop-enter-active, .lv-pause-pop-leave-active { transition: opacity 0.16s ease, transform 0.18s cubic-bezier(0.22, 1.2, 0.36, 1); }
.lv-pause-pop-enter-from, .lv-pause-pop-leave-to { opacity: 0; transform: translate(-50%, -50%) scale(0.84); }
</style>
