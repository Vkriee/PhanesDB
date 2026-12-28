<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ICONS, resolvePluginBadgeSvg } from '../../icons'
import type { CdpHubStatus, PluginItem } from '../../types'

const props = defineProps<{
  plugins: PluginItem[]
  hiddenPlugins: string[]
  saveState?: 'saving' | 'saved'
  cdpHubStatus?: CdpHubStatus | null
  cdpDisconnecting?: boolean
}>()

const emit = defineEmits<{
  (e: 'toggleVisible', pluginId: string, visible: boolean): void
  (e: 'selectPlugin', pluginId: string): void
  (e: 'disconnectCdp', addr?: string): void
}>()

const hiddenSet = computed(() => new Set(props.hiddenPlugins || []))
const visibleCount = computed(
  () => props.plugins.filter((p) => !hiddenSet.value.has(p.id)).length,
)

const cdpConnected = computed(() => Boolean(props.cdpHubStatus?.connected))
const cdpConnections = computed(() => props.cdpHubStatus?.connections || [])
const cdpActiveClientsCount = computed(() => props.cdpHubStatus?.active_clients_count || 0)
const cdpActiveClientsTip = computed(() => {
  const labels: string[] = []
  for (const conn of cdpConnections.value) {
    for (const cli of conn.active_clients || []) {
      labels.push(cli.tabs_count > 0 ? `${cli.client}（${cli.tabs_count} 页签）` : cli.client)
    }
  }
  return labels.length > 0 ? `正在使用：${labels.join('、')}` : ''
})

const confirmingDisconnect = ref(false)
let confirmTimer: ReturnType<typeof setTimeout> | null = null

function resetConfirm() {
  confirmingDisconnect.value = false
  if (confirmTimer) {
    clearTimeout(confirmTimer)
    confirmTimer = null
  }
}

function onClickDisconnect() {
  if (props.cdpDisconnecting || !cdpConnected.value) return
  if (cdpActiveClientsCount.value > 0 && !confirmingDisconnect.value) {
    confirmingDisconnect.value = true
    if (confirmTimer) clearTimeout(confirmTimer)
    confirmTimer = setTimeout(() => {
      confirmingDisconnect.value = false
      confirmTimer = null
    }, 3000)
    return
  }
  resetConfirm()
  emit('disconnectCdp')
}

watch(
  () => [cdpConnected.value, cdpActiveClientsCount.value],
  ([connected, active]) => {
    if (!connected || !active) resetConfirm()
  },
)

onBeforeUnmount(() => {
  resetConfirm()
})

function isVisible(pluginId: string): boolean {
  return !hiddenSet.value.has(pluginId)
}
</script>

<template>
  <div class="plugins-panel-stack">
    <section class="cfg-section">
      <header class="sec-head-row">
        <div class="sec-head-left">
          <span class="sec-label">浏览器连接</span>
          <span class="sec-meta">
            {{
              cdpConnected
                ? cdpConnections.length > 1
                  ? `${cdpConnections.length} 个窗口`
                  : '保持连接中'
                : '需要时自动连接'
            }}
          </span>
        </div>
      </header>

      <div class="rows-surface">
        <div class="cdp-row">
          <div
            class="cdp-row-left"
            :data-tip="!cdpConnected ? '开始抓取、更新登录状态或同步收藏夹时会自动连接，后续直接复用' : undefined"
          >
            <span
              class="status-dot"
              :class="cdpConnected ? 'run' : 'idle'"
            ></span>
            <span class="cdp-title">{{ cdpConnected ? '已连接' : '未连接' }}</span>
            <template v-if="cdpConnected">
              <span
                v-for="conn in cdpConnections"
                :key="conn.addr"
                class="cdp-addr-chip"
              >
                {{ conn.addr }}
              </span>
              <span
                class="cdp-meta"
                :data-tip="cdpActiveClientsTip || undefined"
              >
                {{
                  cdpActiveClientsCount > 0
                    ? `${cdpActiveClientsCount} 个任务使用中`
                    : '空闲保持中'
                }}
              </span>
            </template>
            <span v-else class="cdp-meta info-detail-only">
              开始抓取、更新登录状态或同步收藏夹时会自动连接，后续直接复用
            </span>
          </div>

          <div v-if="cdpConnected" class="cdp-row-right">
            <button
              type="button"
              class="cdp-disconnect-btn"
              :class="{ confirm: confirmingDisconnect }"
              :disabled="Boolean(cdpDisconnecting)"
              :data-tip="
                confirmingDisconnect
                  ? '再次点击将强制断开当前任务使用的浏览器连接'
                  : cdpActiveClientsCount > 0
                    ? '当前有运行中任务使用浏览器，点击需二次确认'
                    : '断开当前的浏览器连接'
              "
              @click="onClickDisconnect"
            >
              {{
                cdpDisconnecting
                  ? '断开中...'
                  : confirmingDisconnect
                    ? '确认断开'
                    : '断开连接'
              }}
            </button>
          </div>
        </div>
      </div>
    </section>

    <section class="cfg-section">
    <header class="sec-head-row">
      <div class="sec-head-left">
        <span class="sec-label">侧栏插件</span>
        <span class="sec-meta">{{ visibleCount }} / {{ plugins.length }}</span>
        <span v-if="saveState === 'saving'" class="save-pill saving">保存中...</span>
        <span v-else-if="saveState === 'saved'" class="save-pill saved">
          <span class="save-ico" v-html="ICONS.check"></span>已保存
        </span>
      </div>
    </header>

    <div class="rows-surface">
      <div
        v-for="p in plugins"
        :key="p.id"
        class="plugin-row"
        :class="{ muted: !isVisible(p.id) }"
        role="switch"
        :aria-checked="isVisible(p.id)"
        @click="emit('toggleVisible', p.id, !isVisible(p.id))"
      >
        <div class="plugin-row-left">
          <span
            v-if="resolvePluginBadgeSvg(p.manifest.badge)"
            class="plugin-chip plugin-chip-ico"
            v-html="resolvePluginBadgeSvg(p.manifest.badge)"
          ></span>
          <span v-else class="plugin-chip">{{ p.manifest.badge }}</span>
          <span class="plugin-name">{{ p.manifest.name }}</span>
          <span
            v-if="p.status.state === 'running'"
            class="status-dot run"
            data-tip="运行中"
          ></span>
        </div>

        <div class="plugin-row-right" @click.stop>
          <button
            type="button"
            class="open-btn"
            data-tip="打开插件页"
            @click="emit('selectPlugin', p.id)"
            v-html="ICONS.chevRight"
          ></button>
          <button
            type="button"
            class="modern-switch"
            :class="{ on: isVisible(p.id) }"
            :aria-pressed="isVisible(p.id)"
            :data-tip="isVisible(p.id) ? '在侧栏显示' : '已在侧栏隐藏'"
            @click="emit('toggleVisible', p.id, !isVisible(p.id))"
          >
            <span class="switch-thumb"></span>
          </button>
        </div>
      </div>
    </div>
    </section>
  </div>
