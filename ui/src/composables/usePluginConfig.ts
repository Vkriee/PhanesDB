import { onBeforeUnmount, ref } from 'vue'
import { api } from '../api'
import type { PluginItem } from '../types'

export type SaveState = 'idle' | 'saving' | 'saved' | 'error'

export function getNested(obj: any, dotted: string): any {
  if (!dotted) return undefined
  return dotted.split('.').reduce((acc, part) => (acc != null ? acc[part] : undefined), obj)
}

export function buildPatch(dotted: string, val: any): Record<string, any> {
  const parts = dotted.split('.')
  const root: Record<string, any> = {}
  let cur = root
  for (let i = 0; i < parts.length - 1; i++) {
    cur[parts[i]] = {}
    cur = cur[parts[i]]
  }
  cur[parts[parts.length - 1]] = val
  return root
}

export function formatCardDesc(card: Record<string, any>, config: Record<string, any>): string {
  if (card.description) return String(card.description)
  const tpl: string = card.description_template || ''
  return tpl.replace(/\{([^}]+)\}/g, (_, expr: string) => {
    if (expr.endsWith('.length')) {
      const arr = getNested(config, expr.slice(0, -7))
      return Array.isArray(arr) ? String(arr.length) : '0'
    }
    const v = getNested(config, expr)
    if (Array.isArray(v)) return v.join(', ')
    return v !== undefined && v !== null ? String(v) : ''
  })
}

export function parseFieldLabel(field: Record<string, any>): { title: string; hint: string } {
  const rawLabel = String(field.label || '').trim()
  if (field.hint) {
    return { title: rawLabel, hint: String(field.hint).trim() }
  }
  // 将末尾较长的括号说明自动拆分为副说明，保证两列主标题单行对齐
  const m = rawLabel.match(/^(.+?)\s*[（(]([^()（）]{5,})[)）]$/)
  if (m && m[1].trim().length >= 3) {
    const inner = m[2].trim()
    // 简短单位括号保留在标题中，交由 inferFieldUnit 提取
    if (/^(px|s|秒|小时|分钟|±分钟|元|张|MB|%)$/i.test(inner)) {
      return { title: rawLabel, hint: '' }
    }
    return { title: m[1].trim(), hint: inner }
  }
  return { title: rawLabel, hint: '' }
}

export function inferFieldUnit(field: Record<string, any>): string {
  if (field.unit) return String(field.unit)
  const raw = String(field.label || '')
  if (/[（(]\s*px\b/i.test(raw) || /分辨率/.test(raw)) return 'px'
  if (/[（(]\s*±?分钟\s*[)）]/.test(raw)) return '分'
  if (/[（(]\s*小时\s*[)）]/.test(raw)) return '小时'
  if (/[（(]\s*秒[，,）)]/.test(raw) || /（秒）|\(秒\)/.test(raw)) return 's'
  if (/[（(]\s*元\s*[)）]/.test(raw)) return '元'
  if (/[（(]\s*张\s*[)）]/.test(raw)) return '张'
  return ''
}

export function isSliderNumberField(field: Record<string, any>): boolean {
  if (field.type !== 'number') return false
  if (field.control_style === 'slider') return true
  if (field.control_style === 'stepper') return false
  const min = Number(field.min)
  const max = Number(field.max)
  const step = Number(field.step)
  return Number.isFinite(min) && Number.isFinite(max) && Number.isFinite(step) && max <= 2 && step > 0 && step < 1
}

export function clampNumber(val: number, min?: number, max?: number, step?: number): number {
  let out = Number.isFinite(val) ? val : Number(min ?? 0)
  if (typeof min === 'number' && Number.isFinite(min)) out = Math.max(min, out)
  if (typeof max === 'number' && Number.isFinite(max)) out = Math.min(max, out)
  if (typeof step === 'number' && Number.isFinite(step) && step > 0) {
    const decimals = (String(step).split('.')[1] || '').length
    out = Number(out.toFixed(Math.min(4, decimals)))
  }
  return out
}

export function usePluginConfig(options: {
  getPlugin: () => PluginItem
  onPluginUpdated: (plugin: PluginItem) => void
  onRefreshPlugins: () => void
  onNotify: (text: string) => void
}) {
  const cardSaveState = ref<Record<string, SaveState>>({})
  const saveTimers = new Map<string, ReturnType<typeof setTimeout>>()

  function setCardSaveState(cardId: string | undefined, state: SaveState) {
    if (!cardId) return
    cardSaveState.value = { ...cardSaveState.value, [cardId]: state }
    const prev = saveTimers.get(cardId)
    if (prev) {
      clearTimeout(prev)
      saveTimers.delete(cardId)
    }
    if (state === 'saved' || state === 'error') {
      const timer = setTimeout(() => {
        cardSaveState.value = { ...cardSaveState.value, [cardId]: 'idle' }
        saveTimers.delete(cardId)
      }, state === 'saved' ? 1600 : 2800)
      saveTimers.set(cardId, timer)
    }
  }

  async function savePatch(patch: Record<string, any>, cardId?: string, successMsg?: string): Promise<boolean> {
    setCardSaveState(cardId, 'saving')
    try {
      const res = await api.savePluginConfig(options.getPlugin().id, patch)
      options.onPluginUpdated(res.plugin)
      setCardSaveState(cardId, 'saved')
      if (successMsg) options.onNotify(successMsg)
      return true
    } catch (err: any) {
      setCardSaveState(cardId, 'error')
      options.onNotify(`保存配置失败: ${err?.message || err}`)
      return false
    }
  }

  async function updateConfigField(dottedKey: string, value: any, cardId?: string): Promise<boolean> {
    return savePatch(buildPatch(dottedKey, value), cardId)
  }

  async function pickFolderField(field: Record<string, any>, cardId?: string) {
    const curVal = String(getNested(options.getPlugin().config, field.key) || '').trim()
    try {
      const resp = await fetch('/api/system/pick-folder', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          initial_dir: curVal,
          title: parseFieldLabel(field).title || '选择文件夹',
        }),
      })
      const data = await resp.json()
      if (data?.ok && data?.path) {
        await updateConfigField(field.key, String(data.path), cardId)
      }
    } catch (err: any) {
      options.onNotify(`打开文件夹选择框失败: ${err?.message || err}`)
    }
  }

  async function openFolderPath(path: string) {
    const target = String(path || '').trim()
    if (!target) return
    try {
      await api.systemOpen('folder', target)
    } catch (err: any) {
      options.onNotify(`打开目录失败: ${err?.message || err}`)
    }
  }

  onBeforeUnmount(() => {
    for (const t of saveTimers.values()) clearTimeout(t)
    saveTimers.clear()
  })

  return {
    cardSaveState,
    savePatch,
    updateConfigField,
    pickFolderField,
    openFolderPath,
  }
}
