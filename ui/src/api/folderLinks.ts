// @role: 文件夹长期同步目标关联 REST 接口封装
import { apiPost } from '../api'
import type { FolderRole } from '../types'

export interface FolderRoleLinkResult {
  ok: boolean
  changed: boolean
  already_linked: boolean
  summary: string
  creator_id: number
  source: string
  folder_role: FolderRole
  folder_role_label: string
  in_target_list: boolean
  can_link_to_config: boolean
}

export function linkFolderToConfig(
  creatorId: number,
  source: string,
  signal?: AbortSignal,
): Promise<FolderRoleLinkResult> {
  const normSource = String(source || '').trim()
  if (!normSource) {
    return Promise.reject(new Error('缺少站点来源 source'))
  }
  return apiPost<FolderRoleLinkResult>(
    `/api/creators/${creatorId}/link-config`,
    { source: normSource },
    signal,
  )
}
