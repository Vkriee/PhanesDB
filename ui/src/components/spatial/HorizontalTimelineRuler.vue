<!-- @role: 文件夹底部横向时间轴快速定位标尺 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ICONS } from '../../icons'
import type { TimelineBucket, TimelineRulerMode } from '../../types'

interface RulerMark { key: string; kind: 'major' | 'dot'; text: string; ratio: number }
const MAJOR_MIN_GAP_PX = 54
const DOT_MAJOR_CLEAR_PX = 16
const DOT_MIN_GAP_PX = 12

const props = defineProps<{
  timeline: TimelineBucket[]
  itemXByIndex: Float64Array | number[]
  itemWidthByIndex?: Float64Array | number[]
  totalLayoutWidth: number
  maxScrollLeft: number
  currentScrollRatio: number
}>()
const emit = defineEmits<{
  (e: 'scrub', ratio: number, smooth: boolean): void
  (e: 'scrubEnd', ratio: number): void
  (e: 'scrollExtreme', where: 'start' | 'end'): void
  (e: 'scrubbingChange', val: boolean): void
}>()

const rulerTrackEl = ref<HTMLElement | null>(null)
const trackWidth = ref(420)
const isHovering = ref(false)
const isScrubbing = ref(false)
const hoverRatio = ref(0)
let resizeObs: ResizeObserver | null = null
let activePointerId: number | null = null

const rulerMode = computed<TimelineRulerMode>(() => props.timeline[0]?.mode || 'published')
const clampRatio = (v: number) => (Number.isFinite(v) ? Math.min(1, Math.max(0, v)) : 0)
const clampedCurrentRatio = computed(() => clampRatio(props.currentScrollRatio))

function resolveBucketMajorText(b: TimelineBucket, mode: TimelineRulerMode, years: number, months: number): string {
  if (mode === 'likes' || mode === 'page') return b.major_label || b.label
  if (years >= 2 && b.year > 0) return String(b.year)
  if (months >= 2 && b.month > 0) return `${b.month}月`
  if (mode === 'crawled' && b.month > 0 && b.day) return `${b.month}/${b.day}`
  return b.major_label || (b.year > 0 ? String(b.year) : b.label)
}

const rawPoints = computed(() => {
  const buckets = props.timeline
  if (!buckets.length) return []
  const { itemXByIndex: xArr, itemWidthByIndex: wArr, maxScrollLeft: maxSc } = props
  const totalW = Math.max(1, props.totalLayoutWidth)
  return buckets.map((bucket, idx) => {
    if (!xArr.length || maxSc <= 0) {
      return { bucket, ratio: buckets.length > 1 ? idx / (buckets.length - 1) : 0 }
    }
    const safeIdx = Math.min(xArr.length - 1, Math.max(0, Math.floor(bucket.first_index)))
    const itemX = Number(xArr[safeIdx]) || 0
    let ratio = clampRatio(itemX / maxSc)
    if (idx === buckets.length - 1 && buckets.length > 1 && ratio < 0.96) {
      const itemW = wArr && safeIdx < wArr.length ? Number(wArr[safeIdx]) || 0 : 0
      ratio = Math.max(ratio, clampRatio((itemX + itemW) / totalW))
    }
    return { bucket, ratio }
  })
})

const rulerMarks = computed<RulerMark[]>(() => {
  const points = rawPoints.value
  if (points.length === 0) return []
  const mode = rulerMode.value
  const widthPx = Math.max(160, trackWidth.value)

  const yearSet = new Set<number>()
  const monthSet = new Set<string>()
  for (const pt of points) {
    if (pt.bucket.year > 0) {
      yearSet.add(pt.bucket.year)
      if (pt.bucket.month > 0) monthSet.add(`${pt.bucket.year}-${pt.bucket.month}`)
    }
  }

  const majorFirst = new Map<string, { text: string; ratio: number }>()
  for (const pt of points) {
    const text = resolveBucketMajorText(pt.bucket, mode, yearSet.size, monthSet.size)
    if (text && !majorFirst.has(text)) majorFirst.set(text, { text, ratio: pt.ratio })
  }

  const entries = Array.from(majorFirst.values())
  const accepted: Array<{ text: string; ratio: number }> = []
  for (let i = 0; i < entries.length; i++) {
    const cur = entries[i]
    const prev = accepted[accepted.length - 1]
    if (!prev || Math.abs(cur.ratio - prev.ratio) * widthPx >= MAJOR_MIN_GAP_PX) {
      accepted.push({ text: cur.text, ratio: cur.ratio })
    } else if (i === entries.length - 1 && accepted.length > 1) {
      accepted[accepted.length - 1] = { text: cur.text, ratio: Math.max(prev.ratio, cur.ratio) }
    }
  }

  const marks: RulerMark[] = accepted.map((m) => ({ key: `m-${m.text}`, kind: 'major', ...m }))
  let lastDotPx = -999
  for (const pt of points) {
    const px = pt.ratio * widthPx
    if (accepted.some((m) => Math.abs(m.ratio * widthPx - px) < DOT_MAJOR_CLEAR_PX)) continue
    if (px - lastDotPx < DOT_MIN_GAP_PX) continue
    lastDotPx = px
    marks.push({ key: `d-${pt.bucket.key}`, kind: 'dot', text: '', ratio: pt.ratio })
  }
  return marks
})

