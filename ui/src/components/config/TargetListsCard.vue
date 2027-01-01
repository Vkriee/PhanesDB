<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { api } from '../../api'
import { ICONS } from '../../icons'
import { buildPatch, getNested, type SaveState } from '../../composables/usePluginConfig'
import type {
  CreatorItem,
  PluginItem,
  PluginSchemaSection,
  PluginTargetItemFilter,
  PluginTargetItemPrompt,
  PluginTargetRef,
} from '../../types'
import { getPluginManifest, isLocalFolderSource } from '../../utils/pluginRegistry'
import { requestRemoveTargetWithFolderOption } from '../../composables/useFolderDelete'
import { formatTargetDisplay, normalizeTargetKey } from '../../utils/targetExtractor'
import AutoCrawlTogglePill from './AutoCrawlTogglePill.vue'
import SingleCrawlActionBtn from './SingleCrawlActionBtn.vue'
import TargetGalleryRow from './TargetGalleryRow.vue'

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
  (e: 'save', patch: Record<string, any>, sectionId: string, successMsg?: string,
    autoCrawlRefs?: PluginTargetRef[]): void
  (e: 'notify', text: string): void
  (e: 'selectCreator', creatorId: number, source: string): void
}>()

const addInput = ref('')
const resolving = ref(false)
const previewMap = ref<Record<string, CreatorItem>>({})
let previewReqSeq = 0
let resolveReqSeq = 0

const primaryList = computed(() => (props.section.lists && props.section.lists[0]) || null)

const targetKey = computed(() => primaryList.value?.key || '')

const targets = computed<string[]>(() => {
  if (!targetKey.value) return []
  const raw = getNested(props.config, targetKey.value)
  if (!Array.isArray(raw)) return []
  return raw.map((x: any) => String(x).trim()).filter(Boolean)
})

const targetUi = computed(() => {
  const base = getPluginManifest(props.pluginId)?.target_ui || {}
  const list = primaryList.value
  return { id_prefix: list?.id_prefix !== undefined ? list.id_prefix : base.id_prefix,
    case_insensitive: list?.case_insensitive !== undefined ? list.case_insensitive : base.case_insensitive,
    compact_long_id: list?.compact_long_id !== undefined ? list.compact_long_id : base.compact_long_id,
    preview_limit: base.preview_limit, thumb_height: base.thumb_height }
})

const showPreviews = computed(() => primaryList.value?.show_previews !== false)
const itemLabel = computed(() => String(primaryList.value?.item_label || '目标').trim() || '目标')
const emptyText = computed(() => String(primaryList.value?.empty_text || '暂无目标画师').trim() || '暂无目标画师')

const itemFilter = computed<PluginTargetItemFilter | null>(() => {
  const f = primaryList.value?.item_filter
  if (!f || !f.key || !Array.isArray(f.options) || f.options.length === 0) return null
  return f
})

const itemPrompt = computed<PluginTargetItemPrompt | null>(() => {
  const p = primaryList.value?.item_prompt
  if (!p || !String(p.key || '').trim()) return null
  return p
})

const promptDrafts = ref<Record<string, string>>({})
const focusedPromptKey = ref('')
const activePromptSaveKey = ref('')

function itemKey(target: string): string {
  return normalizeTargetKey(target, Boolean(targetUi.value.case_insensitive))
}

function getConfigMap(keyPath: string): Record<string, any> {
  if (!keyPath) return {}
  const raw = getNested(props.config, keyPath)
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {}
  return raw as Record<string, any>
}

function getCurrentFilterMap(): Record<string, any> {
  return itemFilter.value ? getConfigMap(itemFilter.value.key) : {}
}

function getCurrentPromptMap(): Record<string, any> {
  return itemPrompt.value ? getConfigMap(itemPrompt.value.key) : {}
}

function findEntryKey(map: Record<string, any>, target: string): string | null {
  const normKey = itemKey(target)
  if (normKey && Object.prototype.hasOwnProperty.call(map, normKey)) return normKey
  if (target && Object.prototype.hasOwnProperty.call(map, target)) return target
  if (targetUi.value.case_insensitive && normKey) {
    const found = Object.keys(map).find((k) => k.toLowerCase() === normKey)
    if (found !== undefined) return found
  }
  return null
}

