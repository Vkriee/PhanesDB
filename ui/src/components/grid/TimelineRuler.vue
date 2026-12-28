<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import type { LayoutRow } from '../../composables/useJustifiedLayout'
import { ICONS } from '../../icons'
import type { TimelineBucket, TimelineRulerMode } from '../../types'

interface RulerMark {
  key: string
  kind: 'year' | 'dot'
  text: string
  ratio: number
  scrollTarget: number
}

const props = defineProps<{
  timeline: TimelineBucket[]
  rows: LayoutRow[]
  itemIndexToRow: number[]
  totalLayoutHeight: number
  maxScrollTop: number
  currentScrollRatio: number
}>()

const emit = defineEmits<{
  (e: 'scrub', ratio: number, smooth: boolean): void
  (e: 'scrollExtreme', where: 'top' | 'bottom'): void
  (e: 'scrubbingChange', val: boolean): void
}>()

const rulerTrackEl = ref<HTMLElement | null>(null)
const rulerTrackHeight = ref(560)
const rulerHovering = ref(false)
const rulerScrubbing = ref(false)
const rulerHoverRatio = ref(0)
let resizeObs: ResizeObserver | null = null

const rulerMode = computed<TimelineRulerMode>(() => props.timeline[0]?.mode || 'published')

function resolveBucketMajorText(
  bucket: TimelineBucket,
  mode: TimelineRulerMode,
  distinctYears: number,
  distinctMonths: number,
): string {
  if (mode === 'likes' || mode === 'page') {
    return bucket.major_label || bucket.label
  }
  if (mode === 'crawled') {
    if (distinctYears >= 2 && bucket.year > 0) return String(bucket.year)
    if (distinctMonths >= 2 && bucket.month > 0) return `${bucket.month}月`
    if (bucket.month > 0 && bucket.day) return `${bucket.month}/${bucket.day}`
    return bucket.major_label || (bucket.year > 0 ? String(bucket.year) : bucket.label)
  }
  if (distinctYears >= 2 && bucket.year > 0) return String(bucket.year)
  if (distinctMonths >= 2 && bucket.month > 0) return `${bucket.month}月`
  return bucket.major_label || (bucket.year > 0 ? String(bucket.year) : bucket.label)
}

// 构建 Windows 10「照片」风格动态比例尺（跟随排序模式切换发布时间 / 入库时间 / 点赞数量 / 收藏时间 / 页码）
const rulerMarks = computed<RulerMark[]>(() => {
  const buckets = props.timeline
  const rows = props.rows
  if (buckets.length === 0 || rows.length === 0) return []

  const mode = rulerMode.value
  const maxSc = props.maxScrollTop
  const trackH = Math.max(180, rulerTrackHeight.value)
  const rawPoints = buckets.map((b, idx) => {
    const rIdx = props.itemIndexToRow[b.first_index] ?? 0
    const row = rows[rIdx]
    const rowTop = row ? row.top : 0
    let ratio =
      maxSc > 0
        ? Math.min(1, Math.max(0, rowTop / maxSc))
        : buckets.length > 1
          ? idx / (buckets.length - 1)
          : 0
    if (idx === buckets.length - 1 && buckets.length > 1 && maxSc > 0 && ratio < 0.96) {
      ratio = Math.max(ratio, Math.min(1, (rowTop + (row?.height || 0)) / Math.max(1, props.totalLayoutHeight)))
    }
    return { bucket: b, ratio, scrollTarget: maxSc > 0 ? Math.min(maxSc, rowTop) : 0 }
  })

  const yearSet = new Set<number>()
  const monthSet = new Set<string>()
  for (const b of buckets) {
    if (b.year > 0) {
      yearSet.add(b.year)
      if (b.month > 0) monthSet.add(`${b.year}-${b.month}`)
    }
  }
  const distinctYears = yearSet.size
  const distinctMonths = monthSet.size

  const majorFirstMap = new Map<string, { text: string; ratio: number; scrollTarget: number }>()
  for (const pt of rawPoints) {
    const text = resolveBucketMajorText(pt.bucket, mode, distinctYears, distinctMonths)
    if (!text) continue
    if (!majorFirstMap.has(text)) {
      majorFirstMap.set(text, { text, ratio: pt.ratio, scrollTarget: pt.scrollTarget })
    }
  }

  const majorEntries = Array.from(majorFirstMap.values())
  const acceptedMajors: Array<{ text: string; ratio: number; scrollTarget: number }> = []
  for (let i = 0; i < majorEntries.length; i++) {
    const mpt = majorEntries[i]
    const isLast = i === majorEntries.length - 1
    const prev = acceptedMajors[acceptedMajors.length - 1]
    if (!prev) {
      acceptedMajors.push({ text: mpt.text, ratio: mpt.ratio, scrollTarget: mpt.scrollTarget })
    } else {
      const distPx = Math.abs(mpt.ratio - prev.ratio) * trackH
      if (distPx >= 20) {
        acceptedMajors.push({ text: mpt.text, ratio: mpt.ratio, scrollTarget: mpt.scrollTarget })
      } else if (isLast && acceptedMajors.length > 1) {
        acceptedMajors[acceptedMajors.length - 1] = {
          text: mpt.text,
          ratio: Math.max(prev.ratio, mpt.ratio),
          scrollTarget: mpt.scrollTarget,
        }
      }
    }
  }

  const marks: RulerMark[] = acceptedMajors.map((m) => ({
    key: `m-${m.text}`,
    kind: 'year',
    text: m.text,
    ratio: m.ratio,
    scrollTarget: m.scrollTarget,
  }))

  let lastDotPx = -999
  for (const pt of rawPoints) {
    const px = pt.ratio * trackH
    if (acceptedMajors.some((m) => Math.abs(m.ratio * trackH - px) < 14)) continue
    if (px - lastDotPx < 12) continue
    lastDotPx = px
    marks.push({
      key: `d-${pt.bucket.key}`,
      kind: 'dot',
      text: '',
      ratio: pt.ratio,
      scrollTarget: pt.scrollTarget,
    })
  }
  return marks
})

