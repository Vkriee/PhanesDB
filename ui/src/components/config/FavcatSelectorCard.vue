<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api } from '../../api'
import { ICONS } from '../../icons'
import { getNested, type SaveState } from '../../composables/usePluginConfig'
import type { CreatorItem, PluginItem, PluginSchemaSection, PluginTargetRef } from '../../types'
import AutoCrawlTogglePill from './AutoCrawlTogglePill.vue'
import SingleCrawlActionBtn from './SingleCrawlActionBtn.vue'
import TargetGalleryRow from './TargetGalleryRow.vue'

const FAVCATS = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9] as const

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
  (e: 'notify', text: string): void
  (e: 'selectCreator', creatorId: number, source: string): void
}>()

const previewMap = ref<Record<string, CreatorItem>>({})
let previewReqSeq = 0

const fieldKey = computed(() => props.section.key || 'crawler.favcats')

const selectedSet = computed(() => {
  const arr = getNested(props.config, fieldKey.value)
  return new Set<number>(Array.isArray(arr) ? arr.map(Number) : [])
})

async function loadPreviews() {
  const seq = ++previewReqSeq
  try {
    const res = await api.pluginTargetPreviews(props.pluginId, { preview_limit: 8 })
    if (seq !== previewReqSeq) return
    previewMap.value = res.items || {}
  } catch {
    // 预览加载失败时保留默认收藏夹行
  }
}

watch(
  [() => props.pluginId, () => props.refreshTick ?? 0],
  () => {
    void loadPreviews()
  },
  { immediate: true },
)

function creatorForFavcat(cat: number): CreatorItem | null {
  return previewMap.value[`favcat_${cat}`] || null
}

function favcatTitle(cat: number): string {
  const c = creatorForFavcat(cat)
  const name = String(c?.favcat_name || c?.display_name || '').trim()
  return name || `收藏夹 ${cat}`
}

function isFavcatSelected(cat: number): boolean {
  return selectedSet.value.has(cat)
}

function toggleFavcat(cat: number) {
  const set = new Set<number>(selectedSet.value)
  const enabling = !set.has(cat)
  if (enabling) set.add(cat)
  else set.delete(cat)
  const autoRefs: PluginTargetRef[] | undefined = enabling
    ? [{ kind: 'collection', value: String(cat), label: favcatTitle(cat) }]
    : undefined
  emit('updateField', fieldKey.value, Array.from(set).sort((a, b) => a - b), props.section.id, autoRefs)
}

function setAllFavcats(mode: 'all' | 'invert' | 'none') {
  if (mode === 'all') {
    emit('updateField', fieldKey.value, [...FAVCATS], props.section.id)
    return
  }
  if (mode === 'none') {
    emit('updateField', fieldKey.value, [], props.section.id)
    return
  }
  const next = FAVCATS.filter((c) => !selectedSet.value.has(c))
  emit('updateField', fieldKey.value, next, props.section.id)
}
</script>

<template>
  <section class="favcat-section">
    <div class="favcat-toolbar">
      <div class="toolbar-left">
        <span v-if="saveState === 'saving'" class="save-pill saving">保存中...</span>
        <span v-else-if="saveState === 'saved'" class="save-pill saved">
          <span class="save-ico" v-html="ICONS.check"></span>已保存
        </span>
      </div>
      <div class="toolbar-actions">
        <AutoCrawlTogglePill :plugin="plugin" />
        <button type="button" class="mini-btn" @click="setAllFavcats('all')">全选</button>
        <button type="button" class="mini-btn" @click="setAllFavcats('invert')">反选</button>
        <button type="button" class="mini-btn" @click="setAllFavcats('none')">清空</button>
      </div>
    </div>

    <div class="rows-surface">
      <TargetGalleryRow
        v-for="cat in FAVCATS"
        :key="cat"
        :source="source"
        :title="favcatTitle(cat)"
        :badge-text="`#${cat}`"
        :creator="creatorForFavcat(cat)"
        :selectable="true"
        :selected="isFavcatSelected(cat)"
        :thumb-height="68"
        empty-hint="暂无本地图集"
        @row-click="toggleFavcat(cat)"
        @open-creator="(c) => emit('selectCreator', c.id, c.source)"
      >
        <template #leading>
          <span class="fav-checkbox" :class="{ checked: isFavcatSelected(cat) }" aria-hidden="true">
            <span v-if="isFavcatSelected(cat)" class="fav-check-ico" v-html="ICONS.check"></span>
          </span>
        </template>

        <template #actions>
          <SingleCrawlActionBtn
            :plugin="plugin"
            :target-ref="{
              kind: 'collection',
              value: String(cat),
              label: favcatTitle(cat),
            }"
            :match-values="[`favcat_${cat}`, String(cat)]"
            @notify="emit('notify', $event)"
          />
          <button
            v-if="creatorForFavcat(cat)"
            type="button"
            class="open-btn"
            data-tip="打开收藏夹"
            @click.stop="emit('selectCreator', creatorForFavcat(cat)!.id, creatorForFavcat(cat)!.source)"
          >
            <span class="open-ico" v-html="ICONS.folder"></span>
          </button>
        </template>
      </TargetGalleryRow>
    </div>
  </section>
</template>

<style scoped>
.favcat-section {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.favcat-toolbar {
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
}

.toolbar-actions {
  display: flex;
  align-items: center;
  gap: 6px;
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

.fav-checkbox {
  width: 17px;
  height: 17px;
  border-radius: 5px;
  border: 1.5px solid var(--border-strong);
  background: var(--bg-input);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  transition: background 0.14s ease, border-color 0.14s ease;
}
.fav-checkbox.checked {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--text-on-accent);
}
.fav-check-ico {
  display: inline-flex;
  width: 11px;
  height: 11px;
}
.fav-check-ico :deep(svg) {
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
.mini-btn:hover {
  background: var(--bg-hover);
  border-color: var(--border-strong);
  color: var(--text-primary);
}
</style>
