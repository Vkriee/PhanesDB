<script setup lang="ts">
import { ref } from 'vue'
import { ICONS } from '../../icons'

const props = defineProps<{
  isActiveRun: boolean
  isPaused: boolean
  actionBusy: boolean
  sending: boolean
}>()

const emit = defineEmits<{
  (e: 'start'): void
  (e: 'pause'): void
  (e: 'stop'): void
  (e: 'send', text: string): void
}>()

const chatDraft = ref('')
const chatInputRef = ref<HTMLTextAreaElement | null>(null)

function submitChat() {
  const text = chatDraft.value.trim()
  if (!text || props.sending) return
  chatDraft.value = ''
  emit('send', text)
}

function onChatInputKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Enter' && !ev.shiftKey) {
    ev.preventDefault()
    submitChat()
  }
}

function focusInput(): boolean {
  if (!chatInputRef.value) return false
  chatInputRef.value.focus()
  return true
}

defineExpose({ focusInput })
</script>

<template>
  <div class="bottom-input-dock">
    <div class="dock-hunt-ctrl">
      <template v-if="!isActiveRun">
        <button type="button" class="hunt-go-btn" :disabled="actionBusy" @click="emit('start')">
          <span class="go-ico" v-html="ICONS.paw"></span>
          <span>{{ actionBusy ? '启动中...' : '老吴？内个！' }}</span>
        </button>
      </template>
      <template v-else>
        <div class="run-pill">
          <span class="run-dot" :class="{ paused: isPaused }"></span>
          <span>{{ isPaused ? '已暂停' : '捕猎中' }}</span>
        </div>
        <button type="button" class="tb-pill compact" :disabled="actionBusy" @click="emit('pause')">
          {{ isPaused ? '继续' : '暂停' }}
        </button>
        <button type="button" class="tb-danger compact" :disabled="actionBusy" @click="emit('stop')">
          停止
        </button>
      </template>
    </div>

    <textarea
      ref="chatInputRef"
      v-model="chatDraft"
      class="dock-textarea"
      rows="1"
      placeholder="描述想抓的标签、画风或数量..."
      @keydown="onChatInputKeydown"
    ></textarea>

    <button
      type="button"
      class="dock-send-btn"
      :disabled="sending || !chatDraft.trim()"
      @click="submitChat"
    >
      {{ sending ? '解析中' : '发送' }}
    </button>
  </div>
</template>

<style scoped>
.bottom-input-dock {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 12px;
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
}
.dock-hunt-ctrl {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.tb-pill.compact,
.tb-danger.compact {
  height: 28px;
  padding: 0 11px;
  font-size: 12px;
}
.hunt-go-btn {
  height: 38px;
  padding: 0 16px;
  border-radius: 8px;
  border: 1px solid var(--accent-border);
  background: linear-gradient(
    135deg,
    var(--accent) 0%,
    color-mix(in srgb, var(--accent) 72%, var(--bg-window-solid)) 100%
  );
  color: var(--text-on-accent);
  font-size: 13px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  transition: filter 0.14s ease, transform 0.1s ease;
}
.hunt-go-btn:hover:not(:disabled) { filter: brightness(1.06); }
.hunt-go-btn:active:not(:disabled) { transform: scale(0.98); }
.hunt-go-btn:disabled { opacity: 0.55; cursor: not-allowed; }
.go-ico {
  width: 15px;
  height: 15px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.run-pill {
  height: 32px;
  padding: 0 10px;
  border-radius: 8px;
  background: var(--accent-soft);
  border: 1px solid var(--accent-border);
  color: var(--accent);
  font-size: 12px;
  font-weight: 600;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.run-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--accent);
}
.run-dot.paused { background: var(--status-warning); }
.dock-textarea {
  flex: 1;
  min-width: 0;
  min-height: 38px;
  max-height: 88px;
  resize: none;
  border-radius: 8px;
  border: 1px solid var(--border-strong);
  background: var(--bg-input);
  color: var(--text-primary);
  font-family: inherit;
  font-size: 13px;
  line-height: 1.45;
  padding: 8px 12px;
  outline: none;
}
.dock-textarea:focus { border-color: var(--accent); }
.dock-send-btn {
  height: 38px;
  padding: 0 18px;
  border-radius: 8px;
  border: 1px solid var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  flex-shrink: 0;
}
.dock-send-btn:hover:not(:disabled) { background: var(--accent-hover); }
.dock-send-btn:disabled { opacity: 0.45; cursor: not-allowed; }
</style>