// 根据鼠标在比例尺上的位置与当前排序方式，实时反查对应悬浮角标文本
const rulerHoverDateLabel = computed(() => {
  const rows = props.rows
  if (rows.length === 0) return ''
  const targetY = rulerHoverRatio.value * props.maxScrollTop
  let lo = 0
  let hi = rows.length - 1
  let hitRow = rows[0]
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    if (rows[mid].top <= targetY + 4) {
      hitRow = rows[mid]
      lo = mid + 1
    } else {
      hi = mid - 1
    }
  }
  const cell = hitRow?.cells[0]
  const item = cell?.item
  const mode = rulerMode.value

  if (mode === 'likes' && item) {
    const likes = Math.max(0, Math.floor(Number(item.like_count) || 0))
    return `点赞 ${likes.toLocaleString('zh-CN')}`
  }
  if (mode === 'crawled' && item) {
    const ts = Number(item.crawled_at || 0)
    if (ts > 0) {
      const d = new Date(ts * 1000)
      return `入库 ${d.getFullYear()}年${d.getMonth() + 1}月${d.getDate()}日`
    }
  }
  if (mode === 'favorited' && item) {
    const ts = Number(item.favorited_at || item.published_at || 0)
    if (ts > 0) {
      const d = new Date(ts * 1000)
      return `收藏 ${d.getFullYear()}年${d.getMonth() + 1}月`
    }
  }
  if (mode === 'page' && cell) {
    return `第 ${cell.index + 1} 页`
  }
  if (item && item.published_at > 0) {
    const d = new Date(item.published_at * 1000)
    return `发布 ${d.getFullYear()}年${d.getMonth() + 1}月`
  }
  if (props.timeline.length > 0) {
    const idx = Math.min(
      props.timeline.length - 1,
      Math.max(0, Math.round(rulerHoverRatio.value * (props.timeline.length - 1))),
    )
    const b = props.timeline[idx]
    return b.label || (b.year > 0 ? `${b.year}年${b.month}月` : '')
  }
  return ''
})

function updateRatioFromClientY(clientY: number): number {
  if (!rulerTrackEl.value) return 0
  const rect = rulerTrackEl.value.getBoundingClientRect()
  if (rect.height <= 0) return 0
  const r = Math.min(1, Math.max(0, (clientY - rect.top) / rect.height))
  rulerHoverRatio.value = r
  return r
}

function onRulerMouseMove(ev: MouseEvent) {
  rulerHovering.value = true
  updateRatioFromClientY(ev.clientY)
}

function onRulerMouseLeave() {
  if (!rulerScrubbing.value) rulerHovering.value = false
}

function onRulerMouseDown(ev: MouseEvent) {
  if (ev.button !== 0) return
  ev.preventDefault()
  rulerScrubbing.value = true
  rulerHovering.value = true
  emit('scrubbingChange', true)
  emit('scrub', updateRatioFromClientY(ev.clientY), false)
}

function onWinScrubMove(ev: MouseEvent) {
  if (!rulerScrubbing.value) return
  emit('scrub', updateRatioFromClientY(ev.clientY), false)
}

