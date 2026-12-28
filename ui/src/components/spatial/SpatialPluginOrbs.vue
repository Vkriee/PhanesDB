<!-- @role: 左右均衡半隐式插件悬浮球与快捷启停坞 -->
<script setup lang="ts">
import { computed } from 'vue'
import { ICONS, resolvePluginBadgeSvg } from '../../icons'
import type { PluginBadgeTone, PluginItem } from '../../types'
import {
  computePluginProgressRatio,
  filterVisibleOrbPlugins,
  formatPluginOrbStatusText,
  getPluginOrbQueueCount,
  isPluginOrbRunning,
  resolvePluginBadgeTone,
  splitPluginsBalanced,
} from '../../composables/spatial/pluginOrbsCore'
import { usePluginOrbsFloat } from '../../composables/spatial/usePluginOrbsFloat'

interface OrbViewModel {
  id: string
  name: string
  tone: PluginBadgeTone
  badgeSvg: string | null
  badge: string
  hideGenericControls: boolean
  running: boolean
  active: boolean
  busy: boolean
  progress: number | null
  dashOffset: number
  queueCount: number
  statusText: string
}

const RING_RADIUS = 22
const RING_CIRCUMFERENCE = 2 * Math.PI * RING_RADIUS
const INDETERMINATE_DASHARRAY = `${(RING_CIRCUMFERENCE * 0.28).toFixed(2)} ${(RING_CIRCUMFERENCE * 0.72).toFixed(2)}`

const props = withDefaults(
  defineProps<{
    plugins: PluginItem[]
    hiddenPlugins?: string[]
    visible: boolean
    activePluginId?: string | null
    anyHunterRunning?: boolean
    busyPluginIds?: Record<string, boolean>
    enableAnimations?: boolean
  }>(),
  {
    hiddenPlugins: () => [],
    activePluginId: null,
    anyHunterRunning: false,
    busyPluginIds: () => ({}),
    enableAnimations: true,
  },
)

const emit = defineEmits<{
  (e: 'selectPlugin', pluginId: string): void
  (e: 'quickStart', pluginId: string): void
  (e: 'quickStop', pluginId: string): void
}>()

const visiblePlugins = computed(() =>
  filterVisibleOrbPlugins(props.plugins, props.hiddenPlugins),
)

function toOrbViewModel(plugin: PluginItem): OrbViewModel {
  const running = isPluginOrbRunning(plugin, props.anyHunterRunning)
  const queueCount = getPluginOrbQueueCount(plugin)
  const hideGenericControls = Boolean(plugin.manifest.hide_generic_controls)
  const badgeSvg = resolvePluginBadgeSvg(plugin.manifest.badge)
  const progress = running ? computePluginProgressRatio(plugin) : null
  const dashOffset = progress === null ? 0 : RING_CIRCUMFERENCE * (1 - progress)

  return {
    id: plugin.id,
    name: plugin.manifest.short_name || plugin.manifest.name,
    tone: resolvePluginBadgeTone(plugin),
    badgeSvg,
    badge: plugin.manifest.badge,
    hideGenericControls,
    running,
    active: props.activePluginId === plugin.id,
    busy: Boolean(props.busyPluginIds?.[plugin.id]),
    progress,
    dashOffset,
    queueCount,
    statusText: formatPluginOrbStatusText(plugin, running, queueCount),
  }
}

const balancedPlugins = computed(() => splitPluginsBalanced(visiblePlugins.value))

const docks = computed(() => {
  const { left, right } = balancedPlugins.value
  return [
    { side: 'left' as const, items: left.map(toOrbViewModel) },
    { side: 'right' as const, items: right.map(toOrbViewModel) },
  ].filter((dock) => dock.items.length > 0)
})

const orbFloat = usePluginOrbsFloat({
  leftIds: computed(() => balancedPlugins.value.left.map((plugin) => plugin.id)),
  rightIds: computed(() => balancedPlugins.value.right.map((plugin) => plugin.id)),
  visible: computed(() => props.visible),
  enableAnimations: computed(() => props.enableAnimations),
})

function bindOrbEl(pluginId: string, el: unknown): void {
  orbFloat.registerOrbEl(pluginId, el instanceof HTMLElement ? el : null)
}

function onOrbClick(pluginId: string): void {
  if (orbFloat.consumeSuppressedClick(pluginId)) return
  emit('selectPlugin', pluginId)
}

function onOrbPointerEnter(pluginId: string, event: PointerEvent): void {
  if (event.pointerType === 'touch') return
  orbFloat.setOrbHovered(pluginId, true)
}

