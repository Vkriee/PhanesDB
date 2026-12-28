<!-- @role: 通用 Schema 驱动的插件只读动作预演卡片（支持快选、取消、树形对比、结果缓存与内存持久化） -->
<script setup lang="ts">
import { computed } from 'vue'
import { getNested } from '../../composables/usePluginConfig'
import type { PluginSchemaSection } from '../../types'
import {
  cancelPluginPreview,
  getPluginPreviewSlot,
  savePluginPreviewCache,
  startPluginPreview,
} from '../../utils/pluginPreviewStore'

interface RelatedDroppedItem {
  dropped_id: string
  dropped_title: string
  origin: 'llm' | 'rule'
  reason: string
}

const props = defineProps<{
  pluginId: string
  section: PluginSchemaSection
  config: Record<string, any>
}>()

const emit = defineEmits<{
  (e: 'notify', text: string): void
}>()

const slotKey = computed(
  () => `${props.pluginId}::${props.section.id || props.section.action || 'preview'}`,
)
const slot = computed(() => getPluginPreviewSlot(slotKey.value))

const quickTargets = computed<string[]>(() => {
  const key = String(props.section.target_list_key || '').trim()
  if (!key) return []
  const raw = getNested(props.config, key)
  if (!Array.isArray(raw)) return []
  const out: string[] = []
  const seen = new Set<string>()
  for (const item of raw) {
    const s = String(item || '').trim()
    if (!s || seen.has(s)) continue
    seen.add(s)
    out.push(s)
  }
  return out
})

const canRun = computed(
  () => !slot.value.running && Boolean(slot.value.targetInput.trim()) && Boolean(props.section.action),
)

const canShowSaveButton = computed(() => {
  const res = slot.value.result
  return Boolean(
    props.section.save_action &&
      res &&
      !res.llm_error &&
      res.cache_payload &&
      res.cache_payload.cache_key,
  )
})

const isCurrentResultSaved = computed(() => {
  const key = slot.value.result?.cache_payload?.cache_key || ''
  return Boolean(key && slot.value.savedCacheKey === key)
})

const droppedByKeptId = computed<Map<string, RelatedDroppedItem[]>>(() => {
  const map = new Map<string, RelatedDroppedItem[]>()
  const res = slot.value.result
  if (!res) return map

  const pushItem = (keptId: string | null | undefined, entry: RelatedDroppedItem) => {
    const k = String(keptId || '').trim()
    if (!k) return
    let list = map.get(k)
    if (!list) {
      list = []
      map.set(k, list)
    }
    list.push(entry)
  }

  for (const item of res.items.llm_dropped) {
    if (item.kept_id) {
      pushItem(item.kept_id, {
        dropped_id: item.dropped_id,
        dropped_title: item.dropped_title,
        origin: 'llm',
        reason: item.reason,
      })
    }
  }
  for (const item of res.items.rule_dropped) {
    if (item.kept_id) {
      pushItem(item.kept_id, {
        dropped_id: item.dropped_id,
        dropped_title: item.dropped_title,
        origin: 'rule',
        reason: item.reason,
      })
    }
  }
  return map
})

function getRelatedDropped(keptId: string): RelatedDroppedItem[] {
  return droppedByKeptId.value.get(keptId) || []
}

function selectQuickTarget(name: string) {
  slot.value.targetInput = name
}

function cancelPreview() {
  cancelPluginPreview(slotKey.value)
}

async function runPreview() {
  const target = slot.value.targetInput.trim()
  const action = String(props.section.action || '').trim()
  if (!target || !action || slot.value.running) return
  await startPluginPreview(slotKey.value, {
    pluginId: props.pluginId,
    action,
    target,
    config: props.config || {},
    onNotify: (text) => emit('notify', text),
  })
}

async function saveCache() {
  const saveAction = String(props.section.save_action || '').trim()
  if (!saveAction) return
  await savePluginPreviewCache(slotKey.value, {
    pluginId: props.pluginId,
    saveAction,
    onNotify: (text) => emit('notify', text),
  })
}

function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return '0 ms'
  if (ms < 1000) return `${Math.round(ms)} ms`
  return `${(ms / 1000).toFixed(1)} s`
}

function formatTokens(n: number | undefined): string {
  const val = Number(n || 0)
  if (!Number.isFinite(val) || val <= 0) return '0'
  return val.toLocaleString('en-US')
}
</script>