function onWinScrubUp() {
  if (!rulerScrubbing.value) return
  rulerScrubbing.value = false
  rulerHovering.value = false
  emit('scrubbingChange', false)
}

function measureTrack() {
  if (rulerTrackEl.value) {
    rulerTrackHeight.value = Math.max(160, rulerTrackEl.value.clientHeight)
  }
}

onMounted(() => {
  measureTrack()
  if (rulerTrackEl.value) {
    resizeObs = new ResizeObserver(() => measureTrack())
    resizeObs.observe(rulerTrackEl.value)
  }
  window.addEventListener('mousemove', onWinScrubMove)
  window.addEventListener('mouseup', onWinScrubUp)
})

onBeforeUnmount(() => {
  resizeObs?.disconnect()
  window.removeEventListener('mousemove', onWinScrubMove)
  window.removeEventListener('mouseup', onWinScrubUp)
})
</script>

<template>
  <div class="win-timeline-ruler">
    <button
      type="button"
      class="tl-arrow-btn"
      data-tip="回到顶部"
      @click="emit('scrollExtreme', 'top')"
      v-html="ICONS.tlUp"
    ></button>

    <div
      ref="rulerTrackEl"
      class="tl-track"
      @mousemove="onRulerMouseMove"
      @mouseleave="onRulerMouseLeave"
      @mousedown="onRulerMouseDown"
    >
      <div class="tl-current-bar" :style="{ top: `${currentScrollRatio * 100}%` }"></div>

      <template v-for="mk in rulerMarks" :key="mk.key">
        <span v-if="mk.kind === 'year'" class="tl-year-label" :style="{ top: `${mk.ratio * 100}%` }">
          {{ mk.text }}
        </span>
        <span v-else class="tl-month-dot" :style="{ top: `${mk.ratio * 100}%` }"></span>
      </template>

      <template v-if="(rulerHovering || rulerScrubbing) && rulerHoverDateLabel">
        <div class="tl-hover-tick" :style="{ top: `${rulerHoverRatio * 100}%` }"></div>
        <div class="tl-hover-badge" :style="{ top: `${rulerHoverRatio * 100}%` }">
          {{ rulerHoverDateLabel }}
        </div>
      </template>
    </div>

    <button
      type="button"
      class="tl-arrow-btn"
      data-tip="跳到底部"
      @click="emit('scrollExtreme', 'bottom')"
      v-html="ICONS.tlDown"
    ></button>
  </div>
</template>

<style scoped>
.win-timeline-ruler {
  width: 44px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 2px 0;
  user-select: none;
  position: relative;
  z-index: 20;
}
.tl-arrow-btn {
  width: 28px;
  height: 18px;
  background: transparent;
  border: none;
  color: var(--text-muted);
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  flex-shrink: 0;
  border-radius: 3px;
  transition: color 0.12s ease, background 0.12s ease;
}
.tl-arrow-btn:hover { color: var(--text-primary); background: var(--bg-hover); }
.tl-track {
  position: relative;
  flex: 1;
  width: 100%;
  margin: 6px 0;
  cursor: pointer;
}
.tl-current-bar {
  position: absolute;
  left: 4px;
  right: 4px;
  height: 2px;
  background: var(--ruler-indicator);
  border-radius: 2px;
  transform: translateY(-50%);
  pointer-events: none;
  z-index: 3;
}
.tl-year-label {
  position: absolute;
  right: 5px;
  transform: translateY(-50%);
  font-size: 11px;
  font-weight: 500;
  color: var(--text-secondary);
  line-height: 1;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
  pointer-events: none;
  letter-spacing: 0.2px;
}
.tl-month-dot {
  position: absolute;
  right: 10px;
  width: 3px;
  height: 3px;
  border-radius: 50%;
  background: var(--text-muted);
  transform: translateY(-50%);
  pointer-events: none;
}
.tl-hover-tick {
  position: absolute;
  left: 6px;
  right: 4px;
  height: 2px;
  background: var(--text-secondary);
  border-radius: 1px;
  transform: translateY(-50%);
  pointer-events: none;
  z-index: 4;
}
.tl-hover-badge {
  position: absolute;
  right: 48px;
  transform: translateY(-50%);
  background: var(--dialog-card-bg);
  border: 1px solid var(--dialog-border);
  color: var(--text-primary);
  font-size: 12px;
  font-weight: 500;
  padding: 5px 11px;
  border-radius: 6px;
  white-space: nowrap;
  box-shadow: var(--shadow-menu);
  pointer-events: none;
  z-index: 30;
}
</style>