const hoverBubbleLabel = computed(() => {
  const points = rawPoints.value
  if (points.length === 0) return ''
  let best = points[0]
  let bestDist = Math.abs(best.ratio - hoverRatio.value)
  for (let i = 1; i < points.length; i++) {
    const dist = Math.abs(points[i].ratio - hoverRatio.value)
    if (dist < bestDist) { best = points[i]; bestDist = dist }
  }
  return best.bucket.label || best.bucket.major_label || ''
})

const bubbleStyle = computed(() => {
  const pct = hoverRatio.value * 100
  return { left: `${pct}%`, transform: `translateX(-${pct}%)` }
})

function updateRatioFromClientX(clientX: number): number {
  const rect = rulerTrackEl.value?.getBoundingClientRect()
  if (!rect || rect.width <= 0) return 0
  const ratio = clampRatio((clientX - rect.left) / rect.width)
  hoverRatio.value = ratio
  return ratio
}

function detachWindowListeners() {
  window.removeEventListener('pointermove', onWindowPointerMove)
  window.removeEventListener('pointerup', onWindowPointerEnd)
  window.removeEventListener('pointercancel', onWindowPointerEnd)
}

function onTrackPointerMove(ev: PointerEvent) {
  if (isScrubbing.value) return
  isHovering.value = true
  updateRatioFromClientX(ev.clientX)
}

function onTrackPointerDown(ev: PointerEvent) {
  if (ev.button !== 0 || props.timeline.length === 0) return
  ev.preventDefault()
  activePointerId = ev.pointerId
  isScrubbing.value = true
  isHovering.value = true
  emit('scrubbingChange', true)
  emit('scrub', updateRatioFromClientX(ev.clientX), false)
  window.addEventListener('pointermove', onWindowPointerMove)
  window.addEventListener('pointerup', onWindowPointerEnd)
  window.addEventListener('pointercancel', onWindowPointerEnd)
}

function onWindowPointerMove(ev: PointerEvent) {
  if (!isScrubbing.value || (activePointerId !== null && ev.pointerId !== activePointerId)) return
  emit('scrub', updateRatioFromClientX(ev.clientX), false)
}

function onWindowPointerEnd(ev: PointerEvent) {
  if (!isScrubbing.value || (activePointerId !== null && ev.pointerId !== activePointerId)) return
  const finalRatio =
    ev.type === 'pointerup' && Number.isFinite(ev.clientX)
      ? updateRatioFromClientX(ev.clientX)
      : hoverRatio.value
  activePointerId = null
  isScrubbing.value = false
  isHovering.value = false
  detachWindowListeners()
  emit('scrubEnd', finalRatio)
  emit('scrubbingChange', false)
}

function onMajorClick(ratio: number) {
  hoverRatio.value = ratio
  emit('scrub', ratio, false)
  emit('scrubEnd', ratio)
}

function measureTrack() {
  if (rulerTrackEl.value) trackWidth.value = Math.max(120, rulerTrackEl.value.clientWidth)
}

watch(rulerTrackEl, (el) => {
  resizeObs?.disconnect()
  resizeObs = null
  if (!el) return
  measureTrack()
  resizeObs = new ResizeObserver(measureTrack)
  resizeObs.observe(el)
}, { flush: 'post' })

onBeforeUnmount(() => {
  resizeObs?.disconnect()
  resizeObs = null
  detachWindowListeners()
  if (isScrubbing.value) {
    activePointerId = null
    isScrubbing.value = false
    emit('scrubbingChange', false)
  }
})
</script>

