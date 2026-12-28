<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  clampNumber,
  inferFieldUnit,
  isSliderNumberField,
  parseFieldLabel,
} from '../../composables/usePluginConfig'
import { computeFieldInheritance } from '../../utils/pluginsGlobalSchema'
import FluentSelect from '../FluentSelect.vue'
import type { LlmCatalogContext } from '../../composables/llm/useLlmModelCatalog'
import FolderPathInput from './FolderPathInput.vue'
import LlmModelSelectField from './LlmModelSelectField.vue'
import NumericFieldInput from './NumericFieldInput.vue'
import PluginActionJobRow from './PluginActionJobRow.vue'
import SecretFieldInput from './SecretFieldInput.vue'
import TagChipInput from './TagChipInput.vue'

const props = defineProps<{
  field: Record<string, any>
  value: any
  pluginId?: string
  formConfig?: Record<string, any>
  inheritable?: boolean
  globalFallback?: any
  llmContext?: LlmCatalogContext
}>()

const emit = defineEmits<{
  (e: 'update', value: any): void
  (e: 'pickFolder', field: Record<string, any>): void
  (e: 'openFolder', path: string): void
  (e: 'notify', text: string): void
}>()

const sliderDraft = ref<number>(0)

const parsed = computed(() => parseFieldLabel(props.field))
const unit = computed(() => inferFieldUnit(props.field))
const useSlider = computed(() => isSliderNumberField(props.field))

const isStackedLayout = computed(() =>
  ['textarea', 'secret_textarea', 'string_list', 'tag_list', 'folder_path'].includes(
    props.field.type,
  ),
)

const stringListCount = computed(() => {
  if (!Array.isArray(props.value)) return 0
  return props.value.filter((x: any) => String(x || '').trim()).length
})

const inheritance = computed(() =>
  computeFieldInheritance(props.field, props.value, Boolean(props.inheritable), props.globalFallback),
)
const isInheriting = computed(() => inheritance.value.isInheriting)
const effectiveValue = computed(() => inheritance.value.effectiveValue)
const effectivePlaceholder = computed(() => inheritance.value.effectivePlaceholder)

function resetToGlobal() {
  emit(
    'update',
    ['folder_path', 'text', 'textarea', 'secret_text'].includes(props.field.type) ? '' : null,
  )
}

watch(
  () => effectiveValue.value,
  (val) => {
    if (useSlider.value) {
      sliderDraft.value = clampNumber(
        Number(val ?? props.field.min ?? 0),
        props.field.min,
        props.field.max,
        props.field.step,
      )
    }
  },
  { immediate: true },
)

function onRowClick() {
  if (props.field.type === 'boolean') {
    emit('update', !Boolean(effectiveValue.value))
  }
}
</script>

