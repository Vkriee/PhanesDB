<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'

const props = defineProps<{
  count: number
  activeIndex: number
  mediaWidth: number
  paneWidth: number
  activeIsVideo?: boolean
  activeProgressPct?: number
}>()

const emit = defineEmits<{
  (e: 'select', idx: number): void
  (e: 'seek', ratio: number): void
  (e: 'scrubChange', scrubbing: boolean): void
}>()

const scrubbing = ref(false)
let scrubTrackEl: HTMLElement | null = null

const barWidthPx = computed(() => {
  const maxByPane = Math.max(80, props.paneWidth - 32)
  const targetByMedia = Math.max(80, props.mediaWidth - 20)
  return Math.round(Math.min(maxByPane, targetByMedia))
})

const gapPx = computed(() => {
  if (props.count <= 12) return 5
  if (props.count <= 36) return 3
  if (props.count <= 80) return 2
  return 1
})

const clampedProgressPct = computed(() => {
  const raw = props.activeProgressPct ?? 0
  if (!Number.isFinite(raw)) return 0
  return Math.min(100, Math.max(0, raw))
})

function isActiveVideoSeg(segIdx: number): boolean {
  return Boolean(props.activeIsVideo) && segIdx === props.activeIndex
}

function segmentFillPct(segIdx: number): number {
  if (segIdx < props.activeIndex) return 100
  if (segIdx > props.activeIndex) return 0
  return props.activeIsVideo ? clampedProgressPct.value : 100
}

function emitSeekByClientX(clientX: number) {
  if (!scrubTrackEl) return
  const rect = scrubTrackEl.getBoundingClientRect()
  if (rect.width <= 0) return
  const ratio = Math.min(1, Math.max(0, (clientX - rect.left) / rect.width))
  emit('seek', ratio)
}

function endScrub() {
  if (!scrubbing.value) return
  scrubbing.value = false
  scrubTrackEl = null
  emit('scrubChange', false)
}

function onSegmentPointerDown(ev: PointerEvent, segIdx: number) {
  if (!isActiveVideoSeg(segIdx) || ev.button !== 0) return
  ev.preventDefault()
  const el = ev.currentTarget as HTMLElement | null
  scrubTrackEl = (el?.querySelector('.seg-line') as HTMLElement | null) || el
  scrubbing.value = true
  emit('scrubChange', true)
  el?.setPointerCapture?.(ev.pointerId)
  emitSeekByClientX(ev.clientX)
}

function onSegmentPointerMove(ev: PointerEvent) {
  if (!scrubbing.value) return
  emitSeekByClientX(ev.clientX)
}

function onSegmentPointerUp(ev: PointerEvent) {
  if (!scrubbing.value) return
  const el = ev.currentTarget as HTMLElement | null
  if (el?.hasPointerCapture?.(ev.pointerId)) {
    el.releasePointerCapture(ev.pointerId)
  }
  endScrub()
}

function onSegmentClick(segIdx: number) {
  if (segIdx === props.activeIndex) return
  emit('select', segIdx)
}

watch(
  () => [props.activeIndex, Boolean(props.activeIsVideo)],
  () => endScrub(),
)

onBeforeUnmount(() => {
  endScrub()
})
</script>

<template>
  <div
    v-if="count > 1"
    class="multi-seg-bar"
    :style="{
      width: `${barWidthPx}px`,
      gap: `${gapPx}px`,
    }"
    @click.stop
    @dblclick.stop
    @mousedown.stop
  >
    <button
      v-for="idx in count"
      :key="idx"
      type="button"
      class="seg-hit"
      :class="{
        active: activeIndex === idx - 1,
        completed: idx - 1 < activeIndex || (idx - 1 === activeIndex && !activeIsVideo),
        'is-active-video': isActiveVideoSeg(idx - 1),
        scrubbing: scrubbing && isActiveVideoSeg(idx - 1),
      }"
      :aria-label="`第 ${idx} 页`"
      @pointerdown.stop="onSegmentPointerDown($event, idx - 1)"
      @pointermove.stop="onSegmentPointerMove"
      @pointerup.stop="onSegmentPointerUp"
      @pointercancel.stop="onSegmentPointerUp"
      @click.stop="onSegmentClick(idx - 1)"
    >
      <span class="seg-line">
        <span
          class="seg-fill"
          :style="{ width: `${segmentFillPct(idx - 1)}%` }"
        ></span>
        <span
          v-if="isActiveVideoSeg(idx - 1)"
          class="seg-thumb"
          :style="{ left: `${clampedProgressPct}%` }"
        ></span>
      </span>
    </button>
  </div>
</template>

<style scoped>
.multi-seg-bar {
  position: absolute;
  left: 50%;
  bottom: 8px;
  transform: translateX(-50%);
  display: flex;
  align-items: center;
  z-index: 26;
  pointer-events: auto;
  user-select: none;
}

.seg-hit {
  flex: 1 1 0;
  min-width: 1px;
  height: 18px;
  padding: 6px 0;
  border: none;
  background: transparent;
  cursor: pointer;
  display: flex;
  align-items: center;
}

.seg-hit.is-active-video {
  touch-action: none;
}

.seg-line {
  position: relative;
  display: block;
  width: 100%;
  height: 3px;
  border-radius: 999px;
  background: var(--media-track);
  box-shadow: var(--shadow-media);
  transition: height 0.14s ease, background 0.16s ease, transform 0.14s ease;
}

.seg-fill {
  position: absolute;
  left: 0;
  top: 0;
  bottom: 0;
  border-radius: 999px;
  background: var(--media-fg);
  box-shadow: 0 0 6px color-mix(in srgb, var(--media-fg) 32%, transparent);
  pointer-events: none;
}

.seg-thumb {
  position: absolute;
  top: 50%;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--media-fg);
  box-shadow: var(--shadow-media);
  transform: translate(-50%, -50%) scale(0.5);
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.14s ease, transform 0.14s ease;
}

.seg-hit:not(.is-active-video):hover .seg-line {
  background: color-mix(in srgb, var(--media-fg) 54%, transparent);
  transform: scaleY(1.25);
}

.seg-hit.is-active-video:hover .seg-line,
.seg-hit.is-active-video.scrubbing .seg-line {
  height: 5px;
  background: color-mix(in srgb, var(--media-fg) 38%, transparent);
}

.seg-hit.is-active-video:hover .seg-thumb,
.seg-hit.is-active-video.scrubbing .seg-thumb {
  opacity: 1;
  transform: translate(-50%, -50%) scale(1);
}
</style>
