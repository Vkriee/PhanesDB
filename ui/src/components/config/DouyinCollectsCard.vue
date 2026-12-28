<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api, formatNumber } from '../../api'
import { ICONS } from '../../icons'
import { getNested, type SaveState } from '../../composables/usePluginConfig'
import type { CreatorItem, PluginItem, PluginSchemaSection, PluginTargetRef } from '../../types'
import AutoCrawlTogglePill from './AutoCrawlTogglePill.vue'
import SingleCrawlActionBtn from './SingleCrawlActionBtn.vue'
import TargetGalleryRow from './TargetGalleryRow.vue'

interface KnownCollectItem {
  id: string
  name: string
  total_number?: number
  cover_url?: string
}

interface CollectRowEntry {
  key: string
  id: string
  name: string
  isUncategorized: boolean
  onlineCount: number
  creator: CreatorItem | null
}

// 默认行缩略图高度：兼容抖音竖屏 120px，通用收藏夹默认 96px
const LEGACY_DOUYIN_ROW_THUMB_HEIGHT = 120
const DEFAULT_COLLECTS_ROW_THUMB_HEIGHT = 96

function setNestedPatch(target: Record<string, any>, dottedKey: string, value: any) {
  const parts = dottedKey.split('.').filter(Boolean)
  if (parts.length === 0) return
  let cur: Record<string, any> = target
  for (let i = 0; i < parts.length - 1; i++) {
    const k = parts[i]
    if (!cur[k] || typeof cur[k] !== 'object') cur[k] = {}
    cur = cur[k]
  }
  cur[parts[parts.length - 1]] = value
}

const props = defineProps<{
  pluginId: string
  source: string
  plugin?: PluginItem | null
  section: PluginSchemaSection
  config: Record<string, any>
  saveState?: SaveState
  refreshTick?: number
}>()

const emit = defineEmits<{
  (
    e: 'updateField',
    dottedKey: string,
    value: any,
    sectionId: string,
    autoCrawlRefs?: PluginTargetRef[],
  ): void
  (
    e: 'savePatch',
    patch: Record<string, any>,
    sectionId: string,
    successMsg?: string,
    autoCrawlRefs?: PluginTargetRef[],
  ): void
  (e: 'pluginUpdated', p: PluginItem): void
  (e: 'notify', text: string): void
  (e: 'selectCreator', creatorId: number, source: string): void
}>()

const previewMap = ref<Record<string, CreatorItem>>({})
const syncingCollects = ref(false)
let previewReqSeq = 0

const isLegacyDouyinSchema = computed(() => props.section.type === 'douyin_collects')

const disabledKey = computed(() => props.section.key || 'crawler.disabled_collects_ids')

const rowThumbHeight = computed(() => {
  const n = Number(props.section.thumb_height)
  if (Number.isFinite(n) && n > 0) return n
  return isLegacyDouyinSchema.value
    ? LEGACY_DOUYIN_ROW_THUMB_HEIGHT
    : DEFAULT_COLLECTS_ROW_THUMB_HEIGHT
})

const handlePrefix = computed(() =>
  props.section.handle_prefix !== undefined
    ? String(props.section.handle_prefix)
    : isLegacyDouyinSchema.value
      ? 'favorites_'
      : 'fav_',
)

const showUncategorizedToggle = computed(() =>
  props.section.show_uncategorized_toggle !== undefined
    ? Boolean(props.section.show_uncategorized_toggle)
    : isLegacyDouyinSchema.value,
)

const uncategorizedHandle = computed(() =>
  String(props.section.uncategorized_handle || 'favorites')
    .trim()
    .toLowerCase(),
)

const uncategorizedLabel = computed(
  () => String(props.section.uncategorized_label || '默认收藏').trim() || '默认收藏',
)

const uncategorizedKey = computed(
  () => String(props.section.uncategorized_key || 'crawler.crawl_uncategorized_favorites').trim(),
)

const masterSwitchKey = computed(
  () => String(props.section.master_switch_key || 'crawler.crawl_favorites').trim(),
)

const masterSwitchLabel = computed(
  () => String(props.section.master_switch_label || '下载收藏夹作品').trim() || '下载收藏夹作品',
)

const excludeHandles = computed(
  () =>
    new Set(
      (props.section.exclude_handles || [])
        .map((s) => String(s || '').trim().toLowerCase())
        .filter(Boolean),
    ),
)

