import { computed, ref, type Ref } from 'vue'
import { api } from '../api'
import type { ChromeProfileItem, PluginsGlobalConfig } from '../types'

export function useGlobalChromeSettings(pluginsGlobal: Ref<PluginsGlobalConfig>) {
  const chromeEnv = ref<{ ready: boolean; addr: string; mode: string } | null>(null)
  const probingChrome = ref(false)
  const chromeProfiles = ref<ChromeProfileItem[]>([])
  const loadingProfiles = ref(false)

  const chromeProfileOptions = computed<Array<{ label: string; value: string }>>(() => {
    const opts: Array<{ label: string; value: string }> = [
      { label: '自动（当前活动窗口）', value: '' },
    ]
    const seen = new Set<string>([''])
    for (const item of chromeProfiles.value) {
      const dir = String(item.profile_dir || '').trim()
      if (!dir || seen.has(dir)) continue
      seen.add(dir)
      opts.push({
        label: item.display_label || dir,
        value: dir,
      })
    }
    const saved = String(pluginsGlobal.value?.chrome?.chrome_profile || '').trim()
    if (saved && !seen.has(saved)) {
      opts.push({
        label: `${saved}（未在本机检测到）`,
        value: saved,
      })
    }
    return opts
  })

  async function probeChrome(addr?: string) {
    if (probingChrome.value) return
    probingChrome.value = true
    try {
      const target = addr || pluginsGlobal.value?.chrome?.chrome_debug_addr || '127.0.0.1:9222'
      const res = await api.probeChrome(target)
      if (res?.env) chromeEnv.value = res.env
    } catch {
      chromeEnv.value = null
    } finally {
      probingChrome.value = false
    }
  }

  async function loadChromeProfiles(addr?: string) {
    if (loadingProfiles.value) return
    loadingProfiles.value = true
    try {
      const target = addr || pluginsGlobal.value?.chrome?.chrome_debug_addr || '127.0.0.1:9222'
      const res = await api.chromeProfiles(target)
      chromeProfiles.value = Array.isArray(res?.profiles) ? res.profiles : []
    } catch {
      chromeProfiles.value = []
    } finally {
      loadingProfiles.value = false
    }
  }

  async function refreshChromeState(addr?: string) {
    await Promise.all([probeChrome(addr), loadChromeProfiles(addr)])
  }

  return {
    chromeEnv,
    probingChrome,
    chromeProfiles,
    loadingProfiles,
    chromeProfileOptions,
    probeChrome,
    loadChromeProfiles,
    refreshChromeState,
  }
}
