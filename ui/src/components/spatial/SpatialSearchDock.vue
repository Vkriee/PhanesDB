<!-- @role: 沉浸空间全场景常驻底部语言模型找图输入坞 -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '../../api'
import '../../composables/search/searchHalo.css'
import { useSearchFocusShortcut } from '../../composables/search/useSearchFocusShortcut'
import { useSearchHalo } from '../../composables/search/useSearchHalo'
import {
  bindDockOutsidePointerDown,
  getDockModeCopy,
  isDockModeToggleTabKey,
  type DockInteractionSnapshot,
} from '../../composables/spatial/searchDockAutoHide'
import {
  getNextSearchDockMediaType,
  getSearchDockMediaCycleTip,
  getSearchDockMediaOption,
  normalizeSearchDockMediaType,
  type SearchDockMediaType,
} from '../../composables/spatial/searchDockMediaType'
import {
  formatModelDockLabel,
  resolveEffectiveNlSearch,
  syncActiveNlSearchSelection,
} from '../../composables/llm/useLlmModelCatalog'
import { ICONS } from '../../icons'
import type { PluginItem, PluginsGlobalConfig, SearchSuggestionsResponse } from '../../types'
import SearchSuggestDropdown from '../topbar/SearchSuggestDropdown.vue'
import SearchDockModelPopover from './SearchDockModelPopover.vue'

const props = defineProps<{
  searchQuery: string
  aiMode: boolean
  aiLoading: boolean
  plugins: PluginItem[]
  pluginsGlobal: PluginsGlobalConfig
  sourceFilter?: string
  mediaType?: 'all' | 'image' | 'video'
  compact?: boolean
  detailOpen?: boolean
  autoHidden?: boolean
  enableAnimations?: boolean
  shortcutDisabled?: boolean
  hideModelSwitcher?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:searchQuery', val: string): void
  (e: 'submitSearch', val: string, mediaType?: 'all' | 'image' | 'video', source?: string): void
  (e: 'searchAuthor', handle: string, displayLabel: string): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'clearSearch'): void
  (e: 'toggleAiMode'): void
  (e: 'openModelSettings'): void
  (e: 'updateNlSearchConfig', patch: { model?: string; reasoning_effort?: string }): void
  (e: 'update:sourceFilter', val: string): void
  (e: 'update:mediaType', val: 'all' | 'image' | 'video'): void
  (e: 'interactionChange', payload: DockInteractionSnapshot): void
  (e: 'outsideDismiss'): void
}>()

const dockRef = ref<HTMLElement | null>(null)
const shellRef = ref<HTMLElement | null>(null)
const inputRef = ref<HTMLTextAreaElement | null>(null)
const sourceMenuRef = ref<HTMLElement | null>(null)
const isFocused = ref(false)
const dockFocused = ref(false)
const dockHovered = ref(false)
const sourceMenuOpen = ref(false)
const modelPopoverOpen = ref(false)
const suggestOpen = ref(false)
const activeSuggestIdx = ref(-1)
const suggestions = ref<SearchSuggestionsResponse>({ creators: [], tags: [] })

let suggestTimer: number | null = null
let suggestSeq = 0
let unbindOutsidePointerDown: (() => void) | null = null