function getItemFilterValue(target: string): string {
  const filter = itemFilter.value
  if (!filter) return ''
  const map = getCurrentFilterMap()
  const entryKey = findEntryKey(map, target)
  const rawVal = entryKey !== null ? map[entryKey] : undefined
  const candidate = typeof rawVal === 'string' ? rawVal.trim() : ''
  if (filter.options.some((opt) => opt.value === candidate)) {
    return candidate
  }
  return filter.default
}

function getStoredPromptValue(target: string): string {
  const promptCfg = itemPrompt.value
  if (!promptCfg) return ''
  const map = getCurrentPromptMap()
  const entryKey = findEntryKey(map, target)
  const rawVal = entryKey !== null ? map[entryKey] : undefined
  return typeof rawVal === 'string' ? rawVal.trim() : ''
}

function getPromptDraft(target: string): string {
  const key = itemKey(target)
  if (Object.prototype.hasOwnProperty.call(promptDrafts.value, key)) {
    return promptDrafts.value[key]
  }
  return getStoredPromptValue(target)
}

function onPromptFocus(target: string) {
  const key = itemKey(target)
  focusedPromptKey.value = key
  if (!Object.prototype.hasOwnProperty.call(promptDrafts.value, key)) {
    promptDrafts.value[key] = getStoredPromptValue(target)
  }
}

function onPromptInput(target: string, val: string) {
  const key = itemKey(target)
  promptDrafts.value[key] = val
}

function onPromptEnter(ev: Event) {
  const el = ev.target as HTMLInputElement | null
  el?.blur()
}

function commitPrompt(target: string) {
  const promptCfg = itemPrompt.value
  const key = itemKey(target)
  if (focusedPromptKey.value === key) {
    focusedPromptKey.value = ''
  }
  if (!promptCfg || !key) return

  const maxLen = Math.max(1, Number(promptCfg.max_length || 2000))
  const raw = Object.prototype.hasOwnProperty.call(promptDrafts.value, key)
    ? promptDrafts.value[key]
    : getStoredPromptValue(target)
  const nextVal = raw.trim().slice(0, maxLen)
  const storedVal = getStoredPromptValue(target)
  if (nextVal === storedVal) {
    delete promptDrafts.value[key]
    return
  }

  const currentMap = getCurrentPromptMap()
  const existingKey = findEntryKey(currentMap, target)
  const patchMap: Record<string, string> = { [key]: nextVal }
  if (existingKey && existingKey !== key) {
    patchMap[existingKey] = ''
  }
  promptDrafts.value[key] = nextVal
  activePromptSaveKey.value = key
  const label = itemDisplay(target, false)
  const fieldLabel = String(promptCfg.label || '偏好').trim() || '偏好'
  const msg = nextVal ? `已更新 ${label} 的${fieldLabel}` : `已清空 ${label} 的${fieldLabel}`
  emit('save', buildPatch(promptCfg.key, patchMap), props.section.id, msg)
}

function promptRowStatus(target: string): 'saving' | 'saved' | 'error' | '' {
  const key = itemKey(target)
  if (!key || activePromptSaveKey.value !== key) return ''
  if (props.saveState === 'saving' || props.saveState === 'saved' || props.saveState === 'error') {
    return props.saveState
  }
  return ''
}

watch(
  () => (itemPrompt.value ? getNested(props.config, itemPrompt.value.key) : null),
  () => {
    for (const k of Object.keys(promptDrafts.value)) {
      if (k !== focusedPromptKey.value) {
        delete promptDrafts.value[k]
      }
    }
  },
  { deep: true },
)

watch(
  () => props.saveState,
  (state) => {
    if (state === 'idle' || !state) {
      activePromptSaveKey.value = ''
    }
  },
)

function mergePatches(base: Record<string, any>, extra: Record<string, any>): Record<string, any> {
  const out: Record<string, any> = { ...base }
  for (const [k, v] of Object.entries(extra)) {
    const cur = out[k]
    if (cur && typeof cur === 'object' && !Array.isArray(cur) && v && typeof v === 'object' && !Array.isArray(v)) {
      out[k] = mergePatches(cur, v)
    } else {
      out[k] = v
    }
  }
  return out
}

function setItemFilterValue(target: string, value: string) {
  const filter = itemFilter.value
  if (!filter) return
  const key = itemKey(target)
  if (!key) return
  if (!filter.options.some((opt) => opt.value === value)) return
  if (getItemFilterValue(target) === value) return

  const currentMap = getCurrentFilterMap()
  const existingKey = findEntryKey(currentMap, target)
  // 显式写入 value（即使等于 filter.default），避免后端 _deep_merge 保留旧键值
  const nextMap: Record<string, any> = { ...currentMap, [key]: value }
  if (existingKey && existingKey !== key) {
    nextMap[existingKey] = value
  }
  const optLabel = filter.options.find((opt) => opt.value === value)?.label || value
  const label = itemDisplay(target, false)
  emit('save', buildPatch(filter.key, nextMap), props.section.id, `${label} 设为${optLabel}`)
}