<template>
  <section class="cfg-section preview-card">
    <header class="sec-head-row">
      <div class="sec-head-left">
        <span class="sec-label" :data-tip="section.description || undefined">{{ section.title || '只读预演测试' }}</span>
        <span v-if="section.description" class="sec-meta info-detail-only">{{ section.description }}</span>
      </div>
      <button
        v-if="slot.result"
        type="button"
        class="collapse-btn"
        @click="slot.collapsed = !slot.collapsed"
      >
        {{ slot.collapsed ? '展开结果' : '收起结果' }}
      </button>
    </header>

    <div class="preview-surface">
      <!-- 输入与触发栏 -->
      <div class="preview-input-row">
        <input
          v-model="slot.targetInput"
          type="text"
          class="preview-input selectable-text"
          :placeholder="section.input_placeholder || '输入预演目标'"
          :disabled="slot.running"
          @keydown.enter.prevent="runPreview"
        />
        <button
          v-if="slot.running"
          type="button"
          class="preview-btn cancel"
          @click="cancelPreview"
        >
          取消
        </button>
        <button
          type="button"
          class="preview-btn primary"
          :disabled="!canRun"
          @click="runPreview"
        >
          {{ slot.running ? '预演中...' : section.run_button_label || '开始预演' }}
        </button>
      </div>

      <!-- 已有目标快选芯片 -->
      <div v-if="quickTargets.length > 0" class="quick-chips">
        <span class="quick-label">快速选择：</span>
        <button
          v-for="name in quickTargets"
          :key="name"
          type="button"
          class="quick-chip"
          :class="{ active: slot.targetInput.trim() === name }"
          :disabled="slot.running"
          @click="selectQuickTarget(name)"
        >
          {{ name }}
        </button>
      </div>

      <!-- 请求级错误横幅 -->
      <div v-if="slot.requestError" class="preview-banner error selectable-text">
        <strong>预演失败：</strong>{{ slot.requestError }}
      </div>

      <!-- 预演结果区 -->
      <div v-if="slot.result && !slot.collapsed" class="preview-result">
        <!-- LLM 报错横幅（仍展示下方规则初筛结果） -->
        <div v-if="slot.result.llm_error" class="preview-banner warn selectable-text">
          <strong>AI 筛选失败（以下仅展示基础规则筛选结果）：</strong>{{ slot.result.llm_error }}
        </div>

        <!-- 统计摘要条 -->
        <div class="summary-bar">
          <span class="stat-pill">目标：<strong>{{ slot.result.target }}</strong></span>
          <span class="stat-pill">检索 <strong>{{ slot.result.summary.raw_count }}</strong></span>
          <span v-if="slot.result.summary.filtered_count > 0" class="stat-pill">
            过滤非目标 <strong>{{ slot.result.summary.filtered_count }}</strong>
          </span>
          <span class="stat-pill">规则去重 <strong>{{ slot.result.summary.rule_dropped_count }}</strong></span>
          <span class="stat-pill accent">AI 去重 <strong>{{ slot.result.summary.llm_dropped_count }}</strong></span>
          <span
            v-if="slot.result.summary.custom_excluded_count > 0"
            class="stat-pill custom"
          >
            自定义排除 <strong>{{ slot.result.summary.custom_excluded_count }}</strong>
          </span>
          <span class="stat-pill">本地参考 <strong>{{ slot.result.summary.local_ref_count }}</strong></span>
          <span class="stat-pill keep">最终保留 <strong>{{ slot.result.summary.kept_count }}</strong></span>
          <span v-if="slot.result.summary.model_used" class="stat-pill muted">
            模型 {{ slot.result.summary.model_used }}
          </span>
          <span
            v-if="(slot.result.summary.llm_attempts || 0) > 1"
            class="stat-pill custom"
            title="首次 AI 结果未通过防误删检查，已自动重新判断"
          >
            重试 <strong>{{ (slot.result.summary.llm_attempts || 1) - 1 }}</strong> 次
          </span>
          <span
            v-if="slot.result.summary.llm_usage && slot.result.summary.llm_usage.prompt_tokens > 0"
            class="stat-pill muted"
          >
            输入 <strong>{{ formatTokens(slot.result.summary.llm_usage.prompt_tokens) }}</strong>
          </span>
          <span
            v-if="slot.result.summary.llm_usage && slot.result.summary.llm_usage.reasoning_tokens > 0"
            class="stat-pill muted"
          >
            思考 <strong>{{ formatTokens(slot.result.summary.llm_usage.reasoning_tokens) }}</strong>
          </span>
          <span
            v-if="slot.result.summary.llm_usage && slot.result.summary.llm_usage.completion_tokens > 0"
            class="stat-pill muted"
          >
            输出 <strong>{{ formatTokens(slot.result.summary.llm_usage.completion_tokens) }}</strong>
          </span>
          <span class="stat-pill muted">耗时 {{ formatDuration(slot.result.summary.elapsed_ms) }}</span>
        </div>

        <!-- 分类对比标签页与缓存保存按钮 -->
        <div class="result-tabs-row">
          <div class="result-tabs" role="tablist">
            <button
              type="button"
              class="result-tab"
              :class="{ active: slot.activeTab === 'llm_dropped' }"
              @click="slot.activeTab = 'llm_dropped'"
            >
              AI 筛除 ({{ slot.result.items.llm_dropped.length }})
            </button>
            <button
              type="button"
              class="result-tab"
              :class="{ active: slot.activeTab === 'rule_dropped' }"
              @click="slot.activeTab = 'rule_dropped'"
            >
              规则筛除 ({{ slot.result.items.rule_dropped.length }})
            </button>
            <button
              type="button"
              class="result-tab"
              :class="{ active: slot.activeTab === 'kept' }"
              @click="slot.activeTab = 'kept'"
            >
              最终保留 ({{ slot.result.items.kept.length }})
            </button>
            <button
              type="button"
              class="result-tab"
              :class="{ active: slot.activeTab === 'local_references' }"
              @click="slot.activeTab = 'local_references'"
            >
              本地库参考 ({{ slot.result.items.local_references.length }})
            </button>
          </div>
          <button
            v-if="canShowSaveButton"
            type="button"
            class="save-cache-btn"
            :class="{ saved: isCurrentResultSaved }"
            :disabled="slot.savingCache || isCurrentResultSaved"
            @click="saveCache"
          >
            {{
              slot.savingCache
                ? '保存中...'
                : isCurrentResultSaved
                  ? '已保存至缓存'
                  : section.save_button_label || '保存至缓存'
            }}
          </button>
        </div>

        <!-- 1. LLM 丢弃明细 -->
        <div v-if="slot.activeTab === 'llm_dropped'" class="result-list">
          <div v-if="slot.result.items.llm_dropped.length === 0" class="empty-tip">
            {{
              slot.result.summary.llm_enabled
                ? '本次 AI 未额外筛除任何条目'
                : '当前未开启 AI 智能去重（仅使用了基础规则筛选）'
            }}
          </div>
          <div
            v-for="item in slot.result.items.llm_dropped"
            :key="item.dropped_id"
            class="result-row selectable-text"
            :class="{ 'is-custom': item.drop_type === 'custom_exclusion' }"
          >
            <div class="row-main">
              <span class="item-id">#{{ item.dropped_id }}</span>
              <span class="item-title">{{ item.dropped_title }}</span>
              <span
                v-if="item.drop_type === 'custom_exclusion'"
                class="item-badge custom"
              >
                自定义排除
              </span>
              <span
                v-if="item.kept_is_local_only"
                class="item-badge local"
              >
                命中本地库
              </span>
            </div>
            <div v-if="item.kept_id" class="row-sub">
              保留替代：#{{ item.kept_id }}「{{ item.kept_title }}」
            </div>
            <div v-if="item.reason" class="row-reason">理由：{{ item.reason }}</div>
          </div>
        </div>

        <!-- 2. 规则初筛丢弃明细 -->
        <div v-else-if="slot.activeTab === 'rule_dropped'" class="result-list">
          <div v-if="slot.result.items.rule_dropped.length === 0" class="empty-tip">
            基础规则筛选未筛除任何条目
          </div>
          <div
            v-for="item in slot.result.items.rule_dropped"
            :key="item.dropped_id"
            class="result-row selectable-text"
          >
            <div class="row-main">
              <span class="item-id">#{{ item.dropped_id }}</span>
              <span class="item-title">{{ item.dropped_title }}</span>
            </div>
            <div class="row-sub">
              保留替代：#{{ item.kept_id }}「{{ item.kept_title }}」
            </div>
            <div v-if="item.reason" class="row-reason">{{ item.reason }}</div>
          </div>
        </div>

        <!-- 3. 最终保留列表（树形挂载因该保留项而被丢弃的其他本子） -->
        <div v-else-if="slot.activeTab === 'kept'" class="result-list">
          <div v-if="slot.result.items.kept.length === 0" class="empty-tip">
            无保留条目
          </div>
          <div
            v-for="item in slot.result.items.kept"
            :key="item.id"
            class="result-row selectable-text"
          >
            <div class="row-main">
              <span class="item-id">#{{ item.id }}</span>
              <span class="item-title">{{ item.title }}</span>
              <span v-if="item.owned" class="item-badge owned">本地已有</span>
            </div>
            <div v-if="item.tags && item.tags.length > 0" class="row-tags">
              <span v-for="t in item.tags" :key="t" class="tag-mini">{{ t }}</span>
            </div>
            <div v-if="getRelatedDropped(item.id).length > 0" class="kept-dropped-tree">
              <div
                v-for="dropped in getRelatedDropped(item.id)"
                :key="dropped.dropped_id"
                class="tree-branch"
                :title="dropped.reason || ''"
              >
                <span class="tree-dropped-id">#{{ dropped.dropped_id }}</span>
                <span class="tree-dropped-title">{{ dropped.dropped_title }}</span>
                <span class="tree-origin-badge" :class="dropped.origin">
                  {{ dropped.origin === 'llm' ? 'AI 筛除' : '规则筛除' }}
                </span>
              </div>
            </div>
          </div>
        </div>

        <!-- 4. 本地库只读参考 -->
        <div v-else class="result-list">
          <div v-if="slot.result.items.local_references.length === 0" class="empty-tip">
            未在本地库中找到未上榜的同作者历史作品
          </div>
          <div
            v-for="item in slot.result.items.local_references"
            :key="item.id"
            class="result-row selectable-text"
          >
            <div class="row-main">
              <span class="item-id">#{{ item.id }}</span>
              <span class="item-title">{{ item.title }}</span>
              <span class="item-badge local">本地参考</span>
            </div>
            <div v-if="item.tags && item.tags.length > 0" class="row-tags">
              <span v-for="t in item.tags" :key="t" class="tag-mini">{{ t }}</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.preview-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.sec-head-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 0 2px;
}

