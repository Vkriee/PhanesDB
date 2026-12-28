<script setup lang="ts">
import { onBeforeUnmount, watch } from 'vue'
import { mediaUrl } from '../../api'
import type { StageClickOutcome } from '../../composables/useImageZoomPan'
import { ICONS } from '../../icons'
import type { MediaFileItem, WorkDetail } from '../../types'

const props = defineProps<{
  detail: WorkDetail
  currentMedia: MediaFileItem
  stageCursorClass: string
  hasCompanionAudio?: boolean
  isPaused?: boolean
  stageViewportHeight: number
  scaledImageBox: { w: number; h: number }
  panX: number
  panY: number
  dragging: boolean
  resolveStageClick: (ev: MouseEvent) => StageClickOutcome
}>()

const emit = defineEmits<{
  (e: 'stageMouseMove', ev: MouseEvent): void
  (e: 'mainImgLoad', ev: Event): void
  (e: 'imgMouseDown', ev: MouseEvent): void
  (e: 'togglePause'): void
}>()

let singleClickPauseTimer: ReturnType<typeof setTimeout> | null = null
let pausedBeforeFirstClick = false
let didToggleForFirstClick = false

function clearPendingPauseTimer() {
  if (singleClickPauseTimer) {
    clearTimeout(singleClickPauseTimer)
    singleClickPauseTimer = null
  }
  didToggleForFirstClick = false
}

watch(
  () => `${props.detail.source}-${props.detail.id}-${props.currentMedia.media_index}`,
  () => clearPendingPauseTimer(),
)

onBeforeUnmount(() => {
  clearPendingPauseTimer()
})

function onImageViewportClick(ev: MouseEvent) {
  const result = props.resolveStageClick(ev)
  if (result === 'edge' || result === 'ignored') {
    clearPendingPauseTimer()
    return
  }
  if (!props.hasCompanionAudio) return

  if (result === 'dblclick') {
    const hadToggled = didToggleForFirstClick
    clearPendingPauseTimer()
    if (hadToggled && Boolean(props.isPaused) !== pausedBeforeFirstClick) {
      emit('togglePause')
    }
    return
  }

  clearPendingPauseTimer()
  pausedBeforeFirstClick = Boolean(props.isPaused)
  singleClickPauseTimer = setTimeout(() => {
    singleClickPauseTimer = null
    emit('togglePause')
    didToggleForFirstClick = true
  }, 220)
}
</script>

<template>
  <div
    class="stage-img-viewport"
    :class="[stageCursorClass, { 'has-audio-toggle': hasCompanionAudio }]"
    :style="{ height: `${stageViewportHeight}px` }"
    @mousemove="emit('stageMouseMove', $event)"
    @click.stop="onImageViewportClick"
    @dblclick.prevent
  >
    <img
      :key="`img-${detail.source}-${detail.id}-${currentMedia.media_index}`"
      class="stage-img-fit"
      :class="{ dragging }"
      :src="mediaUrl(detail.id, currentMedia.media_index, detail.source)"
      :style="{
        width: `${scaledImageBox.w}px`,
        height: `${scaledImageBox.h}px`,
        transform: panX !== 0 || panY !== 0 ? `translate(${panX}px, ${panY}px)` : undefined,
      }"
      draggable="false"
      @load="emit('mainImgLoad', $event)"
      @mousedown="emit('imgMouseDown', $event)"
    />

    <Transition name="pause-pop">
      <div v-if="hasCompanionAudio && isPaused" class="center-pause-indicator" aria-hidden="true">
        <span class="center-pause-glyph" v-html="ICONS.vidPlay"></span>
      </div>
    </Transition>
  </div>
</template>

<style scoped>
.stage-img-viewport {
  position: relative;
  width: 100%;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--detail-viewport-bg);
  user-select: none;
  transition: height 0.12s ease-out;
}
.stage-img-viewport.has-audio-toggle { cursor: pointer; }
.stage-img-viewport.zoomed { cursor: grab; }
.stage-img-viewport.dragging { cursor: grabbing; }
.stage-img-viewport.edge-nav { cursor: pointer; }
.stage-img-fit {
  display: block;
  flex-shrink: 0;
  user-select: none;
  -webkit-user-drag: none;
  transition: width 0.1s ease-out, height 0.1s ease-out;
}
.stage-img-fit.dragging { transition: none; }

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
</style>
