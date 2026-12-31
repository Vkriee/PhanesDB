<!-- @role: 主页收藏夹十字多选方位选择器、内凹轮廓实时缩略预览与占屏范围滑块 -->
<script setup lang="ts">
import { computed } from 'vue'
import { clampHomeFavoritesEdgeSpan, describeHomeFavoritesEdges, HOME_FAVORITES_EDGE_SPAN_LIMITS,
  normalizeHomeFavoritesEdges, toggleHomeFavoritesEdge } from '../../composables/spatial/wallpaperPrefs'
import type { HomeFavoritesEdge } from '../../types/system'

const props = withDefaults(
  defineProps<{
    edges?: ReadonlyArray<HomeFavoritesEdge>
    edgeSpan?: number
    compact?: boolean
  }>(),
  { edges: () => [], edgeSpan: 0.42, compact: false },
)

const emit = defineEmits<{
  (e: 'updateEdges', next: HomeFavoritesEdge[]): void
  (e: 'updateEdgeSpan', next: number): void
}>()

const activeEdges = computed(() => normalizeHomeFavoritesEdges(props.edges))
const isCenterOnly = computed(() => activeEdges.value.length === 0)
const safeSpan = computed(() => clampHomeFavoritesEdgeSpan(props.edgeSpan))
const spanPercent = computed(() => Math.round(safeSpan.value * 100))
const modeSummary = computed(() => describeHomeFavoritesEdges(activeEdges.value))

const hasTop = computed(() => activeEdges.value.includes('top'))
const hasBottom = computed(() => activeEdges.value.includes('bottom'))
const hasLeft = computed(() => activeEdges.value.includes('left'))
const hasRight = computed(() => activeEdges.value.includes('right'))

function onToggle(target: HomeFavoritesEdge | 'center'): void {
  emit('updateEdges', toggleHomeFavoritesEdge(activeEdges.value, target))
}

function onSpanInput(event: Event): void {
  const raw = Number((event.target as HTMLInputElement).value)
  if (!Number.isNaN(raw)) {
    emit('updateEdgeSpan', clampHomeFavoritesEdgeSpan(raw))
  }
}

const previewPaths = computed<string[]>(() => {
  const W = 92
  const H = 50
  const padX = 4
  const padY = 4
  const x0 = padX
  const y0 = padY
  const x1 = padX + W
  const y1 = padY + H
  const span = safeSpan.value

  if (isCenterOnly.value) {
    return ['M 31 12 L 48 10 L 58 14 L 70 16 L 73 29 L 68 41 L 52 46 L 38 43 L 28 36 L 26 22 Z']
  }

  const hOpp = hasLeft.value && hasRight.value
  const vOpp = hasTop.value && hasBottom.value
  const wingW = Math.round(W * (hOpp ? Math.min(0.45, span * 0.72) : span))
  const bandH = Math.round(H * (vOpp ? Math.min(0.45, span * 0.72) : span))
  const out: string[] = []

  const concaveLeft = (top: number, bot: number, maxW: number) => {
    const midY = (top + bot) / 2
    const waist = Math.round(maxW * 0.54)
    return `M ${x0} ${top} L ${x0 + maxW} ${top} Q ${x0 + waist} ${midY} ${x0 + maxW} ${bot} L ${x0} ${bot} Z`
  }
  const concaveRight = (top: number, bot: number, maxW: number) => {
    const midY = (top + bot) / 2
    const waist = Math.round(maxW * 0.54)
    return `M ${x1} ${top} L ${x1 - maxW} ${top} Q ${x1 - waist} ${midY} ${x1 - maxW} ${bot} L ${x1} ${bot} Z`
  }
  const concaveTop = (left: number, right: number, maxH: number) => {
    const midX = (left + right) / 2
    const waist = Math.round(maxH * 0.54)
    return `M ${left} ${y0} L ${right} ${y0} L ${right} ${y0 + maxH} Q ${midX} ${y0 + waist} ${left} ${y0 + maxH} Z`
  }
  const concaveBottom = (left: number, right: number, maxH: number) => {
    const midX = (left + right) / 2
    const waist = Math.round(maxH * 0.54)
    return `M ${left} ${y1} L ${left} ${y1 - maxH} Q ${midX} ${y1 - waist} ${right} ${y1 - maxH} L ${right} ${y1} Z`
  }

  // 两边拐角：展示平滑斜向内收的 L 形
  if (hasTop.value !== hasBottom.value && hasLeft.value !== hasRight.value) {
    const tipX = hasLeft.value ? x0 + wingW : x1 - wingW
    const farX = hasLeft.value ? x1 : x0
    const farY = hasTop.value ? y1 : y0
    const baseY = hasTop.value ? y0 : y1
    const baseX = hasLeft.value ? x0 : x1
    const innerY = hasTop.value ? y0 + bandH : y1 - bandH
    const armTipH = Math.round(bandH * 0.36)
    const armEndY = hasTop.value ? y0 + armTipH : y1 - armTipH
    const wingTipW = Math.round(wingW * 0.36)
    const wingEndX = hasLeft.value ? x0 + wingTipW : x1 - wingTipW
    return [`M ${baseX} ${baseY} L ${farX} ${baseY} L ${farX} ${armEndY} Q ${tipX} ${innerY} ${wingEndX} ${farY} L ${baseX} ${farY} Z`]
  }

  const innerTop = hasTop.value ? y0 + bandH + 2 : y0
  const innerBottom = hasBottom.value ? y1 - bandH - 2 : y1
  if (hasTop.value) out.push(concaveTop(x0, x1, bandH))
  if (hasBottom.value) out.push(concaveBottom(x0, x1, bandH))
  if (hasLeft.value && innerBottom > innerTop + 2) out.push(concaveLeft(innerTop, innerBottom, wingW))
  if (hasRight.value && innerBottom > innerTop + 2) out.push(concaveRight(innerTop, innerBottom, wingW))
  return out
})
</script>