function itemDisplay(target: string, includePrefix = true): string {
  return formatTargetDisplay(target, props.pluginId, { includePrefix, idPrefix: targetUi.value.id_prefix ?? '',
    compactLongId: Boolean(targetUi.value.compact_long_id) })
}

const previewLimit = computed(() => {
  const n = Number(targetUi.value?.preview_limit)
  return Number.isFinite(n) && n >= 1 ? Math.min(12, Math.floor(n)) : 8
})

const thumbHeight = computed(() => {
  const n = Number(targetUi.value?.thumb_height)
  return Number.isFinite(n) && n >= 48 ? Math.floor(n) : 68
})

async function loadPreviews() {
  const current = targets.value
  const seq = ++previewReqSeq
  if (!showPreviews.value || !current.length) {
    previewMap.value = {}
    return
  }
  try {
    const res = await api.pluginTargetPreviews(props.pluginId, { targets: current, preview_limit: previewLimit.value })
    if (seq !== previewReqSeq) return
    previewMap.value = res.items || {}
  } catch {
    // 预览加载失败不影响名单管理
  }
}

watch(
  () => `${props.pluginId}|${targetKey.value}|${showPreviews.value}|${previewLimit.value}|${targets.value.join('\n')}|${props.refreshTick ?? 0}`,
  () => {
    void loadPreviews()
  },
  { immediate: true },
)

function creatorForTarget(target: string): CreatorItem | null {
  if (!showPreviews.value) return null
  const key = itemKey(target)
  return previewMap.value[key] || previewMap.value[key.toLowerCase()] || null
}

function sameDisplayAsTarget(disp: string, target: string): boolean {
  if (!disp) return true
  if (targetUi.value?.case_insensitive) {
    return disp.toLowerCase() === target.toLowerCase()
  }
  return disp === target
}

function rowTitle(target: string): string {
  const c = creatorForTarget(target)
  const disp = String(c?.display_name || '').trim()
  const effectiveTarget = String(c?.handle || target).trim() || target
  if (disp && !sameDisplayAsTarget(disp, effectiveTarget) && !sameDisplayAsTarget(disp, target)) {
    return disp
  }
  return itemDisplay(effectiveTarget, true)
}

function rowSubtitle(target: string): string {
  const c = creatorForTarget(target)
  const disp = String(c?.display_name || '').trim()
  const effectiveTarget = String(c?.handle || target).trim() || target
  if (disp && !sameDisplayAsTarget(disp, effectiveTarget) && !sameDisplayAsTarget(disp, target)) {
    return itemDisplay(effectiveTarget, true)
  }
  return ''
}

watch(
  () => props.pluginId,
  () => {
    resolveReqSeq += 1
    resolving.value = false
  },
)

onBeforeUnmount(() => {
  resolveReqSeq += 1
  previewReqSeq += 1
})

async function addTargets() {
  if (!targetKey.value || resolving.value || props.saveState === 'saving') return
  const raw = addInput.value.trim()
  if (!raw) return

  const seq = ++resolveReqSeq
  const targetPid = props.pluginId
  resolving.value = true
  let extracted: string[] = []
  let failedMsgs: string[] = []

  try {
    const res = await api.resolvePluginTargets(targetPid, raw, targetKey.value)
    if (seq !== resolveReqSeq || props.pluginId !== targetPid) return
    extracted = Array.isArray(res.targets) ? res.targets.map((x) => String(x).trim()).filter(Boolean) : []
    failedMsgs = (res.failed || []).map((f) => f.message || '目标解析失败')
  } catch (err: any) {
    if (seq !== resolveReqSeq || props.pluginId !== targetPid) return
    emit('notify', `目标解析失败：${err?.message || '网络异常'}`)
    return
  } finally {
    if (seq === resolveReqSeq) {
      resolving.value = false
    }
  }

  if (extracted.length === 0) {
    emit('notify', failedMsgs[0] || '未识别到有效的目标输入')
    return
  }

  const existingKeys = new Set(targets.value.map((t) => itemKey(t)))
  const added: string[] = []
  for (const item of extracted) {
    const k = itemKey(item)
    if (!k || existingKeys.has(k)) continue
    existingKeys.add(k)
    added.push(item)
  }

  if (added.length === 0) {
    const label = itemDisplay(extracted[0], false)
    emit('notify', extracted.length === 1 ? `${label} 已在列表中` : `输入的${itemLabel.value}均已在列表中`)
    addInput.value = ''
    return
  }

  const next = [...added, ...targets.value]
  addInput.value = ''
  const addedLabel = itemDisplay(added[0], false)
  const baseMsg = added.length === 1 ? `已添加 ${addedLabel}` : `已添加 ${added.length} 项${itemLabel.value}`
  const msg = failedMsgs.length > 0 ? `${baseMsg}（${failedMsgs.length} 条解析失败）` : baseMsg
  const autoRefs: PluginTargetRef[] = added.map((t) => ({ kind: 'config_target', field: targetKey.value, value: t,
    label: itemDisplay(t, false) }))
  emit('save', buildPatch(targetKey.value, next), props.section.id, msg, autoRefs)
}

