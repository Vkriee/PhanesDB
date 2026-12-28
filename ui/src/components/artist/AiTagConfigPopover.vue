<!-- @role: 文件夹打标配置气泡，记忆上次勾选与环境就绪引导 -->
<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { api, formatNumber } from '../../api'
import {
  loadSavedAiTagOptions,
  type SavedAiTagOptions,
} from '../../composables/useAiTagging'
import { ICONS } from '../../icons'
import type { AiFolderStats, AiRuntimeStatus, AiTaggingOptions } from '../../types'
import FluentSelect from '../FluentSelect.vue'

type PopoverSamplingMode = 'adaptive' | 'sample_k' | 'all'

const AI_TAG_OPTIONS_STORAGE_KEY = 'phanesdb_ai_tag_options_v1'
const VALID_SAMPLING_MODES = new Set<PopoverSamplingMode>(['adaptive', 'sample_k', 'all'])

function loadSavedSamplingMode(): PopoverSamplingMode {
  try {
    const raw = localStorage.getItem(AI_TAG_OPTIONS_STORAGE_KEY)
    if (!raw) return 'adaptive'
    const parsed = JSON.parse(raw)
    const val = typeof parsed?.gallery_sampling === 'string' ? parsed.gallery_sampling : ''
    return VALID_SAMPLING_MODES.has(val as PopoverSamplingMode)
      ? (val as PopoverSamplingMode)
      : 'adaptive'
  } catch {
    return 'adaptive'
  }
}

function persistPopoverOptions(opts: SavedAiTagOptions, mode: PopoverSamplingMode): void {
  try {
    localStorage.setItem(
      AI_TAG_OPTIONS_STORAGE_KEY,
      JSON.stringify({
        enable_wd14: opts.enable_wd14,
        enable_rating: opts.enable_rating,
        enable_face_extract: opts.enable_face_extract,
        gallery_sampling: mode,
        sample_k: opts.sample_k,
      }),
    )
  } catch {
    // 忽略隐私模式或配额限制
  }
}

const props = defineProps<{
  stats: AiFolderStats | null
  statsLoading?: boolean
  selectMode?: boolean
  selectedCount?: number
  disabled?: boolean
}>()

const emit = defineEmits<{
  (e: 'start', payload: { options: AiTaggingOptions; scope: 'selected' | 'folder' }): void
  (e: 'openSettings'): void
  (e: 'close'): void
}>()

const form = reactive<SavedAiTagOptions>(loadSavedAiTagOptions())
const samplingMode = ref<PopoverSamplingMode>(loadSavedSamplingMode())
const runtime = ref<AiRuntimeStatus | null>(null)
const runtimeLoading = ref(false)

const samplingOptions: { label: string; value: PopoverSamplingMode }[] = [
  { label: '智能防漏（推荐）', value: 'adaptive' },
  { label: '快速抽样', value: 'sample_k' },
  { label: '全页扫描', value: 'all' },
]

const installedMap = computed(() => {
  const m = new Map<string, boolean>()
  for (const p of runtime.value?.profiles || []) {
    m.set(p.model_id, Boolean(p.installed))
  }
  return m
})

const envIssue = computed<string | null>(() => {
  const rt = runtime.value
  if (!rt) return null
  if (!rt.ai_venv_ready) {
    return 'AI 推理环境（默认 .venv）尚未就绪'
  }
  const missing: string[] = []
  if (form.enable_wd14 && !installedMap.value.get(rt.config.active_wd_model)) {
    missing.push(rt.config.active_wd_model)
  }
  if (form.enable_face_extract && !installedMap.value.get(rt.config.active_face_model)) {
    missing.push(rt.config.active_face_model)
  }
  if (missing.length > 0) {
    return `所选阶段缺少模型：${missing.join('、')}`
  }
  return null
})

const anyStageSelected = computed(
  () => form.enable_wd14 || form.enable_rating || form.enable_face_extract,
)

const canSubmit = computed(
  () => !props.disabled && !runtimeLoading.value && anyStageSelected.value && !envIssue.value,
)

