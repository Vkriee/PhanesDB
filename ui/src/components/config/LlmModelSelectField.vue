<!-- @role: 设置页 LLM 模型可搜索下拉与手输兜底组合控件 -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  buildCatalogCacheKey,
  canAutoFetchLlmModels,
  useLlmModelCatalog,
  type LlmCatalogContext,
} from '../../composables/llm/useLlmModelCatalog'
import { ICONS } from '../../icons'

const props = defineProps<{
  value: string
  placeholder?: string
  llmContext?: LlmCatalogContext
  inheritable?: boolean
  globalFallback?: string
}>()

const emit = defineEmits<{
  (e: 'update', value: string): void
}>()

const rootRef = ref<HTMLElement | null>(null)
const comboRef = ref<HTMLElement | null>(null)
const dropdownRef = ref<HTMLElement | null>(null)
const dropdownStyle = ref<Record<string, string>>({})
const draft = ref(String(props.value ?? ''))
const dropdownOpen = ref(false)
const listFilter = ref('')
const { models, loading, error, lastFetchedAt, readCache, fetchModels, clearError, cancel } = useLlmModelCatalog()

let debounceTimer: ReturnType<typeof setTimeout> | null = null
let lastAutoKey = ''

const canFetch = computed(() => (props.llmContext ? canAutoFetchLlmModels(props.llmContext) : false))
const isNlSearch = computed(() => props.llmContext?.scope === 'nl_search')
const fallbackLabel = computed(() => String(props.globalFallback ?? '').trim())

const filteredModels = computed(() => {
  const q = listFilter.value.trim().toLowerCase()
  if (!q) return models.value
  return models.value.filter(
    (m) => m.id.toLowerCase().includes(q) || (m.owned_by || '').toLowerCase().includes(q),
  )
})

const statusHint = computed(() => {
  if (error.value) return { text: error.value, isError: true }
  if (loading.value) return { text: '正在拉取模型列表…', isError: false }
  if (lastFetchedAt.value > 0 && models.value.length === 0) {
    return { text: '接口返回空列表，可直接手动输入模型名', isError: false }
  }
  if (!canFetch.value && props.llmContext) {
    return {
      text: isNlSearch.value
        ? '填写接口地址与密钥后自动获取（留空跟随全局），仍可手输'
        : '填写接口地址与密钥后自动获取模型（本机地址可免密钥）',
      isError: false,
    }
  }
  return null
})

function clearDebounce(): void {
  if (debounceTimer) {
    clearTimeout(debounceTimer)
    debounceTimer = null
  }
}

function scheduleAutoFetch(immediate = false): void {
  clearDebounce()
  const ctx = props.llmContext
  if (!ctx || !canAutoFetchLlmModels(ctx)) {
    cancel()
    clearError()
    lastAutoKey = ''
    return
  }
  const key = buildCatalogCacheKey(ctx)
  if (readCache(ctx)) {
    lastAutoKey = key
    return
  }
  if (key === lastAutoKey && loading.value) return
  lastAutoKey = key
  if (immediate) {
    void fetchModels(ctx, { force: false })
    return
  }
  debounceTimer = setTimeout(() => {
    debounceTimer = null
    if (props.llmContext && canAutoFetchLlmModels(props.llmContext)) {
      void fetchModels(props.llmContext, { force: false })
    }
  }, 420)
}

function onManualRefresh(): void {
  if (!props.llmContext || loading.value) return
  clearDebounce()
  if (!canAutoFetchLlmModels(props.llmContext)) return
  lastAutoKey = buildCatalogCacheKey(props.llmContext)
  void fetchModels(props.llmContext, { force: true }).then((ok) => {
    if (ok && models.value.length > 0) openDropdown()
  })
}

function commitDraft(): void {
  const clean = draft.value.trim()
  if (clean !== String(props.value ?? '').trim()) {
    emit('update', clean)
  }
}

function updateDropdownPosition(): void {
  const el = comboRef.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  const estHeight = 290
  const placeAbove = rect.bottom + estHeight + 10 > window.innerHeight && rect.top > estHeight
  const width = Math.max(rect.width, 240)
  const left = Math.min(window.innerWidth - width - 10, Math.max(10, rect.left))
  dropdownStyle.value = {
    position: 'fixed',
    left: `${Math.round(left)}px`,
    width: `${Math.round(width)}px`,
    zIndex: '1200',
    ...(placeAbove
      ? { bottom: `${Math.round(window.innerHeight - rect.top + 5)}px` }
      : { top: `${Math.round(rect.bottom + 5)}px` }),
  }
}

function openDropdown(): void {
  dropdownOpen.value = true
  updateDropdownPosition()
  void nextTick(updateDropdownPosition)
}

function onInput(ev: Event): void {
  const val = (ev.target as HTMLInputElement).value
  draft.value = val
  listFilter.value = val
  if (!dropdownOpen.value && models.value.length > 0) openDropdown()
}

function onFocus(): void {
  listFilter.value = ''
  if (models.value.length > 0 || (isNlSearch.value && props.inheritable)) {
    openDropdown()
  }
}

