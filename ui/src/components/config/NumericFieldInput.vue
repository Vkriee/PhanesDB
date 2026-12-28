<script setup lang="ts">
import { computed } from 'vue'
import { ICONS } from '../../icons'
import { clampNumber } from '../../composables/usePluginConfig'

const props = defineProps<{
  field: Record<string, any>
  value: any
  unit: string
  useSlider: boolean
  sliderDraft: number
  nullable?: boolean
}>()

const emit = defineEmits<{
  (e: 'update', value: number | null): void
  (e: 'update:sliderDraft', value: number): void
}>()

const sliderPercent = computed(() => {
  const min = Number(props.field.min ?? 0)
  const max = Number(props.field.max ?? 1)
  if (max <= min) return 0
  return Math.max(0, Math.min(100, ((props.sliderDraft - min) / (max - min)) * 100))
})

function stepNumber(delta: number) {
  const step = Number(props.field.step ?? 1)
  const cur = Number(props.value ?? props.field.min ?? 0)
  const next = clampNumber(cur + delta * step, props.field.min, props.field.max, step)
  if (next !== cur) emit('update', next)
}

function commitNumberInput(ev: Event) {
  const el = ev.target as HTMLInputElement
  if (props.nullable && el.value.trim() === '') {
    el.value = props.value != null ? String(props.value) : ''
    emit('update', null)
    return
  }
  const raw = Number(el.value)
  const clamped = clampNumber(raw, props.field.min, props.field.max, props.field.step)
  el.value = String(clamped)
  emit('update', clamped)
}

function onSliderInput(ev: Event) {
  emit('update:sliderDraft', Number((ev.target as HTMLInputElement).value))
}

function onSliderCommit() {
  const clamped = clampNumber(
    props.sliderDraft,
    props.field.min,
    props.field.max,
    props.field.step,
  )
  emit('update:sliderDraft', clamped)
  emit('update', clamped)
}
</script>

<template>
  <!-- 比例/阈值类：Fluent 深色滑块 -->
  <div v-if="useSlider" class="slider-wrap">
    <span class="slider-bound">{{ field.min }}</span>
    <input
      type="range"
      class="fluent-slider"
      :min="field.min"
      :max="field.max"
      :step="field.step"
      :value="sliderDraft"
      :style="{ '--slider-pct': `${sliderPercent}%` }"
      @input="onSliderInput"
      @change="onSliderCommit"
    />
    <span class="slider-bound">{{ field.max }}</span>
  </div>

  <!-- 数值类：Fluent 深色步进器 -->
  <div v-else class="stepper-wrap">
    <button
      type="button"
      class="stepper-btn"
      :disabled="field.min !== undefined && Number(value ?? 0) <= Number(field.min)"
      data-tip="减少"
      @click="stepNumber(-1)"
    >
      <span class="btn-svg" v-html="ICONS.minus"></span>
    </button>
    <input
      type="number"
      class="stepper-input"
      :min="field.min"
      :max="field.max"
      :step="field.step"
      :value="value"
      @change="commitNumberInput"
    />
    <span v-if="unit" class="stepper-unit">{{ unit }}</span>
    <button
      type="button"
      class="stepper-btn"
      :disabled="field.max !== undefined && Number(value ?? 0) >= Number(field.max)"
      data-tip="增加"
      @click="stepNumber(1)"
    >
      <span class="btn-svg" v-html="ICONS.plus"></span>
    </button>
  </div>
</template>

<style scoped>
.slider-wrap {
  display: flex;
  align-items: center;
  gap: 10px;
  height: 34px;
  padding: 0 10px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
}
.slider-bound {
  font-size: 11px;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
  min-width: 22px;
  text-align: center;
}
.fluent-slider {
  flex: 1;
  -webkit-appearance: none;
  appearance: none;
  height: 4px;
  border-radius: 999px;
  background: linear-gradient(
    to right,
    var(--accent) 0%,
    var(--accent) var(--slider-pct, 50%),
    var(--border-strong) var(--slider-pct, 50%),
    var(--border-strong) 100%
  );
  outline: none;
  cursor: pointer;
}
.fluent-slider::-webkit-slider-thumb {
  -webkit-appearance: none;
  appearance: none;
  width: 15px;
  height: 15px;
  border-radius: 50%;
  background: var(--accent);
  border: 3px solid var(--bg-input);
  box-shadow: 0 0 0 1px var(--border-control);
  transition: transform 0.12s ease;
}
.fluent-slider::-webkit-slider-thumb:hover {
  transform: scale(1.12);
}

.stepper-wrap {
  display: flex;
  align-items: center;
  height: 34px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  overflow: hidden;
  transition: border-color 0.14s ease;
}
.stepper-wrap:hover {
  border-color: var(--border-strong);
}
.stepper-wrap:focus-within {
  border-color: var(--accent);
}
.stepper-btn {
  width: 32px;
  height: 100%;
  border: none;
  background: transparent;
  color: var(--text-secondary);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: background 0.12s ease, color 0.12s ease;
  flex-shrink: 0;
}
.stepper-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.stepper-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}
.btn-svg {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.stepper-input {
  flex: 1;
  min-width: 0;
  height: 100%;
  border: none;
  background: transparent;
  color: var(--text-primary);
  text-align: center;
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
  outline: none;
  padding: 0 4px;
}
.stepper-unit {
  font-size: 11px;
  color: var(--text-muted);
  padding-right: 6px;
  flex-shrink: 0;
  user-select: none;
}
</style>