function buildOptions(): AiTaggingOptions {
  persistPopoverOptions(form, samplingMode.value)
  return {
    enable_wd14: form.enable_wd14,
    enable_rating: form.enable_rating,
    enable_face_extract: form.enable_face_extract,
    // 注：待 AiGallerySampling / useAiTagging 与后端 VALID_GALLERY_SAMPLING 同步支持 'adaptive' | 'all'
    gallery_sampling: samplingMode.value as unknown as AiTaggingOptions['gallery_sampling'],
    sample_k: form.sample_k || 5,
    include_video_keyframes: true,
    force_recompute: form.force_recompute,
  }
}

function onSamplingModeChange(val: string | number): void {
  const next = VALID_SAMPLING_MODES.has(val as PopoverSamplingMode)
    ? (val as PopoverSamplingMode)
    : 'adaptive'
  samplingMode.value = next
  persistPopoverOptions(form, next)
}

function submit(scope: 'selected' | 'folder') {
  if (!canSubmit.value) return
  emit('start', { options: buildOptions(), scope })
}

function onOpenSettings() {
  emit('close')
  emit('openSettings')
}

onMounted(async () => {
  runtimeLoading.value = true
  try {
    runtime.value = await api.aiTagRuntime()
  } catch {
    runtime.value = null
  } finally {
    runtimeLoading.value = false
  }
})
</script>

<template>
  <div class="ai-tag-popover" @click.stop>
    <div class="ai-pop-head">
      <div class="ai-pop-title">
        <span class="ai-pop-ico" v-html="ICONS.sparkle"></span>
        <span>AI 自动打标</span>
      </div>
      <div class="ai-pop-stats">
        <template v-if="statsLoading && !stats">统计中…</template>
        <template v-else-if="stats">
          未打标 <strong>{{ formatNumber(stats.untagged_works) }}</strong> 项
          <span class="ai-stat-sep">/</span>
          可升级至当前模型 <strong>{{ formatNumber(stats.upgradeable_works) }}</strong> 项
        </template>
        <template v-else>就绪</template>
      </div>
    </div>

    <div v-if="envIssue" class="ai-pop-alert">
      <div class="ai-pop-alert-text">{{ envIssue }}</div>
      <button type="button" class="ai-pop-link-btn" @click="onOpenSettings">
        前往设置
      </button>
    </div>

    <div class="ai-pop-section">
      <label class="ai-check-row">
        <input v-model="form.enable_wd14" type="checkbox" />
        <span class="ai-check-label">WD14 自动打标</span>
      </label>
      <label class="ai-check-row">
        <input v-model="form.enable_rating" type="checkbox" />
        <span class="ai-check-label">WD14 自动分级</span>
      </label>
      <label class="ai-check-row" data-tip="真人照片 / Cosplay 推荐">
        <input v-model="form.enable_face_extract" type="checkbox" />
        <span class="ai-check-label">
          人脸检测
          <span class="ai-check-hint info-detail-only">真人照片 / Cosplay 推荐</span>
        </span>
      </label>
    </div>

    <div class="ai-pop-divider"></div>

    <div class="ai-pop-row">
      <span class="ai-row-label">多页图集策略</span>
      <FluentSelect
        :model-value="samplingMode"
        :options="samplingOptions"
        min-width="148px"
        @update:model-value="onSamplingModeChange"
      />
    </div>

    <div class="ai-pop-row">
      <span class="ai-row-label">强制重算已处理项</span>
      <label class="ai-mini-switch">
        <input v-model="form.force_recompute" type="checkbox" />
        <span class="ai-mini-track"></span>
      </label>
    </div>

    <div class="ai-pop-actions">
      <template v-if="selectMode && (selectedCount || 0) > 0">
        <button
          type="button"
          class="ai-btn-primary"
          :disabled="!canSubmit"
          @click="submit('selected')"
        >
          仅对已选 {{ selectedCount }} 项执行
        </button>
        <button
          type="button"
          class="ai-btn-secondary"
          :disabled="!canSubmit"
          @click="submit('folder')"
        >
          对整夹执行
        </button>
      </template>
      <template v-else>
        <button
          type="button"
          class="ai-btn-primary full"
          :disabled="!canSubmit"
          @click="submit('folder')"
        >
          开始打标
        </button>
      </template>
    </div>
  </div>