<template>
  <div class="sflp-root" :class="{ 'is-compact': compact }">
    <div class="sflp-head">
      <div class="sflp-label-wrap">
        <span class="sflp-label">主页收藏夹布局</span>
        <span class="sflp-badge">{{ modeSummary }}</span>
      </div>
      <span v-if="!compact" class="sflp-desc info-detail-only">点选上/下/左/右可多选组合，贴边对齐、内侧内凹避让壁纸主体；点「中」恢复四边不规则居中</span>
    </div>

    <div class="sflp-body">
      <div class="sflp-cross" role="group" aria-label="收藏夹贴边方位选择">
        <button type="button" class="sflp-cell sflp-top" :class="{ 'is-active': hasTop }"
          :aria-pressed="hasTop" aria-label="顶部贴边" data-tip="顶部对齐，底边内凹（可多选）" @click="onToggle('top')">上</button>
        <button type="button" class="sflp-cell sflp-left" :class="{ 'is-active': hasLeft }"
          :aria-pressed="hasLeft" aria-label="左侧贴边" data-tip="左侧对齐，右边内凹（可多选）" @click="onToggle('left')">左</button>
        <button type="button" class="sflp-cell sflp-center" :class="{ 'is-active': isCenterOnly }"
          :aria-pressed="isCenterOnly" aria-label="仅居中显示" data-tip="恢复居中四边不规则拼图" @click="onToggle('center')">中</button>
        <button type="button" class="sflp-cell sflp-right" :class="{ 'is-active': hasRight }"
          :aria-pressed="hasRight" aria-label="右侧贴边" data-tip="右侧对齐，左边内凹（可多选）" @click="onToggle('right')">右</button>
        <button type="button" class="sflp-cell sflp-bottom" :class="{ 'is-active': hasBottom }"
          :aria-pressed="hasBottom" aria-label="底部贴边" data-tip="底部对齐，顶边内凹（可多选）" @click="onToggle('bottom')">下</button>
      </div>

      <div class="sflp-preview-wrap" aria-hidden="true">
        <svg class="sflp-preview" viewBox="0 0 100 58" preserveAspectRatio="xMidYMid meet">
          <rect class="sflp-preview-frame" x="1" y="1" width="98" height="56" rx="6" />
          <path v-for="(d, idx) in previewPaths" :key="idx" class="sflp-preview-zone" :d="d" />
        </svg>
      </div>
    </div>

    <div class="sflp-span-row" :class="{ 'is-disabled': isCenterOnly }"
      :data-tip="isCenterOnly ? '仅在贴边布局下生效，当前居中模式保持四边不规则聚簇' : '调节贴边区域最宽/最高占舞台的比例'">
      <div class="sflp-span-head">
        <span class="sflp-span-label">布局范围</span>
        <span class="sflp-span-value">{{ isCenterOnly ? `未生效 · ${spanPercent}%` : `${spanPercent}%` }}</span>
      </div>
      <input class="sflp-range" type="range" :min="HOME_FAVORITES_EDGE_SPAN_LIMITS.min"
        :max="HOME_FAVORITES_EDGE_SPAN_LIMITS.max" :step="HOME_FAVORITES_EDGE_SPAN_LIMITS.step"
        :value="safeSpan" :disabled="isCenterOnly" aria-label="布局范围" @input="onSpanInput" />
    </div>
  </div>
