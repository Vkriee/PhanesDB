<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, toRef, watch } from 'vue'
import { api } from '../api'
import { resolveLlmFetchContext, type LlmCatalogContext } from '../composables/llm/useLlmModelCatalog'
import { useGlobalChromeSettings } from '../composables/useGlobalChromeSettings'
import { ICONS } from '../icons'
import type {
  CdpHubStatus,
  PluginItem,
  PluginSchemaField,
  PluginSchemaPage,
  PluginsGlobalConfig,
} from '../types'
import {
  buildDottedPatch,
  getDottedValue,
  PLUGINS_GLOBAL_PAGES,
} from '../utils/pluginsGlobalSchema'
import CatsGlobalPluginsPanel from './config/CatsGlobalPluginsPanel.vue'
import CatsSubnavList from './config/CatsSubnavList.vue'
import ConfigFieldControl from './config/ConfigFieldControl.vue'

const props = defineProps<{
  plugins: PluginItem[]
  pluginsGlobal: PluginsGlobalConfig
  activePageId?: string
  cdpHubStatus?: CdpHubStatus | null
  embedded?: boolean
  allowedPageIds?: string[]
}>()

const emit = defineEmits<{
  (e: 'update:activePageId', pageId: string): void
  (e: 'update:cdpHubStatus', status: CdpHubStatus): void
  (e: 'updatePluginsGlobal', patch: Record<string, any>): Promise<void> | void
  (e: 'selectPlugin', pluginId: string): void
  (e: 'notify', text: string): void
}>()

const visiblePages = computed<PluginSchemaPage[]>(() => {
  if (Array.isArray(props.allowedPageIds) && props.allowedPageIds.length > 0) {
    const matched = props.allowedPageIds
      .map((id) => PLUGINS_GLOBAL_PAGES.find((p) => p.id === id))
      .filter((p): p is PluginSchemaPage => Boolean(p))
    if (matched.length > 0) return matched
  }
  return PLUGINS_GLOBAL_PAGES
})

const effectivePageId = computed<string>(() => {
  const fallback = visiblePages.value[0]?.id || 'plugins'
  const req = props.activePageId || fallback
  return visiblePages.value.some((p) => p.id === req) ? req : fallback
})

const activePage = computed<PluginSchemaPage>(
  () => visiblePages.value.find((p) => p.id === effectivePageId.value) || visiblePages.value[0] || PLUGINS_GLOBAL_PAGES[0],
)

const llmContext = computed<LlmCatalogContext | undefined>(() => {
  if (effectivePageId.value === 'llm') return resolveLlmFetchContext(props.pluginsGlobal, 'llm')
  if (effectivePageId.value === 'nl_search') return resolveLlmFetchContext(props.pluginsGlobal, 'nl_search')
  return undefined
})

const saveState = ref<Record<string, 'saving' | 'saved' | undefined>>({})
const saveTimers: Record<string, ReturnType<typeof setTimeout>> = {}

const {
  chromeEnv,
  probingChrome,
  loadingProfiles,
  chromeProfileOptions,
  refreshChromeState,
} = useGlobalChromeSettings(toRef(props, 'pluginsGlobal'))

function resolveField(field: PluginSchemaField): PluginSchemaField {
  if (field.key === 'chrome.chrome_profile') {
    return { ...field, options: chromeProfileOptions.value }
  }
  return field
}

function markSaved(secId: string) {
  saveState.value[secId] = 'saved'
  if (saveTimers[secId]) clearTimeout(saveTimers[secId])
  saveTimers[secId] = setTimeout(() => {
    if (saveState.value[secId] === 'saved') saveState.value[secId] = undefined
  }, 1600)
}

function getNestedValue(key: string): any {
  return getDottedValue(props.pluginsGlobal, key)
}

async function applyGlobalPatch(patch: Record<string, any>, secId: string) {
  saveState.value[secId] = 'saving'
  try {
    await emit('updatePluginsGlobal', patch)
    markSaved(secId)
  } catch (err: any) {
    saveState.value[secId] = undefined
    emit('notify', `保存全局配置失败: ${err?.message || err}`)
  }
}