.sec-head-left {
  display: flex;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
  flex-wrap: wrap;
}

.sec-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.sec-meta {
  font-size: 12px;
  color: var(--text-muted);
}

.collapse-btn {
  border: 1px solid var(--border-subtle);
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  padding: 3px 10px;
  border-radius: 6px;
  cursor: pointer;
}

.collapse-btn:hover {
  color: var(--text-primary);
  background: var(--bg-hover);
}

.preview-surface {
  background: var(--bg-surface);
  border: 1px solid var(--border-subtle);
  border-radius: 10px;
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.preview-input-row {
  display: flex;
  align-items: center;
  gap: 8px;
}

.preview-input {
  flex: 1;
  min-width: 0;
  height: 34px;
  padding: 0 12px;
  border-radius: 7px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-primary);
  font-size: 13px;
  outline: none;
}

.preview-input:focus {
  border-color: var(--accent);
}

.preview-btn {
  height: 34px;
  padding: 0 14px;
  border-radius: 7px;
  border: 1px solid transparent;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: opacity 0.15s ease, background 0.15s ease;
}

.preview-btn.primary {
  background: var(--accent);
  color: var(--text-on-accent);
}

.preview-btn.primary:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.preview-btn.cancel {
  background: var(--bg-elevated);
  border-color: var(--border-subtle);
  color: var(--text-primary);
}

