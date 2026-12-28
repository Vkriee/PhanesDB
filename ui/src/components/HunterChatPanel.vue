<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import type { HuntMessageItem } from '../types'

const props = defineProps<{
  messages: HuntMessageItem[]
  streamingText: string
  sending: boolean
}>()

const listRef = ref<HTMLElement | null>(null)
const expandedDiffs = ref<Record<number, boolean>>({})

function hasPolicyDiff(diff: Record<string, any> | null | undefined): boolean {
  if (!diff || typeof diff !== 'object') return false
  return Object.keys(diff).some((k) => {
    const v = diff[k]
    if (Array.isArray(v)) return v.length > 0
    return v !== null && v !== undefined && v !== ''
  })
}

function formatDiffSummary(diff: Record<string, any>): string[] {
  const lines: string[] = []
  if (Array.isArray(diff.add_positive_tags) && diff.add_positive_tags.length) {
    lines.push(`+ 正向标签：${diff.add_positive_tags.join(', ')}`)
  }
  if (Array.isArray(diff.remove_positive_tags) && diff.remove_positive_tags.length) {
    lines.push(`- 移除正向：${diff.remove_positive_tags.join(', ')}`)
  }
  if (Array.isArray(diff.add_negative_tags) && diff.add_negative_tags.length) {
    lines.push(`+ 排除标签：${diff.add_negative_tags.join(', ')}`)
  }
  if (Array.isArray(diff.remove_negative_tags) && diff.remove_negative_tags.length) {
    lines.push(`- 移除排除：${diff.remove_negative_tags.join(', ')}`)
  }
  if (diff.run_constraints && typeof diff.run_constraints === 'object') {
    const rc = diff.run_constraints
    if (rc.min_score !== null && rc.min_score !== undefined) {
      lines.push(`最低热度 → ${rc.min_score}`)
    }
  }
  return lines
}

function toggleDiff(id: number) {
  expandedDiffs.value[id] = !expandedDiffs.value[id]
}

function scrollToBottom() {
  nextTick(() => {
    if (listRef.value) {
      listRef.value.scrollTop = listRef.value.scrollHeight
    }
  })
}

watch(
  () => [props.messages.length, props.streamingText, props.sending],
  () => scrollToBottom(),
)
</script>

<template>
  <div class="chat-panel">
    <div class="chat-head">
      <span class="chat-head-title">哈基米对话</span>
      <span class="chat-head-sub">{{ messages.length }} 条消息</span>
    </div>

    <div ref="listRef" class="chat-messages">
      <div v-if="messages.length === 0 && !streamingText && !sending" class="chat-empty">
        输入标签或画风需求，确认后点击「老吴？内个！」开始
      </div>

      <div
        v-for="m in messages"
        :key="m.id"
        class="msg-row"
        :class="m.role === 'user' ? 'is-user' : 'is-assistant'"
      >
        <div class="msg-bubble" :class="{ pending: m.id < 0 }">
          <div class="msg-text">{{ m.content }}</div>
          <div v-if="m.role === 'assistant' && hasPolicyDiff(m.policy_diff)" class="diff-box">
            <button type="button" class="diff-toggle" @click="toggleDiff(m.id)">
              {{ expandedDiffs[m.id] ? '收起策略变更 ⌃' : '已更新捕猎条件 · 查看变更 ⌄' }}
            </button>
            <ul v-if="expandedDiffs[m.id]" class="diff-list">
              <li v-for="(line, idx) in formatDiffSummary(m.policy_diff!)" :key="idx">
                {{ line }}
              </li>
            </ul>
          </div>
        </div>
      </div>

      <div v-if="streamingText" class="msg-row is-assistant">
        <div class="msg-bubble streaming">
          <div class="msg-text">{{ streamingText }}<span class="cursor-blink">▍</span></div>
        </div>
      </div>
      <div v-else-if="sending" class="msg-row is-assistant">
        <div class="msg-bubble thinking">
          <span class="thinking-dots"><i></i><i></i><i></i></span>
          <span>正在解析标签...</span>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.chat-panel {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  overflow: hidden;
}
.chat-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle);
}
.chat-head-title {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-primary);
}
.chat-head-sub {
  font-size: 11px;
  color: var(--text-muted);
}
.chat-messages {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.chat-empty {
  margin: auto 0;
  text-align: center;
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--text-muted);
  padding: 18px 12px;
}
.msg-row {
  display: flex;
}
.msg-row.is-user {
  justify-content: flex-end;
}
.msg-row.is-assistant {
  justify-content: flex-start;
}
.msg-bubble {
  max-width: 90%;
  padding: 8px 11px;
  border-radius: 10px;
  font-size: 12.5px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-word;
}
.is-user .msg-bubble {
  background: var(--accent-soft);
  border: 1px solid var(--accent-border);
  color: var(--text-primary);
}
.is-user .msg-bubble.pending {
  opacity: 0.88;
}
.is-assistant .msg-bubble {
  background: var(--bg-surface-subtle);
  border: 1px solid var(--border-subtle);
  color: var(--text-primary);
}
.msg-bubble.streaming {
  border-color: var(--accent-border);
}
.msg-bubble.thinking {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: var(--text-secondary);
  font-size: 12px;
}
.thinking-dots {
  display: inline-flex;
  gap: 3px;
}
.thinking-dots i {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--accent);
  animation: dotPulse 1.1s infinite ease-in-out;
}
.thinking-dots i:nth-child(2) {
  animation-delay: 0.18s;
}
.thinking-dots i:nth-child(3) {
  animation-delay: 0.36s;
}
@keyframes dotPulse {
  0%, 80%, 100% { opacity: 0.25; transform: scale(0.8); }
  40% { opacity: 1; transform: scale(1); }
}
.cursor-blink {
  color: var(--accent);
  animation: blink 0.9s infinite;
}
@keyframes blink {
  0%, 49% { opacity: 1; }
  50%, 100% { opacity: 0; }
}
.diff-box {
  margin-top: 7px;
  padding-top: 6px;
  border-top: 1px dashed var(--border-subtle);
}
.diff-toggle {
  background: transparent;
  border: none;
  padding: 0;
  color: var(--accent);
  font-size: 11.5px;
  cursor: pointer;
}
.diff-toggle:hover {
  text-decoration: underline;
}
.diff-list {
  margin: 5px 0 0;
  padding-left: 16px;
  font-size: 11.5px;
  color: var(--text-secondary);
  display: flex;
  flex-direction: column;
  gap: 2px;
}
</style>
