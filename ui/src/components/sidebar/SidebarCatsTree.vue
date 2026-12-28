<script setup lang="ts">
import { toRef } from 'vue'
import { useCatsDragReorder } from '../../composables/useCatsDragReorder'
import { ICONS, resolvePluginBadgeSvg } from '../../icons'
import type { ActiveViewType, HuntSessionItem, PluginItem } from '../../types'

const props = defineProps<{
  activeView: ActiveViewType
  activePluginId: string
  activeHunterSessionId?: string | null
  hunterExpanded?: boolean
  plugins: PluginItem[]
  hunterSessions?: HuntSessionItem[]
  anyHunterRunning: boolean
}>()

const emit = defineEmits<{
  (e: 'toggleHunter'): void
  (e: 'selectHunterSession', sessionId: string): void
  (e: 'createHunterSession'): void
  (e: 'deleteHunterSession', sessionId: string): void
  (e: 'selectPlugin', pluginId: string): void
  (e: 'reorderPlugins', order: string[]): void
}>()

const {
  draggingId,
  displayPlugins,
  setContainerEl,
  onPluginPointerDown,
  shouldSuppressClick,
} = useCatsDragReorder(toRef(props, 'plugins'), (order) => emit('reorderPlugins', order))

function onPluginClick(pluginId: string) {
  if (shouldSuppressClick()) return
  emit('selectPlugin', pluginId)
}
</script>

<template>
  <TransitionGroup
    :ref="setContainerEl"
    name="cat-reorder"
    tag="div"
    class="tree-group"
    :class="{ 'is-reordering': draggingId !== null }"
  >
    <div
      v-for="p in displayPlugins"
      :key="p.id"
      class="cat-group"
      :class="{ 'is-dragging': draggingId === p.id }"
      :data-plugin-id="p.id"
    >
      <template v-if="p.manifest.supports_subnav">
        <div
          class="tree-l1"
          :class="{
            active: activeView === 'cat' && activePluginId === p.id,
            dragging: draggingId === p.id,
          }"
          @pointerdown="onPluginPointerDown(p.id, $event)"
          @click="onPluginClick(p.id)"
        >
          <span
            v-if="resolvePluginBadgeSvg(p.manifest.badge)"
            class="plugin-badge plugin-ico"
            v-html="resolvePluginBadgeSvg(p.manifest.badge)"
          ></span>
          <span v-else class="plugin-badge">{{ p.manifest.badge }}</span>
          <span class="tree-text">{{ p.manifest.name }}</span>
          <div class="tree-l1-actions">
            <span v-if="anyHunterRunning" class="status-dot run"></span>
            <button
              type="button"
              class="hajimi-add-btn"
              data-tip="新建对话"
              @click.stop="emit('createHunterSession')"
            >
              +
            </button>
            <button
              type="button"
              class="tree-chev-btn"
              :data-tip="hunterExpanded !== false ? '收起对话列表' : '展开对话列表'"
              @click.stop="emit('toggleHunter')"
            >
              <span
                class="nav-chevron"
                :class="{ open: hunterExpanded !== false }"
                v-html="ICONS.chevDown"
              ></span>
            </button>
          </div>
        </div>
        <template v-if="hunterExpanded !== false">
          <div
            v-for="s in hunterSessions || []"
            :key="s.id"
            class="tree-l2"
            :class="{ active: activeView === 'hunter_session' && activeHunterSessionId === s.id }"
            :data-tip="s.title"
            @click="emit('selectHunterSession', s.id)"
          >
            <span class="tree-text">{{ s.title }}</span>
            <span
              v-if="s.running || s.runtime_state === 'running' || s.runtime_state === 'paused'"
              class="status-dot"
              :class="s.runtime_state === 'paused' ? 'sleep' : 'run'"
            ></span>
            <button
              type="button"
              class="session-del-btn"
              data-tip="删除该对话"
              @click.stop="emit('deleteHunterSession', s.id)"
              v-html="ICONS.clear"
            ></button>
          </div>
        </template>
      </template>
      <div
        v-else
        class="tree-l1"
        :class="{
          active: activeView === 'cat' && activePluginId === p.id,
          dragging: draggingId === p.id,
        }"
        @pointerdown="onPluginPointerDown(p.id, $event)"
        @click="onPluginClick(p.id)"
      >
        <span
          v-if="resolvePluginBadgeSvg(p.manifest.badge)"
          class="plugin-badge plugin-ico"
          v-html="resolvePluginBadgeSvg(p.manifest.badge)"
        ></span>
        <span v-else class="plugin-badge">{{ p.manifest.badge }}</span>
        <span class="tree-text">{{ p.manifest.name }}</span>
        <span
          v-if="p.status.state === 'running'"
          class="status-dot run"
        ></span>
        <span
          v-if="(p.status.queue_size || 0) > 0"
          class="queue-badge"
          :data-tip="`待跑队列 ${p.status.queue_size} 项`"
        >+{{ p.status.queue_size }}</span>
      </div>
    </div>
  </TransitionGroup>