async function onUpdateField(field: PluginSchemaField, value: any, secId: string) {
  let cleanVal = value
  if (field.key === 'chrome.chrome_debug_addr') {
    cleanVal = String(value || '').trim() || '127.0.0.1:9222'
  } else if (field.key === 'chrome.chrome_profile') {
    cleanVal = String(value ?? '').trim()
  } else if (field.key === 'llm.api_base') {
    cleanVal = String(value || '').trim() || 'https://api.openai.com/v1'
  } else if (field.key === 'llm.model') {
    cleanVal = String(value || '').trim() || 'gpt-4o-mini'
  } else if (field.key === 'nl_search.reasoning_effort') {
    cleanVal = String(value ?? '').trim()
  } else if (field.key === 'nl_search.extra_body') {
    const raw = String(value ?? '').trim()
    if (raw) {
      try {
        const parsed = JSON.parse(raw)
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          emit('notify', '扩展参数必须是合法 JSON 对象，例如 {"enable_thinking": false}')
          return
        }
      } catch {
        emit('notify', '扩展参数 JSON 语法无效，请检查格式')
        return
      }
    }
    cleanVal = raw
  } else if (field.type === 'nullable_text') {
    const s = String(value ?? '').trim()
    cleanVal = s ? s : null
  }
  await applyGlobalPatch(buildDottedPatch(field.key, cleanVal), secId)
  if (field.key === 'chrome.chrome_debug_addr') {
    void refreshChromeState(cleanVal)
  }
}

async function onTogglePluginVisible(pluginId: string, visible: boolean) {
  const cur = new Set(props.pluginsGlobal.hidden_plugins || [])
  if (visible) cur.delete(pluginId)
  else cur.add(pluginId)
  await applyGlobalPatch({ hidden_plugins: Array.from(cur) }, 'plugins')
}

async function onPickFolder(field: PluginSchemaField, secId: string) {
  try {
    const current = String(getNestedValue(field.key) || '')
    const res = await api.pickFolder(current, `选择${field.label}`)
    if (!res.cancelled && res.path) {
      await onUpdateField(field, res.path, secId)
    }
  } catch (err: any) {
    emit('notify', `打开目录选择器失败: ${err?.message || err}`)
  }
}

async function onOpenFolder(path: string) {
  const clean = String(path || '').trim()
  if (!clean) return
  try {
    await api.systemOpen('folder', clean)
  } catch (err: any) {
    emit('notify', `打开目录失败: ${err?.message || err}`)
  }
}

const cdpDisconnecting = ref(false)
let cdpStatusAbort: AbortController | null = null
let cdpStatusSeq = 0

async function refreshCdpHubStatus() {
  cdpStatusAbort?.abort()
  const ac = new AbortController()
  cdpStatusAbort = ac
  const seq = ++cdpStatusSeq
  try {
    const res = await api.cdpHubStatus(ac.signal)
    if (seq === cdpStatusSeq && res?.status) {
      emit('update:cdpHubStatus', res.status)
    }
  } catch (err: any) {
    if (err?.name === 'AbortError') return
  } finally {
    if (cdpStatusAbort === ac) cdpStatusAbort = null
  }
}

async function onDisconnectCdpHub(addr?: string) {
  if (cdpDisconnecting.value) return
  cdpDisconnecting.value = true
  try {
    const res = await api.disconnectCdpHub(addr)
    if (res?.status) {
      emit('update:cdpHubStatus', res.status)
    }
    emit('notify', '已断开浏览器连接')
  } catch (err: any) {
    emit('notify', `断开浏览器连接失败: ${err?.message || err}`)
  } finally {
    cdpDisconnecting.value = false
  }
}

watch(effectivePageId, (id) => {
  if (id === 'chrome') void refreshChromeState()
  if (id === 'plugins') void refreshCdpHubStatus()
})

onMounted(() => {
  if (effectivePageId.value === 'chrome') void refreshChromeState()
  if (effectivePageId.value === 'plugins') void refreshCdpHubStatus()
})

onBeforeUnmount(() => {
  cdpStatusAbort?.abort()
  cdpStatusAbort = null
})
</script>

