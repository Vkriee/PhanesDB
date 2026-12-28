<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '../../api'
import '../../composables/search/searchHalo.css'
import { useSearchFocusShortcut } from '../../composables/search/useSearchFocusShortcut'
import { useSearchHalo } from '../../composables/search/useSearchHalo'
import { ICONS } from '../../icons'
import type { SearchSuggestionsResponse } from '../../types'
import SearchSuggestDropdown from './SearchSuggestDropdown.vue'

const props = defineProps<{
  searchQuery: string
  placeholder: string
  aiMode?: boolean
  aiLoading?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:searchQuery', val: string): void
  (e: 'submitSearch', val: string, mediaType?: 'all' | 'image' | 'video'): void
  (e: 'searchAuthor', handle: string, displayLabel: string): void
  (e: 'clearSearch'): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'toggleAiMode'): void
}>()

const focused = ref(false)
const showSuggest = ref(false)
const inputEl = ref<HTMLInputElement | null>(null)
const searchBoxEl = ref<HTMLElement | null>(null)
const halo = useSearchHalo(searchBoxEl)
const suggestions = ref<SearchSuggestionsResponse>({ creators: [], tags: [] })
const activeSuggestIdx = ref(-1)

type FlatSuggestion =
  | { kind: 'creator'; data: SearchSuggestionsResponse['creators'][number] }
  | { kind: 'tag'; data: SearchSuggestionsResponse['tags'][number] }

const flatSuggestions = computed<FlatSuggestion[]>(() => {
  const list: FlatSuggestion[] = []
  for (const c of suggestions.value.creators) list.push({ kind: 'creator', data: c })
  for (const tg of suggestions.value.tags) list.push({ kind: 'tag', data: tg })
  return list
})

let suggestTimer: ReturnType<typeof setTimeout> | null = null