const syncTip = computed(
  () =>
    props.section.sync_tip ||
    (isLegacyDouyinSchema.value
      ? '从当前打开的 Chrome 获取自定义收藏夹分组列表'
      : '获取账号收藏夹分组列表'),
)

const emptyHintText = computed(
  () =>
    props.section.empty_hint ||
    '点击「获取收藏夹分组」或启动抓取后将自动同步全部自定义收藏夹分组',
)

const crawlFavoritesEnabled = computed(
  () => getNested(props.config, masterSwitchKey.value) !== false,
)

const crawlUncategorized = computed(
  () => getNested(props.config, uncategorizedKey.value) !== false,
)

const disabledSet = computed(() => {
  const arr = getNested(props.config, disabledKey.value)
  if (!Array.isArray(arr)) return new Set<string>()
  return new Set(arr.map((x: unknown) => String(x || '').trim()).filter(Boolean))
})

const knownCollects = computed<KnownCollectItem[]>(() => {
  const raw = getNested(props.config, 'crawler.known_collects')
  if (!Array.isArray(raw)) return []
  const out: KnownCollectItem[] = []
  const seen = new Set<string>()
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const cid = String((item as any).id || '').trim()
    if (!cid || seen.has(cid)) continue
    seen.add(cid)
    out.push({
      id: cid,
      name: String((item as any).name || cid).trim() || cid,
      total_number: Number((item as any).total_number || 0),
      cover_url: String((item as any).cover_url || ''),
    })
  }
  return out
})

async function loadPreviews() {
  const seq = ++previewReqSeq
  try {
    const res = await api.pluginTargetPreviews(props.pluginId, { preview_limit: 10 })
    if (seq !== previewReqSeq) return
    previewMap.value = res.items || {}
  } catch {
    // 预览加载失败时保留配置中的已知收藏夹
  }
}

watch(
  () => `${props.pluginId}|${knownCollects.value.map((c) => c.id).join(',')}|${props.refreshTick ?? 0}`,
  () => {
    void loadPreviews()
  },
  { immediate: true },
)

const rows = computed<CollectRowEntry[]>(() => {
  const list: CollectRowEntry[] = []
  const usedCreatorIds = new Set<number>()
  const seenIds = new Set<string>()
  const prefix = handlePrefix.value
  const prefixLow = prefix.toLowerCase()

  const findLocalCreator = (cid: string): CreatorItem | null => {
    if (prefixLow) {
      const byHandle = previewMap.value[`${prefixLow}${cid.toLowerCase()}`]
      if (byHandle) return byHandle
    }
    const byExt = previewMap.value[cid.toLowerCase()]
    if (byExt) return byExt
    return null
  }

  for (const col of knownCollects.value) {
    const creator = findLocalCreator(col.id)
    if (creator) usedCreatorIds.add(creator.id)
    seenIds.add(col.id)
    list.push({
      key: `col:${col.id}`,
      id: col.id,
      name: col.name || creator?.display_name || col.id,
      isUncategorized: false,
      onlineCount: Number(col.total_number || 0),
      creator,
    })
  }

  // 合并仅存在于本地库中的自定义收藏夹分组（如存量扫描入库）
  const uniqueLocal = new Map<number, CreatorItem>()
  for (const c of Object.values(previewMap.value)) {
    if (c && !uniqueLocal.has(c.id)) uniqueLocal.set(c.id, c)
  }

  let defaultFavCreator: CreatorItem | null = null
  for (const c of uniqueLocal.values()) {
    const hLow = String(c.handle || '').trim().toLowerCase()
    if (excludeHandles.value.has(hLow)) continue
    if (showUncategorizedToggle.value && hLow === uncategorizedHandle.value) {
      defaultFavCreator = c
      continue
    }
    if (usedCreatorIds.has(c.id)) continue
    let extractedId = ''
    if (prefixLow) {
      if (hLow.startsWith(prefixLow)) {
        extractedId = String(c.handle || '').slice(prefix.length).trim()
      } else if (String(c.external_id || '').trim()) {
        extractedId = String(c.external_id || '').trim()
      }
    } else {
      extractedId = String(c.external_id || c.handle || '').trim()
    }
    if (!extractedId || seenIds.has(extractedId)) continue
    seenIds.add(extractedId)
    list.push({
      key: `col:${extractedId}`,
      id: extractedId,
      name: c.display_name || extractedId,
      isUncategorized: false,
      onlineCount: 0,
      creator: c,
    })
  }

  // 按配置在末尾附加「默认收藏」（未分组收藏）
  if (showUncategorizedToggle.value) {
    list.push({
      key: 'uncategorized',
      id: '__uncategorized__',
      name: defaultFavCreator?.display_name || uncategorizedLabel.value,
      isUncategorized: true,
      onlineCount: 0,
      creator: defaultFavCreator,
    })
  }

  return list
})

