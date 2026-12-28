<!-- @role: 沉浸空间图2风格双栏搜索式统一设置弹窗 -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { formatNumber } from '../../api'
import { ESCAPE_PRIORITY, useEscapeHandler } from '../../composables/useEscapeStack'
import {
  buildSettingsNavGroups,
  filterSettingsNavGroups,
  getSettingsSectionHeader,
  resolveActiveSettingsSection,
  type SettingsNavItem,
  type SpatialSettingsSectionId,
} from '../../composables/spatial/settingsNavCore'
import type { ThemeAppearanceApi } from '../../composables/useThemeAppearance'
import { ICONS, resolvePluginBadgeSvg } from '../../icons'
import type {
  AppSettings,
  CacheStats,
  CdpHubStatus,
  PluginItem,
  SummaryCounts,
  UpdateStatus,
  WallpaperPreferences,
} from '../../types'
import CatsGlobalConfigView from '../CatsGlobalConfigView.vue'
import FluentConfirmModal from '../FluentConfirmModal.vue'
import AiTaggingSettingsCard from '../settings/AiTaggingSettingsCard.vue'
import AppearanceSettingsCard from '../settings/AppearanceSettingsCard.vue'
import StorageAndUpdateCard from '../settings/StorageAndUpdateCard.vue'
import SettingsAboutPane from './SettingsAboutPane.vue'
import SettingsGeneralPane from './SettingsGeneralPane.vue'
import SettingsMindMapCard from './SettingsMindMapCard.vue'
import SettingsNlSearchPane from './SettingsNlSearchPane.vue'
import SettingsPluginPane from './SettingsPluginPane.vue'
import SettingsRailLayoutCard from './SettingsRailLayoutCard.vue'
import SettingsWallpaperPane from './SettingsWallpaperPane.vue'

const props = defineProps<{
  open: boolean
  initialSection?: SpatialSettingsSectionId
  initialSubPage?: string
  settings: AppSettings
  themeApi: ThemeAppearanceApi
  summary: SummaryCounts
  cacheStats: CacheStats
  plugins: PluginItem[]
  cdpHubStatus?: CdpHubStatus | null
  scanning: boolean
  refreshTick: number
  updateStatus?: UpdateStatus | null
  checkingUpdate?: boolean
  applyingUpdate?: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'updatePref', key: keyof AppSettings['preferences'], value: any): void
  (e: 'updateWallpaper', patch: Partial<WallpaperPreferences>): void
  (e: 'updatePluginsGlobal', patch: Record<string, any>): Promise<void> | void
  (e: 'update:cdpHubStatus', status: CdpHubStatus): void
  (e: 'reorderPlugins', order: string[]): void
  (e: 'pluginUpdated', plugin: PluginItem): void
  (e: 'refreshPlugins'): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'openFailedWorksFolder'): void
  (e: 'openControlModal', pluginId: string): void
  (e: 'triggerScan'): void
  (e: 'checkUpdate'): void
  (e: 'applyUpdate'): void
  (e: 'resetSettings'): void
  (e: 'notify', msg: string): void
}>()

const DEFAULT_WALLPAPER: WallpaperPreferences = {
  enabled: true,
  mode: 'aurora',
  media_path: '',
  media_kind: 'image',
  dim_opacity: 0.35,
  blur_px: 0,
  playback_rate: 1,
  muted: true,
  pause_when_hidden: true,
}

const MODELS_PAGE_IDS = ['llm']
const ENV_PAGE_IDS = ['plugins', 'paths', 'chrome', 'network']
const ICON_MAP: Record<string, string> = ICONS

const searchQuery = ref('')
const activeSection = ref<SpatialSettingsSectionId>('general')
const envSubPage = ref('plugins')
const showResetConfirm = ref(false)

const navGroups = computed(() => buildSettingsNavGroups(props.plugins))
const filteredGroups = computed(() => filterSettingsNavGroups(navGroups.value, searchQuery.value))
const sectionHeader = computed(() => getSettingsSectionHeader(activeSection.value, props.plugins))

const activePlugin = computed<PluginItem | null>(() => {
  if (!activeSection.value.startsWith('plugin:')) return null
  const pid = activeSection.value.slice('plugin:'.length)
  return props.plugins.find((p) => p.id === pid) || null
})

