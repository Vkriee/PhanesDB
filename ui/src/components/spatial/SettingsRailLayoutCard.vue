<!-- @role: 沉浸空间设置弹窗「图片排列」配置卡片 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, watch } from 'vue'
import {
  DEFAULT_SPATIAL_RAIL_PREFS,
  normalizeSpatialRailPrefs,
  SPATIAL_RAIL_LIMITS,
} from '../../composables/spatial/spatialRailLayoutCore'
import type { SpatialRailLayoutMode, SpatialRailPreferences } from '../../types/system'

const props = defineProps<{
  value?: Partial<SpatialRailPreferences> | null
}>()

const emit = defineEmits<{
  (e: 'update', next: SpatialRailPreferences): void
}>()

type NumericField = Exclude<keyof SpatialRailPreferences, 'layout_mode'>

const MODE_OPTIONS: ReadonlyArray<{ value: SpatialRailLayoutMode; label: string; desc: string }> = [
  { value: 'interlocked', label: '嵌合', desc: '紧贴上一行底部错落咬合，消除上下空洞' },
  { value: 'separated', label: '分离', desc: '保持多条独立水平轨道排布' },
]

const PADDING_FIELDS: ReadonlyArray<{ key: NumericField; label: string }> = [
  { key: 'padding_top', label: '顶部' },
  { key: 'padding_bottom', label: '底部' },
  { key: 'padding_left', label: '左侧' },
  { key: 'padding_right', label: '右侧' },
]

const draft = reactive<SpatialRailPreferences>({ ...DEFAULT_SPATIAL_RAIL_PREFS })
let flushTimer: ReturnType<typeof setTimeout> | null = null

function syncDraft(raw?: Partial<SpatialRailPreferences> | null): void {
  Object.assign(draft, normalizeSpatialRailPrefs(raw))
}

watch(
  () => props.value,
  (val) => {
    if (flushTimer === null) syncDraft(val)
  },
  { immediate: true, deep: true },
)

const isDefault = computed(() =>
  (Object.keys(DEFAULT_SPATIAL_RAIL_PREFS) as Array<keyof SpatialRailPreferences>).every(
    (k) => draft[k] === DEFAULT_SPATIAL_RAIL_PREFS[k],
  ),
)

const activeModeDesc = computed(
  () => MODE_OPTIONS.find((m) => m.value === draft.layout_mode)?.desc || '',
)

function clearFlushTimer(): void {
  if (flushTimer !== null) {
    clearTimeout(flushTimer)
    flushTimer = null
  }
}

function emitCurrent(): void {
  clearFlushTimer()
  emit('update', normalizeSpatialRailPrefs(draft))
}

function scheduleEmit(): void {
  clearFlushTimer()
  flushTimer = setTimeout(() => {
    flushTimer = null
    emit('update', normalizeSpatialRailPrefs(draft))
  }, 60)
}

function setMode(mode: SpatialRailLayoutMode): void {
  if (draft.layout_mode === mode) return
  draft.layout_mode = mode
  emitCurrent()
}

function clampField(key: NumericField, raw: number): number {
  const lim = SPATIAL_RAIL_LIMITS[key]
  if (!Number.isFinite(raw)) return DEFAULT_SPATIAL_RAIL_PREFS[key]
  return Math.min(lim.max, Math.max(lim.min, Math.round(raw)))
}

function onSliderInput(key: NumericField, ev: Event): void {
  const val = Number((ev.target as HTMLInputElement).value)
  if (!Number.isFinite(val)) return
  draft[key] = clampField(key, val)
  scheduleEmit()
}

function onNumberCommit(key: NumericField, ev: Event): void {
  const val = Number((ev.target as HTMLInputElement).value)
  draft[key] = clampField(key, val)
  ;(ev.target as HTMLInputElement).value = String(draft[key])
  emitCurrent()
}

function onReset(): void {
  syncDraft(DEFAULT_SPATIAL_RAIL_PREFS)
  emitCurrent()
}

onBeforeUnmount(clearFlushTimer)
</script>

