<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { ICONS } from '../icons'

export interface SelectOption {
  label: string
  value: string | number
}

const props = defineProps<{
  modelValue: string | number
  options: SelectOption[]
  tip?: string
  minWidth?: string
  fullWidth?: boolean
  icon?: string
  iconOnly?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', val: any): void
  (e: 'change', val: any): void
}>()

const open = ref(false)
const openAbove = ref(false)
const triggerEl = ref<HTMLElement | null>(null)
const menuEl = ref<HTMLElement | null>(null)
const menuStyle = ref<Record<string, string>>({})

const currentLabel = computed(() => {
  const found = props.options.find((o) => String(o.value) === String(props.modelValue))
  return found ? found.label : String(props.modelValue ?? '')
})

const triggerTip = computed(() => {
  if (open.value) return undefined
  if (props.iconOnly) {
    return props.tip ? `${props.tip}：${currentLabel.value}` : currentLabel.value
  }
  return props.tip || undefined
})

function updateMenuPosition() {
  if (!triggerEl.value) return
  const rect = triggerEl.value.getBoundingClientRect()
  const estHeight = Math.min(320, props.options.length * 33 + 10)
  const placeAbove = rect.bottom + estHeight + 8 > window.innerHeight && rect.top > estHeight
  openAbove.value = placeAbove
  const width = Math.max(rect.width, 148)
  const left = Math.min(window.innerWidth - width - 8, Math.max(8, rect.left))

  menuStyle.value = {
    left: `${Math.round(left)}px`,
    minWidth: `${Math.round(width)}px`,
    ...(placeAbove
      ? { bottom: `${Math.round(window.innerHeight - rect.top + 5)}px` }
      : { top: `${Math.round(rect.bottom + 5)}px` }),
  }
}

async function toggleOpen() {
  open.value = !open.value
  if (open.value) {
    updateMenuPosition()
    await nextTick()
    updateMenuPosition()
  }
}

function selectOption(opt: SelectOption) {
  open.value = false
  if (opt.value !== props.modelValue) {
    emit('update:modelValue', opt.value)
    emit('change', opt.value)
  }
}

function onGlobalPointerDown(ev: MouseEvent) {
  if (!open.value) return
  const target = ev.target as Node | null
  if (
    target &&
    (triggerEl.value?.contains(target) || menuEl.value?.contains(target))
  ) {
    return
  }
  open.value = false
}

function onGlobalClose() {
  if (open.value) open.value = false
}

function onGlobalKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && open.value) {
    open.value = false
  }
}

onMounted(() => {
  window.addEventListener('mousedown', onGlobalPointerDown, true)
  window.addEventListener('resize', onGlobalClose)
  window.addEventListener('blur', onGlobalClose)
  window.addEventListener('keydown', onGlobalKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('mousedown', onGlobalPointerDown, true)
  window.removeEventListener('resize', onGlobalClose)
  window.removeEventListener('blur', onGlobalClose)
  window.removeEventListener('keydown', onGlobalKeydown)
})
</script>

<template>
  <button
    ref="triggerEl"
    type="button"
    class="fselect-trigger"
    :class="{ open, full: fullWidth, 'icon-only': iconOnly }"
    :style="!iconOnly && minWidth ? { minWidth } : undefined"
    :data-tip="triggerTip"
    @click="toggleOpen"
  >
    <span v-if="icon" class="fselect-ico" v-html="icon"></span>
    <span v-if="!iconOnly" class="fselect-label">{{ currentLabel }}</span>
    <span class="fselect-chev" :class="{ open }" v-html="ICONS.chevDown"></span>
  </button>

  <Teleport to="body">
    <Transition :name="openAbove ? 'fluent-clip-up' : 'fluent-clip-drop'">
      <div
        v-if="open"
        ref="menuEl"
        class="fselect-menu"
        :style="menuStyle"
        @click.stop
      >
        <button
          v-for="opt in options"
          :key="String(opt.value)"
          type="button"
          class="fselect-opt"
          :class="{ selected: String(opt.value) === String(modelValue) }"
          @click="selectOption(opt)"
        >
          <span
            v-if="String(opt.value) === String(modelValue)"
            class="fselect-bar"
          ></span>
          <span class="fselect-opt-text">{{ opt.label }}</span>
        </button>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.fselect-trigger {
  height: 32px;
  padding: 0 10px 0 11px;
  border-radius: 5px;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  color: var(--text-primary);
  font-size: 12.5px;
  font-family: inherit;
  display: inline-flex;
  align-items: center;
  justify-content: space-between;
  gap: 9px;
  cursor: pointer;
  outline: none;
  transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}
.fselect-trigger.full {
  width: 100%;
}
.fselect-trigger:hover {
  background: var(--bg-active);
  border-color: var(--border-strong);
}
.fselect-trigger.open {
  background: var(--bg-active);
  border-color: var(--border-strong);
}

.fselect-trigger.icon-only {
  padding: 0 8px;
  gap: 5px;
  background: transparent;
  border-color: transparent;
  color: var(--text-secondary);
}
.fselect-trigger.icon-only:hover {
  background: var(--bg-hover);
  border-color: transparent;
  color: var(--text-primary);
}
.fselect-trigger.icon-only.open {
  background: var(--bg-active);
  border-color: var(--border-subtle);
  color: var(--text-primary);
}

.fselect-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.fselect-label {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.fselect-chev {
  display: inline-flex;
  align-items: center;
  color: var(--text-secondary);
  flex-shrink: 0;
  transition: transform 0.18s cubic-bezier(0.16, 1, 0.3, 1);
}
.fselect-chev.open {
  transform: rotate(180deg);
}

.fselect-menu {
  position: fixed;
  z-index: 9000;
  max-height: 320px;
  overflow-y: auto;
  background: var(--bg-menu);
  backdrop-filter: blur(22px) saturate(140%);
  border: 1px solid var(--border-menu);
  border-radius: 7px;
  padding: 4px;
  box-shadow: var(--shadow-menu);
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.fselect-opt {
  position: relative;
  height: 31px;
  padding: 0 11px 0 13px;
  border-radius: 5px;
  border: none;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12.5px;
  font-family: inherit;
  text-align: left;
  display: flex;
  align-items: center;
  cursor: pointer;
  transition: background 0.11s ease, color 0.11s ease;
  flex-shrink: 0;
}
.fselect-opt:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.fselect-opt.selected {
  background: var(--bg-active);
  color: var(--text-primary);
  font-weight: 500;
}

.fselect-bar {
  position: absolute;
  left: 4px;
  top: 8px;
  width: 3px;
  height: 15px;
  border-radius: 2px;
  background: var(--accent);
}

.fselect-opt-text {
  white-space: nowrap;
}
</style>