function commitRemoveTarget(target: string) {
  if (!targetKey.value) return
  const keyToRemove = itemKey(target)
  const next = targets.value.filter((t) => itemKey(t) !== keyToRemove)
  const label = itemDisplay(target, false)
  let patch = buildPatch(targetKey.value, next)
  const filter = itemFilter.value
  if (filter) {
    const currentMap = getCurrentFilterMap()
    const existingKey = findEntryKey(currentMap, target)
    if (existingKey !== null) {
      const nextMap: Record<string, any> = { ...currentMap, [keyToRemove]: filter.default }
      if (existingKey !== keyToRemove) {
        nextMap[existingKey] = filter.default
      }
      patch = mergePatches(patch, buildPatch(filter.key, nextMap))
    }
  }
  const promptCfg = itemPrompt.value
  if (promptCfg) {
    const currentPromptMap = getCurrentPromptMap()
    const existingPromptKey = findEntryKey(currentPromptMap, target)
    if (existingPromptKey !== null) {
      const promptPatch: Record<string, string> = { [keyToRemove]: '' }
      if (existingPromptKey !== keyToRemove) {
        promptPatch[existingPromptKey] = ''
      }
      patch = mergePatches(patch, buildPatch(promptCfg.key, promptPatch))
    }
    delete promptDrafts.value[keyToRemove]
  }
  emit('save', patch, props.section.id, `已移除 ${label}`)
}

function removeTarget(target: string) {
  if (!targetKey.value) return
  const creator = creatorForTarget(target)
  const hasLocalFolder = Boolean(
    showPreviews.value &&
      creator &&
      creator.id > 0 &&
      !isLocalFolderSource(creator.source || props.source) &&
      (creator.work_count > 0 || Boolean(creator.folder_rel_path || creator.full_folder_path)),
  )
  if (!hasLocalFolder || !creator) {
    commitRemoveTarget(target)
    return
  }
  const removedFilter = itemFilter.value ? getItemFilterValue(target) : undefined
  requestRemoveTargetWithFolderOption(
    { source: creator.source || props.source, creatorId: creator.id, displayName: rowTitle(target),
      fullFolderPath: creator.full_folder_path || creator.folder_rel_path },
    () => commitRemoveTarget(target),
    {
      removedTargetPayload: {
        list_key: targetKey.value,
        target,
        ...(removedFilter !== undefined && itemFilter.value
          ? { filter_key: itemFilter.value.key, filter_value: removedFilter }
          : {}),
      },
      onDeleted: () => {
        void loadPreviews()
      },
    },
  )
}
</script>

