<script setup lang="ts">
import { computed, ref } from 'vue'
import { api } from '../../api'
import { ICONS } from '../../icons'
import type { PluginItem } from '../../types'

const props = defineProps<{
  plugin: PluginItem
  widgets: Array<'cookie_sync' | 'collects_sync' | 'browser_probe'>
}>()

const emit = defineEmits<{
  (e: 'pluginUpdated', p: PluginItem): void
  (e: 'refreshPlugins'): void
  (e: 'notify', text: string): void
}>()

const syncingCookies = ref(false)
const syncingCollects = ref(false)

const showCookieSync = computed(
  () => props.widgets.includes('cookie_sync') && Boolean(props.plugin.manifest.supports_cookie_sync),
)
const showCollectsSync = computed(
  () => props.widgets.includes('collects_sync') && Boolean(props.plugin.manifest.supports_collects_sync),
)
const showBrowserProbe = computed(
  () => props.widgets.includes('browser_probe') && Boolean(props.plugin.manifest.supports_browser_probe),
)
const debugPort = computed(() => props.plugin.env?.addr?.split(':')[1] || '9222')
const hasCookies = computed(() => Boolean(String(props.plugin.config?.auth?.cookies || '').trim()))
const hasCollects = computed(
  () =>
    Array.isArray(props.plugin.config?.crawler?.known_collects) &&
    props.plugin.config.crawler.known_collects.length > 0,
)

async function syncCookies() {
  if (syncingCookies.value) return
  syncingCookies.value = true
  try {
    const res = await api.syncPluginCookies(props.plugin.id)
    emit('pluginUpdated', res.plugin)
    emit('notify', `Cookies 同步完成：${res.status_text}`)
  } catch (err: any) {
    emit('notify', `同步 Cookies 失败: ${err?.message || err}`)
  } finally {
    syncingCookies.value = false
  }
}

async function syncCollects() {
  if (syncingCollects.value) return
  syncingCollects.value = true
  try {
    const res = await api.syncPluginCollects(props.plugin.id)
    emit('pluginUpdated', res.plugin)
    emit('notify', res.status_text || `已获取 ${res.count} 个收藏夹分组`)
  } catch (err: any) {
    emit('notify', `获取收藏夹分组失败: ${err?.message || err}`)
  } finally {
    syncingCollects.value = false
  }
}
</script>

<template>
  <div v-if="showCookieSync || showCollectsSync || showBrowserProbe" class="env-actions-bar">
    <button
      v-if="showBrowserProbe"
      type="button"
      class="env-action-pill"
      data-tip="重新检测浏览器连接状态（不会弹窗打扰）"
      @click="emit('refreshPlugins')"
    >
      <span class="env-dot" :class="plugin.env.ready ? 'ready' : 'offline'"></span>
      <span>Chrome {{ debugPort }} {{ plugin.env.ready ? '就绪' : '未开' }}</span>
      <span class="env-ico" v-html="ICONS.refresh"></span>
    </button>

    <button
      v-if="showCookieSync"
      type="button"
      class="env-action-pill primary"
      :disabled="syncingCookies"
      data-tip="从当前打开的 Chrome 读取并更新本网站登录状态"
      @click="syncCookies"
    >
      <span class="env-dot" :class="hasCookies ? 'ready' : 'offline'"></span>
      <span>{{ syncingCookies ? '同步中...' : '更新 Cookies' }}</span>
    </button>

    <button
      v-if="showCollectsSync"
      type="button"
      class="env-action-pill primary"
      :disabled="syncingCollects"
      data-tip="从当前打开的 Chrome 获取收藏夹分组列表"
      @click="syncCollects"
    >
      <span class="env-dot" :class="hasCollects ? 'ready' : 'offline'"></span>
      <span>{{ syncingCollects ? '获取中...' : '获取收藏夹分组' }}</span>
    </button>
  </div>
</template>

<style scoped>
.env-actions-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.env-action-pill {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  height: 30px;
  padding: 0 12px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease, transform 0.12s ease;
}
.env-action-pill:hover:not(:disabled) {
  background: var(--bg-hover);
  border-color: var(--border-strong);
  color: var(--text-primary);
}
.env-action-pill:active:not(:disabled) {
  transform: scale(0.98);
}
.env-action-pill.primary {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}
.env-action-pill.primary:hover:not(:disabled) {
  background: var(--accent-hover);
  border-color: var(--accent);
  color: var(--text-primary);
}
.env-action-pill:disabled {
  opacity: 0.55;
  cursor: wait;
}

.env-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}
.env-dot.ready {
  background: var(--status-success);
  box-shadow: 0 0 6px color-mix(in srgb, var(--status-success) 45%, transparent);
}
.env-dot.offline {
  background: var(--text-muted);
}

.env-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  opacity: 0.72;
}
</style>