<template>
  <PluginActionJobRow
    v-if="field.type === 'action_job' && pluginId"
    :plugin-id="pluginId"
    :field="field"
    :form-config="formConfig"
    @notify="emit('notify', $event)"
  />
  <div
    v-else
    class="setting-row"
    :class="{
      stacked: isStackedLayout,
      clickable: field.type === 'boolean',
    }"
    :role="field.type === 'boolean' ? 'switch' : undefined"
    :aria-checked="field.type === 'boolean' ? Boolean(effectiveValue) : undefined"
    @click="onRowClick"
  >
    <!-- 左侧标题与副说明 -->
    <div class="row-meta" :data-tip="parsed.hint || undefined">
      <div class="row-title-line">
        <span class="row-title">{{ parsed.title }}</span>
        <span v-if="inheritable && isInheriting" class="row-chip" data-tip="当前使用全局默认设置">
          全局
        </span>
        <button
          v-else-if="inheritable && !field.hide_reset_global"
          type="button"
          class="reset-global-btn"
          data-tip="清除单独设置，改回使用全局默认设置"
          @click.stop="resetToGlobal"
        >
          恢复全局
        </button>
        <span
          v-if="field.type === 'string_list' || field.type === 'tag_list'"
          class="row-chip"
        >
          {{ stringListCount }} 项
        </span>
        <span v-else-if="useSlider" class="row-chip accent">
          {{ sliderDraft }}{{ unit ? ` ${unit}` : '' }}
        </span>
      </div>
      <div v-if="parsed.hint" class="row-hint info-detail-only">{{ parsed.hint }}</div>
    </div>

    <!-- 右侧（或下方）现代化控件 -->
    <div class="row-control" :class="{ full: isStackedLayout }" @click.stop>
      <!-- 1. 布尔胶囊开关 -->
      <button
        v-if="field.type === 'boolean'"
        type="button"
        class="modern-switch"
        :class="{ on: Boolean(effectiveValue) }"
        :aria-pressed="Boolean(effectiveValue)"
        @click="emit('update', !Boolean(effectiveValue))"
      >
        <span class="switch-thumb"></span>
      </button>

      <!-- 2. 现代化胶囊分段选择器 -->
      <div
        v-else-if="field.type === 'segmented'"
        class="modern-segmented"
        role="radiogroup"
      >
        <button
          v-for="opt in field.options || []"
          :key="opt.value"
          type="button"
          class="seg-pill"
          :class="{ active: value === opt.value }"
          @click="emit('update', opt.value)"
        >
          {{ opt.label }}
        </button>
      </div>

      <!-- 3. 下拉选择 -->
      <div v-else-if="field.type === 'select'" class="ctl-select">
        <FluentSelect
          :model-value="value"
          :options="field.options"
          full-width
          @update:model-value="emit('update', $event)"
        />
      </div>

      <!-- 3b. 语言模型可搜索下拉与手输兜底 -->
      <LlmModelSelectField
        v-else-if="field.type === 'model_select'"
        :value="String(value ?? '')"
        :placeholder="effectivePlaceholder"
        :llm-context="llmContext"
        :inheritable="Boolean(inheritable)"
        :global-fallback="globalFallback !== undefined && globalFallback !== null ? String(globalFallback) : ''"
        @update="emit('update', $event)"
      />

      <!-- 4. 数值步进器 / 滑块 -->
      <div
        v-else-if="useSlider || field.type === 'number'"
        :class="useSlider ? 'ctl-slider' : 'ctl-stepper'"
      >
        <NumericFieldInput
          :field="field"
          :value="effectiveValue"
          :unit="unit"
          :use-slider="useSlider"
          :slider-draft="sliderDraft"
          :nullable="Boolean(inheritable)"
          @update:slider-draft="sliderDraft = $event"
          @update="emit('update', $event)"
        />
      </div>

      <!-- 5. 文件夹路径（整行下方展开） -->
      <FolderPathInput
        v-else-if="field.type === 'folder_path'"
        :value="String(value ?? '')"
        :placeholder="effectivePlaceholder"
        @update="emit('update', $event)"
        @pick-folder="emit('pickFolder', field)"
        @open-folder="emit('openFolder', $event)"
      />

      <!-- 6. 脱敏单行 / 脱敏多行 -->
      <div
        v-else-if="field.type === 'secret_text' || field.type === 'secret_textarea'"
        :class="field.type === 'secret_textarea' ? 'ctl-full' : 'ctl-text'"
      >
        <SecretFieldInput
          :field="field"
          :value="value"
          :placeholder="effectivePlaceholder"
          :multiline="field.type === 'secret_textarea'"
          @update="emit('update', $event)"
          @notify="emit('notify', $event)"
        />
      </div>

      <!-- 7. 标签胶囊输入框 -->
      <TagChipInput
        v-else-if="field.type === 'tag_list'"
        :value="value"
        :placeholder="field.placeholder"
        :tone="field.tone === 'negative' ? 'negative' : 'default'"
        @update="emit('update', $event)"
      />

      <!-- 8. 普通多行文本 -->
      <textarea
        v-else-if="field.type === 'textarea'"
        :rows="field.rows || 3"
        class="flat-textarea selectable-text"
        :placeholder="effectivePlaceholder || field.placeholder || ''"
        :value="value ?? ''"
        @change="
          emit('update', ($event.target as HTMLTextAreaElement).value.replace(/\r\n/g, '\n').trim())
        "
      ></textarea>

      <!-- 8b. 多行字符串列表 -->
      <textarea
        v-else-if="field.type === 'string_list'"
        rows="3"
        class="flat-textarea selectable-text"
        :placeholder="field.placeholder || ''"
        :value="Array.isArray(value) ? value.join('\n') : ''"
        @change="
          emit(
            'update',
            ($event.target as HTMLTextAreaElement).value
              .split(/[\r\n]+/)
              .map((s) => s.trim())
              .filter(Boolean),
          )
        "
      ></textarea>

      <!-- 9. 可空文本 -->
      <input
        v-else-if="field.type === 'nullable_text'"
        type="text"
        class="flat-input ctl-text"
        :placeholder="effectivePlaceholder || '留空为默认'"
        :value="value || ''"
        @change="emit('update', ($event.target as HTMLInputElement).value.trim() || null)"
      />

      <!-- 10. 默认单行文本 -->
      <input
        v-else
        type="text"
        class="flat-input ctl-text"
        :placeholder="effectivePlaceholder"
        :value="value ?? ''"
        @change="emit('update', ($event.target as HTMLInputElement).value.trim())"
      />
    </div>
  </div>