<template>
  <div :class="embedded ? 'cats-embedded-root' : 'pane-padded cats-flat-root'">
    <!-- 顶部精简页头（与 CatsWorkspaceView 对齐） -->
    <header v-if="!embedded" class="cats-topbar">
      <div class="cats-identity">
        <span class="badge-chip badge-chip-ico" v-html="ICONS.cat"></span>
        <div class="cats-title-line">
          <span class="cats-name">Cats 全局配置</span>
        </div>
      </div>
    </header>
    <nav v-else-if="visiblePages.length > 1" class="cats-embedded-tabs" role="tablist">
      <button
        v-for="p in visiblePages"
        :key="p.id"
        type="button"
        role="tab"
        class="cats-tab-pill"
        :class="{ active: p.id === effectivePageId }"
        :aria-selected="p.id === effectivePageId"
        @click="emit('update:activePageId', p.id)"
      >{{ p.title }}</button>
    </nav>

    <!-- 双栏主从体（风格 2） / 嵌入单栏 -->
    <div :class="embedded ? 'cats-embedded-body' : 'cats-split-shell'">
      <CatsSubnavList
        v-if="!embedded"
        :pages="visiblePages"
        :active-page-id="effectivePageId"
        hide-logs
        @select="(id) => emit('update:activePageId', id)"
      />

      <div class="cats-detail-pane">
        <Transition name="pane-fade" mode="out-in">
          <div :key="effectivePageId" class="cfg-page-scroll">
            <div class="cfg-page-inner">
              <header class="cfg-page-head">
                <h2 class="cfg-page-title">{{ activePage.title }}</h2>
              </header>

              <!-- 1. 插件管理 -->
              <CatsGlobalPluginsPanel
                v-if="effectivePageId === 'plugins'"
                :plugins="plugins"
                :hidden-plugins="pluginsGlobal.hidden_plugins || []"
                :save-state="saveState.plugins"
                :cdp-hub-status="cdpHubStatus ?? null"
                :cdp-disconnecting="cdpDisconnecting"
                @toggle-visible="onTogglePluginVisible"
                @select-plugin="(id) => emit('selectPlugin', id)"
                @disconnect-cdp="onDisconnectCdpHub"
              />

              <!-- 2~5. 本地路径 / Chrome / 网络配置 / 语言模型 -->
              <div v-else class="cfg-sections-stack">
                <section
                  v-for="sec in activePage.sections"
                  :key="sec.id"
                  class="cfg-section"
                >
                  <header class="sec-head-row">
                    <div class="sec-head-left">
                      <span class="sec-label">{{ sec.title }}</span>
                      <span v-if="saveState[sec.id] === 'saving'" class="save-pill saving">
                        保存中...
                      </span>
                      <span v-else-if="saveState[sec.id] === 'saved'" class="save-pill saved">
                        <span class="save-ico" v-html="ICONS.check"></span>已保存
                      </span>
                    </div>

                    <div v-if="sec.id === 'global_chrome_addr'" class="chrome-probe-bar">
                      <span
                        class="probe-pill"
                        :class="{ ready: chromeEnv?.ready }"
                        data-tip="仅检测浏览器是否可连接，不会干扰你正在使用的网页"
                      >
                        <span class="probe-dot"></span>
                        <span>
                          {{
                            probingChrome
                              ? '检测中...'
                              : chromeEnv?.ready
                                ? '浏览器已连接'
                                : '未检测到可用浏览器'
                          }}
                        </span>
                      </span>
                      <button
                        type="button"
                        class="probe-refresh-btn"
                        :disabled="probingChrome || loadingProfiles"
                        data-tip="重新检测浏览器连接状态和本机 Chrome 账号列表"
                        @click="refreshChromeState()"
                        v-html="ICONS.refresh"
                      ></button>
                    </div>
                  </header>

                  <div class="rows-surface">
                    <ConfigFieldControl
                      v-for="field in sec.fields || []"
                      :key="field.key"
                      :field="resolveField(field)"
                      :value="getNestedValue(field.key)"
                      :inheritable="Boolean(field.global_key)"
                      :global-fallback="field.global_key ? getNestedValue(field.global_key) : undefined"
                      :llm-context="field.type === 'model_select' ? llmContext : undefined"
                      @update="(val) => onUpdateField(field, val, sec.id)"
                      @pick-folder="(f) => onPickFolder(f as PluginSchemaField, sec.id)"
                      @open-folder="onOpenFolder"
                      @notify="emit('notify', $event)"
                    />
                  </div>
                </section>
              </div>
            </div>
          </div>
        </Transition>
      </div>
    </div>
  </div>
