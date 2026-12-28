<!-- @role: 主页底部搜索坞上方深空玻璃模型与思考强度快切浮层 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  canAutoFetchLlmModels,
  getReasoningEffortLabel,
  REASONING_EFFORT_OPTIONS,
  resolveEffectiveNlSearch,
  resolveLlmFetchContext,
  useLlmModelCatalog,
} from '../../composables/llm/useLlmModelCatalog'
import { ESCAPE_PRIORITY, useEscapeHandler } from '../../composables/useEscapeStack'
import { ICONS } from '../../icons'
import type { PluginsGlobalConfig } from '../../types'

const props = defineProps<{
  open: boolean
  pluginsGlobal: PluginsGlobalConfig
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'openModelSettings'): void
  (e: 'updateNlSearchConfig', patch: { model?: string; reasoning_effort?: string }): void
}>()

const popoverRef = ref<HTMLElement | null>(null)
const filterText = ref('')
const { models, loading, error, lastFetchedAt, readCache, fetchModels, clearError } = useLlmModelCatalog()

const llmCtx = computed(() => resolveLlmFetchContext(props.pluginsGlobal, 'nl_search'))
const canFetch = computed(() => canAutoFetchLlmModels(llmCtx.value))
const eff = computed(() => resolveEffectiveNlSearch(props.pluginsGlobal))

const effortPills = computed(() => [
  { value: '', label: '跟随全局' },
  ...REASONING_EFFORT_OPTIONS.map((opt) => ({ value: opt.value, label: opt.label })),
])

const filteredModels = computed(() => {
  const q = filterText.value.trim().toLowerCase()
  if (!q) return models.value
  return models.value.filter(
    (m) => m.id.toLowerCase().includes(q) || (m.owned_by || '').toLowerCase().includes(q),
  )
})

const currentGlobalEffortLabel = computed(() => getReasoningEffortLabel(eff.value.globalEffort))

function loadCatalogIfNeeded(force = false): void {
  if (!canFetch.value) {
    clearError()
    return
  }
  if (!force && readCache(llmCtx.value)) return
  void fetchModels(llmCtx.value, { force })
}

function onRefresh(): void {
  if (loading.value || !canFetch.value) return
  loadCatalogIfNeeded(true)
}

function pickModel(modelId: string): void {
  emit('updateNlSearchConfig', { model: modelId })
}

function pickEffort(effort: string): void {
  emit('updateNlSearchConfig', { reasoning_effort: effort })
}

function onOpenSettings(): void {
  emit('close')
  emit('openModelSettings')
}

function onDocumentMouseDown(ev: MouseEvent): void {
  if (!props.open) return
  const target = ev.target as Element | null
  if (!target) return
  if (popoverRef.value?.contains(target)) return
  if (target.closest('.ssd-model-pill')) return
  emit('close')
}

useEscapeHandler({
  priority: ESCAPE_PRIORITY.OVERLAY,
  enabled: () => props.open,
  onEscape: () => emit('close'),
})

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      filterText.value = ''
      loadCatalogIfNeeded(false)
      document.addEventListener('mousedown', onDocumentMouseDown)
    } else {
      document.removeEventListener('mousedown', onDocumentMouseDown)
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  document.removeEventListener('mousedown', onDocumentMouseDown)
})
</script>