<template>
  <section class="targets-section">
    <!-- 顶部添加画师输入条 -->
    <form class="add-bar" @submit.prevent="addTargets">
      <div class="add-input-wrap">
        <input v-model="addInput" type="text" class="add-input"
          :placeholder="primaryList?.placeholder || '输入画师账号或主页链接，回车添加'" autocomplete="off" spellcheck="false" />
        <span v-if="resolving" class="status-pill saving">解析中...</span>
        <span v-else-if="saveState === 'saving'" class="status-pill saving">保存中...</span>
        <span v-else-if="saveState === 'saved'" class="status-pill saved">
          <span class="save-ico" v-html="ICONS.check"></span>已保存
        </span>
      </div>
      <button type="submit" class="add-btn" :disabled="!addInput.trim() || saveState === 'saving' || resolving">
        <span class="add-ico" v-html="ICONS.plus"></span>
        <span>添加</span>
      </button>
      <AutoCrawlTogglePill :plugin="plugin" />
    </form>

    <!-- 等高图库式画师名单 -->
    <div v-if="targets.length > 0" class="rows-surface">
      <div v-for="target in targets" :key="itemKey(target)" class="target-entry">
        <TargetGalleryRow :source="source" :title="rowTitle(target)"
          :subtitle="rowSubtitle(target)" :creator="creatorForTarget(target)" :thumb-height="thumbHeight" empty-hint="待抓取"
          @open-creator="(c) => emit('selectCreator', c.id, c.source)">
          <template #actions>
            <div v-if="itemFilter" class="item-filter-group" @click.stop>
              <button v-for="opt in itemFilter.options" :key="opt.value" type="button" class="item-filter-btn"
                :class="{
                  active: getItemFilterValue(target) === opt.value,
                  custom:
                    getItemFilterValue(target) === opt.value &&
                    opt.value !== itemFilter.default,
                }"
                :aria-pressed="getItemFilterValue(target) === opt.value"
                @click.stop="setItemFilterValue(target, opt.value)">
                {{ opt.label }}
              </button>
            </div>
            <SingleCrawlActionBtn :plugin="plugin"
              :target-ref="{
                kind: 'config_target',
                field: targetKey,
                value: target,
                label: rowTitle(target),
              }"
              :match-values="[target, itemKey(target), creatorForTarget(target)?.handle, creatorForTarget(target)?.external_id]"
              @notify="emit('notify', $event)" />
            <button type="button" class="remove-btn" :data-tip="`移出列表`" @click="removeTarget(target)">
              <span class="remove-ico" v-html="ICONS.clear"></span>
            </button>
          </template>
        </TargetGalleryRow>

        <div v-if="itemPrompt" class="item-prompt-row" @click.stop>
          <span v-if="itemPrompt.label" class="item-prompt-label">{{ itemPrompt.label }}</span>
          <div class="item-prompt-input-wrap" :class="{ filled: Boolean(getPromptDraft(target).trim()) }">
            <input :value="getPromptDraft(target)" type="text" class="item-prompt-input"
              :placeholder="itemPrompt.placeholder || '留空则按默认规则处理'" :maxlength="itemPrompt.max_length || 2000"
              autocomplete="off" spellcheck="false"
              @focus="onPromptFocus(target)"
              @input="onPromptInput(target, ($event.target as HTMLInputElement).value)"
              @blur="commitPrompt(target)"
              @keydown.enter.prevent="onPromptEnter($event)" />
            <span v-if="promptRowStatus(target) === 'saving'" class="item-prompt-pill saving">保存中...</span>
            <span v-else-if="promptRowStatus(target) === 'saved'" class="item-prompt-pill saved">
              <span class="save-ico" v-html="ICONS.check"></span>已保存
            </span>
            <span v-else-if="promptRowStatus(target) === 'error'" class="item-prompt-pill error">保存失败</span>
          </div>
        </div>
      </div>
    </div>

    <div v-else class="empty-surface">
      <span>{{ emptyText }}</span>
    </div>
  </section>
</template>

<style scoped>
.targets-section { display: flex; flex-direction: column; gap: 10px; }

.add-bar { display: flex; align-items: center; gap: 8px; }

.add-input-wrap { flex: 1; min-width: 0; height: 36px; display: flex; align-items: center; gap: 8px; padding: 0 12px; border-radius: 9px;
  border: 1px solid var(--border-subtle); background: var(--bg-input); transition: border-color 0.14s ease, background-color 0.14s ease; }
.add-input-wrap:hover { border-color: var(--border-strong); }
.add-input-wrap:focus-within { border-color: var(--accent); }

.add-input { flex: 1; min-width: 0; height: 100%; border: none; background: transparent; color: var(--text-primary); font-size: 13px;
  outline: none; }
.add-input::placeholder { color: var(--text-muted); }

.status-pill { flex-shrink: 0; display: inline-flex; align-items: center; gap: 4px; font-size: 11px; padding: 1px 8px;
  border-radius: 999px; }
.status-pill.saving { color: var(--accent); background: var(--accent-soft); }
.status-pill.saved { color: var(--status-success); background: var(--status-success-bg); }
.save-ico { display: inline-flex; width: 11px; height: 11px; }