</template>

<style scoped>
.sflp-root { display: flex; flex-direction: column; gap: 10px; }
.sflp-head { display: flex; flex-direction: column; gap: 3px; }
.sflp-label-wrap { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.sflp-label { font-size: calc(13px * var(--font-scale)); font-weight: 500; color: var(--text-primary); }
.sflp-root.is-compact .sflp-label { font-size: calc(12px * var(--font-scale)); font-weight: 400; color: var(--text-secondary); }
.sflp-badge { flex-shrink: 0; padding: 1px 8px; border-radius: 999px; background: var(--accent-soft);
  border: 1px solid var(--accent-border); color: var(--text-link); font-size: calc(10.5px * var(--font-scale)); font-weight: 600;
  line-height: 1.45; }
.sflp-desc { font-size: calc(11.5px * var(--font-scale)); color: var(--text-muted); line-height: 1.4; }
.sflp-body { display: flex; align-items: center; justify-content: space-between; gap: 14px; }
.sflp-cross { display: grid; grid-template-columns: repeat(3, 28px); grid-template-rows: repeat(3, 26px); gap: 4px; flex-shrink: 0; }
.sflp-root.is-compact .sflp-cross { grid-template-columns: repeat(3, 26px); grid-template-rows: repeat(3, 24px); gap: 3px; }
.sflp-top { grid-column: 2; grid-row: 1; }
.sflp-left { grid-column: 1; grid-row: 2; }
.sflp-center { grid-column: 2; grid-row: 2; }
.sflp-right { grid-column: 3; grid-row: 2; }
.sflp-bottom { grid-column: 2; grid-row: 3; }
.sflp-cell { display: inline-flex; align-items: center; justify-content: center; border-radius: 6px; padding: 0;
  border: 1px solid var(--border-subtle); background: var(--dialog-seg-track-bg); color: var(--text-secondary);
  font-size: calc(11px * var(--font-scale)); font-weight: 500; cursor: pointer;
  transition: background-color 0.14s ease, border-color 0.14s ease, color 0.14s ease; }
.sflp-cell:hover { background: var(--bg-hover); color: var(--text-primary); border-color: var(--border-strong); }
.sflp-cell.is-active { background: var(--accent-soft); border-color: var(--accent-border); color: var(--text-primary); font-weight: 600; }
.sflp-preview-wrap { flex: 1; display: flex; align-items: center; justify-content: flex-end; min-width: 0; }
.sflp-preview { width: 124px; height: 72px; display: block; }
.sflp-root.is-compact .sflp-preview { width: 112px; height: 65px; }
.sflp-preview-frame { fill: color-mix(in srgb, var(--bg-input) 55%, transparent); stroke: var(--border-strong); stroke-width: 1; }
.sflp-preview-zone { fill: var(--accent-soft); stroke: var(--accent); stroke-width: 1.3; stroke-linejoin: round;
  transition: d 0.18s ease, opacity 0.16s ease; }
.sflp-span-row { display: flex; flex-direction: column; gap: 6px; transition: opacity 0.14s ease; }
.sflp-span-row.is-disabled { opacity: 0.5; }
.sflp-span-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.sflp-span-label { font-size: calc(12px * var(--font-scale)); color: var(--text-secondary); }
.sflp-span-value { font-size: calc(12px * var(--font-scale)); font-weight: 500; color: var(--text-secondary); font-variant-numeric: tabular-nums; }
.sflp-range { width: 100%; height: 4px; border-radius: 999px; background: var(--border-strong); accent-color: var(--accent); cursor: pointer; }
.sflp-range:disabled { cursor: default; }
@media (prefers-reduced-motion: reduce) {
  .sflp-cell,
  .sflp-preview-zone,
  .sflp-span-row { transition: none; }
}
</style>
