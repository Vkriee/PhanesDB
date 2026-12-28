<script setup lang="ts">
import { ICONS } from '../../icons'
import type { PluginSchemaPage } from '../../types'

defineProps<{
  pages: PluginSchemaPage[]
  activePageId: string
  isRunning?: boolean
  logCount?: number
  hideLogs?: boolean
}>()

const emit = defineEmits<{
  (e: 'select', pageId: string): void
}>()
</script>

<template>
  <nav class="cats-subnav" aria-label="插件子页面导航">
    <button
      v-if="!hideLogs"
      type="button"
      class="subnav-item"
      :class="{ active: activePageId === 'logs' }"
      @click="emit('select', 'logs')"
    >
      <span class="subnav-left">
        <span class="subnav-title">日志</span>
        <span v-if="isRunning" class="subnav-live-dot"></span>
        <span v-else-if="(logCount || 0) > 0" class="subnav-badge">{{ logCount }}</span>
      </span>
      <span class="subnav-chev" v-html="ICONS.chevRight"></span>
    </button>

    <button
      v-for="pg in pages"
      :key="pg.id"
      type="button"
      class="subnav-item"
      :class="{ active: activePageId === pg.id }"
      @click="emit('select', pg.id)"
    >
      <span class="subnav-left">
        <span class="subnav-title">{{ pg.title }}</span>
      </span>
      <span class="subnav-chev" v-html="ICONS.chevRight"></span>
    </button>
  </nav>
</template>

<style scoped>
.cats-subnav {
  width: 210px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 4px 0 16px 0;
  border-right: 1px solid var(--border-subtle);
  overflow-y: auto;
}

.subnav-item {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  height: 44px;
  padding: 0 14px;
  border: none;
  background: transparent;
  color: var(--text-secondary);
  font-size: 13.5px;
  font-weight: 400;
  text-align: left;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease;
}
.subnav-item:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.subnav-item.active {
  background: var(--bg-surface);
  color: var(--text-primary);
  font-weight: 600;
}
.subnav-item.active::after {
  content: '';
  position: absolute;
  top: 0;
  right: 0;
  bottom: 0;
  width: 2.5px;
  background: var(--accent);
  border-radius: 2px 0 0 2px;
}

.subnav-left {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}
.subnav-title {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.subnav-live-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--accent);
  box-shadow: 0 0 6px color-mix(in srgb, var(--accent) 70%, transparent);
  flex-shrink: 0;
}
.subnav-badge {
  font-size: 10.5px;
  padding: 0 6px;
  height: 17px;
  line-height: 17px;
  border-radius: 999px;
  background: var(--bg-hover);
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}
.subnav-chev {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--text-muted);
  opacity: 0.65;
  flex-shrink: 0;
  transition: transform 0.14s ease, opacity 0.14s ease, color 0.14s ease;
}
.subnav-chev :deep(svg) {
  width: 14px;
  height: 14px;
}
.subnav-item:hover .subnav-chev,
.subnav-item.active .subnav-chev {
  opacity: 1;
  color: var(--text-secondary);
  transform: translateX(1px);
}

@media (max-width: 820px) {
  .cats-subnav {
    width: 100%;
    flex-direction: row;
    border-right: none;
    border-bottom: 1px solid var(--border-subtle);
    padding: 0 0 6px 0;
    overflow-x: auto;
  }
  .subnav-item {
    width: auto;
    height: 36px;
    padding: 0 12px;
    border-radius: 8px;
  }
  .subnav-item.active::after {
    top: auto;
    left: 10px;
    right: 10px;
    bottom: 0;
    width: auto;
    height: 2px;
  }
  .subnav-chev {
    display: none;
  }
}
</style>