</template>

<style scoped>
.plugins-panel-stack {
  display: flex;
  flex-direction: column;
  gap: 20px;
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

.sec-meta {
  font-size: 11.5px;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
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

.plugin-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--border-subtle);
  cursor: pointer;
  user-select: none;
  transition: background 0.14s ease, opacity 0.16s ease;
}
.plugin-row:last-child {
  border-bottom: none;
}
.plugin-row:hover {
  background: var(--bg-hover);
}
.plugin-row.muted .plugin-row-left {
  opacity: 0.56;
}

.plugin-row-left {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  transition: opacity 0.16s ease;
}

.plugin-chip {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 28px;
  height: 28px;
  padding: 0 7px;
  border-radius: 7px;
  background: var(--accent-soft);
  border: 1px solid var(--accent-border);
  color: var(--accent);
  font-size: 12px;
  font-weight: 700;
  flex-shrink: 0;
}
.plugin-chip-ico {
  padding: 0;
  width: 28px;
}
.plugin-chip-ico :deep(svg) {
  width: 15px;
  height: 15px;
}

.plugin-name {
  font-size: 13.5px;
  font-weight: 500;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.status-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}
.status-dot.run {
  background: var(--status-success);
  box-shadow: 0 0 8px color-mix(in srgb, var(--status-success) 80%, transparent);
}
.status-dot.idle {
  background: var(--text-muted);
  opacity: 0.55;
}

.cdp-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 12px 16px;
}

.cdp-row-left {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 10px;
  min-width: 0;
}

.cdp-title {
  font-size: 13.5px;
  font-weight: 500;
  color: var(--text-primary);
  white-space: nowrap;
}

.cdp-addr-chip {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11.5px;
  color: var(--text-secondary);
  background: var(--bg-input);
  border: 1px solid var(--border-subtle);
  border-radius: 6px;
  padding: 1px 7px;
  white-space: nowrap;
}

.cdp-meta {
  font-size: 12px;
  color: var(--text-muted);
  min-width: 0;
}

.cdp-row-right {
  display: inline-flex;
  align-items: center;
  flex-shrink: 0;
}

.cdp-disconnect-btn {
  height: 28px;
  padding: 0 12px;
  border-radius: 7px;
  border: 1px solid var(--status-danger-border);
  background: var(--status-danger-bg);
  color: var(--status-danger);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease, opacity 0.14s ease;
}
.cdp-disconnect-btn:hover:not(:disabled) {
  background: var(--status-danger-hover);
}
.cdp-disconnect-btn.confirm {
  border-color: var(--status-danger);
  background: var(--status-danger);
  color: var(--text-on-accent);
}
.cdp-disconnect-btn.confirm:hover:not(:disabled) {
  opacity: 0.9;
}
.cdp-disconnect-btn:disabled {
  opacity: 0.55;
  cursor: default;
}

.plugin-row-right {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  flex-shrink: 0;
}

.open-btn {
  width: 26px;
  height: 26px;
  padding: 0;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  opacity: 0.65;
  transition: background 0.14s ease, color 0.14s ease, opacity 0.14s ease, transform 0.14s ease;
}
.open-btn :deep(svg) {
  width: 14px;
  height: 14px;
}
.plugin-row:hover .open-btn {
  opacity: 1;
}
.open-btn:hover {
  background: var(--bg-active);
  color: var(--text-primary);
  transform: translateX(1px);
}

.modern-switch {
  position: relative;
  width: 40px;
  height: 22px;
  padding: 0;
  border-radius: 999px;
  border: 1px solid var(--border-strong);
  background: var(--bg-input);
  cursor: pointer;
  flex-shrink: 0;
  transition: background 0.18s ease, border-color 0.18s ease;
}
.modern-switch:hover {
  border-color: var(--border-control);
}
.modern-switch .switch-thumb {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 16px;
  height: 16px;
  border-radius: 50%;
  background: var(--switch-thumb-bg);
  transition: transform 0.18s cubic-bezier(0.16, 1, 0.3, 1), background 0.18s ease;
}
.modern-switch.on {
  background: var(--accent);
  border-color: var(--accent);
}
.modern-switch.on .switch-thumb {
  transform: translateX(18px);
  background: var(--text-on-accent);
}
</style>