function onOrbPointerLeave(pluginId: string, event: PointerEvent): void {
  if (event.pointerType === 'touch') return
  orbFloat.setOrbHovered(pluginId, false)
}

function onOrbFocusOut(pluginId: string, event: FocusEvent): void {
  const current = event.currentTarget as HTMLElement | null
  const next = event.relatedTarget as Node | null
  if (current && next && current.contains(next)) return
  orbFloat.setOrbFocused(pluginId, false)
}

function onQuickAction(orb: OrbViewModel): void {
  if (orb.busy) return
  if (orb.running) {
    emit('quickStop', orb.id)
  } else {
    emit('quickStart', orb.id)
  }
}
</script>

<template>
  <Transition name="spatial-orbs-fade">
    <div
      v-if="visible && visiblePlugins.length > 0"
      :ref="(el) => (orbFloat.containerRef.value = el instanceof HTMLElement ? el : null)"
      class="spatial-plugin-orbs"
      :class="{ 'no-anim': !enableAnimations }"
    >
      <div
        v-for="dock in docks"
        :key="dock.side"
        class="orbs-dock"
        :class="`is-${dock.side}`"
        role="toolbar"
        :aria-label="dock.side === 'left' ? '左侧插件悬浮球' : '右侧插件悬浮球'"
      >
        <div
          v-for="orb in dock.items"
          :key="orb.id"
          :ref="(el) => bindOrbEl(orb.id, el)"
          class="orb-item"
          :class="{
            'is-running': orb.running,
            'is-active': orb.active,
            'is-dragging': orbFloat.draggingId.value === orb.id,
          }"
          :style="orbFloat.getOrbStyle(orb.id)"
          :data-tone="orb.tone"
          @click.stop
          @mousedown.stop
          @wheel.stop
          @pointerenter="onOrbPointerEnter(orb.id, $event)"
          @pointerleave="onOrbPointerLeave(orb.id, $event)"
          @focusin="orbFloat.setOrbFocused(orb.id, true)"
          @focusout="onOrbFocusOut(orb.id, $event)"
        >
          <button
            type="button"
            class="orb-trigger"
            :aria-label="`${orb.name}：${orb.statusText}`"
            @pointerdown="orbFloat.onOrbPointerDown(orb.id, $event)"
            @pointermove="orbFloat.onOrbPointerMove(orb.id, $event)"
            @pointerup="orbFloat.onOrbPointerUp(orb.id, $event)"
            @pointercancel="orbFloat.onOrbPointerCancel(orb.id, $event)"
            @click.stop="onOrbClick(orb.id)"
          >
            <svg
              v-if="orb.running"
              class="orb-ring"
              :class="{ 'is-indeterminate': orb.progress === null }"
              viewBox="0 0 48 48"
              width="48"
              height="48"
              aria-hidden="true"
            >
              <circle
                class="orb-ring-track"
                cx="24"
                cy="24"
                :r="RING_RADIUS"
                fill="none"
                stroke-width="2"
              />
              <circle
                class="orb-ring-arc"
                cx="24"
                cy="24"
                :r="RING_RADIUS"
                fill="none"
                stroke-width="2.2"
                stroke-linecap="round"
                transform="rotate(-90 24 24)"
                :stroke-dasharray="orb.progress === null ? INDETERMINATE_DASHARRAY : RING_CIRCUMFERENCE"
                :stroke-dashoffset="orb.dashOffset"
              />
            </svg>

            <span v-if="orb.badgeSvg" class="orb-badge is-icon" v-html="orb.badgeSvg" />
            <span v-else class="orb-badge is-text">{{ orb.badge }}</span>
          </button>

          <span v-if="orb.running" class="orb-status-dot" aria-hidden="true" />
          <span v-if="orb.queueCount > 0" class="orb-queue-badge">+{{ orb.queueCount }}</span>

          <div
            class="orb-flyout"
            :class="`is-${orbFloat.getOrbDisplaySide(orb.id, dock.side)}`"
          >
            <div class="orb-flyout-card">
              <div class="orb-flyout-meta">
                <span class="orb-flyout-name">{{ orb.name }}</span>
                <span class="orb-flyout-status">{{ orb.statusText }}</span>
              </div>
              <button
                v-if="!orb.hideGenericControls"
                type="button"
                class="orb-quick-btn"
                :class="{ 'is-stop': orb.running }"
                :disabled="orb.busy"
                :title="orb.running ? '停止' : '启动'"
                :aria-label="orb.running ? `停止${orb.name}` : `启动${orb.name}`"
                @click.stop="onQuickAction(orb)"
              >
                <svg
                  v-if="orb.running"
                  width="10"
                  height="10"
                  viewBox="0 0 12 12"
                  fill="currentColor"
                  aria-hidden="true"
                >
                  <rect x="2" y="2" width="8" height="8" rx="1.5" />
                </svg>
                <span v-else class="orb-quick-icon" v-html="ICONS.bolt" />
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
.spatial-plugin-orbs {
  position: relative;
  width: 100%;
  height: 100%;
  pointer-events: none;
}

