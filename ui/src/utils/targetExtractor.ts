/**
 * 插件目标列表通用归一化与展示格式化工具。
 * 站点 URL/账号解析统一收口至后端 `POST /api/plugins/{id}/resolve-targets`（core_hooks.resolve_targets），
 * 前端不再维护重复的站点正则规则。
 */
import { getPluginManifest } from './pluginRegistry'

export function normalizeTargetKey(val: string, pluginIdOrCaseInsensitive: string | boolean): string {
  const s = String(val || '').trim()
  const caseInsensitive =
    typeof pluginIdOrCaseInsensitive === 'boolean'
      ? pluginIdOrCaseInsensitive
      : Boolean(getPluginManifest(pluginIdOrCaseInsensitive)?.target_ui?.case_insensitive)
  return caseInsensitive ? s.toLowerCase() : s
}

export function formatCompactTargetId(uid: string, maxLen = 22): string {
  const s = String(uid || '').trim()
  if (s.length <= maxLen) return s
  return `${s.slice(0, 12)}…${s.slice(-6)}`
}

export const formatDouyinSecUid = formatCompactTargetId

export function formatTargetDisplay(
  target: string,
  pluginId: string,
  opts?: { includePrefix?: boolean; idPrefix?: string; compactLongId?: boolean },
): string {
  const raw = String(target || '').trim()
  if (!raw) return ''
  const ui = getPluginManifest(pluginId)?.target_ui
  const compactLongId = opts?.compactLongId !== undefined ? opts.compactLongId : Boolean(ui?.compact_long_id)
  const core = compactLongId ? formatCompactTargetId(raw) : raw
  const includePrefix = opts?.includePrefix !== false
  const idPrefix = opts?.idPrefix !== undefined ? opts.idPrefix : (ui?.id_prefix || '')
  const prefix = includePrefix && idPrefix ? idPrefix : ''
  return `${prefix}${core}`
}