function onKeyDown(ev: KeyboardEvent): void {
  if (ev.key === 'Escape') {
    dropdownOpen.value = false
    return
  }
  if (ev.key === 'Enter') {
    ev.preventDefault()
    commitDraft()
    dropdownOpen.value = false
  }
}

function selectModel(modelId: string): void {
  draft.value = modelId
  listFilter.value = ''
  dropdownOpen.value = false
  if (modelId !== String(props.value ?? '').trim()) {
    emit('update', modelId)
  }
}

function toggleDropdown(): void {
  listFilter.value = ''
  if (dropdownOpen.value) dropdownOpen.value = false
  else openDropdown()
}

function onDocumentMouseDown(ev: MouseEvent): void {
  const target = ev.target as Node | null
  if (!dropdownOpen.value || !target) return
  if (rootRef.value?.contains(target) || dropdownRef.value?.contains(target)) return
  dropdownOpen.value = false
}

function onWindowResize(): void {
  if (dropdownOpen.value) updateDropdownPosition()
}

function onWindowScroll(ev: Event): void {
  if (!dropdownOpen.value) return
  if (ev.target instanceof Node && dropdownRef.value?.contains(ev.target)) return
  updateDropdownPosition()
}

watch(
  () => props.value,
  (val) => {
    const next = String(val ?? '')
    if (next !== draft.value) draft.value = next
  },
)

watch(
  () => (props.llmContext ? buildCatalogCacheKey(props.llmContext) : ''),
  (newKey, oldKey) => {
    if (!newKey) return
    scheduleAutoFetch(!oldKey)
  },
)

onMounted(() => {
  document.addEventListener('mousedown', onDocumentMouseDown, true)
  window.addEventListener('resize', onWindowResize)
  window.addEventListener('scroll', onWindowScroll, true)
  scheduleAutoFetch(true)
})

onBeforeUnmount(() => {
  clearDebounce()
  document.removeEventListener('mousedown', onDocumentMouseDown, true)
  window.removeEventListener('resize', onWindowResize)
  window.removeEventListener('scroll', onWindowScroll, true)
})
</script>

<template>
  <div ref="rootRef" class="lms-wrap">
    <div class="lms-input-row">
      <div ref="comboRef" class="lms-combo" :class="{ 'is-open': dropdownOpen }">
        <input
          type="text"
          class="lms-input"
          :value="draft"
          :placeholder="placeholder || (isNlSearch ? '跟随全局 AI 模型' : '输入或选择模型名称')"
          autocomplete="off"
          spellcheck="false"
          @input="onInput"
          @focus="onFocus"
          @blur="commitDraft"
          @keydown="onKeyDown"
        />
        <button
          type="button"
          class="lms-icon-btn"
          :aria-expanded="dropdownOpen"
          aria-label="展开模型列表"
          data-tip="展开/收起模型列表"
          @mousedown.prevent
          @click="toggleDropdown"
        >
          <span class="lms-ico" :class="{ 'is-rotated': dropdownOpen }" v-html="ICONS.chevDown"></span>
        </button>
      </div>

      <button
        type="button"
        class="lms-refresh-btn"
        :disabled="loading || !canFetch"
        :data-tip="canFetch ? '重新从接口拉取模型列表' : '请先填写接口地址与密钥（本机地址免密钥）'"
        aria-label="刷新模型列表"
        @click="onManualRefresh"
      >
        <span class="lms-ico" :class="{ 'is-spinning': loading }" v-html="ICONS.refresh"></span>
      </button>
    </div>

    <Teleport to="body">
      <div v-if="dropdownOpen" ref="dropdownRef" class="lms-dropdown" :style="dropdownStyle" role="listbox">
        <button
          v-if="inheritable && isNlSearch"
          type="button"
          class="lms-item lms-item-inherit"
          :class="{ 'is-selected': !String(value ?? '').trim() }"
          role="option"
          :aria-selected="!String(value ?? '').trim()"
          @mousedown.prevent
          @click="selectModel('')"
        >
          <span class="lms-item-id">跟随全局{{ fallbackLabel ? `（${fallbackLabel}）` : '' }}</span>
          <span v-if="!String(value ?? '').trim()" class="lms-ico lms-check" v-html="ICONS.check"></span>
        </button>

        <div v-if="models.length > 0" class="lms-filter-box">
          <span class="lms-ico lms-filter-ico" v-html="ICONS.search"></span>
          <input
            v-model="listFilter"
            type="text"
            class="lms-filter-input"
            placeholder="筛选模型…"
            autocomplete="off"
            @keydown.esc.stop="dropdownOpen = false"
          />
        </div>

        <div class="lms-list">
          <button
            v-for="item in filteredModels"
            :key="item.id"
            type="button"
            class="lms-item"
            :class="{ 'is-selected': item.id === String(value ?? '').trim() }"
            role="option"
            :aria-selected="item.id === String(value ?? '').trim()"
            @mousedown.prevent
            @click="selectModel(item.id)"
          >
            <span class="lms-item-main">
              <span class="lms-item-id">{{ item.id }}</span>
              <span v-if="item.owned_by" class="lms-item-owner">{{ item.owned_by }}</span>
            </span>
            <span v-if="item.id === String(value ?? '').trim()" class="lms-ico lms-check" v-html="ICONS.check"></span>
          </button>

          <div v-if="filteredModels.length === 0" class="lms-empty">
            {{ loading ? '正在拉取模型列表…' : models.length > 0 ? '无匹配模型，回车可直接使用输入值' : '暂无可选模型，可直接手动输入' }}
          </div>
        </div>
      </div>
    </Teleport>

    <div v-if="statusHint" class="lms-hint" :class="{ 'is-error': statusHint.isError }">
      {{ statusHint.text }}
    </div>
  </div>