<template>
  <div class="srl-card">
    <div class="srl-row" :data-tip="activeModeDesc">
      <div class="srl-row-info">
        <span class="srl-label">排列方式</span>
        <span class="srl-desc info-detail-only">{{ activeModeDesc }}</span>
      </div>
      <div class="srl-head-actions">
        <div class="srl-segmented" role="group" aria-label="图片排列方式">
          <button
            v-for="opt in MODE_OPTIONS"
            :key="opt.value"
            type="button"
            class="srl-seg-btn"
            :class="{ 'is-active': draft.layout_mode === opt.value }"
            :aria-pressed="draft.layout_mode === opt.value"
            :data-tip="opt.desc"
            @click="setMode(opt.value)"
          >
            {{ opt.label }}
          </button>
        </div>
        <button
          type="button"
          class="srl-reset-btn"
          :disabled="isDefault"
          @click="onReset"
        >
          恢复默认
        </button>
      </div>
    </div>

    <div class="srl-row" data-tip="默认 3 行（作用于搜索与文件夹视图；主页默认收藏夹为自由矩形拼图）">
      <div class="srl-row-info">
        <span class="srl-label">图片行数</span>
        <span class="srl-desc info-detail-only">默认 3 行（作用于搜索与文件夹视图；主页默认收藏夹为自由矩形拼图）</span>
      </div>
      <div class="srl-control">
        <input
          type="range"
          class="srl-slider"
          :min="SPATIAL_RAIL_LIMITS.rows.min"
          :max="SPATIAL_RAIL_LIMITS.rows.max"
          step="1"
          :value="draft.rows"
          aria-label="图片行数"
          @input="onSliderInput('rows', $event)"
          @change="emitCurrent"
        />
        <input
          type="number"
          class="srl-num"
          :min="SPATIAL_RAIL_LIMITS.rows.min"
          :max="SPATIAL_RAIL_LIMITS.rows.max"
          step="1"
          :value="draft.rows"
          aria-label="图片行数数值"
          @change="onNumberCommit('rows', $event)"
        />
        <span class="srl-unit">行</span>
      </div>
    </div>

    <div
      class="srl-row"
      :data-tip="`控制主页收藏拼图聚簇距离舞台四周边缘的留白（默认 ${DEFAULT_SPATIAL_RAIL_PREFS.mosaic_edge_padding} px，叠加在顶/底栏安全区之上）`"
    >
      <div class="srl-row-info">
        <span class="srl-label">拼图离边缘距离</span>
        <span class="srl-desc info-detail-only">控制主页收藏拼图聚簇距离舞台四周边缘的留白（默认 {{ DEFAULT_SPATIAL_RAIL_PREFS.mosaic_edge_padding }} px，叠加在顶/底栏安全区之上）</span>
      </div>
      <div class="srl-control">
        <input
          type="range"
          class="srl-slider"
          :min="SPATIAL_RAIL_LIMITS.mosaic_edge_padding.min"
          :max="SPATIAL_RAIL_LIMITS.mosaic_edge_padding.max"
          step="2"
          :value="draft.mosaic_edge_padding"
          aria-label="拼图离边缘距离"
          @input="onSliderInput('mosaic_edge_padding', $event)"
          @change="emitCurrent"
        />
        <input
          type="number"
          class="srl-num"
          :min="SPATIAL_RAIL_LIMITS.mosaic_edge_padding.min"
          :max="SPATIAL_RAIL_LIMITS.mosaic_edge_padding.max"
          step="1"
          :value="draft.mosaic_edge_padding"
          aria-label="拼图离边缘距离数值"
          @change="onNumberCommit('mosaic_edge_padding', $event)"
        />
        <span class="srl-unit">px</span>
      </div>
    </div>

    <div class="srl-row srl-row-stack">
      <span class="srl-label">卡片间距</span>
      <div class="srl-grid-2">
        <label class="srl-field">
          <span class="srl-field-label">行间距</span>
          <input
            type="range"
            class="srl-slider"
            :min="SPATIAL_RAIL_LIMITS.row_gap.min"
            :max="SPATIAL_RAIL_LIMITS.row_gap.max"
            step="1"
            :value="draft.row_gap"
            aria-label="行间距"
            @input="onSliderInput('row_gap', $event)"
            @change="emitCurrent"
          />
          <input
            type="number"
            class="srl-num"
            :min="SPATIAL_RAIL_LIMITS.row_gap.min"
            :max="SPATIAL_RAIL_LIMITS.row_gap.max"
            step="1"
            :value="draft.row_gap"
            aria-label="行间距数值"
            @change="onNumberCommit('row_gap', $event)"
          />
          <span class="srl-unit">px</span>
        </label>

        <label class="srl-field">
          <span class="srl-field-label">列间距</span>
          <input
            type="range"
            class="srl-slider"
            :min="SPATIAL_RAIL_LIMITS.col_gap.min"
            :max="SPATIAL_RAIL_LIMITS.col_gap.max"
            step="1"
            :value="draft.col_gap"
            aria-label="列间距"
            @input="onSliderInput('col_gap', $event)"
            @change="emitCurrent"
          />
          <input
            type="number"
            class="srl-num"
            :min="SPATIAL_RAIL_LIMITS.col_gap.min"
            :max="SPATIAL_RAIL_LIMITS.col_gap.max"
            step="1"
            :value="draft.col_gap"
            aria-label="列间距数值"
            @change="onNumberCommit('col_gap', $event)"
          />
          <span class="srl-unit">px</span>
        </label>
      </div>
    </div>

    <div class="srl-row srl-row-stack">
      <div class="srl-row-info" data-tip="控制图片网格距离舞台上下左右边缘的宽度">
        <span class="srl-label">边缘留白</span>
        <span class="srl-desc info-detail-only">控制图片网格距离舞台上下左右边缘的宽度</span>
      </div>
      <div class="srl-grid-2">
        <label v-for="pf in PADDING_FIELDS" :key="pf.key" class="srl-field">
          <span class="srl-field-label">{{ pf.label }}</span>
          <input
            type="range"
            class="srl-slider"
            :min="SPATIAL_RAIL_LIMITS[pf.key].min"
            :max="SPATIAL_RAIL_LIMITS[pf.key].max"
            step="1"
            :value="draft[pf.key]"
            :aria-label="`${pf.label}边缘留白`"
            @input="onSliderInput(pf.key, $event)"
            @change="emitCurrent"
          />
          <input
            type="number"
            class="srl-num"
            :min="SPATIAL_RAIL_LIMITS[pf.key].min"
            :max="SPATIAL_RAIL_LIMITS[pf.key].max"
            step="1"
            :value="draft[pf.key]"
            :aria-label="`${pf.label}边缘留白数值`"
            @change="onNumberCommit(pf.key, $event)"
          />
          <span class="srl-unit">px</span>
        </label>
      </div>
    </div>
  </div>
