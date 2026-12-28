<!-- @role: 垂直时间轴快速定位标尺（横向时间轴标尺 90° 镜像：箭头、圆点刻度、标签、短发光指针与未裁切气泡） -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ICONS } from '../../icons'
import {
  computeVerticalRulerLayout,
  resolveNearestRulerDetail,
  type VerticalRulerMarker,
} from '../../composables/spatial/verticalRulerCore'

const props = withDefaults(defineProps<{
  scrollEl: HTMLElement | null
  markers?: VerticalRulerMarker[]
  getLabel?: (progress: number) => string
  showLabels?: boolean
  compact?: boolean
  ariaLabel?: string
}>(), {
  markers: undefined,
  getLabel: undefined,
  showLabels: true,
  compact: false,
  ariaLabel: '垂直时间轴标尺',
})

const emit = defineEmits<{
  (e: 'load-more'): void
  (e: 'scrub', progress: number): void
  (e: 'scrubEnd', progress: number): void
}>()

const rootEl = ref<HTMLElement | null>(null)
const trackEl = ref<HTMLElement | null>(null)
const trackHeight = ref(0)
const scrollTop = ref(0)
const scrollHeight = ref(0)
const clientHeight = ref(0)
const isHovering = ref(false)
const isScrubbing = ref(false)
const hoverRatio = ref(0)
const bubbleAnchor = ref<{ left: number; right: number; top: number; height: number } | null>(null)

let activePointerId: number | null = null
let scrollResizeObs: ResizeObserver | null = null
let contentResizeObs: ResizeObserver | null = null
let trackResizeObs: ResizeObserver | null = null
let contentMutationObs: MutationObserver | null = null
let observedContentEl: Element | null = null
let measureRaf: number | null = null
let emittedLoadMoreAtMax = -1

const clamp01 = (v: number) => (Number.isFinite(v) ? Math.min(1, Math.max(0, v)) : 0)
const maxScroll = computed(() => Math.max(0, scrollHeight.value - clientHeight.value))
const isOverflowing = computed(() => maxScroll.value > 2 && clientHeight.value > 0)
const scrollProgress = computed(() => (maxScroll.value > 0 ? clamp01(scrollTop.value / maxScroll.value) : 0))
const effectiveShowLabels = computed(() => props.showLabels && !props.compact)

const rulerLayout = computed(() =>
  computeVerticalRulerLayout(props.markers ?? [], Math.max(0, trackHeight.value), {
    showLabels: effectiveShowLabels.value,
  }),
)

const activeBubbleRatio = computed(() => (isScrubbing.value ? scrollProgress.value : hoverRatio.value))

const bubbleLabel = computed(() => {
  if ((!isHovering.value && !isScrubbing.value) || !isOverflowing.value) return ''
  const ratio = activeBubbleRatio.value
  if (props.getLabel) {
    const custom = String(props.getLabel(ratio) ?? '').trim()
    if (custom) return custom
  }
  return resolveNearestRulerDetail(props.markers, ratio)
})

const showBubble = computed(() => Boolean(bubbleLabel.value && bubbleAnchor.value))

const bubbleFixedStyle = computed(() => {
  const anchor = bubbleAnchor.value
  if (!anchor) return {}
  const vh = typeof window !== 'undefined' ? window.innerHeight : 900
  const vw = typeof window !== 'undefined' ? window.innerWidth : 1440
  const rawTop = anchor.top + activeBubbleRatio.value * anchor.height
  const clampedTop = Math.min(vh - 20, Math.max(20, rawTop))
  const flipRight = anchor.left < 196
  if (flipRight) {
    const left = Math.min(vw - 12, Math.max(12, anchor.right + 10))
    return { top: `${clampedTop}px`, left: `${left}px`, transform: 'translate(0, -50%)' }
  }
  const left = Math.min(vw - 12, Math.max(12, anchor.left - 10))
  return { top: `${clampedTop}px`, left: `${left}px`, transform: 'translate(-100%, -50%)' }
})

function syncBubbleAnchor(): void {
  const root = rootEl.value
  const track = trackEl.value
  if (!root || !track) { bubbleAnchor.value = null; return }
  const rRect = root.getBoundingClientRect()
  const tRect = track.getBoundingClientRect()
  bubbleAnchor.value = { left: rRect.left, right: rRect.right, top: tRect.top, height: tRect.height }
}

function measure(): void {
  const el = props.scrollEl
  scrollTop.value = el ? el.scrollTop : 0
  scrollHeight.value = el ? el.scrollHeight : 0
  clientHeight.value = el ? el.clientHeight : 0
  trackHeight.value = trackEl.value ? trackEl.value.clientHeight : 0
  if (isHovering.value || isScrubbing.value) syncBubbleAnchor()
}

