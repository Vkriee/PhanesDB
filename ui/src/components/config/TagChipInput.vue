<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { ICONS } from '../../icons'

const props = withDefaults(
  defineProps<{
    value: any
    placeholder?: string
    tone?: 'default' | 'negative'
  }>(),
  {
    placeholder: '输入标签后回车添加...',
    tone: 'default',
  },
)

const emit = defineEmits<{
  (e: 'update', value: string[]): void
}>()

const inputRef = ref<HTMLInputElement | null>(null)
const draft = ref('')
const duplicateTag = ref('')
let dupTimer: ReturnType<typeof setTimeout> | null = null

const tags = computed<string[]>(() => {
  if (!Array.isArray(props.value)) return []
  return props.value.map((x) => String(x ?? '').trim()).filter(Boolean)
})

function flashDuplicate(tag: string) {
  duplicateTag.value = tag
  if (dupTimer) clearTimeout(dupTimer)
  dupTimer = setTimeout(() => {
    duplicateTag.value = ''
    dupTimer = null
  }, 650)
}

function parseTokens(raw: string): string[] {
  return raw
    .split(/[\r\n,，]+/)
    .map((s) => s.trim())
    .filter(Boolean)
}

function commitRaw(raw: string) {
  const tokens = parseTokens(raw)
  if (tokens.length === 0) {
    draft.value = ''
    return
  }

  const existingByLower = new Map<string, string>()
  for (const t of tags.value) {
    existingByLower.set(t.toLowerCase(), t)
  }

  const next = [...tags.value]
  let added = 0
  let firstDup = ''

  for (const tok of tokens) {
    const low = tok.toLowerCase()
    const existed = existingByLower.get(low)
    if (existed) {
      if (!firstDup) firstDup = existed
      continue
    }
    existingByLower.set(low, tok)
    next.push(tok)
    added++
  }

  draft.value = ''
  if (added > 0) {
    emit('update', next)
  } else if (firstDup) {
    flashDuplicate(firstDup)
  }
}

function removeTag(index: number) {
  if (index < 0 || index >= tags.value.length) return
  const next = tags.value.filter((_, idx) => idx !== index)
  emit('update', next)
}

function onKeydown(e: KeyboardEvent) {
  if (e.isComposing) return
  if (e.key === 'Enter' || e.key === ',' || e.key === '，') {
    e.preventDefault()
    commitRaw(draft.value)
    return
  }
  if (e.key === 'Backspace' && !draft.value && tags.value.length > 0) {
    e.preventDefault()
    removeTag(tags.value.length - 1)
  }
}

function onPaste(e: ClipboardEvent) {
  const pasted = e.clipboardData?.getData('text') || ''
  if (!pasted) return
  if (/[\r\n,，]/.test(pasted)) {
    e.preventDefault()
    commitRaw(`${draft.value}\n${pasted}`)
  }
}

function onBlur() {
  if (draft.value.trim()) {
    commitRaw(draft.value)
  }
}

function focusInput() {
  inputRef.value?.focus()
}

onBeforeUnmount(() => {
  if (dupTimer) {
    clearTimeout(dupTimer)
    dupTimer = null
  }
})
</script>

<template>
  <div class="chip-box" @click="focusInput">
    <TransitionGroup name="chip-fade" tag="div" class="chip-flow">
      <span
        v-for="(tag, idx) in tags"
        :key="tag"
        class="tag-chip"
        :class="[tone, { dup: duplicateTag === tag }]"
      >
        <span class="chip-text selectable-text">{{ tag }}</span>
        <button
          type="button"
          class="chip-rm"
          :aria-label="`移除 ${tag}`"
          data-tip="移除标签"
          @click.stop="removeTag(idx)"
          v-html="ICONS.clear"
        ></button>
      </span>
      <input
        ref="inputRef"
        key="__chip_input__"
        v-model="draft"
        type="text"
        class="chip-input"
        :placeholder="tags.length === 0 ? placeholder : '+ 添加标签'"
        @keydown="onKeydown"
        @paste="onPaste"
        @blur="onBlur"
      />
    </TransitionGroup>
  </div>
</template>

<style scoped>
.chip-box {
  width: 100%;
  min-height: 38px;
  max-height: 156px;
  overflow-y: auto;
  padding: 6px 8px;
  border-radius: 6px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  cursor: text;
  transition: border-color 0.14s ease, background 0.14s ease;
}
.chip-box:hover {
  border-color: var(--border-strong);
}
.chip-box:focus-within {
  border-color: var(--accent);
}

.chip-flow {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.tag-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 24px;
  padding: 0 6px 0 9px;
  border-radius: 999px;
  font-size: 11.5px;
  line-height: 1;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle);
  color: var(--text-primary);
  transition: border-color 0.14s ease, background 0.14s ease, transform 0.14s ease;
}
.tag-chip:hover {
  border-color: var(--border-strong);
  background: var(--bg-hover);
}

.tag-chip.negative {
  border-color: var(--status-danger-border);
  background: var(--status-danger-bg);
  color: var(--status-danger);
}
.tag-chip.negative:hover {
  border-color: var(--status-danger);
  background: var(--status-danger-hover);
}

.tag-chip.dup {
  animation: chip-dup-pulse 0.45s ease;
}

.chip-text {
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chip-rm {
  width: 15px;
  height: 15px;
  border-radius: 999px;
  border: none;
  background: transparent;
  color: inherit;
  cursor: pointer;
  padding: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  opacity: 0.72;
  transition: opacity 0.12s ease, background 0.12s ease;
}
.chip-rm :deep(svg) {
  width: 10px;
  height: 10px;
}
.chip-rm:hover {
  opacity: 1;
  background: var(--bg-active);
}

.chip-input {
  flex: 1 1 120px;
  min-width: 96px;
  height: 24px;
  border: none;
  background: transparent;
  color: var(--text-primary);
  font-size: 12px;
  padding: 0 2px;
  outline: none;
}
.chip-input::placeholder {
  color: var(--text-muted);
}

.chip-fade-enter-active,
.chip-fade-leave-active {
  transition: opacity 0.14s ease, transform 0.14s ease;
}
.chip-fade-enter-from,
.chip-fade-leave-to {
  opacity: 0;
  transform: scale(0.92);
}

@keyframes chip-dup-pulse {
  0%,
  100% {
    transform: scale(1);
  }
  40% {
    transform: scale(1.05);
    border-color: var(--accent);
  }
}
</style>