.quick-chips {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.quick-label {
  font-size: 12px;
  color: var(--text-muted);
}

.quick-chip {
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle);
  color: var(--text-secondary);
  font-size: 12px;
  padding: 3px 10px;
  border-radius: 999px;
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}

.quick-chip:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.quick-chip.active {
  border-color: var(--accent);
  background: var(--accent-soft);
  color: var(--text-primary);
}

.preview-banner {
  padding: 10px 12px;
  border-radius: 8px;
  font-size: 12.5px;
  line-height: 1.5;
  word-break: break-word;
}

.preview-banner.error {
  background: var(--status-danger-bg);
  border: 1px solid var(--status-danger-border);
  color: var(--status-danger);
}

.preview-banner.warn {
  background: var(--status-warning-bg);
  border: 1px solid var(--status-warning-border);
  color: var(--status-warning);
}

.preview-result {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding-top: 4px;
  border-top: 1px solid var(--border-subtle);
}

.summary-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.stat-pill {
  font-size: 12px;
  padding: 3px 9px;
  border-radius: 6px;
  background: var(--bg-surface-subtle);
  color: var(--text-secondary);
}

.stat-pill strong {
  color: var(--text-primary);
  font-weight: 600;
}

.stat-pill.accent {
  background: var(--accent-soft);
  color: var(--accent);
}