const currentSource = computed(() => props.sourceFilter ?? '')
const currentMediaType = computed<SearchDockMediaType>(() => normalizeSearchDockMediaType(props.mediaType))
const currentMediaOption = computed(() => getSearchDockMediaOption(currentMediaType.value))
const currentMediaIcon = computed(() => ICONS[currentMediaOption.value.iconKey])
const mediaCycleTip = computed(() => getSearchDockMediaCycleTip(currentMediaType.value))
const hasActiveFilter = computed(() => Boolean(currentSource.value) || currentMediaType.value !== 'all')
const sourceOptions = computed(() => [
  { value: '', label: '全部站点' },
  ...props.plugins.map((p) => ({ value: p.source, label: p.manifest?.short_name || p.manifest?.name || p.source })),
])
const currentSourceLabel = computed(() =>
  currentSource.value
    ? sourceOptions.value.find((item) => item.value === currentSource.value)?.label || currentSource.value
    : '全部站点',
)
const effNlSearch = computed(() => resolveEffectiveNlSearch(props.pluginsGlobal))
const activeModelLabel = computed(() => formatModelDockLabel(effNlSearch.value.effectiveModel, effNlSearch.value.effectiveEffort))
const modeCopy = computed(() => getDockModeCopy(props.aiMode))
const placeholderText = computed(() => modeCopy.value.placeholder)
const totalSuggestCount = computed(() => suggestions.value.creators.length + suggestions.value.tags.length)
const showSuggest = computed(
  () => !props.aiMode && suggestOpen.value && props.searchQuery.trim().length > 0 && totalSuggestCount.value > 0,
)
const canSubmit = computed(() => props.searchQuery.trim().length > 0 && !props.aiLoading)
const hasOpenDropdown = computed(() => sourceMenuOpen.value || modelPopoverOpen.value || showSuggest.value)
const anyFocused = computed(() => isFocused.value || dockFocused.value)
const isAutoHidden = computed(() => Boolean(props.autoHidden))
const animationsEnabled = computed(() => props.enableAnimations !== false)
const halo = useSearchHalo(shellRef, { disabled: computed(() => !animationsEnabled.value || isAutoHidden.value) })

function cancelSuggestTimer(): void {
  if (suggestTimer !== null) {
    window.clearTimeout(suggestTimer)
    suggestTimer = null
  }
}

function closeSuggest(): void {
  cancelSuggestTimer()
  suggestOpen.value = false
  activeSuggestIdx.value = -1
}

