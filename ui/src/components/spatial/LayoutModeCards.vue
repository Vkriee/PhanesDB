<!-- @role: 沉浸空间与经典工作台双卡片布局选择器 -->
<script setup lang="ts">
import { ICONS } from '../../icons'
import type { UiLayoutMode } from '../../types/system'

defineProps<{
  modelValue: UiLayoutMode
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: UiLayoutMode): void
}>()

const OPTIONS: ReadonlyArray<{
  value: UiLayoutMode
  title: string
  description: string
  icon: string
}> = [
  {
    value: 'spatial',
    title: '沉浸空间',
    description: '动态壁纸画布、横向多行图墙、思维导图图库与常驻底栏找图',
    icon: ICONS.sparkle,
  },
  {
    value: 'classic',
    title: '经典工作台',
    description: '保留传统左侧导航栏、可自由缩放窗口与完整经典工作台',
    icon: ICONS.tbGrid,
  },
]
</script>

<template>
  <div class="layout-cards" role="group" aria-label="界面布局模式">
    <button
      v-for="opt in OPTIONS"
      :key="opt.value"
      type="button"
      class="layout-card"
      :class="{ 'is-active': modelValue === opt.value }"
      :aria-pressed="modelValue === opt.value"
      :data-tip="opt.description"
      @click="emit('update:modelValue', opt.value)"
    >
      <div class="layout-card-head">
        <span class="layout-card-ico" v-html="opt.icon"></span>
        <span class="layout-card-title">{{ opt.title }}</span>
        <span v-if="modelValue === opt.value" class="layout-card-badge">当前</span>
      </div>
      <p class="layout-card-desc info-detail-only">{{ opt.description }}</p>
    </button>
  </div>
</template>

<style scoped>
.layout-cards {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.layout-card {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
  padding: 13px 14px;
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle);
  color: var(--text-primary);
  text-align: left;
  cursor: pointer;
  transition:
    background-color 0.16s ease,
    border-color 0.16s ease,
    box-shadow 0.16s ease,
    transform 0.12s ease;
}

.layout-card:hover {
  background: var(--bg-hover);
  border-color: var(--border-strong);
}

.layout-card:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

.layout-card.is-active {
  background: var(--accent-soft);
  border-color: var(--accent);
  box-shadow: var(--shadow-sm), var(--shadow-inset-highlight);
}

.layout-card-head {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  min-width: 0;
}

.layout-card-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: 7px;
  flex-shrink: 0;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  color: var(--text-secondary);
  line-height: 0;
  transition: color 0.16s ease, border-color 0.16s ease, background-color 0.16s ease;
}

.layout-card.is-active .layout-card-ico {
  color: var(--accent);
  border-color: var(--accent-border);
  background: color-mix(in srgb, var(--accent) 14%, transparent);
}

.layout-card-ico :deep(svg) {
  width: 15px;
  height: 15px;
  display: block;
}

.layout-card-title {
  flex: 1;
  min-width: 0;
  font-size: calc(13px * var(--font-scale));
  font-weight: 600;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.layout-card-badge {
  flex-shrink: 0;
  padding: 2px 7px;
  border-radius: 999px;
  background: var(--accent);
  color: var(--text-on-accent);
  font-size: calc(10.5px * var(--font-scale));
  font-weight: 600;
  line-height: 1.3;
}

.layout-card-desc {
  font-size: calc(12px * var(--font-scale));
  line-height: 1.5;
  color: var(--text-secondary);
}

@media (max-width: 560px) {
  .layout-cards {
    grid-template-columns: 1fr;
  }
}
</style>
