<!-- @role: 条漫页码比例尺：按页排列的右侧滚动条（与图集文件夹同款） -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { findPageAt } from '../../composables/stripLayout'
import { ICONS } from '../../icons'

const props = defineProps<{
  scrollEl: HTMLElement | null
  /** 页占位盒前缀和（长度 = 页数 + 1） */
  offsets: Float64Array
  /** 页列表上方的额外内容高度 */
  inset: number
  currentPage: number
}>()

const trackEl = ref<HTMLElement | null>(null)
const trackH = ref(400)
const scrollTop = ref(0)
const maxScroll = ref(0)
const hovering = ref(false)
const scrubbing = ref(false)
const hoverRatio = ref(0)
let trackObs: ResizeObserver | null = null
let scrollObs: ResizeObserver | null = null

const totalPages = computed(() => Math.max(0, props.offsets.length - 1))
const scrollRatio = computed(() => (maxScroll.value > 0 ? Math.min(1, scrollTop.value / maxScroll.value) : 0))

interface Mark {
  key: string
  kind: 'label' | 'dot'
  text: string
  ratio: number
}

// 页码刻度：首页必标，其余按 ≥22px 间距标整齐页码；其间补小圆点
const marks = computed<Mark[]>(() => {
  const n = totalPages.value
  const max = maxScroll.value
  if (n === 0 || max <= 0) return []
  const h = Math.max(160, trackH.value)
  const ratioOf = (i: number) => Math.min(1, Math.max(0, (props.offsets[i] + props.inset) / max))
  const out: Mark[] = []
  let lastLabelPx = -999
  let lastDotPx = -999
  for (let i = 0; i < n; i++) {
    const r = ratioOf(i)
    const px = r * h
    const pageNo = i + 1
    const round = pageNo === 1 || pageNo % 10 === 0 || pageNo === n
    if (round && px - lastLabelPx >= 22) {
      out.push({ key: `l-${i}`, kind: 'label', text: String(pageNo), ratio: r })
      lastLabelPx = px
      lastDotPx = px
    } else if (px - lastDotPx >= 12 && Math.abs(px - lastLabelPx) >= 14) {
      out.push({ key: `d-${i}`, kind: 'dot', text: '', ratio: r })
      lastDotPx = px
    }
  }
  return out
})

const hoverLabel = computed(() => {
  const n = totalPages.value
  if (n === 0) return ''
  const y = hoverRatio.value * maxScroll.value - props.inset
  return `第 ${findPageAt(props.offsets, y) + 1} 页`
})

function measure() {
  const el = props.scrollEl
  if (el) {
    scrollTop.value = el.scrollTop
    maxScroll.value = Math.max(0, el.scrollHeight - el.clientHeight)
  }
  if (trackEl.value) trackH.value = Math.max(160, trackEl.value.clientHeight)
}

function onScroll() {
  const el = props.scrollEl
  if (!el) return
  scrollTop.value = el.scrollTop
  maxScroll.value = Math.max(0, el.scrollHeight - el.clientHeight)
}

function ratioFromY(clientY: number): number {
  if (!trackEl.value) return 0
  const rect = trackEl.value.getBoundingClientRect()
  if (rect.height <= 0) return 0
  const r = Math.min(1, Math.max(0, (clientY - rect.top) / rect.height))
  hoverRatio.value = r
  return r
}

function scrubTo(ratio: number) {
  props.scrollEl?.scrollTo({ top: ratio * maxScroll.value, behavior: 'auto' })
}

function onMove(ev: MouseEvent) {
  hovering.value = true
  ratioFromY(ev.clientY)
}

function onLeave() {
  if (!scrubbing.value) hovering.value = false
}

function onDown(ev: MouseEvent) {
  if (ev.button !== 0) return
  ev.preventDefault()
  scrubbing.value = true
  hovering.value = true
  scrubTo(ratioFromY(ev.clientY))
}

function onWinMove(ev: MouseEvent) {
  if (scrubbing.value) scrubTo(ratioFromY(ev.clientY))
}

function onWinUp() {
  if (!scrubbing.value) return
  scrubbing.value = false
  hovering.value = false
}

function toExtreme(where: 'top' | 'bottom') {
  props.scrollEl?.scrollTo({ top: where === 'top' ? 0 : maxScroll.value, behavior: 'auto' })
}

function bindScroll(el: HTMLElement | null, prev: HTMLElement | null) {
  prev?.removeEventListener('scroll', onScroll)
  scrollObs?.disconnect()
  if (!el) return
  el.addEventListener('scroll', onScroll, { passive: true })
  scrollObs = new ResizeObserver(measure)
  scrollObs.observe(el)
  measure()
}

watch(() => props.scrollEl, bindScroll)
watch(
  () => [props.offsets, props.inset],
  async () => {
    await nextTick()
    measure()
  },
)

onMounted(() => {
  if (trackEl.value) {
    trackObs = new ResizeObserver(measure)
    trackObs.observe(trackEl.value)
  }
  bindScroll(props.scrollEl, null)
  window.addEventListener('mousemove', onWinMove)
  window.addEventListener('mouseup', onWinUp)
})

onBeforeUnmount(() => {
  props.scrollEl?.removeEventListener('scroll', onScroll)
  trackObs?.disconnect()
  scrollObs?.disconnect()
  window.removeEventListener('mousemove', onWinMove)
  window.removeEventListener('mouseup', onWinUp)
})
</script>

<template>
  <div class="strip-ruler">
    <button type="button" class="tl-arrow-btn" data-tip="回到顶部" @click="toExtreme('top')" v-html="ICONS.tlUp"></button>

    <div ref="trackEl" class="tl-track" @mousemove="onMove" @mouseleave="onLeave" @mousedown="onDown">
      <div class="tl-current-bar" :style="{ top: `${scrollRatio * 100}%` }"></div>

      <template v-for="mk in marks" :key="mk.key">
        <span v-if="mk.kind === 'label'" class="tl-year-label" :style="{ top: `${mk.ratio * 100}%` }">{{ mk.text }}</span>
        <span v-else class="tl-month-dot" :style="{ top: `${mk.ratio * 100}%` }"></span>
      </template>

      <template v-if="(hovering || scrubbing) && hoverLabel">
        <div class="tl-hover-tick" :style="{ top: `${hoverRatio * 100}%` }"></div>
        <div class="tl-hover-badge" :style="{ top: `${hoverRatio * 100}%` }">{{ hoverLabel }}</div>
      </template>
    </div>

    <button type="button" class="tl-arrow-btn" data-tip="跳到底部" @click="toExtreme('bottom')" v-html="ICONS.tlDown"></button>
  </div>
</template>

<style scoped>
.strip-ruler {
  position: absolute;
  right: 0;
  top: 52px;
  bottom: 8px;
  width: 44px;
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 2px 0;
  user-select: none;
  z-index: 29;
  background: var(--surface-transparent);
  border-radius: 8px 0 0 8px;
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
