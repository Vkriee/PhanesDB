<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { StageClickOutcome } from '../../composables/useImageZoomPan'
import { ICONS } from '../../icons'

const props = defineProps<{
  src: string
  mediaKey: string
  fallbackDurationMs?: number
  defaultMuted?: boolean
  externalPaused?: boolean
  hideProgressBar?: boolean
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
  (e: 'videoMetaLoad', width: number, height: number): void
  (e: 'toggleExternalPause'): void
  (e: 'progressChange', pct: number): void
}>()

const videoEl = ref<HTMLVideoElement | null>(null)
const progressTrackEl = ref<HTMLElement | null>(null)
const localPaused = ref(false)
const vidCurrentSec = ref(0)
const vidDurationSec = ref(0)
const scrubbing = ref(false)

let singleClickPlayTimer: ReturnType<typeof setTimeout> | null = null
let pausedBeforeFirstClick = false
let didToggleForFirstClick = false
let progressRafId: number | null = null

const isExternallyControlled = computed(() => props.externalPaused !== undefined)
const isPaused = computed(() =>
  isExternallyControlled.value ? Boolean(props.externalPaused) : localPaused.value,
)

const effectiveVideoDurationSec = computed(() => {
  if (vidDurationSec.value > 0 && Number.isFinite(vidDurationSec.value)) {
    return vidDurationSec.value
  }
  const ms = props.fallbackDurationMs || 0
  return ms > 0 ? ms / 1000 : 0
})

const progressPct = computed(() => {
  const dur = effectiveVideoDurationSec.value
  if (!dur || dur <= 0) return 0
  return Math.min(100, Math.max(0, (vidCurrentSec.value / dur) * 100))
})

const progressBarWidthPx = computed(() => {
  const maxByPane = Math.max(80, props.paneWidth - 32)
  const targetByMedia = Math.max(80, props.scaledVideoBox.w - 20)
  return Math.round(Math.min(maxByPane, targetByMedia))
})

function clearPendingPlayTimer() {
  if (singleClickPlayTimer) {
    clearTimeout(singleClickPlayTimer)
    singleClickPlayTimer = null
  }
  didToggleForFirstClick = false
}

function stopProgressRaf() {
  if (progressRafId !== null) {
    cancelAnimationFrame(progressRafId)
    progressRafId = null
  }
}

function tickProgressRaf() {
  const v = videoEl.value
  if (!v || v.paused || v.ended || scrubbing.value) {
    stopProgressRaf()
    return
  }
  vidCurrentSec.value = v.currentTime || 0
  progressRafId = requestAnimationFrame(tickProgressRaf)
}

function startProgressRaf() {
  if (progressRafId === null) {
    progressRafId = requestAnimationFrame(tickProgressRaf)
  }
}

function applyVideoPausedState(shouldPause: boolean) {
  const v = videoEl.value
  if (!v) return
  if (shouldPause) {
    if (!v.paused) v.pause()
  } else if (v.paused) {
    v.play().catch(() => {
      if (!isExternallyControlled.value) localPaused.value = true
    })
  }
}

function togglePlay() {
  if (isExternallyControlled.value) {
    emit('toggleExternalPause')
    return
  }
  const v = videoEl.value
  if (!v) return
  if (v.paused) {
    v.play().catch(() => {
      localPaused.value = true
    })
  } else {
    v.pause()
  }
}

watch(
  progressPct,
  (pct) => {
    emit('progressChange', pct)
  },
  { immediate: true },
)

watch(
  [() => props.mediaKey, () => Boolean(props.defaultMuted)],
  ([, muted]) => {
    clearPendingPlayTimer()
    stopProgressRaf()
    vidCurrentSec.value = 0
    vidDurationSec.value = 0
    localPaused.value = false
    if (videoEl.value) {
      videoEl.value.muted = muted
    }
  },
)

watch(
  () => props.externalPaused,
  (paused) => {
    if (paused === undefined) return
    applyVideoPausedState(Boolean(paused))
  },
)

function isActiveVideoEvent(ev: Event): HTMLVideoElement | null {
  const target = ev.currentTarget as HTMLVideoElement | null
  if (!target || target !== videoEl.value || !target.isConnected) return null
  if (target.dataset.mediaKey !== props.mediaKey) return null
  return target
}

function pauseForWindowHide() {
  clearPendingPlayTimer()
  stopProgressRaf()
  if (!isExternallyControlled.value) {
    localPaused.value = true
  }
  const v = videoEl.value
  if (v && !v.paused) {
    v.pause()
  }
}

function onHostMessage(ev: MessageEvent) {
  if (ev.data === 'window_hidden') {
    pauseForWindowHide()
  }
}

