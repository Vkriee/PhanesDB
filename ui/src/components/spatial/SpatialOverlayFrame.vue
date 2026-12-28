<!-- @role: 沉浸空间通用居中深空玻璃浮层容器壳 -->
<script setup lang="ts">
import { computed } from 'vue'
import { ESCAPE_PRIORITY, useEscapeHandler } from '../../composables/useEscapeStack'
import { ICONS } from '../../icons'

const props = withDefaults(
  defineProps<{
    open: boolean
    title: string
    subtitle?: string
    icon?: string
    size?: 'md' | 'lg' | 'xl'
    maxHeight?: string
    closeOnBackdrop?: boolean
  }>(),
  {
    subtitle: '',
    icon: '',
    size: 'lg',
    maxHeight: 'min(84vh, 880px)',
    closeOnBackdrop: true,
  },
)

const emit = defineEmits<{
  (e: 'close'): void
}>()

const panelStyle = computed(() => ({
  maxHeight: props.maxHeight,
  height: props.maxHeight,
}))

function onBackdropClick(): void {
  if (props.closeOnBackdrop) {
    emit('close')
  }
}

useEscapeHandler({
  priority: ESCAPE_PRIORITY.OVERLAY,
  enabled: () => props.open,
  onEscape: () => {
    emit('close')
  },
})
</script>

<template>
  <Transition name="spatial-overlay-fade">
    <div
      v-if="open"
      class="sof-backdrop"
      role="dialog"
      aria-modal="true"
      :aria-label="title"
      @click.self="onBackdropClick"
      @wheel.stop
    >
      <section class="sof-panel" :class="`sof-size-${size}`" :style="panelStyle">
        <header class="sof-header">
          <div class="sof-title-block">
            <span v-if="icon" class="sof-title-ico" aria-hidden="true" v-html="icon"></span>
            <div class="sof-title-text" :data-tip="subtitle || undefined">
              <h2 class="sof-title">{{ title }}</h2>
              <p v-if="subtitle" class="sof-subtitle info-detail-only">{{ subtitle }}</p>
            </div>
          </div>

          <div class="sof-header-extra">
            <slot name="header-extra" />
          </div>

          <button
            type="button"
            class="sof-close-btn"
            aria-label="关闭"
            title="关闭 (Esc)"
            @click="emit('close')"
          >
            <span class="sof-close-ico" aria-hidden="true" v-html="ICONS.clear"></span>
          </button>
        </header>

        <div class="sof-body">
          <slot />
        </div>
      </section>
    </div>
  </Transition>
</template>

<style scoped>
.sof-backdrop {
  position: fixed;
  inset: 0;
  z-index: 105;
  pointer-events: auto;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: var(--overlay-backdrop);
}

.sof-panel {
  display: flex;
  flex-direction: column;
  max-width: 100%;
  background: var(--dialog-panel-bg);
  border: 1px solid var(--dialog-border);
  border-radius: 16px;
  box-shadow: var(--shadow-modal);
  overflow: hidden;
}

.sof-size-md {
  width: min(820px, 88vw);
}

.sof-size-lg {
  width: min(1120px, 90vw);
}

.sof-size-xl {
  width: min(1320px, 94vw);
}

.sof-header {
  display: flex;
  align-items: center;
  gap: 14px;
  min-height: 54px;
  padding: 10px 14px 10px 18px;
  border-bottom: 1px solid var(--dialog-divider);
  flex-shrink: 0;
}

.sof-title-block {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-shrink: 0;
  min-width: 0;
}

.sof-title-ico {
  width: 28px;
  height: 28px;
  border-radius: 8px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: var(--accent-soft);
  border: 1px solid var(--accent-border);
  color: var(--accent);
  flex-shrink: 0;
}

.sof-title-ico :deep(svg) {
  display: block;
}

.sof-title-text {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.sof-title {
  margin: 0;
  font-size: calc(15px * var(--font-scale));
  font-weight: 600;
  line-height: 1.25;
  color: var(--text-primary);
  white-space: nowrap;
}

.sof-subtitle {
  margin: 0;
  font-size: calc(11.5px * var(--font-scale));
  line-height: 1.25;
  color: var(--text-muted);
  white-space: nowrap;
}

.sof-header-extra {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
}

.sof-close-btn {
  width: 30px;
  height: 30px;
  border: 1px solid transparent;
  border-radius: 8px;
  background: transparent;
  color: var(--text-secondary);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  cursor: pointer;
  transition: background-color 0.16s ease, color 0.16s ease, border-color 0.16s ease;
}

.sof-close-btn:hover {
  background: var(--bg-hover);
  border-color: var(--border-subtle);
  color: var(--text-primary);
}

.sof-close-btn:active {
  background: var(--bg-active);
}

.sof-close-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  line-height: 0;
}

.sof-body {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.spatial-overlay-fade-enter-active,
.spatial-overlay-fade-leave-active {
  transition: opacity 0.2s ease;
}

.spatial-overlay-fade-enter-active .sof-panel,
.spatial-overlay-fade-leave-active .sof-panel {
  transition: transform 0.22s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.2s ease;
}

.spatial-overlay-fade-enter-from,
.spatial-overlay-fade-leave-to {
  opacity: 0;
}

.spatial-overlay-fade-enter-from .sof-panel,
.spatial-overlay-fade-leave-to .sof-panel {
  opacity: 0;
  transform: translateY(10px) scale(0.98);
}
</style>