function scheduleMeasure(): void {
  if (measureRaf !== null) return
  measureRaf = requestAnimationFrame(() => { measureRaf = null; measure() })
}

function observeFirstChild(el: HTMLElement | null): void {
  const child = el?.firstElementChild ?? null
  if (child === observedContentEl) return
  contentResizeObs?.disconnect()
  contentResizeObs = null
  observedContentEl = child
  if (child && typeof ResizeObserver !== 'undefined') {
    contentResizeObs = new ResizeObserver(scheduleMeasure)
    contentResizeObs.observe(child)
  }
}

function maybeEmitLoadMore(progress = scrollProgress.value): void {
  if (!isOverflowing.value) return
  if (progress >= 0.85 && maxScroll.value !== emittedLoadMoreAtMax) {
    emittedLoadMoreAtMax = maxScroll.value
    emit('load-more')
  } else if (progress < 0.75) {
    emittedLoadMoreAtMax = -1
  }
}

function onScroll(): void {
  const el = props.scrollEl
  if (!el) return
  scrollTop.value = el.scrollTop
  scrollHeight.value = el.scrollHeight
  clientHeight.value = el.clientHeight
  maybeEmitLoadMore()
}

function ratioFromClientY(clientY: number): number {
  const rect = trackEl.value?.getBoundingClientRect()
  if (!rect || rect.height <= 0) return 0
  return clamp01((clientY - rect.top) / rect.height)
}

function updateHoverFromClientY(clientY: number): number {
  const ratio = ratioFromClientY(clientY)
  hoverRatio.value = ratio
  syncBubbleAnchor()
  return ratio
}

function jumpToProgress(progress: number, smooth: boolean): void {
  const el = props.scrollEl
  if (!el || maxScroll.value <= 0) return
  const clamped = clamp01(progress)
  const targetTop = clamped * maxScroll.value
  emit('scrub', clamped)
  if (smooth && typeof el.scrollTo === 'function') {
    el.scrollTo({ top: targetTop, behavior: 'smooth' })
  } else {
    el.scrollTop = targetTop
    scrollTop.value = targetTop
  }
  maybeEmitLoadMore(clamped)
}

function scrollToExtreme(where: 'start' | 'end'): void {
  const ratio = where === 'start' ? 0 : 1
  hoverRatio.value = ratio
  jumpToProgress(ratio, true)
  emit('scrubEnd', ratio)
}

function onMajorClick(ratio: number): void {
  const clamped = clamp01(ratio)
  hoverRatio.value = clamped
  jumpToProgress(clamped, true)
  emit('scrubEnd', clamped)
}

function onWheel(ev: WheelEvent): void {
  const el = props.scrollEl
  if (!el || maxScroll.value <= 0 || ev.ctrlKey || ev.metaKey) return
  ev.preventDefault()
  el.scrollTop += ev.deltaY
  onScroll()
}

function onTrackPointerEnter(ev: PointerEvent): void {
  isHovering.value = true
  updateHoverFromClientY(ev.clientY)
}

function onTrackPointerLeave(): void {
  if (!isScrubbing.value) isHovering.value = false
}

function onTrackPointerDown(ev: PointerEvent): void {
  if (ev.button !== 0 || !isOverflowing.value) return
  ev.preventDefault()
  ev.stopPropagation()
  const track = trackEl.value
  if (track) {
    try { track.setPointerCapture(ev.pointerId) } catch { /* 忽略失效指针 */ }
  }
  activePointerId = ev.pointerId
  isScrubbing.value = true
  isHovering.value = true
  jumpToProgress(updateHoverFromClientY(ev.clientY), false)
}

function onTrackPointerMove(ev: PointerEvent): void {
  if (isScrubbing.value) {
    if (activePointerId !== null && ev.pointerId !== activePointerId) return
    jumpToProgress(updateHoverFromClientY(ev.clientY), false)
    return
  }
  isHovering.value = true
  updateHoverFromClientY(ev.clientY)
}