.stat-pill.custom {
  background: var(--status-warning-bg);
  color: var(--status-warning);
}

.stat-pill.keep {
  background: var(--status-success-bg);
  color: var(--status-success);
}

.stat-pill.muted {
  color: var(--text-muted);
}

.result-tabs-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}

.result-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.save-cache-btn {
  border: 1px solid var(--accent);
  background: var(--accent-soft);
  color: var(--text-primary);
  font-size: 12px;
  font-weight: 500;
  padding: 5px 12px;
  border-radius: 7px;
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease, opacity 0.15s ease;
}

.save-cache-btn:hover:not(:disabled) {
  background: var(--accent);
  color: var(--text-on-accent);
}

.save-cache-btn.saved {
  border-color: var(--status-success-border);
  background: var(--status-success-bg);
  color: var(--status-success);
  cursor: default;
}

.save-cache-btn:disabled:not(.saved) {
  opacity: 0.6;
  cursor: not-allowed;
}

.result-tab {
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle);
  color: var(--text-secondary);
  font-size: 12px;
  padding: 5px 11px;
  border-radius: 7px;
  cursor: pointer;
}

.result-tab:hover {
  color: var(--text-primary);
  background: var(--bg-hover);
}

.result-tab.active {
  border-color: var(--accent);
  background: var(--accent-soft);
  color: var(--text-primary);
  font-weight: 500;
}

.result-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 720px;
  overflow-y: auto;
  padding-right: 2px;
}

.empty-tip {
  font-size: 12.5px;
  color: var(--text-muted);
  padding: 14px 8px;
  text-align: center;
}

.result-row {
  padding: 9px 11px;
  border-radius: 7px;
  background: var(--bg-card);
  border: 1px solid var(--border-subtle);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.result-row.is-custom {
  border-color: var(--status-warning-border);
  background: var(--status-warning-bg);
}

.row-main {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 13px;
}

.item-id {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  color: var(--accent);
}

.item-title {
  color: var(--text-primary);
  font-weight: 500;
  word-break: break-word;
}

.item-badge {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  font-weight: 500;
}

.item-badge.custom {
  background: var(--status-warning-bg);
  color: var(--status-warning);
  border: 1px solid var(--status-warning-border);
}

.item-badge.local {
  background: var(--status-purple-bg);
  color: var(--status-purple);
  border: 1px solid var(--status-purple-border);
}

.item-badge.owned {
  background: var(--status-success-bg);
  color: var(--status-success);
  border: 1px solid var(--status-success-border);
}

.kept-dropped-tree {
  position: relative;
  margin-top: 6px;
  margin-left: 8px;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.tree-branch {
  position: relative;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  padding: 4px 8px;
  border-radius: 6px;
  background: var(--bg-surface-subtle);
  font-size: 12px;
  line-height: 1.45;
}

.tree-branch::before {
  content: '';
  position: absolute;
  left: -14px;
  top: -6px;
  bottom: -6px;
  width: 1px;
  background: var(--border-strong, var(--border-subtle));
}

.tree-branch:first-child::before {
  top: -6px;
}

.tree-branch:last-child::before {
  bottom: auto;
  height: 19px;
}

.tree-branch::after {
  content: '';
  position: absolute;
  left: -14px;
  top: 13px;
  width: 14px;
  height: 1px;
  background: var(--border-strong, var(--border-subtle));
}

.tree-dropped-id {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11.5px;
  color: var(--text-muted);
}

.tree-dropped-title {
  color: var(--text-secondary);
  word-break: break-word;
}

.tree-origin-badge {
  font-size: 10.5px;
  padding: 1px 6px;
  border-radius: 999px;
  margin-left: auto;
  flex-shrink: 0;
}

.tree-origin-badge.llm {
  background: var(--accent-soft);
  color: var(--accent);
}

.tree-origin-badge.rule {
  background: var(--bg-hover);
  color: var(--text-muted);
}

.row-sub {
  font-size: 12px;
  color: var(--text-secondary);
}

.row-reason {
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.45;
}

.row-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 2px;
}

.tag-mini {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--bg-hover);
  color: var(--text-muted);
}
</style>