.add-btn { height: 36px; padding: 0 14px; border-radius: 9px; border: 1px solid var(--accent-border); background: var(--accent-soft);
  color: var(--accent); font-size: 12.5px; font-weight: 600; display: inline-flex; align-items: center; gap: 5px; cursor: pointer;
  flex-shrink: 0; transition: background 0.14s ease, border-color 0.14s ease, transform 0.1s ease, opacity 0.14s ease; }
.add-btn:hover:not(:disabled) { background: var(--accent-hover); border-color: var(--accent); }
.add-btn:active:not(:disabled) { transform: scale(0.97); }
.add-btn:disabled { opacity: 0.45; cursor: not-allowed; }
.add-ico { display: inline-flex; width: 12px; height: 12px; }

.rows-surface { border-radius: 10px; border: 1px solid var(--border-subtle); background: var(--bg-surface); overflow: hidden; }

.target-entry { border-bottom: 1px solid var(--border-subtle); }
.target-entry:last-child { border-bottom: none; }
.target-entry :deep(.tg-row) { border-bottom: none; }

.item-prompt-row { display: flex; align-items: center; gap: 8px; padding: 0 12px 9px 58px; }
.item-prompt-label { flex-shrink: 0; font-size: 11px; color: var(--text-muted); user-select: none; }
.item-prompt-input-wrap { flex: 1; min-width: 0; height: 28px; display: flex; align-items: center; gap: 6px; padding: 0 9px;
  border-radius: 7px; border: 1px solid var(--border-subtle); background: var(--bg-input);
  transition: border-color 0.14s ease, background-color 0.14s ease; }
.item-prompt-input-wrap:hover { border-color: var(--border-strong); }
.item-prompt-input-wrap:focus-within { border-color: var(--accent); }
.item-prompt-input-wrap.filled { border-color: color-mix(in srgb, var(--accent) 42%, var(--border-subtle)); }
.item-prompt-input { flex: 1; min-width: 0; height: 100%; border: none; background: transparent; color: var(--text-primary);
  font-size: 12px; outline: none; }
.item-prompt-input::placeholder { color: var(--text-muted); }
.item-prompt-pill { flex-shrink: 0; display: inline-flex; align-items: center; gap: 3px; font-size: 10.5px; line-height: 1;
  padding: 2px 6px; border-radius: 999px; }
.item-prompt-pill.saving { color: var(--accent); background: var(--accent-soft); }
.item-prompt-pill.saved { color: var(--status-success); background: var(--status-success-bg); }
.item-prompt-pill.error { color: var(--status-danger); background: var(--status-danger-bg); }

@media (max-width: 720px) {
  .item-prompt-row { padding-left: 12px; }
}

.empty-surface { border-radius: 10px; border: 1px dashed var(--border-subtle); background: var(--bg-surface); padding: 28px 16px;
  text-align: center; font-size: 12.5px; color: var(--text-muted); }

.item-filter-group { display: inline-flex; align-items: center; gap: 1px; padding: 2px; margin-right: 2px; border-radius: 7px;
  border: 1px solid var(--border-subtle); background: var(--dialog-seg-track-bg); flex-shrink: 0; }

.item-filter-btn { height: 22px; padding: 0 7px; border-radius: 5px; border: none; background: transparent; color: var(--text-muted);
  font-size: 11px; font-weight: 500; line-height: 1; white-space: nowrap; cursor: pointer;
  transition: background-color 0.14s ease, color 0.14s ease; }

.item-filter-btn:hover:not(.active) { background: var(--bg-hover); color: var(--text-primary); }

.item-filter-btn.active { background: var(--dialog-seg-active-bg); color: var(--text-primary); font-weight: 600; }

.item-filter-btn.active.custom { background: var(--accent-soft); color: var(--accent); }

.remove-btn { width: 28px; height: 28px; border-radius: 7px; border: 1px solid transparent; background: transparent;
  color: var(--text-muted); display: inline-flex; align-items: center; justify-content: center; cursor: pointer; opacity: 0.55;
  transition: opacity 0.14s ease, background 0.14s ease, border-color 0.14s ease, color 0.14s ease; }
:deep(.tg-row:hover) .remove-btn,
.remove-btn:focus-visible { opacity: 1; }
.remove-btn:hover { background: var(--status-danger-bg); border-color: var(--status-danger-border); color: var(--status-danger); }
.remove-ico { display: inline-flex; align-items: center; justify-content: center; }
</style>