onMounted(() => {
  ;(window as any).chrome?.webview?.addEventListener?.('message', onHostMessage)
  window.addEventListener('pagehide', pauseForWindowHide)
})

onBeforeUnmount(() => {
  ;(window as any).chrome?.webview?.removeEventListener?.('message', onHostMessage)
  window.removeEventListener('pagehide', pauseForWindowHide)
  clearPendingPlayTimer()
  stopProgressRaf()
})

function onVideoLoadedMetadata(ev: Event) {
  const v = isActiveVideoEvent(ev)
  if (!v) return
  v.muted = Boolean(props.defaultMuted)
  vidDurationSec.value = v.duration || 0
  if (v.videoWidth > 0 && v.videoHeight > 0) {
    emit('videoMetaLoad', v.videoWidth, v.videoHeight)
  }
  if (isExternallyControlled.value) {
    applyVideoPausedState(Boolean(props.externalPaused))
  } else if (localPaused.value) {
    applyVideoPausedState(true)
  }
}

function onVideoPlay(ev: Event) {
  if (!isActiveVideoEvent(ev)) return
  localPaused.value = false
  startProgressRaf()
}

function onVideoPause(ev: Event) {
  if (!isActiveVideoEvent(ev)) return
  localPaused.value = true
  stopProgressRaf()
}

function onVideoTimeUpdate(ev: Event) {
  const v = isActiveVideoEvent(ev)
  if (!v) return
  if (!scrubbing.value) {
    vidCurrentSec.value = v.currentTime || 0
  }
}

function onVideoViewportClick(ev: MouseEvent) {
  const result = props.resolveStageClick(ev)
  if (result === 'edge' || result === 'ignored') {
    clearPendingPlayTimer()
    return
  }
  if (result === 'dblclick') {
    const hadToggled = didToggleForFirstClick
    clearPendingPlayTimer()
    if (hadToggled) {
      if (isExternallyControlled.value) {
        if (isPaused.value !== pausedBeforeFirstClick) {
          emit('toggleExternalPause')
        }
      } else {
        applyVideoPausedState(pausedBeforeFirstClick)
      }
    }
    return
  }
  if (!videoEl.value) return
  clearPendingPlayTimer()
  pausedBeforeFirstClick = isPaused.value
  singleClickPlayTimer = setTimeout(() => {
    singleClickPlayTimer = null
    togglePlay()
    didToggleForFirstClick = true
  }, 220)
}

function seekToRatio(ratio: number) {
  const v = videoEl.value
  const dur = effectiveVideoDurationSec.value
  if (!v || !dur || dur <= 0) return
  const clamped = Math.min(1, Math.max(0, ratio))
  const targetSec = clamped * dur
  v.currentTime = targetSec
  vidCurrentSec.value = targetSec
}

function setExternalScrubbing(active: boolean) {
  scrubbing.value = active
  if (active) {
    stopProgressRaf()
  } else if (videoEl.value && !videoEl.value.paused) {
    startProgressRaf()
  }
}

function seekByClientX(clientX: number) {
  const track = progressTrackEl.value
  if (!track) return
  const rect = track.getBoundingClientRect()
  if (rect.width <= 0) return
  seekToRatio((clientX - rect.left) / rect.width)
}

function onProgressPointerDown(ev: PointerEvent) {
  if (ev.button !== 0) return
  const el = ev.currentTarget as HTMLElement | null
  scrubbing.value = true
  stopProgressRaf()
  el?.setPointerCapture?.(ev.pointerId)
  seekByClientX(ev.clientX)
}

function onProgressPointerMove(ev: PointerEvent) {
  if (!scrubbing.value) return
  seekByClientX(ev.clientX)
}

function onProgressPointerUp(ev: PointerEvent) {
  if (!scrubbing.value) return
  scrubbing.value = false
  const el = ev.currentTarget as HTMLElement | null
  if (el?.hasPointerCapture?.(ev.pointerId)) {
    el.releasePointerCapture(ev.pointerId)
  }
  if (videoEl.value && !videoEl.value.paused) {
    startProgressRaf()
  }
}

defineExpose({ togglePlay, seekToRatio, setExternalScrubbing })
</script>