</template>

<style scoped>
.srl-card {
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-card);
  overflow: hidden;
}

.srl-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 13px 16px;
  border-bottom: 1px solid var(--border-subtle);
}

.srl-row:last-child {
  border-bottom: none;
}

.srl-row-stack {
  flex-direction: column;
  align-items: stretch;
  gap: 10px;
}

.srl-row-info {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  flex: 1;
}

.srl-label {
  font-size: calc(13px * var(--font-scale));
  font-weight: 500;
  color: var(--text-primary);
}

.srl-desc {
  font-size: calc(11.5px * var(--font-scale));
  color: var(--text-muted);
  line-height: 1.4;
}

.srl-head-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.srl-segmented {
  display: inline-grid;
  grid-template-columns: repeat(2, minmax(54px, auto));
  gap: 3px;
  padding: 3px;
  border-radius: 8px;
  background: var(--bg-input);
  border: 1px solid var(--border-subtle);
}

.srl-seg-btn {
  height: 26px;
  padding: 0 11px;
  border-radius: 6px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-secondary);
  font-size: calc(12px * var(--font-scale));
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}

.srl-seg-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.srl-seg-btn.is-active {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--text-primary);
}

.srl-reset-btn {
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

.srl-reset-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  border-color: var(--accent-border);
  color: var(--text-primary);
}

.srl-reset-btn:disabled {
  opacity: 0.45;
  cursor: default;
}

.srl-control {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.srl-grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 16px;
}

.srl-field {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.srl-field-label {
  width: 42px;
  flex-shrink: 0;
  font-size: calc(12px * var(--font-scale));
  color: var(--text-secondary);
}

.srl-slider {
  flex: 1;
  min-width: 72px;
  accent-color: var(--accent);
  cursor: pointer;
}

.srl-num {
  width: 54px;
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

.srl-num:focus {
  border-color: var(--accent-border);
}

.srl-unit {
  width: 16px;
  flex-shrink: 0;
  font-size: calc(11px * var(--font-scale));
  color: var(--text-muted);
}

@media (max-width: 760px) {
  .srl-grid-2 {
    grid-template-columns: 1fr;
  }
}
</style>
