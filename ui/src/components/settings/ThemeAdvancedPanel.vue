<!-- @role: 设置页高级主题 Token 折叠覆写面板（按组折叠、取色/表达式覆盖、单项/全量恢复） -->
<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import type { ThemeAppearanceApi } from '../../composables/useThemeAppearance'
import {
  OVERRIDABLE_TOKENS_BY_GROUP,
  TOKEN_GROUPS,
  formatComputedHex,
  type TokenDef,
  type TokenGroup,
} from '../../theme'

const props = defineProps<{
  themeApi: ThemeAppearanceApi
}>()

const expanded = ref(false)
const searchQuery = ref('')
const openGroups = reactive<Record<string, boolean>>({
  surface: true,
  text: false,
  border: false,
  accent: false,
  status: false,
  overlay: false,
  shadow: false,
  scrollbar: false,
  detail: false,
})
const draftErrors = reactive<Record<string, string>>({})

const overrideCount = computed(() => Object.keys(props.themeApi.themeConfig.value.overrides).length)

const visibleGroups = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  return TOKEN_GROUPS.map((g) => {
    const items = OVERRIDABLE_TOKENS_BY_GROUP[g.id] || []
    const filtered = q
      ? items.filter(
          (t) =>
            t.name.toLowerCase().includes(q) ||
            t.label.toLowerCase().includes(q) ||
            g.label.toLowerCase().includes(q),
        )
      : items
    return { meta: g, items: filtered }
  }).filter((g) => g.items.length > 0)
})

function isOverridden(name: string): boolean {
  return Object.prototype.hasOwnProperty.call(props.themeApi.themeConfig.value.overrides, name)
}

function getEffectiveValue(name: string): string {
  const ov = props.themeApi.themeConfig.value.overrides[name]
  if (ov !== undefined) return ov
  return props.themeApi.computedTheme.value.resolved[name] || ''
}

function getPickerHex(token: TokenDef): string {
  const resolved = props.themeApi.computedTheme.value.resolved[token.name] || ''
  return formatComputedHex(resolved) || props.themeApi.themeConfig.value.seed.accent
}

function toggleGroup(id: TokenGroup) {
  openGroups[id] = !openGroups[id]
}

function onColorPick(token: TokenDef, ev: Event) {
  const val = (ev.target as HTMLInputElement).value
  delete draftErrors[token.name]
  props.themeApi.setTokenOverride(token.name, val)
}

function onTextCommit(token: TokenDef, ev: Event) {
  const input = ev.target as HTMLInputElement
  const raw = input.value.trim()
  if (!raw) {
    delete draftErrors[token.name]
    props.themeApi.clearTokenOverride(token.name)
    return
  }
  const ok = props.themeApi.setTokenOverride(token.name, raw)
  if (!ok) {
    draftErrors[token.name] = '颜色格式不正确（支持十六进制色值或 RGBA 等常见格式）'
  } else {
    delete draftErrors[token.name]
  }
}

function onClearSingle(tokenName: string) {
  delete draftErrors[tokenName]
  props.themeApi.clearTokenOverride(tokenName)
}

function onClearAll() {
  for (const key of Object.keys(draftErrors)) delete draftErrors[key]
  props.themeApi.clearAllOverrides()
}
</script>