<template>
  <Transition name="smp-pop">
    <div
      v-if="open"
      ref="popoverRef"
      class="smp-popover"
      role="dialog"
      aria-label="切换搜图模型与思考强度"
      @wheel.stop
    >
      <!-- 上半部：模型列表与刷新 -->
      <div class="smp-head">
        <span class="smp-title">搜图模型</span>
        <div class="smp-head-actions">
          <button
            type="button"
            class="smp-icon-btn"
            :disabled="loading || !canFetch"
            :data-tip="canFetch ? '刷新模型列表' : '请先在设置中配置接口地址与密钥'"
            aria-label="刷新模型列表"
            @click="onRefresh"
          >
            <span class="smp-ico" :class="{ 'is-spinning': loading }" v-html="ICONS.refresh"></span>
          </button>
          <button type="button" class="smp-link-btn" @click="onOpenSettings">
            打开模型设置
          </button>
        </div>
      </div>

      <div v-if="models.length > 0" class="smp-search-box">
        <span class="smp-ico smp-search-ico" v-html="ICONS.search"></span>
        <input
          v-model="filterText"
          type="text"
          class="smp-search-input"
          placeholder="筛选模型…"
          autocomplete="off"
        />
      </div>

      <div class="smp-model-list" role="listbox" aria-label="可用模型列表">
        <button
          type="button"
          class="smp-model-item smp-inherit-item"
          :class="{ 'is-selected': !eff.rawModel }"
          role="option"
          :aria-selected="!eff.rawModel"
          @click="pickModel('')"
        >
          <span class="smp-item-text">
            <span class="smp-item-name">跟随全局{{ eff.globalModel ? `（${eff.globalModel}）` : '' }}</span>
          </span>
          <span v-if="!eff.rawModel" class="smp-ico smp-check" v-html="ICONS.check"></span>
        </button>

        <template v-if="!canFetch">
          <div class="smp-guide">
            <span class="smp-guide-text">尚未配置接口地址或密钥（本机回环地址免密钥）</span>
            <button type="button" class="smp-guide-btn" @click="onOpenSettings">打开模型设置</button>
          </div>
        </template>

        <template v-else-if="error">
          <div class="smp-guide is-error">
            <span class="smp-guide-text">{{ error }}</span>
            <div class="smp-guide-actions">
              <button type="button" class="smp-guide-btn" @click="onRefresh">重试</button>
              <button type="button" class="smp-guide-btn" @click="onOpenSettings">打开模型设置</button>
            </div>
          </div>
        </template>

        <template v-else>
          <button
            v-for="item in filteredModels"
            :key="item.id"
            type="button"
            class="smp-model-item"
            :class="{ 'is-selected': eff.rawModel === item.id }"
            role="option"
            :aria-selected="eff.rawModel === item.id"
            @click="pickModel(item.id)"
          >
            <span class="smp-item-text">
              <span class="smp-item-name">{{ item.id }}</span>
              <span v-if="item.owned_by" class="smp-item-owner">{{ item.owned_by }}</span>
            </span>
            <span v-if="eff.rawModel === item.id" class="smp-ico smp-check" v-html="ICONS.check"></span>
          </button>

          <div v-if="loading && models.length === 0" class="smp-empty">正在拉取模型列表…</div>
          <div v-else-if="filteredModels.length === 0 && models.length > 0" class="smp-empty">
            未找到匹配模型
          </div>
          <div v-else-if="lastFetchedAt > 0 && models.length === 0" class="smp-empty">
            接口返回空列表，可在设置中手动输入模型名
          </div>
        </template>
      </div>

      <!-- 下半部：思考强度快切 -->
      <div class="smp-divider"></div>
      <div class="smp-effort-section">
        <div class="smp-effort-head">
          <span class="smp-title">思考强度</span>
          <span v-if="!eff.rawEffort" class="smp-effort-note">当前：{{ currentGlobalEffortLabel }}</span>
        </div>
        <div class="smp-effort-grid" role="radiogroup" aria-label="思考强度">
          <button
            v-for="opt in effortPills"
            :key="opt.value || '__inherit__'"
            type="button"
            class="smp-effort-pill"
            :class="{ 'is-active': eff.rawEffort === opt.value }"
            role="radio"
            :aria-checked="eff.rawEffort === opt.value"
            @click="pickEffort(opt.value)"
          >
            {{ opt.label }}
          </button>
        </div>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