.orbs-dock {
  position: static;
  pointer-events: none;
}

.orb-item {
  --orb-tone: var(--accent);
  --orb-tone-bg: var(--accent-soft);
  --orb-tone-border: var(--accent-border);
  position: absolute;
  top: 0;
  left: 0;
  width: 48px;
  height: 48px;
  pointer-events: auto;
  opacity: 0.44;
  will-change: transform;
  transition: opacity 0.2s ease;
  z-index: 1;
}

.orb-item[data-tone='info'] {
  --orb-tone: var(--status-info);
  --orb-tone-bg: var(--status-info-bg);
  --orb-tone-border: var(--status-info-border);
}
.orb-item[data-tone='warning'] {
  --orb-tone: var(--status-warning);
  --orb-tone-bg: var(--status-warning-bg);
  --orb-tone-border: var(--status-warning-border);
}
.orb-item[data-tone='danger'] {
  --orb-tone: var(--status-danger);
  --orb-tone-bg: var(--status-danger-bg);
  --orb-tone-border: var(--status-danger-border);
}
.orb-item[data-tone='purple'] {
  --orb-tone: var(--status-purple);
  --orb-tone-bg: var(--status-purple-bg);
  --orb-tone-border: var(--status-purple-border);
}

.orb-item.is-running,
.orb-item.is-active { opacity: 0.94; }

.orb-item:hover,
.orb-item:focus-within { opacity: 1; z-index: 5; }

.orb-item.is-dragging { opacity: 1; z-index: 10; }

:global(:root[data-theme-mode='light']) .orb-item,
:global(.theme-light) .orb-item { opacity: 0.82; }
:global(:root[data-theme-mode='light']) .orb-badge,
:global(.theme-light) .orb-badge { filter: none; }

.orb-trigger {
  position: relative;
  width: 48px;
  height: 48px;
  padding: 0;
  border-radius: 999px;
  border: none;
  background: var(--surface-transparent);
  box-shadow: none;
  color: var(--orb-tone);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: grab;
  touch-action: none;
  user-select: none;
  outline: none;
  transition: background-color 0.2s ease, transform 0.2s cubic-bezier(0.22, 1, 0.36, 1);
}

.orb-item.is-dragging .orb-trigger {
  cursor: grabbing;
}

.orb-item.is-active .orb-trigger,
.orb-item:hover .orb-trigger,
.orb-trigger:focus-visible {
  background: var(--bg-hover);
  transform: scale(1.05);
}

.orb-trigger:focus-visible {
  box-shadow: 0 0 0 2px var(--orb-tone-border);
}

.orb-ring {
  position: absolute;
  inset: -1px;
  width: 48px;
  height: 48px;
  pointer-events: none;
}

.orb-ring-track {
  stroke: color-mix(in srgb, var(--orb-tone) 18%, transparent);
}

.orb-ring-arc {
  stroke: var(--orb-tone);
  transition: stroke-dashoffset 0.35s ease;
}

.orb-ring.is-indeterminate {
  animation: orb-ring-spin 1.35s linear infinite;
}

.orb-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  line-height: 1;
  user-select: none;
  filter: drop-shadow(0 0 3px var(--spatial-legibility-halo));
}

.orb-badge.is-text {
  font-size: calc(13px * var(--font-scale, 1));
  font-weight: 700;
  letter-spacing: 0.02em;
}

.orb-badge.is-icon :deep(svg) {
  width: 19px;
  height: 19px;
  display: block;
}

.orb-status-dot {
  position: absolute;
  top: 2px;
  right: 2px;
  width: 9px;
  height: 9px;
  border-radius: 999px;
  background: var(--status-success);
  border: none;
  pointer-events: none;
  animation: orb-dot-pulse 1.8s ease-in-out infinite;
}

