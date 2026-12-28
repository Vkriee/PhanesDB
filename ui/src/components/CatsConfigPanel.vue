<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import { ICONS } from '../icons'
import type { PluginItem, PluginSchemaField, PluginSchemaPage, PluginTargetRef, PluginsGlobalConfig } from '../types'
import { api } from '../api'
import { runPluginAction } from '../api/plugins'
import {
  summarizeCrawlResults,
  useAutoCrawlPreference,
} from '../composables/useSingleTargetCrawl'
import {
  formatCardDesc,
  getNested,
  usePluginConfig,
} from '../composables/usePluginConfig'
import { resolvePluginGlobalFallback } from '../utils/pluginsGlobalSchema'
import ConfigFieldControl from './config/ConfigFieldControl.vue'
import DouyinCollectsCard from './config/DouyinCollectsCard.vue'
import FavcatSelectorCard from './config/FavcatSelectorCard.vue'
import PluginActionPreviewCard from './config/PluginActionPreviewCard.vue'
import PluginEnvActionsBar from './config/PluginEnvActionsBar.vue'
import TargetListsCard from './config/TargetListsCard.vue'

const props = defineProps<{
  plugin: PluginItem
  pluginsGlobal?: PluginsGlobalConfig
  page: PluginSchemaPage
  initialScrollTop?: number
  refreshTick?: number
}>()

const emit = defineEmits<{
  (e: 'scrollPositionChange', top: number): void
  (e: 'pluginUpdated', p: PluginItem): void
  (e: 'refreshPlugins'): void
  (e: 'notify', text: string): void
  (e: 'selectCreator', creatorId: number, source: string): void
}>()

const scrollEl = ref<HTMLElement | null>(null)

function onScroll() {
  if (!scrollEl.value) return
  emit('scrollPositionChange', scrollEl.value.scrollTop)
}

onMounted(async () => {
  const targetTop = props.initialScrollTop || 0
  if (targetTop <= 0) return
  await nextTick()
  if (scrollEl.value) scrollEl.value.scrollTop = targetTop
  requestAnimationFrame(() => {
    if (scrollEl.value) scrollEl.value.scrollTop = targetTop
  })
})

const isGalleryListPage = computed(() =>
  props.page.sections.some(
    (sec) =>
      sec.type === 'target_lists' ||
      sec.type === 'favcat_selector' ||
      sec.type === 'douyin_collects' ||
      sec.type === 'collects_selector',
  ),
)

const {
  cardSaveState,
  savePatch,
  updateConfigField,
  pickFolderField,
  openFolderPath,
} = usePluginConfig({
  getPlugin: () => props.plugin,
  onPluginUpdated: (p) => emit('pluginUpdated', p),
  onRefreshPlugins: () => emit('refreshPlugins'),
  onNotify: (t) => emit('notify', t),
})

const { autoCrawlOnAdd } = useAutoCrawlPreference()

async function triggerAutoCrawl(refs: PluginTargetRef[]) {
  if (!refs.length || !autoCrawlOnAdd.value) return
  if (!props.plugin.manifest?.supports_single_creator_crawl) return
  try {
    const res = await api.crawlPluginTarget(props.plugin.id, {
      targets: refs,
      mode: 'update',
      trigger: 'auto_add',
    })
    if (res.status) {
      Object.assign(props.plugin.status, res.status)
    }
    const summary = summarizeCrawlResults(
      props.plugin.manifest.short_name || props.plugin.id,
      res.results || [],
      'auto_add',
    )
    if (summary.message) {
      emit('notify', summary.message)
    }
  } catch (err: any) {
    emit('notify', `自动触发爬取失败: ${err?.message || err}`)
  }
}

async function saveTargetPatch(
  patch: Record<string, any>,
  sectionId: string,
  successMsg?: string,
  autoCrawlRefs?: PluginTargetRef[],
) {
  const ok = await savePatch(patch, sectionId, successMsg)
  if (ok && autoCrawlRefs && autoCrawlRefs.length > 0) {
    await triggerAutoCrawl(autoCrawlRefs)
  }
}