const customCollectIds = computed(() =>
  rows.value.filter((r) => !r.isUncategorized).map((r) => r.id),
)

function isRowEnabled(row: CollectRowEntry): boolean {
  if (row.isUncategorized) return crawlUncategorized.value
  return !disabledSet.value.has(row.id)
}

function badgeForRow(row: CollectRowEntry): string {
  if (row.isUncategorized) return '未分组'
  if (row.onlineCount > 0) return `在线 ${formatNumber(row.onlineCount)}`
  return ''
}

function targetRefForRow(row: CollectRowEntry): PluginTargetRef {
  return {
    kind: 'collection',
    value: row.isUncategorized ? uncategorizedHandle.value || 'favorites' : row.id,
    label: row.name,
  }
}

function matchValuesForRow(row: CollectRowEntry): Array<string | null | undefined> {
  if (row.isUncategorized) {
    return [uncategorizedHandle.value || 'favorites', row.creator?.handle]
  }
  return [row.id, `${handlePrefix.value}${row.id}`, row.creator?.handle]
}

function toggleRow(row: CollectRowEntry) {
  if (row.isUncategorized) {
    const enabling = !crawlUncategorized.value
    const autoRefs = enabling ? [targetRefForRow(row)] : undefined
    emit(
      'updateField',
      uncategorizedKey.value,
      enabling,
      props.section.id,
      autoRefs,
    )
    return
  }
  const next = new Set(disabledSet.value)
  const enabling = next.has(row.id)
  if (enabling) next.delete(row.id)
  else next.add(row.id)
  const autoRefs = enabling ? [targetRefForRow(row)] : undefined
  emit('updateField', disabledKey.value, Array.from(next), props.section.id, autoRefs)
}

async function syncCollects() {
  if (syncingCollects.value) return
  syncingCollects.value = true
  try {
    const res = await api.syncPluginCollects(props.pluginId)
    emit('pluginUpdated', res.plugin)
    emit('notify', res.status_text || `已获取 ${res.count} 个收藏夹分组`)
    void loadPreviews()
  } catch (err: any) {
    emit('notify', `获取收藏夹分组失败: ${err?.message || err}`)
  } finally {
    syncingCollects.value = false
  }
}

function applyBatchMode(mode: 'all' | 'invert' | 'none') {
  const allIds = customCollectIds.value
  let nextDisabled: string[] = []
  let nextUncat = crawlUncategorized.value

  if (mode === 'all') {
    nextDisabled = []
    nextUncat = true
  } else if (mode === 'none') {
    nextDisabled = [...allIds]
    nextUncat = false
  } else {
    nextDisabled = allIds.filter((id) => !disabledSet.value.has(id))
    nextUncat = !crawlUncategorized.value
  }

  const patch: Record<string, any> = {}
  setNestedPatch(patch, disabledKey.value, nextDisabled)
  if (showUncategorizedToggle.value) {
    setNestedPatch(patch, uncategorizedKey.value, nextUncat)
  }

  emit('savePatch', patch, props.section.id)
}
</script>