function resizeTextarea(): void {
  const el = inputRef.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${Math.min(el.scrollHeight, props.compact ? 62 : 74)}px`
}

function scheduleSuggest(raw: string): void {
  cancelSuggestTimer()
  const q = raw.trim()
  if (props.aiMode || !q) {
    if (!q) suggestions.value = { creators: [], tags: [] }
    closeSuggest()
    return
  }
  const seq = ++suggestSeq
  suggestTimer = window.setTimeout(async () => {
    suggestTimer = null
    try {
      const res = await api.searchSuggest(q, 10)
      if (seq !== suggestSeq || props.aiMode || props.searchQuery.trim() !== q) return
      suggestions.value = {
        creators: Array.isArray(res?.creators) ? res.creators : [],
        tags: Array.isArray(res?.tags) ? res.tags : [],
      }
      activeSuggestIdx.value = -1
      suggestOpen.value = isFocused.value
    } catch {
      if (seq !== suggestSeq) return
      suggestions.value = { creators: [], tags: [] }
      suggestOpen.value = false
    }
  }, 150)
}

function onInput(ev: Event): void {
  const value = (ev.target as HTMLTextAreaElement).value
  emit('update:searchQuery', value)
  nextTick(resizeTextarea)
  if (!props.aiMode) scheduleSuggest(value)
}

function onFocus(): void {
  isFocused.value = true
  if (!props.aiMode && props.searchQuery.trim()) scheduleSuggest(props.searchQuery)
}

function onBlur(): void {
  isFocused.value = false
  window.setTimeout(() => {
    if (!isFocused.value) closeSuggest()
  }, 140)
}

function submitCurrent(): void {
  const q = props.searchQuery.trim()
  if (!q) return
  closeSuggest()
  sourceMenuOpen.value = false
  modelPopoverOpen.value = false
  emit('submitSearch', q, currentMediaType.value, currentSource.value)
}

function onSubmitOrAbort(): void {
  if (props.aiLoading) emit('clearSearch')
  else submitCurrent()
}

function onKeyDown(ev: KeyboardEvent): void {
  if (ev.isComposing || ev.keyCode === 229) return
  if (isDockModeToggleTabKey(ev)) { ev.preventDefault(); emit('toggleAiMode'); return }
  if (ev.key === 'Escape') {
    if (props.aiLoading) {
      ev.preventDefault()
      emit('clearSearch')
    } else if (modelPopoverOpen.value) {
      ev.preventDefault()
      modelPopoverOpen.value = false
    } else if (sourceMenuOpen.value) {
      ev.preventDefault()
      sourceMenuOpen.value = false
    } else if (showSuggest.value) {
      ev.preventDefault()
      closeSuggest()
    } else {
      inputRef.value?.blur()
    }
    return
  }
  if (!props.aiMode && showSuggest.value && totalSuggestCount.value > 0) {
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
      ev.preventDefault()
      const delta = ev.key === 'ArrowDown' ? 1 : -1
      activeSuggestIdx.value = (activeSuggestIdx.value + delta + totalSuggestCount.value) % totalSuggestCount.value
      return
    }
    if (ev.key === 'Enter' && !ev.shiftKey && activeSuggestIdx.value >= 0) {
      ev.preventDefault()
      const idx = activeSuggestIdx.value
      const creatorsLen = suggestions.value.creators.length
      if (idx < creatorsLen) onSelectCreator(suggestions.value.creators[idx])
      else if (suggestions.value.tags[idx - creatorsLen]) onSubmitToken(suggestions.value.tags[idx - creatorsLen].name)
      return
    }
  }
  if (ev.key === 'Enter' && !ev.shiftKey) {
    ev.preventDefault()
    submitCurrent()
  }
}

function onSubmitToken(token: string, mediaType?: 'all' | 'image' | 'video'): void {
  const clean = token.trim()
  if (!clean) return
  closeSuggest()
  emit('update:searchQuery', clean)
  emit('submitSearch', clean, mediaType ?? currentMediaType.value, currentSource.value)
}

function onSelectCreator(creator: SearchSuggestionsResponse['creators'][number]): void {
  closeSuggest()
  if (creator.has_folder && creator.id > 0) emit('selectCreator', creator.id, creator.source)
  else emit('searchAuthor', creator.handle, creator.display_name || creator.handle)
}

function toggleModelPopover(): void {
  if (props.hideModelSwitcher) return
  sourceMenuOpen.value = false
  closeSuggest()
  modelPopoverOpen.value = !modelPopoverOpen.value
}
function onUpdateNlSearchConfig(patch: { model?: string; reasoning_effort?: string }): void {
  const nextModel = patch.model !== undefined ? patch.model : effNlSearch.value.rawModel
  const nextEffort = patch.reasoning_effort !== undefined ? patch.reasoning_effort : effNlSearch.value.rawEffort
  syncActiveNlSearchSelection(nextModel, nextEffort)
  emit('updateNlSearchConfig', patch)
}
function pickSource(val: string): void {
  sourceMenuOpen.value = false
  emit('update:sourceFilter', val)
}

function cycleMediaType(): void {
  sourceMenuOpen.value = false
  emit('update:mediaType', getNextSearchDockMediaType(currentMediaType.value))
}

function clearFilters(): void {
  sourceMenuOpen.value = false
  emit('update:sourceFilter', '')
  emit('update:mediaType', 'all')
}

useSearchFocusShortcut({ shortcutDisabled: () => Boolean(props.shortcutDisabled), onFocus: () => { dockFocused.value = true; inputRef.value?.focus() } })

function onDockPointerEnter(): void { dockHovered.value = true }
function onDockPointerLeave(): void { dockHovered.value = false }
function onDockFocusIn(): void { dockFocused.value = true }
function onDockFocusOut(ev: FocusEvent): void {
  const next = ev.relatedTarget as Node | null
  dockFocused.value = Boolean(next && dockRef.value?.contains(next))
}
function onWindowBlur(): void { dockHovered.value = false; halo.resetHalo() }
function dismissOutside(): void {
  sourceMenuOpen.value = false; modelPopoverOpen.value = false; closeSuggest()
  inputRef.value?.blur()
  isFocused.value = false; dockFocused.value = false; dockHovered.value = false
  halo.resetHalo()
  emit('outsideDismiss')
}
watch([() => effNlSearch.value.rawModel, () => effNlSearch.value.rawEffort], ([m, e]) => syncActiveNlSearchSelection(m, e), { immediate: true })
watch([() => props.detailOpen, () => props.shortcutDisabled, () => props.hideModelSwitcher], () => { modelPopoverOpen.value = false })
watch([dockHovered, anyFocused, hasOpenDropdown], ([hovered, focused, dropdownOpen]) => {
  emit('interactionChange', { hovered, focused, dropdownOpen })
}, { immediate: true })
watch([() => props.searchQuery, () => props.compact], () => nextTick(resizeTextarea))
watch(() => props.aiMode, (isAi) => { if (isAi) closeSuggest() })

onMounted(() => {
  window.addEventListener('blur', onWindowBlur)
  unbindOutsidePointerDown = bindDockOutsidePointerDown({
    getDockEl: () => dockRef.value,
    getSourceMenuEl: () => (sourceMenuOpen.value ? sourceMenuRef.value : null),
    onCloseSourceMenu: () => { sourceMenuOpen.value = false },
    onOutsideDismiss: dismissOutside,
  })
  nextTick(resizeTextarea)
})
onBeforeUnmount(() => {
  cancelSuggestTimer()
  window.removeEventListener('blur', onWindowBlur)
  unbindOutsidePointerDown?.(); unbindOutsidePointerDown = null
})
</script>

<template>
  <div
    ref="dockRef"
    class="spatial-search-dock"
    :class="{ 'is-compact': compact, 'is-focused': isFocused, 'is-detail-open': Boolean(detailOpen), 'is-auto-hidden': isAutoHidden, 'is-no-motion': !animationsEnabled }"
    @pointerenter="onDockPointerEnter"
    @pointerleave="onDockPointerLeave"
    @focusin="onDockFocusIn"
    @focusout="onDockFocusOut"
    @wheel.stop
  >
    <div ref="shellRef" class="ssd-shell search-halo-host" @pointerenter="halo.onPointerEnter" @pointermove="halo.onPointerMove" @pointerleave="halo.onPointerLeave">
      <span class="search-halo-glow" aria-hidden="true"></span>
      <span class="search-halo-ring" aria-hidden="true"></span>
      <SearchSuggestDropdown
        v-if="showSuggest"
        :search-query="searchQuery"
        :suggestions="suggestions"
        :active-suggest-idx="activeSuggestIdx"
        @update:active-suggest-idx="activeSuggestIdx = $event"
        @submit-token="onSubmitToken"
        @select-creator="onSelectCreator"
      />

      <textarea
        ref="inputRef"
        class="ssd-input selectable-text"
        rows="1"
        :value="searchQuery"
        :placeholder="placeholderText"
        @input="onInput"
        @focus="onFocus"
        @blur="onBlur"
        @keydown="onKeyDown"
      ></textarea>

      <div class="ssd-toolbar">
        <div class="ssd-tb-left">
          <button
            type="button"
            class="ssd-mode-pill"
            :class="{ 'is-ai': aiMode }"
            :data-tip="modeCopy.tip"
            @click="emit('toggleAiMode')"
          >
            <span class="ssd-ico" v-html="aiMode ? ICONS.sparkle : ICONS.search"></span>
            <span>{{ modeCopy.label }}</span>
          </button>
          <div v-if="!hideModelSwitcher" class="ssd-model-wrap">
            <button
              type="button"
              class="ssd-model-pill"
              :class="{ 'is-active': modelPopoverOpen }"
              :data-tip="`切换搜图模型与思考强度（当前：${activeModelLabel}）`"
              aria-haspopup="dialog"
              :aria-expanded="modelPopoverOpen"
              @click="toggleModelPopover"
            >
              <span class="ssd-ico" v-html="ICONS.sliders"></span>
              <span class="ssd-model-name">{{ activeModelLabel }}</span>
              <span class="ssd-ico ssd-chev" :class="{ 'is-open': modelPopoverOpen }" v-html="ICONS.chevDown"></span>
            </button>
            <SearchDockModelPopover
              :open="modelPopoverOpen"
              :plugins-global="pluginsGlobal"
              @close="modelPopoverOpen = false"
              @open-model-settings="emit('openModelSettings')"
              @update-nl-search-config="onUpdateNlSearchConfig"
            />
          </div>
        </div>

        <div class="ssd-tb-right">
          <button
            v-if="hasActiveFilter"
            type="button"
            class="ssd-chip ssd-reset-chip"
            data-tip="清除筛选"
            aria-label="清除筛选"
            @click="clearFilters"
          >
            <span class="ssd-ico ssd-chip-ico" v-html="ICONS.restore"></span>
            <span class="ssd-reset-label">重置</span>
          </button>

          <div ref="sourceMenuRef" class="ssd-source-wrap">
            <button
              type="button"
              class="ssd-chip ssd-source-btn"
              :class="{ 'is-active': Boolean(currentSource) }"
              :data-tip="`当前站点：${currentSourceLabel}`"
              :aria-label="`筛选站点，当前：${currentSourceLabel}`"
              aria-haspopup="listbox"
              :aria-expanded="sourceMenuOpen"
              @click="sourceMenuOpen = !sourceMenuOpen"
            >
              <span class="ssd-source-label">{{ currentSourceLabel }}</span>
              <span class="ssd-ico ssd-chev" :class="{ 'is-open': sourceMenuOpen }" v-html="ICONS.chevDown"></span>
            </button>
            <div v-if="sourceMenuOpen" class="ssd-source-menu" role="listbox">
              <button
                v-for="opt in sourceOptions"
                :key="opt.value || '__all__'"
                type="button"
                class="ssd-source-item"
                :class="{ 'is-selected': currentSource === opt.value }"
                role="option"
                :aria-selected="currentSource === opt.value"
                @click="pickSource(opt.value)"
              >
                <span>{{ opt.label }}</span>
                <span v-if="currentSource === opt.value" class="ssd-ico ssd-check" v-html="ICONS.check"></span>
              </button>
            </div>
          </div>

          <button
            type="button"
            class="ssd-chip ssd-media-btn"
            :class="{ 'is-active': currentMediaType !== 'all' }"
            :data-tip="mediaCycleTip"
            :aria-label="mediaCycleTip"
            @click="cycleMediaType"
          >
            <span class="ssd-ico ssd-chip-ico" v-html="currentMediaIcon"></span>
            <span>{{ currentMediaOption.label }}</span>
          </button>

          <button
            v-if="searchQuery.trim() && !aiLoading"
            type="button"
            class="ssd-clear-btn"
            data-tip="清空输入"
            aria-label="清空输入"
            @click="emit('clearSearch')"
          >
            <span class="ssd-ico" v-html="ICONS.clear"></span>
          </button>
          <button
            type="button"
            class="ssd-submit-btn"
            :class="{ 'is-loading': aiLoading, 'is-ready': canSubmit }"
            :disabled="!aiLoading && !searchQuery.trim()"
            :data-tip="aiLoading ? '停止检索 (Esc)' : '发送检索 (Enter)'"
            :aria-label="aiLoading ? '停止检索' : '发送检索'"
            @click="onSubmitOrAbort"
          >
            <span v-if="aiLoading" class="ssd-spinner-wrap">
              <span class="ssd-spinner"></span>
              <span class="ssd-stop-square"></span>
            </span>
            <span v-else class="ssd-ico ssd-send-arrow" v-html="ICONS.arrowLeft"></span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.spatial-search-dock {
  position: relative;
  width: min(720px, calc(100vw - 160px));
  display: flex;
  flex-direction: column;
  z-index: 80;
  pointer-events: auto;
}
.ssd-source-wrap, .ssd-model-wrap { position: relative; flex-shrink: 0; }
.ssd-model-wrap { min-width: 0; flex: 0 1 auto; }
.ssd-chip,
.ssd-mode-pill,
.ssd-model-pill {
  height: 26px;
  padding: 0 10px;
  border-radius: 999px;
  border: 1px solid var(--dialog-border);
  background: var(--dialog-card-bg);
  color: var(--text-secondary);
  font-size: calc(11.5px * var(--font-scale));
  font-weight: 500;
  white-space: nowrap;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  cursor: pointer;
  flex-shrink: 0;
  transition: background-color 0.15s ease, color 0.15s ease, border-color 0.15s ease;
}
.ssd-chip:hover,
.ssd-mode-pill:hover,
.ssd-model-pill:hover {
  background: var(--bg-active);
  border-color: var(--border-control);
  color: var(--text-primary);
}
.ssd-chip.is-active,
.ssd-mode-pill.is-ai,
.ssd-model-pill.is-active {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}
.ssd-chip-ico :deep(svg) { width: 12px; height: 12px; flex-shrink: 0; }
.ssd-reset-chip { padding: 0 8px; color: var(--text-muted); }
.ssd-source-label { max-width: 104px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ssd-media-btn { min-width: 62px; justify-content: center; }
.ssd-chev { transition: transform 0.16s ease; }
.ssd-chev.is-open { transform: rotate(180deg); }
.ssd-source-menu {
  position: absolute;
  bottom: calc(100% + 10px);
  right: 0;
  left: auto;
  min-width: 148px;
  max-height: 260px;
  overflow-y: auto;
  padding: 5px;
  border-radius: 12px;
  border: 1px solid var(--dialog-border);
  background: var(--dialog-card-bg);
  box-shadow: var(--shadow-menu);
  display: flex;
  flex-direction: column;
  gap: 2px;
  z-index: 95;
}
.ssd-source-item {
  height: 30px;
  padding: 0 10px;
  border: none;
  border-radius: 7px;
  background: transparent;
  color: var(--text-secondary);
  font-size: calc(12px * var(--font-scale));
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  cursor: pointer;
  text-align: left;
  transition: background-color 0.14s ease, color 0.14s ease;
}
.ssd-source-item:hover { background: var(--bg-hover); color: var(--text-primary); }
.ssd-source-item.is-selected { background: var(--accent-soft); color: var(--accent); }
.ssd-check :deep(svg) { width: 12px; height: 12px; }
.ssd-shell {
  position: relative;
  border-radius: 20px;
  border: 1px solid var(--dialog-border);
  background: var(--dialog-panel-bg);
  box-shadow: var(--shadow-card);
  padding: 12px 14px 10px 16px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  transition: background-color 0.18s ease, border-color 0.18s ease;
}
.spatial-search-dock.is-compact .ssd-shell { border-radius: 16px; padding: 9px 12px 8px 14px; gap: 6px; }
.spatial-search-dock.is-focused .ssd-shell {
  background: var(--dialog-panel-bg);
  border-color: var(--border-control);
}
.spatial-search-dock.is-detail-open .ssd-shell {
  background: var(--dialog-panel-bg);
  border: 1px solid var(--dialog-border);
  box-shadow: var(--shadow-card);
}
.spatial-search-dock.is-detail-open.is-focused .ssd-shell {
  background: var(--dialog-panel-bg);
  border-color: var(--border-control);
}
.ssd-shell::before {
  content: ''; position: absolute; top: 6px; left: 50%; width: 38px; height: 3px; border-radius: 999px;
  background: color-mix(in srgb, var(--text-muted) 60%, transparent);
  transform: translateX(-50%); opacity: 0; pointer-events: none; transition: opacity 0.18s ease;
}
.spatial-search-dock :is(.ssd-input, .ssd-toolbar) { transition: opacity 0.18s ease; }
.spatial-search-dock.is-auto-hidden :is(.ssd-input, .ssd-toolbar) { opacity: 0; pointer-events: none; }
.spatial-search-dock.is-auto-hidden .ssd-shell { cursor: pointer; }
.spatial-search-dock.is-auto-hidden .ssd-shell:hover { border-color: var(--border-control); }
.spatial-search-dock.is-auto-hidden .ssd-shell::before { opacity: 1; }
.spatial-search-dock.is-no-motion :is(.ssd-input, .ssd-toolbar),
.spatial-search-dock.is-no-motion .ssd-shell::before { transition: none; }
@media (prefers-reduced-motion: reduce) {
  .spatial-search-dock :is(.ssd-input, .ssd-toolbar),
  .ssd-shell::before { transition: none; }
}
.ssd-shell :deep(.search-suggest-pop) {
  top: auto;
  bottom: calc(100% + 10px);
  left: 0;
  right: 0;
  z-index: 90;
  max-height: min(340px, 46vh);
  overflow-y: auto;
  border-radius: 14px;
  background: var(--dialog-card-bg);
  border: 1px solid var(--dialog-border);
  backdrop-filter: none;
}
.ssd-input {
  width: 100%;
  min-height: 24px;
  max-height: 74px;
  border: none;
  outline: none;
  resize: none;
  background: transparent;
  color: var(--text-primary);
  font-family: inherit;
  font-size: calc(13.5px * var(--font-scale));
  line-height: 1.5;
  overflow-y: auto;
}
.spatial-search-dock.is-compact .ssd-input { font-size: calc(13px * var(--font-scale)); max-height: 62px; }
.ssd-input::placeholder { color: var(--text-muted); }
.ssd-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 8px; min-width: 0; }
.ssd-tb-left { display: flex; align-items: center; gap: 6px; min-width: 0; flex: 1 1 auto; }
.ssd-tb-right { display: flex; align-items: center; gap: 6px; flex: 0 0 auto; }
.ssd-model-pill { max-width: 228px; min-width: 0; width: 100%; }
.ssd-model-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ssd-mode-pill :deep(svg),
.ssd-model-pill :deep(svg) { width: 13px; height: 13px; flex-shrink: 0; }
.ssd-clear-btn {
  width: 26px;
  height: 26px;
  border: none;
  border-radius: 50%;
  background: transparent;
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  flex-shrink: 0;
  transition: background-color 0.14s ease, color 0.14s ease;
}
.ssd-clear-btn:hover { background: var(--bg-hover); color: var(--text-primary); }
.ssd-submit-btn {
  width: 30px;
  height: 30px;
  border-radius: 50%;
  border: 1px solid var(--dialog-border);
  background: var(--dialog-nav-active-bg);
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: default;
  flex-shrink: 0;
  transition: background-color 0.16s ease, color 0.16s ease, border-color 0.16s ease, transform 0.12s ease;
}
@media (max-width: 820px) {
  .spatial-search-dock { width: min(720px, calc(100vw - 48px)); }
  .ssd-model-pill { max-width: 140px; }
}
@media (max-width: 640px) {
  .ssd-toolbar { flex-wrap: wrap; row-gap: 6px; }
  .ssd-tb-right { margin-left: auto; }
  .ssd-reset-label { display: none; }
}
.ssd-submit-btn.is-ready { background: var(--accent); border-color: var(--accent); color: var(--text-on-accent); cursor: pointer; }
.ssd-submit-btn.is-ready:hover { filter: brightness(1.08); transform: translateY(-1px); }
.ssd-submit-btn.is-loading { background: var(--accent-soft); border-color: var(--accent-border); color: var(--accent); cursor: pointer; }
.ssd-send-arrow { transform: rotate(90deg); }
.ssd-send-arrow :deep(svg) { width: 14px; height: 14px; }
.ssd-spinner-wrap { position: relative; width: 18px; height: 18px; display: inline-flex; align-items: center; justify-content: center; }
.ssd-spinner {
  position: absolute;
  inset: 0;
  border-radius: 50%;
  border: 2px solid color-mix(in srgb, var(--accent) 28%, transparent);
  border-top-color: var(--accent);
  animation: ssd-spin 0.8s linear infinite;
}
.ssd-stop-square { width: 6px; height: 6px; border-radius: 1.5px; background: currentColor; }
@keyframes ssd-spin { to { transform: rotate(360deg); } }
.ssd-ico { display: inline-flex; align-items: center; justify-content: center; line-height: 0; }
.ssd-ico :deep(svg) { display: block; }
</style>
