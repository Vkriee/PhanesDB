<!-- @role: 插件接口模式人机验证交接与继续横幅 -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api } from '../../api'
import { resumePlugin } from '../../api/plugins'
import type { PluginItem } from '../../types'

const props = defineProps<{
  plugin: PluginItem
}>()

const emit = defineEmits<{
  (e: 'notify', text: string): void
}>()

const busyAction = ref<'open' | 'sync' | 'resume' | null>(null)
const inlineError = ref('')

const verification = computed(() => props.plugin.status?.verification ?? null)
const isVisible = computed(() => Boolean(verification.value?.required))
const isBusy = computed(() => busyAction.value !== null)

const safeUrl = computed(() => {
  const raw = String(verification.value?.url || '').trim()
  return /^https?:\/\//i.test(raw) ? raw : ''
})

const displayMessage = computed(() => {
  const msg = String(verification.value?.message || '').trim()
  return msg || '当前请求触发了人机验证，任务已暂停。请完成验证后再继续执行。'
})

const displayReason = computed(() => String(verification.value?.reason || '').trim())
const supportsCookieSync = computed(() => Boolean(verification.value?.supports_cookie_sync))

watch(
  () => [props.plugin.id, Boolean(verification.value?.required)] as const,
  () => {
    inlineError.value = ''
  },
)

async function openVerificationUrl() {
  if (!safeUrl.value || isBusy.value) return
  busyAction.value = 'open'
  inlineError.value = ''
  try {
    await api.systemOpen('url', safeUrl.value)
  } catch (err: any) {
    const msg = `打开验证页面失败：${err?.message || err}`
    inlineError.value = msg
    emit('notify', msg)
  } finally {
    busyAction.value = null
  }
}

async function handleResume(syncCookies: boolean) {
  if (isBusy.value) return
  busyAction.value = syncCookies ? 'sync' : 'resume'
  inlineError.value = ''
  try {
    const res = await resumePlugin(props.plugin.id, { sync_cookies: syncCookies })
    if (!res.ok) {
      const msg = res.error || '恢复任务失败，请稍后重试'
      inlineError.value = msg
      emit('notify', msg)
      return
    }
    if (syncCookies) {
      emit('notify', res.synced_cookies ? '已同步 Cookies 并继续任务' : '已发送继续指令')
    } else {
      emit('notify', '已发送继续指令')
    }
  } catch (err: any) {
    const msg = `恢复任务失败：${err?.message || err}`
    inlineError.value = msg
    emit('notify', msg)
  } finally {
    busyAction.value = null
  }
}
</script>

<template>
  <section v-if="isVisible" class="verify-banner" role="alert">
    <div class="verify-main">
      <div class="verify-icon" aria-hidden="true">
        <svg viewBox="0 0 16 16" width="16" height="16" fill="none">
          <path
            d="M8 1.75 14.25 13H1.75L8 1.75Z"
            stroke="currentColor"
            stroke-width="1.4"
            stroke-linejoin="round"
          />
          <path
            d="M8 6.1v3.2"
            stroke="currentColor"
            stroke-width="1.4"
            stroke-linecap="round"
          />
          <circle cx="8" cy="11.2" r="0.85" fill="currentColor" />
        </svg>
      </div>

      <div class="verify-body">
        <div class="verify-title">需要人工完成人机验证</div>
        <div class="verify-message">{{ displayMessage }}</div>
        <div v-if="displayReason" class="verify-reason">原因：{{ displayReason }}</div>
        <div v-if="inlineError" class="verify-error">{{ inlineError }}</div>
      </div>
    </div>

    <div class="verify-actions">
      <button
        v-if="safeUrl"
        type="button"
        class="verify-btn"
        :disabled="isBusy"
        @click="openVerificationUrl"
      >
        {{ busyAction === 'open' ? '正在打开...' : '前往浏览器验证' }}
      </button>

      <button
        v-if="supportsCookieSync"
        type="button"
        class="verify-btn primary"
        :disabled="isBusy"
        @click="handleResume(true)"
      >
        {{ busyAction === 'sync' ? '正在同步并继续...' : '同步 Cookies 并继续' }}
      </button>

      <button
        type="button"
        class="verify-btn"
        :class="{ primary: !supportsCookieSync }"
        :disabled="isBusy"
        @click="handleResume(false)"
      >
        {{ busyAction === 'resume' ? '正在继续...' : '已更新，直接继续' }}
      </button>
    </div>
  </section>
</template>

<style scoped>
.verify-banner {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 14px;
  border-radius: 8px;
  border: 1px solid var(--status-warning-border);
  background: var(--status-warning-bg);
  flex-shrink: 0;
}

.verify-main {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  min-width: 0;
}

.verify-icon {
  flex-shrink: 0;
  margin-top: 1px;
  color: var(--status-warning);
  display: flex;
  align-items: center;
  justify-content: center;
}

.verify-body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.verify-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--status-warning);
  line-height: 1.4;
}

.verify-message {
  font-size: 12px;
  color: var(--text-primary);
  line-height: 1.5;
  word-break: break-word;
}

.verify-reason {
  font-size: 11.5px;
  color: var(--text-secondary);
  line-height: 1.45;
  word-break: break-word;
}

.verify-error {
  margin-top: 4px;
  padding: 6px 9px;
  border-radius: 6px;
  border: 1px solid var(--status-danger-border);
  background: var(--status-danger-bg);
  color: var(--status-danger);
  font-size: 11.5px;
  line-height: 1.45;
  word-break: break-word;
}

.verify-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding-left: 26px;
}

.verify-btn {
  height: 28px;
  padding: 0 12px;
  border-radius: 6px;
  border: 1px solid var(--border-strong);
  background: var(--bg-input);
  color: var(--text-primary);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease, opacity 0.14s ease;
}

.verify-btn:hover:not(:disabled) {
  background: var(--bg-hover);
}

.verify-btn.primary {
  border-color: transparent;
  background: var(--accent);
  color: var(--text-on-accent);
}

.verify-btn.primary:hover:not(:disabled) {
  background: var(--accent);
  opacity: 0.9;
}

.verify-btn:disabled {
  opacity: 0.56;
  cursor: not-allowed;
}
</style>