const resolvedWallpaper = computed<WallpaperPreferences>(() => ({
  ...DEFAULT_WALLPAPER,
  ...(props.settings.preferences.wallpaper || {}),
}))

const isEmbeddedPane = computed(
  () =>
    activeSection.value === 'models' ||
    activeSection.value === 'nl_search' ||
    activeSection.value === 'plugins_env' ||
    activeSection.value.startsWith('plugin:'),
)

function getNavIcon(name?: string): string {
  return (name && ICON_MAP[name]) || ICONS.gear
}

function onSelectSection(item: SettingsNavItem): void {
  const resolved = resolveActiveSettingsSection(item.id, props.plugins)
  activeSection.value = resolved
  if (item.matchedSubPage && resolved === 'plugins_env' && ENV_PAGE_IDS.includes(item.matchedSubPage)) {
    envSubPage.value = item.matchedSubPage
  }
}

function onSelectPluginFromEnv(pluginId: string): void {
  activeSection.value = resolveActiveSettingsSection(`plugin:${pluginId}`, props.plugins)
}

function movePlugin(index: number, delta: -1 | 1): void {
  const target = index + delta
  if (target < 0 || target >= props.plugins.length) return
  const nextIds = props.plugins.map((p) => p.id)
  const [moved] = nextIds.splice(index, 1)
  nextIds.splice(target, 0, moved)
  emit('reorderPlugins', nextIds)
}

function confirmResetAll(): void {
  showResetConfirm.value = false
  emit('resetSettings')
}

useEscapeHandler({
  priority: ESCAPE_PRIORITY.OVERLAY,
  enabled: () => props.open && !showResetConfirm.value,
  onEscape: () => {
    emit('close')
  },
})

watch(
  () => [props.open, props.initialSection, props.initialSubPage] as const,
  ([isOpen, initSection, initSubPage]) => {
    if (!isOpen) return
    searchQuery.value = ''
    showResetConfirm.value = false
    const resolved = resolveActiveSettingsSection(initSection || 'general', props.plugins)
    activeSection.value = resolved
    if (initSubPage && resolved === 'plugins_env') envSubPage.value = initSubPage
  },
  { immediate: true },
)

watch(
  () => props.plugins,
  (list) => {
    const resolved = resolveActiveSettingsSection(activeSection.value, list)
    if (resolved !== activeSection.value) activeSection.value = resolved
  },
)
</script>

