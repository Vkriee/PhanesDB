<!-- @role: 沉浸空间设置弹窗单插件配置面板 -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ICONS, resolvePluginBadgeSvg } from '../../icons'
import type { PluginBadgeTone, PluginItem, PluginSchemaPage, PluginsGlobalConfig } from '../../types'
import CatsConfigPanel from '../CatsConfigPanel.vue'

const props = defineProps<{
  plugin: PluginItem
  pluginsGlobal: PluginsGlobalConfig
  refreshTick: number
}>()

const emit = defineEmits<{
  (e: 'pluginUpdated', plugin: PluginItem): void
  (e: 'refreshPlugins'): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'notify', msg: string): void
  (e: 'openControlModal', pluginId: string): void
}>()

const activePageId = ref<string>('')

const configPages = computed<PluginSchemaPage[]>(() => props.plugin.schema?.pages || [])

const isRunning = computed(() => props.plugin.status.state === 'running')

const badgeTone = computed<PluginBadgeTone>(() => {
  const raw = props.plugin.manifest.badge_tone
  if (raw === 'info' || raw === 'warning' || raw === 'danger' || raw === 'purple') return raw
  return 'accent'
})

const activePage = computed<PluginSchemaPage | null>(() => {
  if (configPages.value.length === 0) return null
  return configPages.value.find((p) => p.id === activePageId.value) || configPages.value[0]
})

watch(
  () => props.plugin.id,
  () => {
    activePageId.value = configPages.value[0]?.id || ''
  },
  { immediate: true },
)
</script>

<template>
  <div class="spp-root" :data-tone="badgeTone">
    <!-- 插件身份卡片 -->
    <header class="spp-head-card">
      <div class="spp-identity" :data-tip="plugin.manifest.description || undefined">
        <span
          v-if="resolvePluginBadgeSvg(plugin.manifest.badge)"
          class="spp-badge spp-badge-ico"
          v-html="resolvePluginBadgeSvg(plugin.manifest.badge)"
        ></span>
        <span v-else class="spp-badge">{{ plugin.manifest.badge }}</span>

        <div class="spp-meta">
          <div class="spp-title-row">
            <span class="spp-name">{{ plugin.manifest.name }}</span>
            <span v-if="plugin.manifest.version" class="spp-ver">v{{ plugin.manifest.version }}</span>
            <span class="spp-state" :class="{ running: isRunning }">
              <span class="spp-state-dot"></span>
              {{ isRunning ? '运行中' : '空闲' }}
            </span>
          </div>
          <p v-if="plugin.manifest.description" class="spp-desc info-detail-only">
            {{ plugin.manifest.description }}
          </p>
        </div>
      </div>

      <button
        type="button"
        class="spp-ctrl-btn"
        @click="emit('openControlModal', plugin.id)"
      >
        <span class="spp-ctrl-ico" v-html="ICONS.bolt"></span>
        <span>运行控制与日志</span>
      </button>
    </header>

    <!-- 多页胶囊切换条 -->
    <nav v-if="configPages.length > 1" class="spp-tabs" role="tablist">
      <button
        v-for="p in configPages"
        :key="p.id"
        type="button"
        role="tab"
        class="spp-tab-pill"
        :class="{ active: activePage?.id === p.id }"
        :aria-selected="activePage?.id === p.id"
        @click="activePageId = p.id"
      >
        {{ p.title }}
      </button>
    </nav>

    <!-- 配置主体 -->
    <div v-if="activePage" class="spp-body">
      <Transition name="pane-fade" mode="out-in">
        <CatsConfigPanel
          :key="`${plugin.id}:${activePage.id}`"
          :plugin="plugin"
          :plugins-global="pluginsGlobal"
          :page="activePage"
          :refresh-tick="refreshTick"
          @plugin-updated="(p) => emit('pluginUpdated', p)"
          @refresh-plugins="emit('refreshPlugins')"
          @select-creator="(cid, src) => emit('selectCreator', cid, src)"
          @notify="(msg) => emit('notify', msg)"
        />
      </Transition>
    </div>

    <div v-else class="spp-empty">此插件暂无可配置项</div>
  </div>
</template>

<style scoped>
.spp-root {
  --spp-tone: var(--accent);
  --spp-tone-bg: var(--accent-soft);
  --spp-tone-border: var(--accent-border);
  display: flex;
  flex-direction: column;
  gap: 12px;
  flex: 1;
  min-height: 0;
  width: 100%;
  overflow: hidden;
}
.spp-root[data-tone='info'] {
  --spp-tone: var(--status-info);
  --spp-tone-bg: var(--status-info-bg);
  --spp-tone-border: var(--status-info-border);
}
.spp-root[data-tone='warning'] {
  --spp-tone: var(--status-warning);
  --spp-tone-bg: var(--status-warning-bg);
  --spp-tone-border: var(--status-warning-border);
}
.spp-root[data-tone='danger'] {
  --spp-tone: var(--status-danger);
  --spp-tone-bg: var(--status-danger-bg);
  --spp-tone-border: var(--status-danger-border);
}
.spp-root[data-tone='purple'] {
  --spp-tone: var(--status-purple);
  --spp-tone-bg: var(--status-purple-bg);
  --spp-tone-border: var(--status-purple-border);
}

.spp-head-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 12px 14px;
  border-radius: 12px;
  background: var(--bg-surface);
  border: 1px solid var(--border-subtle);
  flex-shrink: 0;
}

.spp-identity {
  display: flex;
  align-items: center;
  gap: 11px;
  min-width: 0;
  flex: 1;
}

.spp-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 36px;
  height: 36px;
  padding: 0 9px;
  border-radius: 9px;
  background: var(--spp-tone-bg);
  border: 1px solid var(--spp-tone-border);
  color: var(--spp-tone);
  font-size: 13px;
  font-weight: 700;
  flex-shrink: 0;
}
.spp-badge-ico {
  width: 36px;
  padding: 0;
}

.spp-meta {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}

.spp-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.spp-name {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}

.spp-ver {
  font-size: 11.5px;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}

.spp-state {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 20px;
  padding: 0 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 500;
  color: var(--text-muted);
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
}
.spp-state.running {
  color: var(--status-success);
  background: var(--status-success-bg);
  border-color: var(--status-success-border);
}

.spp-state-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}

.spp-desc {
  margin: 0;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.4;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.spp-ctrl-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 30px;
  padding: 0 12px;
  border-radius: 8px;
  border: 1px solid var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  flex-shrink: 0;
  transition: background 0.14s ease, border-color 0.14s ease;
}
.spp-ctrl-btn:hover {
  background: var(--accent-hover);
}
.spp-ctrl-ico {
  display: inline-flex;
  width: 14px;
  height: 14px;
}
.spp-ctrl-ico :deep(svg) {
  width: 14px;
  height: 14px;
}

.spp-tabs {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  flex-shrink: 0;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--border-subtle);
}

.spp-tab-pill {
  height: 28px;
  padding: 0 12px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  color: var(--text-secondary);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.spp-tab-pill:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.spp-tab-pill.active {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
  font-weight: 600;
}

.spp-body {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.spp-empty {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 36px 16px;
  font-size: 13px;
  color: var(--text-muted);
  border-radius: 12px;
  border: 1px dashed var(--border-subtle);
  background: var(--bg-surface-subtle);
}
</style>