async function updateFieldWithAutoCrawl(
  dottedKey: string,
  value: any,
  sectionId: string,
  autoCrawlRefs?: PluginTargetRef[],
) {
  const ok = await updateConfigField(dottedKey, value, sectionId)
  if (ok && autoCrawlRefs && autoCrawlRefs.length > 0) {
    await triggerAutoCrawl(autoCrawlRefs)
  }
}

function resolveGlobalFallback(field: PluginSchemaField): any {
  return resolvePluginGlobalFallback(field, props.plugin.id, props.pluginsGlobal)
}

const runningEnableActions = ref<Record<string, boolean>>({})

async function handleFieldUpdate(
  field: PluginSchemaField,
  value: any,
  sectionId: string,
) {
  const prevValue = getNested(props.plugin.config, field.key)
  const onEnableAction = String(
    (field as PluginSchemaField & { on_enable_action?: string }).on_enable_action || '',
  ).trim()
  const shouldTrigger =
    Boolean(onEnableAction) &&
    field.type === 'boolean' &&
    !prevValue &&
    Boolean(value)

  const ok = await updateConfigField(field.key, value, sectionId)
  if (!ok || !shouldTrigger) return

  const actionKey = `${props.plugin.id}:${onEnableAction}`
  if (runningEnableActions.value[actionKey]) return
  runningEnableActions.value = { ...runningEnableActions.value, [actionKey]: true }
  emit('notify', '正在同步关联数据...')
  try {
    const res = await runPluginAction<{
      ok?: boolean
      error?: string
      summary?: string
      added_count?: number
      total_count?: number
    }>(props.plugin.id, onEnableAction)
    const data = res?.data
    if (data && data.ok === false) {
      emit('notify', data.error || '同步失败')
      return
    }
    if (res?.plugin) {
      emit('pluginUpdated', res.plugin)
    } else if (res?.config_saved || res?.config) {
      emit('refreshPlugins')
    }
    if (data?.summary) {
      emit('notify', data.summary)
    }
  } catch (err: any) {
    emit('notify', `同步失败: ${err?.message || err}`)
  } finally {
    const next = { ...runningEnableActions.value }
    delete next[actionKey]
    runningEnableActions.value = next
  }
}

function isSectionActionRunning(sec: { fields?: PluginSchemaField[] }): boolean {
  if (!sec.fields) return false
  return sec.fields.some((f) => {
    const act = String((f as PluginSchemaField & { on_enable_action?: string }).on_enable_action || '').trim()
    return Boolean(act && runningEnableActions.value[`${props.plugin.id}:${act}`])
  })
}
</script>