<template>
  <Transition name="ssm-fade">
    <div
      v-if="open"
      class="ssm-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="设置"
      @click.self="emit('close')"
      @wheel.stop
    >
      <div class="ssm-dialog">
        <!-- 左侧搜索与分组导航栏 -->
        <aside class="ssm-sidebar">
          <div class="ssm-search-wrap">
            <span class="ssm-search-ico" v-html="ICONS.search"></span>
            <input
              v-model="searchQuery"
              type="text"
              class="ssm-search-input"
              placeholder="Search settings"
              aria-label="搜索设置"
            />
            <button
              v-if="searchQuery"
              type="button"
              class="ssm-search-clear"
              aria-label="清空搜索"
              @click="searchQuery = ''"
              v-html="ICONS.clear"
            ></button>
          </div>

          <nav class="ssm-nav" aria-label="设置分类">
            <template v-if="filteredGroups.length > 0">
              <div v-for="group in filteredGroups" :key="group.id" class="ssm-nav-group">
                <div class="ssm-group-title">{{ group.title }}</div>
                <button
                  v-for="item in group.items"
                  :key="item.id"
                  type="button"
                  class="ssm-nav-item"
                  :class="{ 'is-active': activeSection === item.id }"
                  :data-tone="item.badgeTone || undefined"
                  @click="onSelectSection(item)"
                >
                  <template v-if="group.id === 'plugins'">
                    <span
                      v-if="resolvePluginBadgeSvg(item.badge)"
                      class="ssm-plugin-chip ssm-plugin-chip-ico"
                      v-html="resolvePluginBadgeSvg(item.badge)"
                    ></span>
                    <span v-else class="ssm-plugin-chip">{{ item.badge || item.label.slice(0, 1) }}</span>
                  </template>
                  <span v-else class="ssm-nav-ico" v-html="getNavIcon(item.icon)"></span>
                  <span class="ssm-nav-label">{{ item.label }}</span>
                  <span v-if="item.running" class="ssm-run-dot" title="运行中"></span>
                </button>
              </div>
            </template>
            <div v-else class="ssm-nav-empty">未找到匹配的配置项</div>
          </nav>

          <footer class="ssm-footer">
            <img :src="'/api/app-icon'" alt="PhanesDB" class="ssm-footer-icon" />
            <div class="ssm-footer-meta">
              <span class="ssm-footer-title">PhanesDB</span>
              <span class="ssm-footer-stats">
                {{ formatNumber(summary.work_count) }} 作品 · {{ formatNumber(summary.favorite_count) }} 收藏
              </span>
            </div>
          </footer>
        </aside>

        <!-- 右侧主内容区 -->
        <section class="ssm-content">
          <header class="ssm-header">
            <div class="ssm-header-text" :data-tip="sectionHeader.subtitle || undefined">
              <h2 class="ssm-title">{{ sectionHeader.title }}</h2>
              <p class="ssm-subtitle info-detail-only">{{ sectionHeader.subtitle }}</p>
            </div>
            <button
              type="button"
              class="ssm-close-btn"
              aria-label="关闭设置"
              @click="emit('close')"
              v-html="ICONS.clear"
            ></button>
          </header>

          <div class="ssm-body" :class="{ 'is-embedded': isEmbeddedPane }">
            <SettingsGeneralPane
              v-if="activeSection === 'general'"
              :preferences="settings.preferences"
              @update-pref="(k, v) => emit('updatePref', k, v)"
            />

            <div v-else-if="activeSection === 'appearance'" class="ssm-appearance-stack">
              <AppearanceSettingsCard
                :preferences="settings.preferences"
                :theme-api="themeApi"
                @update-pref="(k, v) => emit('updatePref', k, v)"
                @notify="(msg) => emit('notify', msg)"
              />

              <section class="ssm-section">
                <h3 class="ssm-section-title">图片排列</h3>
                <SettingsRailLayoutCard
                  :value="settings.preferences.spatial_rail"
                  @update="emit('updatePref', 'spatial_rail', $event)"
                />
              </section>

              <section class="ssm-section">
                <h3 class="ssm-section-title">图库导图</h3>
                <SettingsMindMapCard
                  :panel-height="settings.preferences.mind_map_panel_height"
                  :scrim-opacity="settings.preferences.mind_map_scrim_opacity"
                  @update="emit('updatePref', 'mind_map_panel_height', $event)"
                  @update-scrim-opacity="emit('updatePref', 'mind_map_scrim_opacity', $event)"
                />
              </section>
            </div>

            <SettingsWallpaperPane
              v-else-if="activeSection === 'wallpaper'"
              :wallpaper="resolvedWallpaper"
              :is-light-theme="themeApi.computedTheme.value.effectiveMode === 'light'"
              @update-wallpaper="(patch) => emit('updateWallpaper', patch)"
              @notify="(msg) => emit('notify', msg)"
            />

            <CatsGlobalConfigView
              v-else-if="activeSection === 'models'"
              embedded
              :plugins="plugins"
              :plugins-global="settings.plugins_global"
              :allowed-page-ids="MODELS_PAGE_IDS"
              active-page-id="llm"
              :cdp-hub-status="cdpHubStatus"
              @update:cdp-hub-status="(s) => emit('update:cdpHubStatus', s)"
              @update-plugins-global="(patch) => emit('updatePluginsGlobal', patch)"
              @select-plugin="onSelectPluginFromEnv"
              @notify="(msg) => emit('notify', msg)"
            />

            <SettingsNlSearchPane
              v-else-if="activeSection === 'nl_search'"
              :hide-search-dock-model-switcher="Boolean(settings.preferences.hide_search_dock_model_switcher)"
              :plugins="plugins"
              :plugins-global="settings.plugins_global"
              :cdp-hub-status="cdpHubStatus"
              @update-pref="(k, v) => emit('updatePref', k, v)"
              @update:cdp-hub-status="(s) => emit('update:cdpHubStatus', s)"
              @update-plugins-global="(patch) => emit('updatePluginsGlobal', patch)"
              @select-plugin="onSelectPluginFromEnv"
              @notify="(msg) => emit('notify', msg)"
            />

            <AiTaggingSettingsCard
              v-else-if="activeSection === 'ai_tagging'"
              @open-failed-works-folder="emit('openFailedWorksFolder')"
              @notify="(msg) => emit('notify', msg)"
            />

            <div v-else-if="activeSection === 'plugins_env'" class="ssm-env-wrap">
              <CatsGlobalConfigView
                embedded
                :plugins="plugins"
                :plugins-global="settings.plugins_global"
                :allowed-page-ids="ENV_PAGE_IDS"
                :active-page-id="envSubPage"
                :cdp-hub-status="cdpHubStatus"
                @update:active-page-id="envSubPage = $event"
                @update:cdp-hub-status="(s) => emit('update:cdpHubStatus', s)"
                @update-plugins-global="(patch) => emit('updatePluginsGlobal', patch)"
                @select-plugin="onSelectPluginFromEnv"
                @notify="(msg) => emit('notify', msg)"
              />

              <section v-if="envSubPage === 'plugins' && plugins.length > 1" class="ssm-reorder-card">
                <div class="ssm-reorder-title">悬浮球排序</div>
                <div class="ssm-reorder-list">
                  <div v-for="(p, idx) in plugins" :key="p.id" class="ssm-reorder-row">
                    <span class="ssm-reorder-name">{{ p.manifest.short_name || p.manifest.name }}</span>
                    <div class="ssm-reorder-actions">
                      <button
                        type="button"
                        class="ssm-order-btn"
                        :disabled="idx === 0"
                        aria-label="上移"
                        @click="movePlugin(idx, -1)"
                        v-html="ICONS.tlUp"
                      ></button>
                      <button
                        type="button"
                        class="ssm-order-btn"
                        :disabled="idx === plugins.length - 1"
                        aria-label="下移"
                        @click="movePlugin(idx, 1)"
                        v-html="ICONS.tlDown"
                      ></button>
                    </div>
                  </div>
                </div>
              </section>
            </div>

            <div v-else-if="activeSection === 'storage'" class="ssm-storage-stack">
              <StorageAndUpdateCard
                :summary="summary"
                :cache-stats="cacheStats"
                :plugins="plugins"
                :scanning="scanning"
                hide-update
                @trigger-scan="emit('triggerScan')"
                @request-reset="showResetConfirm = true"
              />
            </div>

            <SettingsAboutPane
              v-else-if="activeSection === 'about'"
              :summary="summary"
              :update-status="updateStatus"
              :checking-update="checkingUpdate"
              :applying-update="applyingUpdate"
              @check-update="emit('checkUpdate')"
              @apply-update="emit('applyUpdate')"
            />

            <SettingsPluginPane
              v-else-if="activePlugin"
              :plugin="activePlugin"
              :plugins-global="settings.plugins_global"
              :refresh-tick="refreshTick"
              @plugin-updated="(p) => emit('pluginUpdated', p)"
              @refresh-plugins="emit('refreshPlugins')"
              @select-creator="(cid, src) => emit('selectCreator', cid, src)"
              @notify="(msg) => emit('notify', msg)"
              @open-control-modal="(pid) => emit('openControlModal', pid)"
            />
          </div>
        </section>
      </div>

      <FluentConfirmModal
        :open="showResetConfirm"
        title="重置全部设置"
        message="将恢复界面偏好、材质透明度与布局参数为默认值，本地媒体库数据不会受到影响。"
        confirm-text="确认重置"
        cancel-text="取消"
        tone="danger"
        @confirm="confirmResetAll"
        @cancel="showResetConfirm = false"
      />
    </div>
  </Transition>