.orb-queue-badge {
  position: absolute;
  right: -3px;
  bottom: -2px;
  min-width: 18px;
  height: 16px;
  padding: 0 4px;
  border-radius: 999px;
  border: 1px solid var(--orb-tone-border);
  background: var(--orb-tone-bg);
  color: var(--text-primary);
  font-size: calc(10px * var(--font-scale, 1));
  font-weight: 600;
  line-height: 14px;
  text-align: center;
  font-variant-numeric: tabular-nums;
  pointer-events: none;
}

.orb-flyout {
  position: absolute;
  top: 50%;
  opacity: 0;
  pointer-events: none;
  transition:
    opacity 0.18s ease,
    transform 0.2s cubic-bezier(0.22, 1, 0.36, 1);
}

.orb-flyout.is-left {
  left: 100%;
  padding-left: 10px;
  transform: translateY(-50%) translateX(-6px);
}

.orb-flyout.is-right {
  right: 100%;
  padding-right: 10px;
  transform: translateY(-50%) translateX(6px);
}

.orb-item:hover .orb-flyout,
.orb-item:focus-within .orb-flyout {
  opacity: 1;
  pointer-events: auto;
  transform: translateY(-50%) translateX(0);
}

.orb-item.is-dragging .orb-flyout {
  opacity: 0;
  pointer-events: none;
}

.orb-flyout-card {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  height: 44px;
  padding: 0 10px 0 12px;
  border-radius: 999px;
  border: none;
  background: var(--surface-transparent);
  box-shadow: none;
  white-space: nowrap;
}

.orb-flyout.is-right .orb-flyout-card {
  flex-direction: row-reverse;
  padding: 0 12px 0 10px;
}

.orb-flyout-meta {
  display: flex;
  flex-direction: column;
  gap: 1px;
  line-height: 1.15;
}

.orb-flyout.is-right .orb-flyout-meta {
  align-items: flex-end;
}

.orb-flyout-name {
  font-size: calc(12px * var(--font-scale, 1));
  font-weight: 600;
  color: var(--text-primary);
}

.orb-flyout-status {
  font-size: calc(11px * var(--font-scale, 1));
  color: var(--text-secondary);
  max-width: 148px;
  overflow: hidden;
  text-overflow: ellipsis;
}

.orb-quick-btn {
  width: 28px;
  height: 28px;
  padding: 0;
  border-radius: 999px;
  border: 1px solid var(--orb-tone-border);
  background: var(--orb-tone-bg);
  color: var(--orb-tone);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  flex-shrink: 0;
  transition: background-color 0.16s ease, border-color 0.16s ease, opacity 0.16s ease;
}

.orb-quick-btn:hover:not(:disabled) {
  background: color-mix(in srgb, var(--orb-tone) 24%, transparent);
}

.orb-quick-btn.is-stop {
  border-color: var(--status-danger-border);
  background: var(--status-danger-bg);
  color: var(--status-danger);
}

.orb-quick-btn.is-stop:hover:not(:disabled) {
  background: color-mix(in srgb, var(--status-danger) 24%, transparent);
}

.orb-quick-btn:disabled {
  opacity: 0.48;
  cursor: not-allowed;
}

.orb-quick-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.orb-quick-icon :deep(svg) {
  width: 13px;
  height: 13px;
  display: block;
}

.spatial-orbs-fade-enter-active,
.spatial-orbs-fade-leave-active {
  transition: opacity 0.2s ease;
}

.spatial-orbs-fade-enter-from,
.spatial-orbs-fade-leave-to {
  opacity: 0;
}

.spatial-plugin-orbs.no-anim .orb-ring.is-indeterminate,
.spatial-plugin-orbs.no-anim .orb-status-dot { animation: none; }

.spatial-plugin-orbs.no-anim .orb-item,
.spatial-plugin-orbs.no-anim .orb-trigger,
.spatial-plugin-orbs.no-anim .orb-ring-arc,
.spatial-plugin-orbs.no-anim .orb-flyout,
.spatial-plugin-orbs.no-anim .orb-quick-btn { transition: none; }

@keyframes orb-ring-spin { to { transform: rotate(360deg); } }

@keyframes orb-dot-pulse {
  0%, 100% { opacity: 1; transform: scale(1); }
  50% { opacity: 0.55; transform: scale(0.86); }
}

@media (prefers-reduced-motion: reduce) {
  .orb-ring.is-indeterminate,
  .orb-status-dot { animation: none; }
  .orb-item,
  .orb-trigger,
  .orb-ring-arc,
  .orb-flyout,
  .orb-quick-btn { transition: none; }
}
</style>