// 解析查询串中的结构化过滤与否定快捷胶囊以展示高亮预览
const detectedChips = computed(() => {
  const q = props.searchQuery || ''
  const chips: Array<{ text: string; kind: 'tag' | 'author' | 'type'; negated?: boolean }> = []
  const matches =
    q.match(
      /(?:^|[\s(])(-?(?:[#@](?:"[^"]+"|[^\s()]+)|(?:type|media|is|rating|has|source|site|date|after|before):(?:"[^"]+"|[^\s()]+)))/gi,
    ) || []
  for (const raw of matches.slice(0, 4)) {
    const t = raw.trim().replace(/^\(/, '')
    const negated = t.startsWith('-')
    const core = negated ? t.slice(1) : t
    if (core.startsWith('#')) chips.push({ text: t, kind: 'tag', negated })
    else if (core.startsWith('@')) chips.push({ text: t, kind: 'author', negated })
    else chips.push({ text: t, kind: 'type', negated })
  }
  return chips
})

const hasSuggestions = computed(
  () =>
    !props.aiMode &&
    props.searchQuery.trim().length > 0 &&
    (suggestions.value.creators.length > 0 ||
      suggestions.value.tags.length > 0 ||
      focused.value),
)

const aiToggleTip = computed(() => {
  if (props.aiLoading) return 'AI 正在解析自然语言标签（按 Esc 可取消）'
  return props.aiMode
    ? 'AI 自然语言搜图已开启（点击切回普通搜索）'
    : '开启 AI 自然语言搜图（自然语言转标签）'
})

function scheduleFetchSuggestions(val: string) {
  if (suggestTimer) clearTimeout(suggestTimer)
  if (props.aiMode) {
    suggestions.value = { creators: [], tags: [] }
    return
  }
  const q = val.trim()
  if (!q) {
    suggestions.value = { creators: [], tags: [] }
    return
  }
  suggestTimer = setTimeout(async () => {
    try {
      suggestions.value = await api.searchSuggest(q, 10)
      activeSuggestIdx.value = -1
    } catch {
      suggestions.value = { creators: [], tags: [] }
      activeSuggestIdx.value = -1
    }
  }, 150)
}

watch(
  () => props.searchQuery,
  (val) => scheduleFetchSuggestions(val),
)

watch(
  () => props.aiMode,
  (enabled) => {
    if (enabled) {
      showSuggest.value = false
      activeSuggestIdx.value = -1
      suggestions.value = { creators: [], tags: [] }
    } else if (focused.value && props.searchQuery.trim()) {
      showSuggest.value = true
      scheduleFetchSuggestions(props.searchQuery)
    }
  },
)

function onInput(ev: Event) {
  const val = (ev.target as HTMLInputElement).value
  emit('update:searchQuery', val)
  showSuggest.value = !props.aiMode && Boolean(val.trim())
}

function onFocus() {
  focused.value = true
  if (!props.aiMode && props.searchQuery.trim()) {
    showSuggest.value = true
    scheduleFetchSuggestions(props.searchQuery)
  }
}

function triggerCurrentSubmit() {
  showSuggest.value = false
  activeSuggestIdx.value = -1
  emit('submitSearch', props.searchQuery)
}

function onKeydown(ev: KeyboardEvent) {
  const total = flatSuggestions.value.length
  if (ev.key === 'ArrowDown' && showSuggest.value && total > 0) {
    ev.preventDefault()
    activeSuggestIdx.value = (activeSuggestIdx.value + 1) % total
    return
  }
  if (ev.key === 'ArrowUp' && showSuggest.value && total > 0) {
    ev.preventDefault()
    activeSuggestIdx.value = activeSuggestIdx.value <= 0 ? total - 1 : activeSuggestIdx.value - 1
    return
  }
  if (ev.key === 'Enter') {
    if (showSuggest.value && activeSuggestIdx.value >= 0 && activeSuggestIdx.value < total) {
      ev.preventDefault()
      const picked = flatSuggestions.value[activeSuggestIdx.value]
      activeSuggestIdx.value = -1
      if (picked.kind === 'creator') {
        onSelectSuggestedCreator(picked.data)
      } else {
        submitWithToken(picked.data.name)
      }
      return
    }
    triggerCurrentSubmit()
  } else if (ev.key === 'Escape') {
    if (showSuggest.value) {
      showSuggest.value = false
      activeSuggestIdx.value = -1
    } else if (props.aiLoading || props.searchQuery) {
      emit('clearSearch')
    }
  }
}

useSearchFocusShortcut({
  onFocus: () => {
    inputEl.value?.focus()
    inputEl.value?.select()
  },
})

function onWindowBlur() {
  halo.resetHalo()
}

function submitWithToken(token: string, mediaType?: 'all' | 'image' | 'video') {
  showSuggest.value = false
  emit('update:searchQuery', token)
  emit('submitSearch', token, mediaType)
}

function onSelectSuggestedCreator(c: SearchSuggestionsResponse['creators'][number]) {
  showSuggest.value = false
  if (c.has_folder && c.id > 0) {
    emit('selectCreator', c.id, c.source)
  } else {
    const label = c.display_name || c.handle
    emit('update:searchQuery', label)
    emit('searchAuthor', c.handle, label)
  }
}

function onOutsideMouseDown(ev: MouseEvent) {
  if (!showSuggest.value && !focused.value) return
  const t = ev.target as Node | null
  if (t && searchBoxEl.value?.contains(t)) {
    return
  }
  showSuggest.value = false
  focused.value = false
}

onMounted(() => {
  document.addEventListener('mousedown', onOutsideMouseDown, true)
  window.addEventListener('blur', onWindowBlur)
})

onBeforeUnmount(() => {
  if (suggestTimer) clearTimeout(suggestTimer)
  document.removeEventListener('mousedown', onOutsideMouseDown, true)
  window.removeEventListener('blur', onWindowBlur)
})
</script>

<template>
  <div
    ref="searchBoxEl"
    class="search-box search-halo-host is-halo-compact no-drag"
    :class="{
      active: focused || searchQuery.trim().length > 0,
      'ai-active': Boolean(aiMode),
      'ai-loading': Boolean(aiLoading),
    }"
    @pointerenter="halo.onPointerEnter"
    @pointermove="halo.onPointerMove"
    @pointerleave="halo.onPointerLeave"
    @click="inputEl?.focus()"
  >
    <span class="search-halo-glow" aria-hidden="true"></span>
    <span class="search-halo-ring" aria-hidden="true"></span>
    <div v-if="!focused && !aiMode && detectedChips.length > 0" class="chip-preview">
      <span
        v-for="chip in detectedChips"
        :key="chip.text"
        class="search-chip"
        :class="[chip.kind, { neg: chip.negated }]"
      >
        {{ chip.text }}
      </span>
    </div>
    <input
      ref="inputEl"
      type="text"
      class="search-input"
      :value="searchQuery"
      :placeholder="placeholder"
      @focus="onFocus"
      @input="onInput"
      @keydown="onKeydown"
    />
    <kbd v-if="!focused && !searchQuery && !aiLoading" class="search-kbd-hint">Ctrl+K</kbd>
    <button
      v-if="searchQuery || aiLoading"
      type="button"
      class="clear-btn"
      :data-tip="aiLoading ? '取消 AI 解析' : '清空搜索'"
      @click.stop="
        showSuggest = false;
        emit('clearSearch');
      "
      v-html="ICONS.clear"
    ></button>
    <button
      type="button"
      class="ai-toggle-btn"
      :class="{ on: Boolean(aiMode), loading: Boolean(aiLoading) }"
      :aria-pressed="Boolean(aiMode)"
      :data-tip="aiToggleTip"
      @click.stop="emit('toggleAiMode')"
      v-html="ICONS.sparkle"
    ></button>
    <button
      type="button"
      class="search-btn"
      :data-tip="aiMode ? 'AI 自然语言搜图' : '搜索图片与视频'"
      @click.stop="triggerCurrentSubmit"
      v-html="ICONS.search"
    ></button>
    <span v-if="aiLoading" class="ai-loading-bar" aria-hidden="true"></span>

    <!-- 即时模糊搜索建议面板（裁切下拉展开动效） -->
    <Transition name="fluent-clip-drop">
      <SearchSuggestDropdown
        v-if="showSuggest && hasSuggestions"
        :search-query="searchQuery"
        :suggestions="suggestions"
        :active-suggest-idx="activeSuggestIdx"
        @update:active-suggest-idx="activeSuggestIdx = $event"
        @submit-token="submitWithToken"
        @select-creator="onSelectSuggestedCreator"
      />
    </Transition>
  </div>
</template>

<style scoped>
.search-box {
  position: relative;
  width: 100%;
  height: 32px;
  background: var(--surface-transparent);
  border: none;
  border-radius: 5px;
  display: flex;
  align-items: center;
  padding: 0 8px 0 12px;
  gap: 6px;
  transition: background 0.15s ease;
  cursor: text;
}
.search-box:hover {
  background: var(--bg-hover);
}
.search-box.active {
  background: var(--bg-hover);
  border-bottom: none;
}
.search-kbd-hint {
  font-family: inherit;
  font-size: 10.5px;
  color: var(--text-muted);
  background: var(--bg-hover);
  border: 1px solid var(--border-subtle);
  border-radius: 4px;
  padding: 1px 5px;
  flex-shrink: 0;
  pointer-events: none;
}
.chip-preview {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-shrink: 0;
}
.search-chip {
  background: var(--accent-soft);
  color: var(--accent);
  border: 1px solid var(--accent);
  padding: 1px 7px;
  border-radius: 4px;
  font-size: 11.5px;
  white-space: nowrap;
}
.search-chip.author {
  background: var(--accent-soft);
  color: var(--text-link);
  border-color: var(--text-link);
}
.search-chip.type {
  background: var(--status-success-bg);
  color: var(--status-success);
  border-color: var(--status-success-border);
}
.search-chip.neg {
  border-style: dashed;
  opacity: 0.85;
}
.search-input {
  flex: 1;
  min-width: 60px;
  background: transparent;
  border: none;
  outline: none;
  color: var(--text-primary);
  font-size: 13px;
  font-family: inherit;
}
.search-input::placeholder {
  color: var(--text-muted);
}
.clear-btn,
.ai-toggle-btn,
.search-btn {
  background: transparent;
  border: none;
  color: var(--text-muted);
  width: 24px;
  height: 24px;
  border-radius: 4px;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  flex-shrink: 0;
  transition: background 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.ai-toggle-btn :deep(svg) {
  width: 14px;
  height: 14px;
}
.clear-btn:hover,
.ai-toggle-btn:hover,
.search-btn:hover {
  color: var(--text-primary);
  background: var(--bg-hover);
}
.ai-toggle-btn.on {
  color: var(--accent);
  background: color-mix(in srgb, var(--accent) 16%, transparent);
}
.ai-toggle-btn.on:hover {
  color: var(--accent);
  background: color-mix(in srgb, var(--accent) 24%, transparent);
}
.ai-toggle-btn.loading :deep(svg) {
  animation: ai-sparkle-pulse 1.1s ease-in-out infinite;
}
.search-box.ai-active {
  border-color: color-mix(in srgb, var(--accent) 34%, var(--border-subtle));
}
.ai-loading-bar {
  position: absolute;
  left: 6px;
  right: 6px;
  bottom: 0;
  height: 2px;
  border-radius: 2px;
  overflow: hidden;
  pointer-events: none;
  background: color-mix(in srgb, var(--accent) 18%, transparent);
}
.ai-loading-bar::after {
  content: '';
  position: absolute;
  inset: 0;
  width: 38%;
  border-radius: 2px;
  background: var(--accent);
  animation: ai-bar-slide 1.15s ease-in-out infinite;
}
@keyframes ai-sparkle-pulse {
  0%,
  100% {
    opacity: 0.55;
    transform: scale(0.92);
  }
  50% {
    opacity: 1;
    transform: scale(1.08);
  }
}
@keyframes ai-bar-slide {
  0% {
    transform: translateX(-110%);
  }
  100% {
    transform: translateX(300%);
  }
}
</style>