</template>

<style scoped>
.ssm-backdrop {
  position: fixed; inset: 0; z-index: 120; pointer-events: auto;
  display: flex; align-items: center; justify-content: center; padding: 20px;
  background: var(--overlay-backdrop);
}
.ssm-dialog {
  width: min(980px, 92vw); height: min(82vh, 800px); border-radius: 14px;
  display: flex; overflow: hidden;
  background: var(--dialog-panel-bg);
  border: 1px solid var(--dialog-border);
  box-shadow: var(--shadow-modal);
}
.ssm-sidebar {
  width: 232px; flex-shrink: 0; display: flex; flex-direction: column;
  background: var(--dialog-sidebar-bg);
  border-right: 1px solid var(--dialog-divider);
}
.ssm-search-wrap {
  position: relative; display: flex; align-items: center; gap: 7px;
  margin: 14px 12px 10px; height: 32px; padding: 0 10px; border-radius: 8px;
  background: var(--dialog-seg-track-bg); border: 1px solid var(--dialog-border);
  transition: border-color 0.14s ease, background-color 0.14s ease;
}
.ssm-search-wrap:focus-within { border-color: var(--accent-border); background: var(--bg-elevated); }
.ssm-search-ico { display: inline-flex; color: var(--text-muted); flex-shrink: 0; }
.ssm-search-input {
  flex: 1; min-width: 0; border: none; outline: none; background: transparent;
  color: var(--text-primary); font-size: calc(12.5px * var(--font-scale));
}
.ssm-search-input::placeholder { color: var(--text-muted); }
.ssm-search-clear {
  display: inline-flex; align-items: center; justify-content: center;
  width: 18px; height: 18px; border-radius: 50%; border: none;
  background: transparent; color: var(--text-muted); cursor: pointer; flex-shrink: 0;
}
.ssm-search-clear:hover { background: var(--bg-hover); color: var(--text-primary); }
.ssm-nav {
  flex: 1; min-height: 0; overflow-y: auto; padding: 4px 10px 12px;
  display: flex; flex-direction: column; gap: 14px;
}
.ssm-nav-group { display: flex; flex-direction: column; gap: 2px; }
.ssm-group-title {
  padding: 2px 10px 5px; font-size: calc(11px * var(--font-scale));
  font-weight: 600; color: var(--text-muted); letter-spacing: 0.03em;
}
.ssm-nav-item {
  --ssm-tone: var(--accent); --ssm-tone-bg: var(--accent-soft); --ssm-tone-border: var(--accent-border);
  display: flex; align-items: center; gap: 9px; height: 34px; padding: 0 10px;
  border-radius: 8px; border: 1px solid transparent; background: transparent;
  color: var(--text-secondary); font-size: calc(12.5px * var(--font-scale));
  font-weight: 500; cursor: pointer; text-align: left;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.ssm-nav-item[data-tone='info'] { --ssm-tone: var(--status-info); --ssm-tone-bg: var(--status-info-bg); --ssm-tone-border: var(--status-info-border); }
.ssm-nav-item[data-tone='warning'] { --ssm-tone: var(--status-warning); --ssm-tone-bg: var(--status-warning-bg); --ssm-tone-border: var(--status-warning-border); }
.ssm-nav-item[data-tone='danger'] { --ssm-tone: var(--status-danger); --ssm-tone-bg: var(--status-danger-bg); --ssm-tone-border: var(--status-danger-border); }
.ssm-nav-item[data-tone='purple'] { --ssm-tone: var(--status-purple); --ssm-tone-bg: var(--status-purple-bg); --ssm-tone-border: var(--status-purple-border); }
.ssm-nav-item:hover { background: var(--bg-hover); color: var(--text-primary); }
.ssm-nav-item.is-active { background: var(--dialog-nav-active-bg); border-color: transparent; color: var(--text-primary); font-weight: 600; }
.ssm-nav-ico { display: inline-flex; align-items: center; justify-content: center; width: 18px; height: 18px; color: currentColor; flex-shrink: 0; }
.ssm-nav-ico :deep(svg) { width: 16px; height: 16px; }
.ssm-plugin-chip {
  display: inline-flex; align-items: center; justify-content: center;
  min-width: 20px; height: 20px; padding: 0 5px; border-radius: 6px;
  background: var(--ssm-tone-bg); border: 1px solid var(--ssm-tone-border);
  color: var(--ssm-tone); font-size: calc(10px * var(--font-scale)); font-weight: 700; flex-shrink: 0;
}
.ssm-plugin-chip-ico { width: 20px; padding: 0; }
.ssm-plugin-chip-ico :deep(svg) { width: 13px; height: 13px; }
.ssm-nav-label { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ssm-run-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--status-success); flex-shrink: 0; }
.ssm-nav-empty { padding: 28px 12px; text-align: center; font-size: calc(12px * var(--font-scale)); color: var(--text-muted); }
.ssm-footer {
  display: flex; align-items: center; gap: 10px; padding: 12px 14px;
  border-top: 1px solid var(--dialog-divider); flex-shrink: 0;
}
.ssm-footer-icon { width: 28px; height: 28px; border-radius: 7px; object-fit: cover; flex-shrink: 0; }
.ssm-footer-meta { display: flex; flex-direction: column; gap: 1px; min-width: 0; }
.ssm-footer-title { font-size: calc(12.5px * var(--font-scale)); font-weight: 600; color: var(--text-primary); }
.ssm-footer-stats {
  font-size: calc(11px * var(--font-scale)); color: var(--text-muted);
  font-variant-numeric: tabular-nums; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.ssm-content { flex: 1; min-width: 0; display: flex; flex-direction: column; }
.ssm-header {
  display: flex; align-items: flex-start; justify-content: space-between;
  gap: 16px; padding: 20px 24px 16px; flex-shrink: 0;
}
:root[data-info-mode="compact"] .ssm-header { align-items: center; padding: 18px 24px 14px; }
.ssm-header-text { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.ssm-title { font-size: calc(22px * var(--font-scale)); font-weight: 700; color: var(--text-primary); line-height: 1.25; }
.ssm-subtitle { font-size: calc(12.5px * var(--font-scale)); color: var(--text-muted); line-height: 1.4; }
.ssm-close-btn {
  display: inline-flex; align-items: center; justify-content: center;
  width: 32px; height: 32px; border-radius: 50%; border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle); color: var(--text-secondary); cursor: pointer; flex-shrink: 0;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.ssm-close-btn:hover { background: var(--bg-hover); border-color: var(--border-strong); color: var(--text-primary); }
.ssm-body { flex: 1; min-height: 0; overflow-y: auto; padding: 0 24px 24px; }
.ssm-body.is-embedded { overflow: hidden; display: flex; flex-direction: column; padding: 0 24px 18px; }
.ssm-storage-stack { display: flex; flex-direction: column; gap: 20px; }
.ssm-appearance-stack { display: flex; flex-direction: column; gap: 18px; }
.ssm-section { display: flex; flex-direction: column; gap: 8px; }
.ssm-section-title {
  font-size: calc(12px * var(--font-scale)); font-weight: 600;
  color: var(--text-muted); letter-spacing: 0.02em; padding: 0 2px;
}
.ssm-env-wrap { flex: 1; min-height: 0; display: flex; flex-direction: column; gap: 12px; overflow: hidden; }
.ssm-reorder-card {
  flex-shrink: 0; border-radius: 10px; border: 1px solid var(--dialog-border);
  background: var(--dialog-card-bg); padding: 10px 14px;
}
.ssm-reorder-title { font-size: calc(11.5px * var(--font-scale)); font-weight: 600; color: var(--text-muted); margin-bottom: 8px; }
.ssm-reorder-list { display: grid; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); gap: 6px; }
.ssm-reorder-row {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 5px 8px; border-radius: 7px; background: var(--bg-surface-subtle); border: 1px solid var(--border-subtle);
}
.ssm-reorder-name { font-size: calc(12px * var(--font-scale)); color: var(--text-primary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ssm-reorder-actions { display: inline-flex; gap: 4px; flex-shrink: 0; }
.ssm-order-btn {
  display: inline-flex; align-items: center; justify-content: center;
  width: 22px; height: 22px; border-radius: 5px; border: 1px solid var(--border-subtle);
  background: var(--bg-elevated); color: var(--text-secondary); cursor: pointer;
}
.ssm-order-btn:hover:not(:disabled) { background: var(--bg-hover); color: var(--text-primary); }
.ssm-order-btn:disabled { opacity: 0.35; cursor: default; }
.ssm-fade-enter-active, .ssm-fade-leave-active { transition: opacity 0.18s ease; }
.ssm-fade-enter-active .ssm-dialog, .ssm-fade-leave-active .ssm-dialog { transition: transform 0.18s ease; }
.ssm-fade-enter-from, .ssm-fade-leave-to { opacity: 0; }
.ssm-fade-enter-from .ssm-dialog, .ssm-fade-leave-to .ssm-dialog { transform: translateY(10px) scale(0.985); }
</style>