function finishScrub(ev: PointerEvent, emitFinal: boolean): void {
  if (!isScrubbing.value || (activePointerId !== null && ev.pointerId !== activePointerId)) return
  const track = trackEl.value
  if (track && activePointerId !== null) {
    try {
      if (track.hasPointerCapture(activePointerId)) track.releasePointerCapture(activePointerId)
    } catch { /* 忽略已释放指针 */ }
  }
  const finalRatio = emitFinal && Number.isFinite(ev.clientY)
    ? updateHoverFromClientY(ev.clientY)
    : scrollProgress.value
  activePointerId = null
  isScrubbing.value = false
  if (track && Number.isFinite(ev.clientX) && Number.isFinite(ev.clientY)) {
    const r = track.getBoundingClientRect()
    isHovering.value = ev.clientX >= r.left && ev.clientX <= r.right && ev.clientY >= r.top && ev.clientY <= r.bottom
  } else {
    isHovering.value = false
  }
  if (emitFinal) {
    maybeEmitLoadMore(finalRatio)
    emit('scrubEnd', finalRatio)
  }
}

function detachScrollEl(el: HTMLElement | null): void {
  el?.removeEventListener('scroll', onScroll)
  scrollResizeObs?.disconnect()
  contentResizeObs?.disconnect()
  contentMutationObs?.disconnect()
  scrollResizeObs = null
  contentResizeObs = null
  contentMutationObs = null
  observedContentEl = null
}

watch(() => props.scrollEl, (el, prev) => {
  detachScrollEl(prev ?? null)
  emittedLoadMoreAtMax = -1
  if (!el) { measure(); return }
  el.addEventListener('scroll', onScroll, { passive: true })
  if (typeof ResizeObserver !== 'undefined') {
    scrollResizeObs = new ResizeObserver(scheduleMeasure)
    scrollResizeObs.observe(el)
  }
  if (typeof MutationObserver !== 'undefined') {
    contentMutationObs = new MutationObserver(() => { observeFirstChild(el); scheduleMeasure() })
    contentMutationObs.observe(el, { childList: true })
  }
  observeFirstChild(el)
  measure()
}, { immediate: true, flush: 'post' })

watch(trackEl, (el) => {
  trackResizeObs?.disconnect()
  trackResizeObs = null
  if (!el) return
  measure()
  if (typeof ResizeObserver !== 'undefined') {
    trackResizeObs = new ResizeObserver(scheduleMeasure)
    trackResizeObs.observe(el)
  }
}, { flush: 'post' })

watch(() => props.markers, () => {
  scheduleMeasure()
}, { deep: false })

onBeforeUnmount(() => {
  detachScrollEl(props.scrollEl)
  trackResizeObs?.disconnect()
  trackResizeObs = null
  if (measureRaf !== null) { cancelAnimationFrame(measureRaf); measureRaf = null }
  activePointerId = null
  isScrubbing.value = false
  isHovering.value = false
})
</script>

<template>
  <nav
    v-show="isOverflowing"
    ref="rootEl"
    class="v-timeline-ruler"
    :class="{
      'is-compact': compact || !effectiveShowLabels,
      'is-hovering': isHovering,
      'is-scrubbing': isScrubbing,
    }"
    data-no-drag-scroll
    :aria-label="ariaLabel"
    @wheel="onWheel"
  >
    <button
      type="button"
      class="vtr-edge-btn"
      data-tip="跳到顶部"
      aria-label="跳到顶部"
      @click="scrollToExtreme('start')"
      v-html="ICONS.tlUp"
    ></button>

    <div
      ref="trackEl"
      class="vtr-track"
      role="slider"
      aria-orientation="vertical"
      :aria-label="ariaLabel"
      :aria-valuemin="0"
      :aria-valuemax="100"
      :aria-valuenow="Math.round(scrollProgress * 100)"
      @pointerenter="onTrackPointerEnter"
      @pointermove="onTrackPointerMove"
      @pointerleave="onTrackPointerLeave"
      @pointerdown="onTrackPointerDown"
      @pointerup="finishScrub($event, true)"
      @pointercancel="finishScrub($event, false)"
      @lostpointercapture="finishScrub($event, false)"
    >
      <div class="vtr-rail" aria-hidden="true"></div>

      <span
        v-for="dot in rulerLayout.dots"
        :key="dot.key"
        class="vtr-dot"
        :style="{ top: `${dot.ratio * 100}%` }"
        aria-hidden="true"
      ></span>

      <template v-if="effectiveShowLabels">
        <button
          v-for="mk in rulerLayout.majors"
          :key="mk.key"
          type="button"
          class="vtr-major-btn"
          :style="{ top: `${mk.ratio * 100}%`, transform: `translateY(-${mk.ratio * 100}%)` }"
          @pointerdown.stop
          @click.stop="onMajorClick(mk.ratio)"
        >{{ mk.label }}</button>
      </template>

      <div class="vtr-indicator" :style="{ top: `${scrollProgress * 100}%` }" aria-hidden="true"></div>

      <div
        v-if="isHovering || isScrubbing"
        class="vtr-hover-tick"
        :style="{ top: `${activeBubbleRatio * 100}%` }"
        aria-hidden="true"
      ></div>
    </div>

    <button
      type="button"
      class="vtr-edge-btn"
      data-tip="跳到底部"
      aria-label="跳到底部"
      @click="scrollToExtreme('end')"
      v-html="ICONS.tlDown"
    ></button>

    <Teleport to="body">
      <div
        v-if="showBubble"
        class="vtr-bubble"
        :class="{ scrubbing: isScrubbing }"
        :style="bubbleFixedStyle"
        role="tooltip"
      >{{ bubbleLabel }}</div>
    </Teleport>
  </nav>