</template>

<style scoped>
.setting-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  padding: 13px 16px;
  border-bottom: 1px solid var(--border-subtle);
  transition: background 0.14s ease;
}
.setting-row:last-child {
  border-bottom: none;
}
.setting-row:hover {
  background: var(--bg-surface-subtle);
}
.setting-row.clickable {
  cursor: pointer;
}
.setting-row.stacked {
  flex-direction: column;
  align-items: stretch;
  gap: 10px;
}

.row-meta {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  flex: 1;
}

.row-title-line {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.row-title {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-primary);
  line-height: 1.35;
}

.reset-global-btn {
  padding: 0 7px;
  height: 18px;
  border-radius: 999px;
  border: 1px solid var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 10.5px;
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease;
}
.reset-global-btn:hover {
  border-color: var(--accent);
  background: var(--accent-hover);
}

.row-hint {
  font-size: 11.5px;
  color: var(--text-muted);
  line-height: 1.45;
}

.row-chip {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--bg-input);
  border: 1px solid var(--border-subtle);
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}
.row-chip.accent {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
  font-weight: 600;
}

.row-control {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: flex-end;
}
.row-control.full {
  width: 100%;
  display: block;
}

/* 现代圆角胶囊开关 */
.modern-switch {
  position: relative;
  width: 42px;
  height: 24px;
  padding: 0;
  border-radius: 999px;
  border: 1px solid var(--border-strong);
  background: var(--switch-track-bg);
  cursor: pointer;
  flex-shrink: 0;
  transition: background 0.18s ease, border-color 0.18s ease;
}
.modern-switch:hover {
  border-color: var(--border-control);
}
.modern-switch.on {
  background: var(--accent);
  border-color: var(--accent);
}
.switch-thumb {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: var(--switch-thumb-bg);
  transition: transform 0.18s cubic-bezier(0.22, 1, 0.36, 1), background 0.18s ease;
}
.modern-switch.on .switch-thumb {
  transform: translateX(18px);
  background: var(--text-on-accent);
}

/* 现代胶囊分段控件 */
.modern-segmented {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
}
.seg-pill {
  height: 26px;
  padding: 0 13px;
  border-radius: 999px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s ease, color 0.15s ease, border-color 0.15s ease;
}
.seg-pill:hover {
  color: var(--text-primary);
}
.seg-pill.active {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
  font-weight: 600;
}

.ctl-stepper {
  width: 152px;
}
.ctl-slider {
  width: 220px;
}
.ctl-select {
  width: 260px;
}
.ctl-text {
  width: 260px;
}
.ctl-full {
  width: 100%;
}

.flat-input {
  height: 34px;
  padding: 0 11px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-primary);
  font-size: 12.5px;
  outline: none;
  transition: border-color 0.14s ease, background 0.14s ease;
}
.flat-input:hover {
  border-color: var(--border-strong);
}
.flat-input:focus {
  border-color: var(--accent);
}

.flat-textarea {
  width: 100%;
  padding: 9px 11px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-primary);
  font-family: Consolas, 'Cascadia Mono', 'Microsoft YaHei UI', monospace;
  font-size: 12px;
  line-height: 1.5;
  resize: vertical;
  outline: none;
  transition: border-color 0.14s ease;
}
.flat-textarea:hover {
  border-color: var(--border-strong);
}
.flat-textarea:focus {
  border-color: var(--accent);
}

@media (max-width: 780px) {
  .setting-row:not(.clickable) {
    flex-direction: column;
    align-items: stretch;
    gap: 10px;
  }
  .row-control:not(.full) {
    justify-content: flex-start;
  }
  .ctl-text,
  .ctl-select,
  .ctl-slider {
    width: 100%;
  }
}
</style>
