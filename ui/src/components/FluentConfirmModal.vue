<script setup lang="ts">
import { ESCAPE_PRIORITY, useEscapeHandler } from '../composables/useEscapeStack'

const props = withDefaults(
  defineProps<{
    open: boolean
    title: string
    message?: string
    confirmText?: string
    cancelText?: string
    tone?: 'default' | 'primary' | 'danger'
    busy?: boolean
    width?: string
  }>(),
  {
    message: '',
    confirmText: '确认',
    cancelText: '取消',
    tone: 'default',
    busy: false,
    width: '440px',
  },
)

const emit = defineEmits<{
  (e: 'confirm'): void
  (e: 'cancel'): void
}>()

useEscapeHandler({
  priority: ESCAPE_PRIORITY.CONFIRM,
  enabled: () => props.open && !props.busy,
  onEscape: () => {
    emit('cancel')
  },
})
</script>

<template>
  <Teleport to="body">
    <Transition name="pane-fade">
      <div
        v-if="open"
        class="modal-backdrop fluent-confirm-backdrop"
        @click.self="!busy && emit('cancel')"
      >
        <div class="modal-card fluent-confirm-card" :style="{ width }">
          <div class="modal-title">{{ title }}</div>
          <div class="fluent-confirm-body">
            <slot>{{ message }}</slot>
          </div>
          <div class="modal-footer">
            <button
              type="button"
              class="tb-pill"
              :disabled="busy"
              @click="emit('cancel')"
            >
              {{ cancelText }}
            </button>
            <button
              type="button"
              :class="[
                tone === 'danger'
                  ? 'tb-danger'
                  : tone === 'primary'
                    ? 'tb-pill fluent-confirm-primary'
                    : 'tb-pill accent',
              ]"
              :disabled="busy"
              @click="emit('confirm')"
            >
              {{ busy ? '处理中...' : confirmText }}
            </button>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.fluent-confirm-backdrop {
  z-index: 260;
}
.fluent-confirm-card {
  max-width: 92vw;
  background: var(--bg-modal);
  border: 1px solid var(--border-strong);
}
.fluent-confirm-body {
  font-size: 13px;
  color: var(--text-secondary);
  line-height: 1.62;
  user-select: text;
}
.fluent-confirm-primary {
  background: var(--accent-soft);
  border-color: var(--accent);
  color: var(--accent);
}
.fluent-confirm-primary:hover:not(:disabled) {
  filter: brightness(1.08);
}
</style>