</template>

<style scoped>
.v-timeline-ruler {
  position: absolute; top: 10px; bottom: 10px; right: 6px; width: 72px;
  display: flex; flex-direction: column; align-items: flex-end; gap: 6px; padding: 4px 0;
  background: var(--surface-transparent); border: none; box-shadow: none;
  z-index: 12; user-select: none; touch-action: none;
}
.v-timeline-ruler.is-compact { width: 20px; right: 2px; gap: 4px; }

.vtr-edge-btn {
  display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0;
  width: 20px; height: 20px; padding: 0; border: none; border-radius: 999px;
  background: var(--surface-transparent); color: var(--text-secondary); cursor: pointer;
  transition: background-color 140ms ease, color 140ms ease;
}
.vtr-edge-btn:hover { background: var(--bg-hover); color: var(--text-primary); }
.vtr-edge-btn :deep(svg) { width: 10px; height: 7px; display: block; }

.vtr-track { position: relative; flex: 1; width: 100%; min-height: 60px; cursor: pointer; }
.vtr-rail {
  position: absolute; top: 0; bottom: 0; right: 9.5px; width: 1px;
  background: var(--border-strong); pointer-events: none;
  transition: background-color 160ms ease;
}
.v-timeline-ruler.is-hovering .vtr-rail,
.v-timeline-ruler.is-scrubbing .vtr-rail { background: color-mix(in srgb, var(--border-strong) 80%, var(--text-secondary)); }

.vtr-dot {
  position: absolute; right: 10px; width: 3px; height: 3px; border-radius: 50%;
  transform: translate(50%, -50%); background: var(--text-muted);
  pointer-events: none; z-index: 1;
}
.vtr-major-btn {
  position: absolute; right: 20px; padding: 1px 5px; max-width: 52px;
  border: 1px solid var(--border-transparent); border-radius: 999px;
  background: var(--surface-transparent); color: var(--text-secondary);
  font-size: 11px; font-weight: 500; line-height: 15px; font-variant-numeric: tabular-nums;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  text-align: right; cursor: pointer; z-index: 2;
  transition: color 140ms ease, background-color 140ms ease, border-color 140ms ease;
}
.vtr-major-btn:hover {
  color: var(--accent); background: var(--accent-soft); border-color: var(--accent-border);
}
.vtr-indicator {
  position: absolute; right: 10px; width: 16px; height: 3px; border-radius: 999px;
  transform: translate(50%, -50%); background: var(--ruler-indicator);
  box-shadow: 0 0 8px color-mix(in srgb, var(--ruler-indicator) 48%, var(--surface-transparent)), var(--shadow-sm);
  pointer-events: none; z-index: 3;
  transition: box-shadow 160ms ease, height 140ms ease;
}
.v-timeline-ruler.is-hovering .vtr-indicator,
.v-timeline-ruler.is-scrubbing .vtr-indicator {
  height: 4px;
  box-shadow: 0 0 12px color-mix(in srgb, var(--ruler-indicator) 68%, var(--surface-transparent)), var(--shadow-sm);
}
.vtr-hover-tick {
  position: absolute; right: 10px; width: 12px; height: 1px;
  transform: translate(50%, -50%); background: var(--accent);
  pointer-events: none; z-index: 2;
}
@media (prefers-reduced-motion: reduce) {
  .vtr-edge-btn, .vtr-rail, .vtr-major-btn, .vtr-indicator { transition: none; }
}
</style>

<style>
.vtr-bubble {
  position: fixed; max-width: 240px; padding: 4px 10px;
  border-radius: 8px; background: var(--dialog-card-bg);
  border: 1px solid var(--dialog-border);
  box-shadow: var(--shadow-menu); color: var(--text-primary);
  font-size: 11px; font-weight: 500; line-height: 16px; font-variant-numeric: tabular-nums;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  pointer-events: none; z-index: 9999;
}
.vtr-bubble.scrubbing { border-color: var(--accent-border); color: var(--accent); }
</style>
