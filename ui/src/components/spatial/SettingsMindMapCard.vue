<!-- @role: 沉浸空间设置弹窗「图库导图」高度与左侧分组蒙版暗度配置卡片 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  DEFAULT_MIND_MAP_PANEL_HEIGHT,
  DEFAULT_MIND_MAP_SCRIM_OPACITY,
  MIND_MAP_PANEL_HEIGHT_BASE,
  MIND_MAP_PANEL_HEIGHT_LIMITS,
  MIND_MAP_SCRIM_OPACITY_LIMITS,
  normalizeMindMapPanelHeight,
  normalizeMindMapScrimOpacity,
} from '../../composables/spatial/mindMapTreeCore'

const props = defineProps<{
  panelHeight?: number | null
  scrimOpacity?: number | null
}>()

const emit = defineEmits<{
  (e: 'update', nextHeight: number): void
  (e: 'updateScrimOpacity', nextOpacity: number): void
}>()

const draftHeight = ref<number>(normalizeMindMapPanelHeight(props.panelHeight))
const draftScrimOpacity = ref<number>(normalizeMindMapScrimOpacity(props.scrimOpacity))
const scrimMinPct = Math.round(MIND_MAP_SCRIM_OPACITY_LIMITS.min * 100)
const scrimMaxPct = Math.round(MIND_MAP_SCRIM_OPACITY_LIMITS.max * 100)
const defaultScrimPct = Math.round(DEFAULT_MIND_MAP_SCRIM_OPACITY * 100)
let flushTimer: ReturnType<typeof setTimeout> | null = null

watch(
  () => props.panelHeight,
  (val) => {
    if (flushTimer === null) {
      draftHeight.value = normalizeMindMapPanelHeight(val)
    }
  },
  { immediate: true },
)

watch(
  () => props.scrimOpacity,
  (val) => {
    draftScrimOpacity.value = normalizeMindMapScrimOpacity(val)
  },
  { immediate: true },
)

const isDefault = computed(() => draftHeight.value === DEFAULT_MIND_MAP_PANEL_HEIGHT)
const draftScrimPct = computed(() => Math.round(draftScrimOpacity.value * 100))
const isScrimDefault = computed(() => draftScrimOpacity.value === DEFAULT_MIND_MAP_SCRIM_OPACITY)

function clearFlushTimer(): void {
  if (flushTimer !== null) {
    clearTimeout(flushTimer)
    flushTimer = null
  }
}

function emitCurrent(): void {
  clearFlushTimer()
  emit('update', normalizeMindMapPanelHeight(draftHeight.value))
}

function scheduleEmit(): void {
  clearFlushTimer()
  flushTimer = setTimeout(() => {
    flushTimer = null
    emit('update', normalizeMindMapPanelHeight(draftHeight.value))
  }, 100)
}

function onSliderInput(ev: Event): void {
  const val = Number((ev.target as HTMLInputElement).value)
  if (!Number.isFinite(val)) return
  draftHeight.value = normalizeMindMapPanelHeight(val)
  scheduleEmit()
}

function onNumberCommit(ev: Event): void {
  const input = ev.target as HTMLInputElement
  const next = normalizeMindMapPanelHeight(input.value)
  draftHeight.value = next
  input.value = String(next)
  emitCurrent()
}

function onReset(): void {
  draftHeight.value = DEFAULT_MIND_MAP_PANEL_HEIGHT
  emitCurrent()
}

function onScrimSliderInput(ev: Event): void {
  const pct = Number((ev.target as HTMLInputElement).value)
  if (!Number.isFinite(pct)) return
  const next = normalizeMindMapScrimOpacity(pct / 100)
  draftScrimOpacity.value = next
  emit('updateScrimOpacity', next)
}

function onScrimNumberCommit(ev: Event): void {
  const input = ev.target as HTMLInputElement
  const rawPct = input.value.trim() === '' ? Number.NaN : Number(input.value)
  const next = normalizeMindMapScrimOpacity(Number.isFinite(rawPct) ? rawPct / 100 : undefined)
  draftScrimOpacity.value = next
  input.value = String(Math.round(next * 100))
  emit('updateScrimOpacity', next)
}

function onScrimReset(): void {
  draftScrimOpacity.value = DEFAULT_MIND_MAP_SCRIM_OPACITY
  emit('updateScrimOpacity', DEFAULT_MIND_MAP_SCRIM_OPACITY)
}

onBeforeUnmount(clearFlushTimer)
</script>