<template>
  <div class="adv-wrap">
    <div class="adv-header" @click="expanded = !expanded">
      <div class="adv-title-row">
        <span class="adv-chevron" :class="{ open: expanded }">▸</span>
        <div>
          <div
            class="adv-title"
            data-tip="可单独修改界面任意部位的颜色或阴影；未修改的部位会自动跟随上方主题色"
          >
            高级配色微调
          </div>
          <div class="adv-sub info-detail-only">
            可单独修改界面任意部位的颜色或阴影；未修改的部位会自动跟随上方主题色
          </div>
        </div>
      </div>
      <div class="adv-header-actions" @click.stop>
        <span v-if="overrideCount > 0" class="adv-badge">已自定义 {{ overrideCount }} 项</span>
        <span v-else class="adv-badge muted">全部跟随默认</span>
        <button
          v-if="overrideCount > 0"
          type="button"
          class="adv-btn"
          @click="onClearAll"
        >
          恢复全部跟随
        </button>
      </div>
    </div>

    <div v-if="expanded" class="adv-body">
      <div class="adv-toolbar">
        <input
          v-model="searchQuery"
          type="text"
          class="adv-search"
          placeholder="搜索部位名称或色值名，如卡片、危险、滚动条..."
        />
      </div>

      <div v-for="grp in visibleGroups" :key="grp.meta.id" class="adv-group">
        <button
          type="button"
          class="adv-group-head"
          :data-tip="grp.meta.description || undefined"
          @click="toggleGroup(grp.meta.id)"
        >
          <span class="adv-chevron" :class="{ open: openGroups[grp.meta.id] || Boolean(searchQuery.trim()) }">▸</span>
          <span class="adv-group-name">{{ grp.meta.label }}</span>
          <span class="adv-group-desc info-detail-only">{{ grp.meta.description }}</span>
          <span class="adv-group-count">{{ grp.items.length }}</span>
        </button>

        <div
          v-if="openGroups[grp.meta.id] || Boolean(searchQuery.trim())"
          class="adv-group-list"
        >
          <div
            v-for="tok in grp.items"
            :key="tok.name"
            class="adv-row"
            :class="{ overridden: isOverridden(tok.name) }"
          >
            <div class="adv-row-meta">
              <span
                class="adv-swatch"
                :style="
                  tok.isShadow
                    ? { background: 'var(--bg-card)', boxShadow: getEffectiveValue(tok.name) }
                    : { background: getEffectiveValue(tok.name) }
                "
              ></span>
              <div class="adv-row-text">
                <div class="adv-row-label">
                  <span>{{ tok.label }}</span>
                  <span class="adv-state-pill" :class="{ custom: isOverridden(tok.name) }">
                    {{ isOverridden(tok.name) ? '自定义' : '跟随' }}
                  </span>
                </div>
                <div class="adv-token-code">{{ tok.name }}</div>
                <div v-if="draftErrors[tok.name]" class="adv-error">{{ draftErrors[tok.name] }}</div>
              </div>
            </div>

            <div class="adv-row-ctrl">
              <label v-if="!tok.isShadow" class="adv-color-btn" :data-tip="`选择颜色替换 ${tok.label}`">
                <span class="adv-color-dot" :style="{ background: getPickerHex(tok) }"></span>
                <input
                  type="color"
                  class="adv-color-native"
                  :value="getPickerHex(tok)"
                  @input="onColorPick(tok, $event)"
                />
              </label>

              <input
                type="text"
                class="adv-val-input"
                :value="getEffectiveValue(tok.name)"
                :placeholder="tok.derive"
                @change="onTextCommit(tok, $event)"
              />

              <button
                v-if="isOverridden(tok.name)"
                type="button"
                class="adv-reset-btn"
                @click="onClearSingle(tok.name)"
              >
                恢复
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.adv-wrap {
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  border-radius: 6px;
  overflow: hidden;
}
.adv-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 12px 18px;
  cursor: pointer;
  transition: background 0.14s ease;
}
.adv-header:hover {
  background: var(--bg-hover);
}
.adv-title-row {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}
.adv-chevron {
  display: inline-block;
  font-size: 12px;
  color: var(--text-secondary);
  transition: transform 0.15s ease;
}
.adv-chevron.open {
  transform: rotate(90deg);
}
.adv-title {
  font-size: 14px;
  color: var(--text-primary);
}
.adv-sub {
  font-size: 12px;
  color: var(--text-muted);
  margin-top: 2px;
}
.adv-header-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.adv-badge {
  font-size: 11.5px;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--accent-soft);
  border: 1px solid var(--accent-border);
  color: var(--accent);
}
.adv-badge.muted {
  background: var(--bg-surface-subtle);
  border-color: var(--border-subtle);
  color: var(--text-muted);
}
.adv-btn {
  height: 28px;
  padding: 0 10px;
  border-radius: 5px;
  border: 1px solid var(--border-strong);
  background: var(--bg-input);
  color: var(--text-primary);
  font-size: 12px;
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease;
}
.adv-btn:hover {
  background: var(--bg-hover);
  border-color: var(--accent);
}
.adv-body {
  border-top: 1px solid var(--border-subtle);
  padding: 12px 16px 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.adv-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
}
.adv-search {
  width: 100%;
  height: 32px;
  padding: 0 11px;
  border-radius: 6px;
  border: 1px solid var(--border-strong);
  background: var(--bg-input);
  color: var(--text-primary);
  font-size: 12.5px;
  outline: none;
}
.adv-search:focus {
  border-color: var(--accent);
}
.adv-group {
  border: 1px solid var(--border-subtle);
  border-radius: 6px;
  background: var(--bg-card);
  overflow: hidden;
}
.adv-group-head {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 12px;
  background: transparent;
  border: none;
  color: var(--text-primary);
  cursor: pointer;
  text-align: left;
}
.adv-group-head:hover {
  background: var(--bg-hover);
}
.adv-group-name {
  font-size: 13px;
  font-weight: 600;
}
.adv-group-desc {
  font-size: 11.5px;
  color: var(--text-muted);
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.adv-group-count {
  font-size: 11px;
  color: var(--text-secondary);
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--bg-surface-subtle);
}
.adv-group-list {
  border-top: 1px solid var(--border-subtle);
  display: flex;
  flex-direction: column;
}
.adv-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border-subtle);
}
.adv-row:last-child {
  border-bottom: none;
}
.adv-row.overridden {
  background: var(--accent-soft);
}
.adv-row-meta {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  flex: 1;
}
.adv-swatch {
  width: 22px;
  height: 22px;
  border-radius: 4px;
  border: 1px solid var(--border-strong);
  flex-shrink: 0;
}
.adv-row-text {
  min-width: 0;
}
.adv-row-label {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: var(--text-primary);
}
.adv-state-pill {
  font-size: 10.5px;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--bg-surface-subtle);
  color: var(--text-muted);
}
.adv-state-pill.custom {
  background: var(--accent-soft);
  color: var(--accent);
}
.adv-token-code {
  font-family: 'Cascadia Mono', 'Consolas', monospace;
  font-size: 11px;
  color: var(--text-muted);
  user-select: text;
}
.adv-error {
  font-size: 11px;
  color: var(--status-danger);
  margin-top: 2px;
}
.adv-row-ctrl {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.adv-color-btn {
  position: relative;
  width: 28px;
  height: 28px;
  border-radius: 5px;
  border: 1px solid var(--border-strong);
  background: var(--bg-input);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}
.adv-color-dot {
  width: 16px;
  height: 16px;
  border-radius: 3px;
  border: 1px solid var(--border-subtle);
}
.adv-color-native {
  position: absolute;
  inset: 0;
  opacity: 0;
  width: 100%;
  height: 100%;
  cursor: pointer;
}
.adv-val-input {
  width: 180px;
  height: 28px;
  padding: 0 8px;
  border-radius: 5px;
  border: 1px solid var(--border-strong);
  background: var(--bg-input);
  color: var(--text-primary);
  font-family: 'Cascadia Mono', 'Consolas', monospace;
  font-size: 11.5px;
  outline: none;
}
.adv-val-input:focus {
  border-color: var(--accent);
}
.adv-reset-btn {
  height: 28px;
  padding: 0 8px;
  border-radius: 5px;
  border: 1px solid var(--border-strong);
  background: var(--bg-input);
  color: var(--text-secondary);
  font-size: 11.5px;
  cursor: pointer;
}
.adv-reset-btn:hover {
  color: var(--text-primary);
  border-color: var(--accent);
}
</style>