</template>

<style scoped>
.ai-tag-popover {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  z-index: 40;
  width: 312px;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid var(--border-menu);
  background: var(--bg-elevated);
  box-shadow: var(--shadow-menu);
  display: flex;
  flex-direction: column;
  gap: 10px;
  color: var(--text-primary);
}

.ai-pop-head {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.ai-pop-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.ai-pop-ico {
  display: inline-flex;
  color: var(--accent);
}

.ai-pop-stats {
  font-size: 11.5px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}

.ai-pop-stats strong {
  color: var(--text-primary);
  font-weight: 600;
}

.ai-stat-sep {
  margin: 0 5px;
  color: var(--text-muted);
}

.ai-pop-alert {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 7px 9px;
  border-radius: 7px;
  background: var(--status-warning-bg);
  border: 1px solid var(--status-warning-border);
  font-size: 11.5px;
  color: var(--status-warning);
}

.ai-pop-alert-text {
  line-height: 1.35;
  flex: 1;
}

.ai-pop-link-btn {
  flex-shrink: 0;
  padding: 4px 8px;
  border-radius: 5px;
  border: 1px solid var(--status-warning-border);
  background: var(--bg-surface);
  color: var(--text-primary);
  font-size: 11.5px;
  cursor: pointer;
}
.ai-pop-link-btn:hover {
  background: var(--bg-hover);
}

.ai-pop-section {
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.ai-check-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  font-size: 12.5px;
  color: var(--text-primary);
  cursor: pointer;
  user-select: none;
}

.ai-check-row input[type='checkbox'] {
  margin-top: 2px;
  accent-color: var(--accent);
  cursor: pointer;
}

.ai-check-label {
  display: flex;
  flex-direction: column;
  gap: 1px;
  line-height: 1.35;
}

.ai-check-hint {
  font-size: 11px;
  color: var(--text-muted);
}

.ai-pop-divider {
  height: 1px;
  background: var(--border-subtle);
}

.ai-pop-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.ai-row-label {
  font-size: 12px;
  color: var(--text-secondary);
}

.ai-mini-switch {
  position: relative;
  display: inline-flex;
  align-items: center;
  width: 34px;
  height: 18px;
  cursor: pointer;
}

.ai-mini-switch input {
  opacity: 0;
  width: 0;
  height: 0;
}

.ai-mini-track {
  position: absolute;
  inset: 0;
  border-radius: 999px;
  border: 1px solid var(--border-control);
  background: var(--bg-input);
  transition: background 0.14s ease, border-color 0.14s ease;
}

.ai-mini-track::after {
  content: '';
  position: absolute;
  top: 2px;
  left: 2px;
  width: 12px;
  height: 12px;
  border-radius: 50%;
  background: var(--text-secondary);
  transition: transform 0.14s ease, background 0.14s ease;
}

.ai-mini-switch input:checked + .ai-mini-track {
  background: var(--accent);
  border-color: var(--accent);
}

.ai-mini-switch input:checked + .ai-mini-track::after {
  transform: translateX(16px);
  background: var(--text-on-accent);
}

.ai-pop-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  padding-top: 2px;
}

.ai-btn-primary,
.ai-btn-secondary {
  height: 30px;
  padding: 0 12px;
  border-radius: 6px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: background 0.14s ease, opacity 0.14s ease;
}

.ai-btn-primary {
  flex: 1;
  border: 1px solid var(--accent);
  background: var(--accent);
  color: var(--text-on-accent);
}
.ai-btn-primary:hover:not(:disabled) {
  background: var(--accent-hover);
}
.ai-btn-primary.full {
  width: 100%;
}

.ai-btn-secondary {
  border: 1px solid var(--border-control);
  background: var(--bg-surface);
  color: var(--text-primary);
}
.ai-btn-secondary:hover:not(:disabled) {
  background: var(--bg-hover);
}

.ai-btn-primary:disabled,
.ai-btn-secondary:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
</style>
