/**
 * 前端已加载插件 manifest 与核心内置数据源元数据的响应式只读索引。
 * 按 plugin.id / plugin.source 与 source_meta 映射，供徽标、分组展示与零硬编码本地文件夹识别读取。
 */
import { shallowRef } from 'vue'
import { formatPluginBadgeText } from '../icons'
import type { PluginBadgeTone, PluginItem, PluginManifest, SourceDisplayMeta } from '../types'

const VALID_BADGE_TONES = new Set<PluginBadgeTone>(['accent', 'info', 'warning', 'danger', 'purple'])

const manifestByKey = shallowRef<Record<string, PluginManifest>>({})
const sourceMetaMap = shallowRef<Record<string, SourceDisplayMeta>>({})

export function syncPluginManifests(list: PluginItem[] | null | undefined): void {
  const next: Record<string, PluginManifest> = {}
  if (Array.isArray(list)) {
    for (const item of list) {
      const m = item?.manifest
      if (!m) continue
      const idKey = String(item.id || m.id || '').trim().toLowerCase()
      const srcKey = String(item.source || m.source || idKey).trim().toLowerCase()
      if (idKey) next[idKey] = m
      if (srcKey) next[srcKey] = m
    }
  }
  manifestByKey.value = next
}

export function setSourceMeta(meta?: Record<string, SourceDisplayMeta> | null): void {
  const next: Record<string, SourceDisplayMeta> = {}
  if (meta && typeof meta === 'object') {
    for (const [rawKey, val] of Object.entries(meta)) {
      const key = String(rawKey || '').trim().toLowerCase()
      if (!key || !val) continue
      next[key] = val
    }
  }
  sourceMetaMap.value = next
}

export function getSourceMeta(source?: string | null): SourceDisplayMeta | undefined {
  const key = String(source || '').trim().toLowerCase()
  if (!key) return undefined
  return sourceMetaMap.value[key]
}

export function getAllSourceMeta(): Record<string, SourceDisplayMeta> {
  return sourceMetaMap.value
}

export function isLocalFolderSource(source?: string | null): boolean {
  return Boolean(getSourceMeta(source)?.is_local_folder)
}

export function getLocalFolderSourceKey(): string | null {
  for (const [key, meta] of Object.entries(sourceMetaMap.value)) {
    if (meta?.is_local_folder === true) return key
  }
  return null
}

export function getSourceSortOrder(source?: string | null): number {
  const m = getPluginManifest(source)
  if (typeof m?.sort_order === 'number' && Number.isFinite(m.sort_order)) {
    return m.sort_order
  }
  const sm = getSourceMeta(source)
  if (typeof sm?.sort_order === 'number' && Number.isFinite(sm.sort_order)) {
    return sm.sort_order
  }
  return 1000
}

export function getPluginManifest(sourceOrId?: string | null): PluginManifest | null {
  const key = String(sourceOrId || '').trim().toLowerCase()
  if (!key) return null
  return manifestByKey.value[key] || null
}

export function getPluginDisplayName(sourceOrId?: string | null): string {
  const key = String(sourceOrId || '').trim()
  const m = getPluginManifest(key)
  if (m) return m.library_tree_label || m.short_name || m.name || key
  const sm = getSourceMeta(key)
  return sm?.label || sm?.short_name || key
}

export function getPluginShortName(sourceOrId?: string | null): string {
  const key = String(sourceOrId || '').trim()
  const m = getPluginManifest(key)
  if (m) return m.short_name || m.name || key
  const sm = getSourceMeta(key)
  return sm?.short_name || sm?.label || key
}

export function getPluginWorkNoun(sourceOrId?: string | null): string {
  const m = getPluginManifest(sourceOrId)
  return (m?.work_noun || '').trim() || '作品'
}

export function getPluginBadgeTone(sourceOrId?: string | null): PluginBadgeTone {
  const raw = String(
    getPluginManifest(sourceOrId)?.badge_tone || getSourceMeta(sourceOrId)?.badge_tone || '',
  )
    .trim()
    .toLowerCase() as PluginBadgeTone
  return VALID_BADGE_TONES.has(raw) ? raw : 'accent'
}

export function getPluginBadgeLabel(sourceOrId?: string | null): string {
  const src = String(sourceOrId || '').trim()
  const m = getPluginManifest(src)
  if (m) {
    const badge = formatPluginBadgeText(m.badge)
    const shortName = (m.short_name || m.name || '').trim()
    if (badge && shortName && badge.toLowerCase() !== shortName.toLowerCase()) {
      return `${badge} ${shortName}`
    }
    return shortName || badge || src
  }
  const sm = getSourceMeta(src)
  if (sm) {
    const badge = formatPluginBadgeText(sm.badge)
    const shortName = (sm.short_name || sm.label || '').trim()
    if (badge && shortName && badge.toLowerCase() !== shortName.toLowerCase()) {
      return `${badge} ${shortName}`
    }
    return shortName || badge || src
  }
  return src
}

export function getPluginDefaultUnfavActions(sourceOrId?: string | null): string[] | undefined {
  const uiCfg = getPluginManifest(sourceOrId)?.online_unfav_ui
  if (!uiCfg) return undefined
  if (Array.isArray(uiCfg.options) && uiCfg.options.length > 0) {
    const checked = uiCfg.options.filter((o) => o.default_checked !== false).map((o) => o.id)
    return checked.length > 0 ? checked : uiCfg.options.map((o) => o.id)
  }
  if (Array.isArray(uiCfg.default_actions) && uiCfg.default_actions.length > 0) {
    return [...uiCfg.default_actions]
  }
  return undefined
}
