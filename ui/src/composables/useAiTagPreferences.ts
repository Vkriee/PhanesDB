// @role: AI 标签中英显示偏好模块级单例状态

import { readonly, ref } from 'vue'
import { api } from '../api'
import type { AiTagLanguage } from '../types'

const aiTagLanguage = ref<AiTagLanguage>('zh')
let loaded = false
let inflight: Promise<void> | null = null
let version = 0

function normalizeLanguage(lang: AiTagLanguage | string | undefined): AiTagLanguage {
  return lang === 'en' ? 'en' : 'zh'
}

export function setAiTagLanguage(lang: AiTagLanguage | string | undefined) {
  version += 1
  loaded = true
  aiTagLanguage.value = normalizeLanguage(lang)
}

export function ensureAiTagLanguageLoaded(): Promise<void> {
  if (loaded) return Promise.resolve()
  if (inflight) return inflight
  const reqVersion = version
  inflight = api
    .getSettings()
    .then((settings) => {
      if (version !== reqVersion) return
      aiTagLanguage.value = normalizeLanguage(settings?.ai_tagging?.tag_language)
      loaded = true
    })
    .catch(() => {
      if (version !== reqVersion) return
      aiTagLanguage.value = 'zh'
      loaded = true
    })
    .finally(() => {
      inflight = null
    })
  return inflight
}

export function useAiTagPreferences() {
  return {
    aiTagLanguage: readonly(aiTagLanguage),
    setAiTagLanguage,
    ensureAiTagLanguageLoaded,
  }
}
