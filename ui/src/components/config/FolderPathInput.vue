<script setup lang="ts">
import { ICONS } from '../../icons'

defineProps<{
  value: string
  placeholder?: string
}>()

const emit = defineEmits<{
  (e: 'update', value: string): void
  (e: 'pickFolder'): void
  (e: 'openFolder', path: string): void
}>()
</script>

<template>
  <div class="action-input-row">
    <input
      type="text"
      class="flat-input"
      :placeholder="placeholder || '选择或粘贴本地文件夹路径'"
      :value="value"
      @change="emit('update', ($event.target as HTMLInputElement).value.trim())"
    />
    <button
      type="button"
      class="mini-btn"
      data-tip="浏览并选择本地文件夹"
      @click="emit('pickFolder')"
    >
      <span class="mini-ico" v-html="ICONS.folder"></span>
      <span>选择目录</span>
    </button>
    <button
      v-if="value.trim()"
      type="button"
      class="mini-btn icon-only"
      data-tip="在资源管理器中打开"
      @click="emit('openFolder', value)"
    >
      <span class="mini-ico" v-html="ICONS.folderExplorer"></span>
    </button>
    <button
      v-if="value.trim()"
      type="button"
      class="mini-btn icon-only"
      data-tip="清空路径"
      @click="emit('update', '')"
    >
      <span class="mini-ico" v-html="ICONS.clear"></span>
    </button>
  </div>
</template>

<style scoped>
.action-input-row {
  display: flex;
  align-items: center;
  gap: 7px;
  width: 100%;
}
.flat-input {
  flex: 1;
  min-width: 0;
  height: 34px;
  padding: 0 11px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-primary);
  font-size: 12.5px;
  outline: none;
  transition: border-color 0.14s ease;
}
.flat-input:hover {
  border-color: var(--border-strong);
}
.flat-input:focus {
  border-color: var(--accent);
}
.mini-btn {
  height: 34px;
  padding: 0 11px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-card);
  color: var(--text-secondary);
  font-size: 12px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.mini-btn.icon-only {
  width: 34px;
  padding: 0;
}
.mini-btn:hover {
  background: var(--bg-hover);
  border-color: var(--border-strong);
  color: var(--text-primary);
}
.mini-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
</style>