</template>

<style scoped>
.cats-flat-root, .cats-embedded-root {
  display: flex; flex-direction: column; gap: 12px; flex: 1; min-height: 0; overflow: hidden;
}
.cats-embedded-root { width: 100%; }
.cats-embedded-tabs {
  display: flex; align-items: center; gap: 6px; flex-wrap: wrap; flex-shrink: 0;
  padding-bottom: 10px; border-bottom: 1px solid var(--border-subtle);
}
.cats-tab-pill {
  height: 28px; padding: 0 12px; border-radius: 999px;
  border: 1px solid var(--border-subtle); background: var(--bg-surface);
  color: var(--text-secondary); font-size: 12.5px; font-weight: 500;
  cursor: pointer; transition: background 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.cats-tab-pill:hover { background: var(--bg-hover); color: var(--text-primary); }
.cats-tab-pill.active {
  background: var(--accent-soft); border-color: var(--accent-border); color: var(--accent); font-weight: 600;
}
.cats-embedded-body { display: flex; flex: 1; min-height: 0; width: 100%; overflow: hidden; }
.cats-embedded-root .cfg-page-scroll { padding: 2px 4px 20px 2px; }
.cats-embedded-root .cfg-page-inner { max-width: none; }

.cats-topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--border-subtle);
  flex-shrink: 0;
}

.cats-identity {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.badge-chip {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: 8px;
  background: var(--accent-soft);
  border: 1px solid var(--accent-border);
  color: var(--accent);
  flex-shrink: 0;
}

.cats-title-line {
  display: flex;
  align-items: center;
  gap: 8px;
}

.cats-name {
  font-size: 16px;
  font-weight: 600;
  color: var(--text-primary);
}

.cats-split-shell {
  display: flex;
  flex: 1;
  min-height: 0;
  overflow: hidden;
}

.cats-detail-pane {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.cfg-page-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 4px 10px 28px 20px;
}

.cfg-page-inner {
  max-width: 780px;
  display: flex;
  flex-direction: column;
  gap: 20px;
}

.cfg-page-head {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--border-subtle);
}

.cfg-page-title {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
  color: var(--text-primary);
  letter-spacing: -0.01em;
}

.cfg-sections-stack {
  display: flex;
  flex-direction: column;
  gap: 22px;
}

.cfg-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.sec-head-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 0 2px;
}

.sec-head-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.sec-label {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-secondary);
}

.save-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  padding: 1px 8px;
  border-radius: 999px;
}
.save-pill.saving {
  color: var(--accent);
  background: var(--accent-soft);
}
.save-pill.saved {
  color: var(--status-success);
  background: var(--status-success-bg);
}
.save-ico {
  display: inline-flex;
  width: 11px;
  height: 11px;
}

.rows-surface {
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  overflow: hidden;
}

.chrome-probe-bar {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.probe-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 24px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  color: var(--text-muted);
  font-size: 11.5px;
}
.probe-pill.ready {
  color: var(--status-success);
  border-color: var(--status-success-border);
  background: var(--status-success-bg);
}

.probe-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}

.probe-refresh-btn {
  width: 24px;
  height: 24px;
  padding: 0;
  border-radius: 6px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  color: var(--text-secondary);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease;
}
.probe-refresh-btn :deep(svg) {
  width: 13px;
  height: 13px;
}
.probe-refresh-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.probe-refresh-btn:disabled {
  opacity: 0.45;
  cursor: default;
}

@media (max-width: 820px) {
  .cats-split-shell {
    flex-direction: column;
  }
  .cfg-page-scroll {
    padding: 8px 6px 24px 6px;
  }
}
</style>