</template>

<style scoped>
.lms-wrap { position: relative; width: 280px; display: flex; flex-direction: column; gap: 5px; }
.lms-input-row { display: flex; align-items: center; gap: 6px; width: 100%; }
.lms-combo {
  flex: 1; min-width: 0; height: 34px; display: flex; align-items: center;
  border-radius: 8px; border: 1px solid var(--border-subtle); background: var(--bg-input);
  transition: border-color 0.14s ease, background 0.14s ease;
}
.lms-combo:hover { border-color: var(--border-strong); }
.lms-combo:focus-within, .lms-combo.is-open { border-color: var(--accent); }
.lms-input {
  flex: 1; min-width: 0; height: 100%; padding: 0 8px 0 11px; border: none; outline: none;
  background: transparent; color: var(--text-primary); font-size: 12.5px;
}
.lms-input::placeholder { color: var(--text-muted); }
.lms-icon-btn {
  width: 28px; height: 100%; padding: 0; border: none; background: transparent;
  color: var(--text-muted); display: inline-flex; align-items: center; justify-content: center;
  cursor: pointer; flex-shrink: 0; transition: color 0.14s ease;
}
.lms-icon-btn:hover { color: var(--text-primary); }
.lms-refresh-btn {
  width: 34px; height: 34px; padding: 0; border-radius: 8px;
  border: 1px solid var(--border-subtle); background: var(--bg-input);
  color: var(--text-secondary); display: inline-flex; align-items: center; justify-content: center;
  cursor: pointer; flex-shrink: 0; transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}
.lms-refresh-btn:hover:not(:disabled) { border-color: var(--border-strong); background: var(--bg-hover); color: var(--text-primary); }
.lms-refresh-btn:disabled { opacity: 0.42; cursor: default; }
.lms-dropdown {
  border-radius: 10px; border: 1px solid var(--dialog-border); background: var(--dialog-card-bg);
  box-shadow: var(--shadow-menu); padding: 6px; display: flex; flex-direction: column; gap: 4px;
}
.lms-filter-box {
  display: flex; align-items: center; gap: 6px; height: 28px; padding: 0 8px;
  border-radius: 6px; border: 1px solid var(--border-subtle); background: var(--bg-input);
}
.lms-filter-ico { color: var(--text-muted); }
.lms-filter-ico :deep(svg) { width: 12px; height: 12px; }
.lms-filter-input {
  flex: 1; min-width: 0; border: none; outline: none; background: transparent;
  color: var(--text-primary); font-size: 12px;
}
.lms-filter-input::placeholder { color: var(--text-muted); }
.lms-list { max-height: 220px; overflow-y: auto; display: flex; flex-direction: column; gap: 2px; }
.lms-item {
  width: 100%; min-height: 30px; padding: 5px 8px; border: none; border-radius: 6px;
  background: transparent; color: var(--text-secondary); font-size: 12px;
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  cursor: pointer; text-align: left; transition: background 0.12s ease, color 0.12s ease;
}
.lms-item:hover { background: var(--bg-hover); color: var(--text-primary); }
.lms-item.is-selected { background: var(--accent-soft); color: var(--accent); font-weight: 600; }
.lms-item-inherit { border-bottom: 1px solid var(--border-subtle); border-radius: 6px 6px 2px 2px; padding-bottom: 6px; }
.lms-item-main { display: flex; align-items: baseline; gap: 6px; min-width: 0; flex: 1; }
.lms-item-id { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.lms-item-owner { font-size: 10.5px; color: var(--text-muted); flex-shrink: 0; }
.lms-empty { padding: 10px 8px; font-size: 11.5px; color: var(--text-muted); text-align: center; }
.lms-hint { font-size: 11px; line-height: 1.35; color: var(--text-muted); }
.lms-hint.is-error { color: var(--status-danger); }
.lms-ico { display: inline-flex; align-items: center; justify-content: center; line-height: 0; transition: transform 0.16s ease; }
.lms-ico.is-rotated { transform: rotate(180deg); }
.lms-ico.is-spinning :deep(svg) { animation: lms-spin 0.8s linear infinite; }
.lms-check :deep(svg) { width: 12px; height: 12px; }
@keyframes lms-spin { to { transform: rotate(360deg); } }
@media (max-width: 780px) { .lms-wrap { width: 100%; } }
</style>