<template>
  <section class="collects-section">
    <div class="collects-toolbar">
      <div class="toolbar-left">
        <span v-if="!crawlFavoritesEnabled" class="master-off-pill">
          总开关「{{ masterSwitchLabel }}」已关闭
        </span>
        <span v-if="saveState === 'saving'" class="save-pill saving">保存中...</span>
        <span v-else-if="saveState === 'saved'" class="save-pill saved">
          <span class="save-ico" v-html="ICONS.check"></span>已保存
        </span>
      </div>
      <div class="toolbar-actions">
        <AutoCrawlTogglePill :plugin="plugin" />
        <button
          type="button"
          class="mini-btn primary"
          :disabled="syncingCollects"
          :data-tip="syncTip"
          @click="syncCollects"
        >
          <span class="mini-ico" v-html="ICONS.refresh"></span>
          <span>{{ syncingCollects ? '获取中...' : '获取收藏夹分组' }}</span>
        </button>
        <button type="button" class="mini-btn" @click="applyBatchMode('all')">全选</button>
        <button type="button" class="mini-btn" @click="applyBatchMode('invert')">反选</button>
        <button type="button" class="mini-btn" @click="applyBatchMode('none')">清空</button>
      </div>
    </div>

    <div v-if="rows.length > 0" class="rows-surface" :class="{ muted: !crawlFavoritesEnabled }">
      <TargetGalleryRow
        v-for="row in rows"
        :key="row.key"
        :source="source"
        :title="row.name"
        :badge-text="badgeForRow(row)"
        :creator="row.creator"
        :selectable="true"
        :selected="isRowEnabled(row)"
        :thumb-height="rowThumbHeight"
        empty-hint="待抓取"
        @row-click="toggleRow(row)"
        @open-creator="(c) => emit('selectCreator', c.id, c.source)"
      >
        <template #leading>
          <span class="col-checkbox" :class="{ checked: isRowEnabled(row) }" aria-hidden="true">
            <span v-if="isRowEnabled(row)" class="col-check-ico" v-html="ICONS.check"></span>
          </span>
        </template>

        <template #actions>
          <SingleCrawlActionBtn
            :plugin="plugin"
            :target-ref="targetRefForRow(row)"
            :match-values="matchValuesForRow(row)"
            @notify="emit('notify', $event)"
          />
          <button
            v-if="row.creator"
            type="button"
            class="open-btn"
            data-tip="打开收藏夹"
            @click.stop="emit('selectCreator', row.creator!.id, row.creator!.source)"
          >
            <span class="open-ico" v-html="ICONS.folder"></span>
          </button>
        </template>
      </TargetGalleryRow>
    </div>

    <div v-if="customCollectIds.length === 0" class="sync-hint">
      {{ emptyHintText }}
    </div>
  </section>
</template>

<style scoped>
.collects-section {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.collects-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 28px;
}

.toolbar-left {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.toolbar-actions {
  display: flex;
  align-items: center;
  gap: 6px;
}

.master-off-pill {
  font-size: 11.5px;
  padding: 2px 9px;
  border-radius: 999px;
  color: var(--status-warning);
  background: var(--status-warning-bg);
  border: 1px solid var(--status-warning-border);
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
  transition: opacity 0.16s ease;
}
.rows-surface.muted {
  opacity: 0.72;
}

.col-checkbox {
  width: 17px;
  height: 17px;
  border-radius: 5px;
  border: 1.5px solid var(--border-strong);
  background: var(--bg-input);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  transition: background 0.14s ease, border-color 0.14s ease, transform 0.12s ease;
}
.col-checkbox.checked {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--text-on-accent);
}
.col-check-ico {
  display: inline-flex;
  width: 11px;
  height: 11px;
}
.col-check-ico :deep(svg) {
  width: 11px;
  height: 11px;
}

.open-btn {
  width: 28px;
  height: 28px;
  border-radius: 7px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  opacity: 0.55;
  transition: opacity 0.14s ease, background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}
:deep(.tg-row:hover) .open-btn,
.open-btn:focus-visible {
  opacity: 1;
}
.open-btn:hover {
  background: var(--bg-card);
  border-color: var(--border-strong);
  color: var(--text-primary);
}
.open-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.mini-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 10px;
  border-radius: 7px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-card);
  color: var(--text-secondary);
  font-size: 11.5px;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.mini-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  border-color: var(--border-strong);
  color: var(--text-primary);
}
.mini-btn.primary {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}
.mini-btn.primary:hover:not(:disabled) {
  background: var(--accent-hover);
  border-color: var(--accent);
  color: var(--text-primary);
}
.mini-btn:disabled {
  opacity: 0.55;
  cursor: wait;
}
.mini-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.mini-ico :deep(svg) {
  width: 12px;
  height: 12px;
}

.sync-hint {
  font-size: 12px;
  color: var(--text-muted);
  padding: 2px 4px;
}
</style>