<template>
  <div
    class="stage-video-viewport"
    :class="stageCursorClass"
    :style="{ height: `${stageViewportHeight}px` }"
    @mousemove="emit('stageMouseMove', $event)"
    @click.stop="onVideoViewportClick"
    @dblclick.prevent
  >
    <video
      ref="videoEl"
      :key="mediaKey"
      :data-media-key="mediaKey"
      class="stage-video-fit"
      :class="{ dragging }"
      :src="src"
      :style="{
        width: `${scaledVideoBox.w}px`,
        height: `${scaledVideoBox.h}px`,
        transform: panX !== 0 || panY !== 0 ? `translate(${panX}px, ${panY}px)` : undefined,
      }"
      :autoplay="!isPaused"
      :muted="Boolean(defaultMuted)"
      loop
      playsinline
      draggable="false"
      @mousedown="emit('videoMouseDown', $event)"
      @play="onVideoPlay"
      @pause="onVideoPause"
      @loadedmetadata="onVideoLoadedMetadata"
      @timeupdate="onVideoTimeUpdate"
    ></video>

    <Transition name="pause-pop">
      <div v-if="isPaused" class="center-pause-indicator" aria-hidden="true">
        <span class="center-pause-glyph" v-html="ICONS.vidPlay"></span>
      </div>
    </Transition>

    <div
      v-if="!hideProgressBar"
      class="vid-progress-hit"
      :class="{ scrubbing }"
      :style="{ width: `${progressBarWidthPx}px` }"
      @pointerdown.stop.prevent="onProgressPointerDown"
      @pointermove.stop="onProgressPointerMove"
      @pointerup.stop="onProgressPointerUp"
      @pointercancel.stop="onProgressPointerUp"
      @click.stop
      @dblclick.stop
      @mousedown.stop
    >
      <div ref="progressTrackEl" class="vid-progress-track">
        <div class="vid-progress-fill" :style="{ width: `${progressPct}%` }"></div>
        <div class="vid-progress-thumb" :style="{ left: `${progressPct}%` }"></div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.stage-video-viewport {
  position: relative;
  width: 100%;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--detail-viewport-bg);
  cursor: pointer;
  user-select: none;
  transition: height 0.12s ease-out;
}
.stage-video-viewport.zoomed { cursor: grab; }
.stage-video-viewport.dragging { cursor: grabbing; }
.stage-video-viewport.edge-nav { cursor: pointer; }

.stage-video-fit {
  display: block;
  flex-shrink: 0;
  object-fit: contain;
  user-select: none;
  -webkit-user-drag: none;
  outline: none;
  transition: width 0.1s ease-out, height 0.1s ease-out;
}
.stage-video-fit.dragging { transition: none; }

.center-pause-indicator {
  position: absolute;
  left: 50%;
  top: 50%;
  transform: translate(-50%, -50%);
  width: 62px;
  height: 62px;
  border-radius: 50%;
  background: var(--media-scrim);
  border: none;
  box-shadow: var(--shadow-card);
  color: var(--media-fg);
  display: flex;
  align-items: center;
  justify-content: center;
  pointer-events: none;
  z-index: 22;
}
.center-pause-glyph {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  transform: translateX(2px) scale(1.7);
}

.pause-pop-enter-active,
.pause-pop-leave-active {
  transition: opacity 0.16s ease, transform 0.18s cubic-bezier(0.22, 1.2, 0.36, 1);
}
.pause-pop-enter-from,
.pause-pop-leave-to {
  opacity: 0;
  transform: translate(-50%, -50%) scale(0.84);
}

.vid-progress-hit {
  position: absolute;
  left: 50%;
  bottom: 8px;
  transform: translateX(-50%);
  height: 18px;
  display: flex;
  align-items: center;
  cursor: pointer;
  z-index: 25;
  touch-action: none;
}

.vid-progress-track {
  position: relative;
  width: 100%;
  height: 3px;
  border-radius: 999px;
  background: var(--media-track);
  box-shadow: var(--shadow-media);
  transition: height 0.14s ease, background 0.14s ease;
}
.vid-progress-hit:hover .vid-progress-track,
.vid-progress-hit.scrubbing .vid-progress-track {
  height: 5px;
  background: color-mix(in srgb, var(--media-fg) 38%, transparent);
}

.vid-progress-fill {
  position: absolute;
  left: 0;
  top: 0;
  bottom: 0;
  border-radius: 999px;
  background: var(--media-fg);
  box-shadow: 0 0 6px color-mix(in srgb, var(--media-fg) 30%, transparent);
  pointer-events: none;
}

.vid-progress-thumb {
  position: absolute;
  top: 50%;
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: var(--media-fg);
  box-shadow: var(--shadow-media);
  transform: translate(-50%, -50%) scale(0.5);
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.14s ease, transform 0.14s ease;
}
.vid-progress-hit:hover .vid-progress-thumb,
.vid-progress-hit.scrubbing .vid-progress-thumb {
  opacity: 1;
  transform: translate(-50%, -50%) scale(1);
}
</style>