<template>
  <div class="smm-card">
    <div
      class="smm-row"
      :data-tip="`默认 ${DEFAULT_MIND_MAP_PANEL_HEIGHT} px（原基准 ${MIND_MAP_PANEL_HEIGHT_BASE} px 的 150%），窄矮视口自动钳制防溢出`"
    >
      <div class="smm-row-info">
        <span class="smm-label">图库文件夹高度</span>
        <span class="smm-desc info-detail-only">
          默认 {{ DEFAULT_MIND_MAP_PANEL_HEIGHT }} px（原基准 {{ MIND_MAP_PANEL_HEIGHT_BASE }} px 的 150%），窄矮视口自动钳制防溢出
        </span>
      </div>
      <div class="smm-control">
        <input
          type="range"
          class="smm-slider"
          :min="MIND_MAP_PANEL_HEIGHT_LIMITS.min"
          :max="MIND_MAP_PANEL_HEIGHT_LIMITS.max"
          :step="MIND_MAP_PANEL_HEIGHT_LIMITS.step"
          :value="draftHeight"
          aria-label="图库文件夹高度"
          @input="onSliderInput"
          @change="emitCurrent"
        />
        <input
          type="number"
          class="smm-num"
          :min="MIND_MAP_PANEL_HEIGHT_LIMITS.min"
          :max="MIND_MAP_PANEL_HEIGHT_LIMITS.max"
          :step="MIND_MAP_PANEL_HEIGHT_LIMITS.step"
          :value="draftHeight"
          aria-label="图库文件夹高度数值"
          @change="onNumberCommit"
        />
        <span class="smm-unit">px</span>
        <button
          type="button"
          class="smm-reset-btn"
          :disabled="isDefault"
          @click="onReset"
        >
          恢复默认
        </button>
      </div>
    </div>

    <div
      class="smm-row smm-row-divider"
      :data-tip="`纯暗度遮罩（无模糊），同时作用于「分组」展开态与文件夹左侧站点列表；默认 ${defaultScrimPct}%`"
    >
      <div class="smm-row-info">
        <span class="smm-label">左侧分组蒙版暗度</span>
        <span class="smm-desc info-detail-only">
          纯暗度遮罩（无模糊），同时作用于「分组」展开态与文件夹左侧站点列表；默认 {{ defaultScrimPct }}%
        </span>
      </div>
      <div class="smm-control">
        <input
          type="range"
          class="smm-slider"
          :min="scrimMinPct"
          :max="scrimMaxPct"
          step="1"
          :value="draftScrimPct"
          aria-label="左侧分组蒙版暗度"
          @input="onScrimSliderInput"
        />
        <input
          type="number"
          class="smm-num"
          :min="scrimMinPct"
          :max="scrimMaxPct"
          step="1"
          :value="draftScrimPct"
          aria-label="左侧分组蒙版暗度数值"
          @change="onScrimNumberCommit"
        />
        <span class="smm-unit">%</span>
        <button
          type="button"
          class="smm-reset-btn"
          :disabled="isScrimDefault"
          @click="onScrimReset"
        >
          恢复默认
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.smm-card {
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-card);
  overflow: hidden;
}

.smm-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px 16px;
  padding: 13px 16px;
}

.smm-row-divider {
  border-top: 1px solid var(--border-subtle);
}

.smm-row-info {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 180px;
  flex: 1;
}

.smm-label {
  font-size: calc(13px * var(--font-scale));
  font-weight: 500;
  color: var(--text-primary);
}

.smm-desc {
  font-size: calc(11.5px * var(--font-scale));
  color: var(--text-muted);
  line-height: 1.4;
}

.smm-control {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.smm-slider {
  width: 132px;
  accent-color: var(--accent);
  cursor: pointer;
}

.smm-num {
  width: 62px;
  height: 26px;
  padding: 0 6px;
  border-radius: 6px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-primary);
  font-size: calc(12px * var(--font-scale));
  font-variant-numeric: tabular-nums;
  text-align: center;
  outline: none;
}

.smm-num:focus {
  border-color: var(--accent-border);
}

.smm-unit {
  width: 18px;
  flex-shrink: 0;
  font-size: calc(11px * var(--font-scale));
  color: var(--text-muted);
}

.smm-reset-btn {
  height: 28px;
  padding: 0 10px;
  border-radius: 7px;
  border: 1px solid var(--border-strong);
  background: var(--bg-elevated);
  color: var(--text-secondary);
  font-size: calc(11.5px * var(--font-scale));
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}

.smm-reset-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  border-color: var(--accent-border);
  color: var(--text-primary);
}

.smm-reset-btn:disabled {
  opacity: 0.45;
  cursor: default;
}
</style>
