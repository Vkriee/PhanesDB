<!-- @role: 沉浸空间哈基米多会话策略与审核居中浮层 -->
<script setup lang="ts">
import { computed } from 'vue'
import { ICONS } from '../../icons'
import type {
  HuntCandidateItem,
  HuntChatDeltaEvent,
  HuntSessionItem,
} from '../../types'
import HunterSessionView from '../HunterSessionView.vue'
import SpatialOverlayFrame from './SpatialOverlayFrame.vue'

const props = withDefaults(
  defineProps<{
    open: boolean
    sessions: HuntSessionItem[]
    activeSessionId: string | null
    latestChatDelta: HuntChatDeltaEvent | null
    latestCandidate: { session_id: string; candidate: HuntCandidateItem } | null
    autoFocusSessionId?: string | null
  }>(),
  {
    autoFocusSessionId: null,
  },
)

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'selectSession', sessionId: string): void
  (e: 'createSession'): void
  (e: 'deleteSession', sessionId: string): void
  (e: 'sessionUpdated', session: HuntSessionItem): void
  (e: 'inputFocused'): void
  (e: 'openConfig'): void
  (e: 'notify', msg: string): void
}>()

const activeSession = computed(
  () => props.sessions.find((s) => s.id === props.activeSessionId) ?? props.sessions[0] ?? null,
)

function getSessionStatus(session: HuntSessionItem): 'running' | 'paused' | null {
  if (session.runtime_state === 'paused') return 'paused'
  if (Boolean(session.running) || session.runtime_state === 'running') return 'running'
  return null
}
</script>

<template>
  <SpatialOverlayFrame
    :open="open"
    size="xl"
    title="哈基米"
    subtitle="策略对话与候选审核"
    :icon="ICONS.paw"
    @close="emit('close')"
  >
    <template #header-extra>
      <div class="session-strip" role="tablist" aria-label="捕猎会话">
        <button
          v-for="s in sessions"
          :key="s.id"
          type="button"
          class="session-pill"
          :class="{ 'is-active': activeSession?.id === s.id }"
          role="tab"
          :aria-selected="activeSession?.id === s.id"
          :title="s.title"
          @click="emit('selectSession', s.id)"
        >
          <span
            v-if="getSessionStatus(s)"
            class="session-dot"
            :class="`is-${getSessionStatus(s)}`"
            :aria-label="getSessionStatus(s) === 'running' ? '运行中' : '已暂停'"
          ></span>
          <span class="session-title">{{ s.title }}</span>
          <span
            class="session-del"
            role="button"
            tabindex="0"
            aria-label="删除会话"
            title="删除会话"
            @click.stop="emit('deleteSession', s.id)"
            @keydown.enter.stop.prevent="emit('deleteSession', s.id)"
            @keydown.space.stop.prevent="emit('deleteSession', s.id)"
            v-html="ICONS.clear"
          ></span>
        </button>
      </div>

      <button
        type="button"
        class="sho-action-btn sho-create-btn"
        @click="emit('createSession')"
      >
        <span class="sho-ico" aria-hidden="true" v-html="ICONS.plus"></span>
        <span>新建会话</span>
      </button>

      <button
        type="button"
        class="sho-action-btn sho-config-btn"
        title="配置"
        @click="emit('openConfig')"
      >
        <span class="sho-ico" aria-hidden="true" v-html="ICONS.gear"></span>
        <span>配置</span>
      </button>
    </template>

    <HunterSessionView
      v-if="activeSession"
      :key="activeSession.id"
      :session="activeSession"
      :latest-chat-delta="latestChatDelta"
      :latest-candidate="latestCandidate"
      :auto-focus-input="autoFocusSessionId === activeSession.id"
      @input-focused="emit('inputFocused')"
      @session-updated="emit('sessionUpdated', $event)"
      @delete-session="emit('deleteSession', $event)"
      @notify="emit('notify', $event)"
    />

    <div v-else class="sho-empty">
      <div class="sho-empty-ico" aria-hidden="true" v-html="ICONS.paw"></div>
      <p class="sho-empty-text">暂无捕猎会话</p>
      <button type="button" class="sho-empty-cta" @click="emit('createSession')">
        <span class="sho-ico" aria-hidden="true" v-html="ICONS.plus"></span>
        <span>新建捕猎会话</span>
      </button>
    </div>
  </SpatialOverlayFrame>
</template>

<style scoped>
.session-strip {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: 1;
  min-width: 0;
  overflow-x: auto;
  scrollbar-width: none;
  padding: 2px 0;
}

.session-strip::-webkit-scrollbar {
  display: none;
}

.session-pill {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 30px;
  max-width: 190px;
  padding: 0 8px 0 11px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: color-mix(in srgb, var(--spatial-surface-float) 70%, transparent);
  color: var(--text-secondary);
  font-size: calc(12px * var(--font-scale));
  font-weight: 500;
  white-space: nowrap;
  flex-shrink: 0;
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}

.session-pill:hover {
  background: var(--bg-hover);
  border-color: var(--border-strong);
  color: var(--text-primary);
}

.session-pill.is-active {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--text-primary);
}

.session-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
}

.session-dot.is-running {
  background: var(--status-success);
  box-shadow: 0 0 6px var(--status-success);
}

.session-dot.is-paused {
  background: var(--status-warning);
}

.session-title {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}

.session-del {
  width: 16px;
  height: 16px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--text-muted);
  opacity: 0;
  flex-shrink: 0;
  transition: opacity 0.14s ease, background-color 0.14s ease, color 0.14s ease;
}

.session-del :deep(svg) {
  width: 10px;
  height: 10px;
  display: block;
}

.session-pill:hover .session-del,
.session-pill.is-active .session-del,
.session-del:focus-visible {
  opacity: 1;
}

.session-del:hover {
  background: var(--status-danger-bg);
  color: var(--status-danger);
}

.sho-action-btn {
  height: 30px;
  padding: 0 11px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: color-mix(in srgb, var(--spatial-surface-float) 76%, transparent);
  color: var(--text-secondary);
  font-size: calc(12px * var(--font-scale));
  font-weight: 500;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  white-space: nowrap;
  flex-shrink: 0;
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}

.sho-action-btn:hover {
  background: var(--bg-hover);
  border-color: var(--border-strong);
  color: var(--text-primary);
}

.sho-create-btn {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  color: var(--text-primary);
}

.sho-create-btn:hover {
  background: var(--accent-hover);
  border-color: var(--accent);
}

.sho-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  line-height: 0;
}

.sho-ico :deep(svg) {
  display: block;
  width: 13px;
  height: 13px;
}

.sho-empty {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 14px;
  padding: 32px;
}

.sho-empty-ico {
  width: 56px;
  height: 56px;
  border-radius: 16px;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--accent-soft);
  border: 1px solid var(--accent-border);
  color: var(--accent);
}

.sho-empty-ico :deep(svg) {
  width: 28px;
  height: 28px;
  display: block;
}

.sho-empty-text {
  margin: 0;
  font-size: calc(14px * var(--font-scale));
  color: var(--text-secondary);
}

.sho-empty-cta {
  height: 36px;
  padding: 0 18px;
  border-radius: 999px;
  border: 1px solid var(--accent-border);
  background: var(--accent);
  color: var(--text-on-accent);
  font-size: calc(13px * var(--font-scale));
  font-weight: 500;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  transition: background-color 0.16s ease, transform 0.14s ease;
}

.sho-empty-cta:hover {
  background: var(--accent-hover);
}

.sho-empty-cta:active {
  transform: scale(0.98);
}
</style>
