<!-- @role: 沉浸空间设置弹窗「搜图设置」面板 -->
<script setup lang="ts">
import type { CdpHubStatus, PluginItem, PluginsGlobalConfig } from '../../types'
import CatsGlobalConfigView from '../CatsGlobalConfigView.vue'

defineProps<{
  hideSearchDockModelSwitcher: boolean
  plugins: PluginItem[]
  pluginsGlobal: PluginsGlobalConfig
  cdpHubStatus?: CdpHubStatus | null
}>()

const emit = defineEmits<{
  (e: 'updatePref', key: 'hide_search_dock_model_switcher', value: boolean): void
  (e: 'updatePluginsGlobal', patch: Record<string, any>): Promise<void> | void
  (e: 'update:cdpHubStatus', status: CdpHubStatus): void
  (e: 'selectPlugin', pluginId: string): void
  (e: 'notify', msg: string): void
}>()

const NL_SEARCH_PAGE_IDS = ['nl_search']
</script>

<template>
  <div class="snsp-root">
    <section class="snsp-pref-card" aria-label="搜索框显示偏好">
      <div
        class="snsp-row"
        data-tip="隐藏主页底部搜索框的模型快切按钮，已保存的搜图模型设置不会清空"
      >
        <div class="snsp-row-info">
          <span class="snsp-row-label">关闭搜索框切换模型</span>
          <span class="snsp-row-desc info-detail-only">
            隐藏主页底部搜索框的模型快切按钮，已保存的搜图模型设置不会清空
          </span>
        </div>
        <button
          type="button"
          class="fluent-switch"
          :class="{ on: hideSearchDockModelSwitcher }"
          role="switch"
          :aria-checked="hideSearchDockModelSwitcher"
          aria-label="关闭搜索框切换模型"
          @click="emit('updatePref', 'hide_search_dock_model_switcher', !hideSearchDockModelSwitcher)"
        ></button>
      </div>
    </section>

    <CatsGlobalConfigView
      embedded
      :plugins="plugins"
      :plugins-global="pluginsGlobal"
      :allowed-page-ids="NL_SEARCH_PAGE_IDS"
      active-page-id="nl_search"
      :cdp-hub-status="cdpHubStatus"
      @update:cdp-hub-status="(s) => emit('update:cdpHubStatus', s)"
      @update-plugins-global="(patch) => emit('updatePluginsGlobal', patch)"
      @select-plugin="(id) => emit('selectPlugin', id)"
      @notify="(msg) => emit('notify', msg)"
    />
  </div>
</template>

<style scoped>
.snsp-root {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 14px;
  overflow: hidden;
}

.snsp-pref-card {
  flex-shrink: 0;
  border-radius: 10px;
  border: 1px solid var(--dialog-border);
  background: var(--dialog-card-bg);
  overflow: hidden;
}

.snsp-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 13px 16px;
}

.snsp-row-info {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  flex: 1;
}

.snsp-row-label {
  font-size: calc(13px * var(--font-scale));
  font-weight: 500;
  color: var(--text-primary);
}

.snsp-row-desc {
  font-size: calc(11.5px * var(--font-scale));
  color: var(--text-muted);
  line-height: 1.4;
}
</style>