<template>
  <nav v-if="timeline.length > 0" class="h-timeline-ruler" aria-label="横向时间轴标尺">
    <button
      type="button" class="htl-edge-btn" data-tip="跳到开头" aria-label="跳到开头"
      @click="emit('scrollExtreme', 'start')" v-html="ICONS.chevLeft"
    ></button>

    <div
      ref="rulerTrackEl" class="htl-track" role="slider" aria-label="时间轴定位"
      :aria-valuemin="0" :aria-valuemax="100" :aria-valuenow="Math.round(clampedCurrentRatio * 100)"
      @pointerenter="onTrackPointerMove" @pointermove="onTrackPointerMove"
      @pointerleave="() => { if (!isScrubbing) isHovering = false }"
      @pointerdown="onTrackPointerDown"
    >
      <div class="htl-rail" aria-hidden="true"></div>
      <template v-for="mk in rulerMarks" :key="mk.key">
        <button
          v-if="mk.kind === 'major'" type="button" class="htl-major-btn"
          :style="{ left: `${mk.ratio * 100}%`, transform: `translate(-${mk.ratio * 100}%, -50%)` }"
          @pointerdown.stop @click.stop="onMajorClick(mk.ratio)"
        >{{ mk.text }}</button>
        <span v-else class="htl-dot" :style="{ left: `${mk.ratio * 100}%` }" aria-hidden="true"></span>
      </template>

      <div class="htl-indicator" :style="{ left: `${clampedCurrentRatio * 100}%` }" aria-hidden="true"></div>

      <template v-if="(isHovering || isScrubbing) && hoverBubbleLabel">
        <div class="htl-hover-tick" :style="{ left: `${hoverRatio * 100}%` }" aria-hidden="true"></div>
        <div class="htl-bubble" :class="{ scrubbing: isScrubbing }" :style="bubbleStyle">{{ hoverBubbleLabel }}</div>
      </template>
    </div>

    <button
      type="button" class="htl-edge-btn" data-tip="跳到末尾" aria-label="跳到末尾"
      @click="emit('scrollExtreme', 'end')" v-html="ICONS.chevRight"
    ></button>
  </nav>
</template>

<style scoped>
.h-timeline-ruler {
  display: flex; align-items: center; gap: 6px;
  height: 32px; width: 100%; padding: 0 6px;
  background: var(--surface-transparent);
  border: none;
  border-radius: 999px;
  box-shadow: none;
  user-select: none; touch-action: none;
}
.htl-edge-btn {
  display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0;
  width: 22px; height: 22px; padding: 0; border: none; border-radius: 999px;
  background: transparent; color: var(--text-secondary); cursor: pointer;
  transition: background-color 140ms ease, color 140ms ease;
}
.htl-edge-btn:hover { background: var(--bg-hover); color: var(--text-primary); }
.htl-edge-btn :deep(svg) { width: 14px; height: 14px; }

.htl-track { position: relative; flex: 1; height: 100%; min-width: 80px; cursor: pointer; }
.htl-rail {
  position: absolute; left: 0; right: 0; top: 50%; height: 1px;
  transform: translateY(-50%); background: var(--border-strong); pointer-events: none;
}
.htl-major-btn {
  position: absolute; top: 50%; padding: 1px 6px;
  border: 1px solid transparent; border-radius: 999px;
  background: var(--surface-transparent); color: var(--text-secondary);
  font-size: 11px; font-weight: 500; line-height: 16px; white-space: nowrap;
  cursor: pointer; z-index: 2;
  transition: color 140ms ease, background-color 140ms ease, border-color 140ms ease;
}
.htl-major-btn:hover {
  color: var(--accent); background: var(--accent-soft); border-color: var(--accent-border);
}
.htl-dot {
  position: absolute; top: 50%; width: 3px; height: 3px; border-radius: 50%;
  transform: translate(-50%, -50%); background: var(--text-muted);
  pointer-events: none; z-index: 1;
}
.htl-indicator {
  position: absolute; top: 50%; width: 3px; height: 16px; border-radius: 999px;
  transform: translate(-50%, -50%); background: var(--ruler-indicator);
  box-shadow: var(--shadow-sm); pointer-events: none; z-index: 3;
}
.htl-hover-tick {
  position: absolute; top: 50%; width: 1px; height: 12px;
  transform: translate(-50%, -50%); background: var(--accent);
  pointer-events: none; z-index: 2;
}
.htl-bubble {
  position: absolute; bottom: calc(100% + 8px); padding: 4px 10px;
  border-radius: 8px; background: var(--dialog-card-bg);
  border: 1px solid var(--dialog-border);
  box-shadow: var(--shadow-menu); color: var(--text-primary);
  font-size: 11px; font-weight: 500; line-height: 16px;
  white-space: nowrap; pointer-events: none; z-index: 10;
}
.htl-bubble.scrubbing { border-color: var(--accent-border); color: var(--accent); }
</style>