<template>
  <div ref="scrollEl" class="cfg-page-scroll" @scroll.passive="onScroll">
    <div class="cfg-page-inner" :class="{ wide: isGalleryListPage }">
      <!-- 子页面页头（对标 X / Twitter 设置右栏页头） -->
      <header class="cfg-page-head">
        <h2 class="cfg-page-title" :data-tip="page.description || undefined">{{ page.title }}</h2>
        <p v-if="page.description" class="cfg-page-desc info-detail-only">{{ page.description }}</p>
      </header>

      <!-- 按 Schema 分区顺序单列排布 -->
      <div class="cfg-sections-stack">
        <template v-for="sec in page.sections" :key="sec.id">
          <!-- 1. 目标名单分区 -->
          <TargetListsCard
            v-if="sec.type === 'target_lists'"
            :plugin-id="plugin.id"
            :source="plugin.source"
            :plugin="plugin"
            :section="sec"
            :config="plugin.config"
            :save-state="cardSaveState[sec.id]"
            :refresh-tick="refreshTick"
            @save="saveTargetPatch"
            @notify="emit('notify', $event)"
            @select-creator="(id, src) => emit('selectCreator', id, src)"
          />

          <!-- 2. EHentai 收藏夹选择器 -->
          <FavcatSelectorCard
            v-else-if="sec.type === 'favcat_selector'"
            :plugin-id="plugin.id"
            :source="plugin.source"
            :plugin="plugin"
            :section="sec"
            :config="plugin.config"
            :save-state="cardSaveState[sec.id]"
            :refresh-tick="refreshTick"
            @update-field="updateFieldWithAutoCrawl"
            @notify="emit('notify', $event)"
            @select-creator="(id, src) => emit('selectCreator', id, src)"
          />

          <!-- 2b. 通用动态收藏夹分组选择器（兼容 douyin_collects 别名） -->
          <DouyinCollectsCard
            v-else-if="sec.type === 'collects_selector' || sec.type === 'douyin_collects'"
            :plugin-id="plugin.id"
            :source="plugin.source"
            :plugin="plugin"
            :section="sec"
            :config="plugin.config"
            :save-state="cardSaveState[sec.id]"
            :refresh-tick="refreshTick"
            @update-field="updateFieldWithAutoCrawl"
            @save-patch="saveTargetPatch"
            @plugin-updated="emit('pluginUpdated', $event)"
            @notify="emit('notify', $event)"
            @select-creator="(id, src) => emit('selectCreator', id, src)"
          />

          <!-- 2c. 通用 Schema 驱动只读动作预演卡片 -->
          <PluginActionPreviewCard
            v-else-if="sec.type === 'action_preview'"
            :plugin-id="plugin.id"
            :section="sec"
            :config="plugin.config"
            @notify="emit('notify', $event)"
          />

          <!-- 3. 标准单列行式设置分区（一行一个配置项） -->
          <section v-else class="cfg-section">
            <header class="sec-head-row">
              <div class="sec-head-left">
                <span
                  class="sec-label"
                  :data-tip="formatCardDesc(sec, plugin.config) || undefined"
                >
                  {{ sec.title }}
                </span>
                <span
                  v-if="formatCardDesc(sec, plugin.config)"
                  class="sec-meta info-detail-only"
                >
                  {{ formatCardDesc(sec, plugin.config) }}
                </span>
                <span v-if="isSectionActionRunning(sec)" class="save-pill saving">
                  同步中...
                </span>
                <span v-else-if="cardSaveState[sec.id] === 'saving'" class="save-pill saving">
                  保存中...
                </span>
                <span v-else-if="cardSaveState[sec.id] === 'saved'" class="save-pill saved">
                  <span class="save-ico" v-html="ICONS.check"></span>已保存
                </span>
              </div>

              <PluginEnvActionsBar
                v-if="sec.env_widgets && sec.env_widgets.length > 0"
                :plugin="plugin"
                :widgets="sec.env_widgets"
                @plugin-updated="emit('pluginUpdated', $event)"
                @refresh-plugins="emit('refreshPlugins')"
                @notify="emit('notify', $event)"
              />
            </header>

            <div v-if="sec.fields && sec.fields.length > 0" class="rows-surface">
              <ConfigFieldControl
                v-for="field in sec.fields"
                :key="field.key"
                :plugin-id="plugin.id"
                :form-config="plugin.config"
                :field="field"
                :value="getNested(plugin.config, field.key)"
                :inheritable="Boolean(field.global_key)"
                :global-fallback="resolveGlobalFallback(field)"
                @update="handleFieldUpdate(field, $event, sec.id)"
                @pick-folder="pickFolderField($event, sec.id)"
                @open-folder="openFolderPath($event)"
                @notify="emit('notify', $event)"
              />
            </div>
          </section>
        </template>
      </div>
    </div>
  </div>
</template>

<style scoped>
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
.cfg-page-inner.wide {
  max-width: 100%;
  gap: 14px;
}

.cfg-page-head {
  display: flex;
  flex-direction: column;
  gap: 5px;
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

.cfg-page-desc {
  margin: 0;
  font-size: 12.5px;
  color: var(--text-muted);
  line-height: 1.5;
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
  flex-wrap: wrap;
  min-width: 0;
}

.sec-label {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-secondary);
}

.sec-meta {
  font-size: 11.5px;
  color: var(--text-muted);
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
</style>