</template>

<style scoped>
.tree-group {
  display: flex;
  flex-direction: column;
  gap: 2px;
  position: relative;
}
.queue-badge {
  margin-left: 4px;
  padding: 0 5px;
  height: 16px;
  line-height: 16px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  background: var(--accent-soft);
  color: var(--accent);
  border: 1px solid var(--accent-border);
  flex-shrink: 0;
}
.tree-group.is-reordering {
  user-select: none;
  cursor: grabbing;
}

.cat-group {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.cat-group.is-dragging {
  position: relative;
  z-index: 2;
  opacity: 0.92;
}
.cat-reorder-move {
  transition: transform 0.18s cubic-bezier(0.2, 0, 0, 1);
}

.nav-chevron {
  margin-left: auto;
  color: var(--text-muted);
  display: flex;
  align-items: center;
  transition: transform 0.18s ease;
}
.nav-chevron.open {
  transform: rotate(180deg);
}

.tree-chev-btn {
  width: 22px;
  height: 22px;
  border-radius: 4px;
  border: none;
  background: transparent;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  flex-shrink: 0;
  padding: 0;
  transition: background 0.14s ease;
}
.tree-chev-btn:hover {
  background: var(--bg-hover);
}
.tree-chev-btn .nav-chevron {
  margin-left: 0;
}

.tree-l1 {
  height: 34px;
  border-radius: 5px;
  display: flex;
  align-items: center;
  padding: 0 10px 0 24px;
  gap: 9px;
  font-size: 13px;
  color: var(--text-primary);
  position: relative;
  cursor: pointer;
  flex-shrink: 0;
  touch-action: none;
  transition: background 0.14s ease, box-shadow 0.14s ease;
}
.tree-l1.dragging {
  background: var(--bg-active);
  box-shadow: inset 0 0 0 1px var(--accent);
  cursor: grabbing;
}
.tree-l1:hover,
.tree-l2:hover {
  background: var(--bg-hover);
}
.tree-l1.active,
.tree-l2.active {
  background: var(--bg-active);
  color: var(--text-primary);
  font-weight: 500;
}
.tree-l1.active::before,
.tree-l2.active::before {
  content: "";
  position: absolute;
  left: 6px;
  top: 7px;
  width: 3px;
  height: 16px;
  border-radius: 2px;
  background: var(--accent);
}

.plugin-badge {
  font-size: 13px;
  width: 16px;
  text-align: center;
  flex-shrink: 0;
}
.plugin-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--text-secondary);
}

.tree-l1-actions {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
}
.tree-l1-actions .status-dot {
  margin-left: 0;
  margin-right: 4px;
}

.tree-l2 {
  height: 30px;
  border-radius: 5px;
  display: flex;
  align-items: center;
  padding: 0 8px 0 38px;
  gap: 7px;
  font-size: 12.5px;
  color: var(--text-secondary);
  position: relative;
  cursor: pointer;
  flex-shrink: 0;
  content-visibility: auto;
  contain-intrinsic-size: auto 30px;
  transition: background 0.12s ease;
}
.tree-l2.active::before {
  left: 14px;
  top: 7px;
}

.hajimi-add-btn {
  width: 22px;
  height: 22px;
  border-radius: 4px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-link);
  font-size: 15px;
  line-height: 1;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  flex-shrink: 0;
  transition: background 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.hajimi-add-btn:hover {
  background: var(--accent-soft);
  border-color: var(--accent);
  color: var(--accent);
}

.session-del-btn {
  width: 18px;
  height: 18px;
  border-radius: 4px;
  border: none;
  background: transparent;
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  opacity: 0;
  flex-shrink: 0;
  transition: opacity 0.12s ease, background 0.12s ease, color 0.12s ease;
}
.tree-l2:hover .session-del-btn,
.session-del-btn:focus-visible {
  opacity: 1;
}
.session-del-btn:hover {
  background: var(--status-danger-bg);
  color: var(--status-danger);
}

.tree-text {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
  flex: 1;
}

.status-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  margin-left: auto;
  flex-shrink: 0;
}
.status-dot.run {
  background: var(--status-success);
  box-shadow: 0 0 8px color-mix(in srgb, var(--status-success) 80%, transparent);
}
.status-dot.sleep {
  background: var(--status-warning);
}
</style>