.smp-popover {
  position: absolute;
  bottom: calc(100% + 10px);
  left: 0;
  width: min(336px, calc(100vw - 48px));
  padding: 10px;
  border-radius: 14px;
  border: 1px solid var(--dialog-border);
  background: color-mix(in srgb, var(--dialog-panel-bg) 92%, transparent);
  backdrop-filter: blur(18px);
  box-shadow: var(--shadow-menu);
  display: flex;
  flex-direction: column;
  gap: 8px;
  z-index: 96;
}
.smp-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 0 2px; }
.smp-title { font-size: calc(11.5px * var(--font-scale)); font-weight: 600; color: var(--text-secondary); }
.smp-head-actions { display: flex; align-items: center; gap: 6px; }
.smp-icon-btn {
  width: 24px; height: 24px; padding: 0; border-radius: 6px;
  border: 1px solid var(--border-subtle); background: var(--dialog-card-bg);
  color: var(--text-secondary); display: inline-flex; align-items: center; justify-content: center;
  cursor: pointer; transition: background-color 0.14s ease, color 0.14s ease;
}
.smp-icon-btn:hover:not(:disabled) { background: var(--bg-hover); color: var(--text-primary); }
.smp-icon-btn:disabled { opacity: 0.4; cursor: default; }
.smp-link-btn {
  height: 24px; padding: 0 8px; border-radius: 6px; border: 1px solid var(--border-subtle);
  background: var(--dialog-card-bg); color: var(--text-secondary);
  font-size: calc(11px * var(--font-scale)); cursor: pointer;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.smp-link-btn:hover { background: var(--bg-hover); border-color: var(--border-control); color: var(--text-primary); }
.smp-search-box {
  display: flex; align-items: center; gap: 6px; height: 28px; padding: 0 8px;
  border-radius: 7px; border: 1px solid var(--border-subtle); background: var(--bg-input);
}
.smp-search-ico { color: var(--text-muted); }
.smp-search-ico :deep(svg) { width: 12px; height: 12px; }
.smp-search-input {
  flex: 1; min-width: 0; border: none; outline: none; background: transparent;
  color: var(--text-primary); font-size: calc(12px * var(--font-scale));
}
.smp-search-input::placeholder { color: var(--text-muted); }
.smp-model-list {
  max-height: 204px; overflow-y: auto; display: flex; flex-direction: column; gap: 2px;
}
.smp-model-item {
  width: 100%; min-height: 30px; padding: 5px 8px; border: none; border-radius: 7px;
  background: transparent; color: var(--text-secondary);
  font-size: calc(12px * var(--font-scale));
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  cursor: pointer; text-align: left; transition: background-color 0.12s ease, color 0.12s ease;
}
.smp-model-item:hover { background: var(--bg-hover); color: var(--text-primary); }
.smp-model-item.is-selected { background: var(--accent-soft); color: var(--accent); font-weight: 600; }
.smp-inherit-item { border-bottom: 1px solid var(--border-subtle); border-radius: 7px 7px 2px 2px; margin-bottom: 2px; }
.smp-item-text { display: flex; align-items: baseline; gap: 6px; min-width: 0; flex: 1; }
.smp-item-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.smp-item-owner { font-size: calc(10.5px * var(--font-scale)); color: var(--text-muted); flex-shrink: 0; }
.smp-guide {
  padding: 10px 8px; border-radius: 8px; border: 1px solid var(--border-subtle);
  background: var(--dialog-card-bg); display: flex; flex-direction: column; gap: 7px; align-items: flex-start;
}
.smp-guide.is-error { border-color: var(--status-danger-border); background: var(--status-danger-bg); }
.smp-guide-text { font-size: calc(11.5px * var(--font-scale)); line-height: 1.4; color: var(--text-secondary); }
.smp-guide.is-error .smp-guide-text { color: var(--status-danger); }
.smp-guide-actions { display: flex; align-items: center; gap: 6px; }
.smp-guide-btn {
  height: 24px; padding: 0 9px; border-radius: 6px; border: 1px solid var(--accent-border);
  background: var(--accent-soft); color: var(--accent); font-size: calc(11px * var(--font-scale));
  font-weight: 500; cursor: pointer; transition: background-color 0.14s ease;
}
.smp-guide-btn:hover { background: var(--accent-hover); }
.smp-empty { padding: 10px 8px; text-align: center; font-size: calc(11.5px * var(--font-scale)); color: var(--text-muted); }
.smp-divider { height: 1px; background: var(--dialog-divider); }
.smp-effort-section { display: flex; flex-direction: column; gap: 6px; }
.smp-effort-head { display: flex; align-items: center; justify-content: space-between; padding: 0 2px; }
.smp-effort-note { font-size: calc(11px * var(--font-scale)); color: var(--text-muted); }
.smp-effort-grid { display: flex; flex-wrap: wrap; gap: 4px; }
.smp-effort-pill {
  height: 26px; padding: 0 9px; border-radius: 999px;
  border: 1px solid var(--border-subtle); background: var(--dialog-seg-track-bg);
  color: var(--text-secondary); font-size: calc(11.5px * var(--font-scale)); font-weight: 500;
  cursor: pointer; white-space: nowrap;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.smp-effort-pill:hover { background: var(--bg-hover); color: var(--text-primary); }
.smp-effort-pill.is-active {
  background: var(--accent-soft); border-color: var(--accent-border); color: var(--accent); font-weight: 600;
}
.smp-ico { display: inline-flex; align-items: center; justify-content: center; line-height: 0; }
.smp-ico :deep(svg) { width: 12px; height: 12px; }
.smp-ico.is-spinning :deep(svg) { animation: smp-spin 0.8s linear infinite; }
.smp-check :deep(svg) { width: 12px; height: 12px; }
@keyframes smp-spin { to { transform: rotate(360deg); } }
.smp-pop-enter-active, .smp-pop-leave-active { transition: opacity 0.14s ease, transform 0.16s cubic-bezier(0.22, 1, 0.36, 1); }
.smp-pop-enter-from, .smp-pop-leave-to { opacity: 0; transform: translateY(6px) scale(0.98); }
</style>
