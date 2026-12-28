// @role: 插件文件夹回收站 REST 接口封装
import { apiGet, apiPost } from '../api'
import type { TrashFolderItem, TrashFolderPreview, WorkItem } from '../types'

export interface MoveFolderToTrashPayload {
  source: string
  creator_id: number
  online_unfavorite?: boolean
  skip_config_unlink?: boolean
  removed_target_payload?: Record<string, any>
  retention_days?: number
}

export interface MoveFolderToTrashResponse {
  ok: boolean
  folder: TrashFolderItem
  config_unlinked: boolean
  config_summary: string
  trash_count: number
}

export interface TrashFolderRef {
  id: number
  source: string
}

export interface RestoreTrashFoldersResponse {
  ok: boolean
  restored_folders: TrashFolderItem[]
  restored_count: number
  config_restored_count: number
  config_summaries: string[]
  failed: Array<{ id?: number; source?: string; error?: string }>
  trash_count: number
}

export interface PurgeTrashFoldersResponse {
  ok: boolean
  purged_folders: TrashFolderItem[]
  purged_count: number
  removed_disk_files: number
  failed: Array<{ id?: number; source?: string; error?: string }>
  deferred: Array<{ id?: number; source?: string; error?: string }>
  trash_count: number
}

export interface TrashFolderWorksResponse {
  ok: boolean
  folder: TrashFolderItem
  total: number
  offset: number
  limit: number
  has_more: boolean
  items: WorkItem[]
}

export function fetchTrashFolderWorks(
  folderId: number,
  source: string,
  offset = 0,
  limit = 60,
  signal?: AbortSignal,
): Promise<TrashFolderWorksResponse> {
  const normalizedSource = String(source || '').trim()
  if (!normalizedSource) {
    return Promise.reject(new Error('缺少站点 source，无法加载回收站文件夹作品'))
  }
  const safeOffset = Math.max(0, Math.floor(offset))
  const safeLimit = Math.max(1, Math.min(200, Math.floor(limit)))
  const qs = new URLSearchParams({
    source: normalizedSource,
    offset: String(safeOffset),
    limit: String(safeLimit),
  })
  return apiGet<TrashFolderWorksResponse>(
    `/api/trash/folders/${encodeURIComponent(String(folderId))}/works?${qs.toString()}`,
    signal,
  )
}

export function previewTrashFolder(
  source: string,
  creatorId: number,
  signal?: AbortSignal,
): Promise<TrashFolderPreview> {
  const qs = new URLSearchParams({
    source: source.trim(),
    creator_id: String(creatorId),
  })
  return apiGet<TrashFolderPreview>(`/api/trash/folders/preview?${qs.toString()}`, signal)
}

export function moveFolderToTrash(
  payload: MoveFolderToTrashPayload,
  signal?: AbortSignal,
): Promise<MoveFolderToTrashResponse> {
  return apiPost<MoveFolderToTrashResponse>(
    '/api/trash/folders',
    {
      source: payload.source,
      creator_id: payload.creator_id,
      online_unfavorite: Boolean(payload.online_unfavorite),
      skip_config_unlink: Boolean(payload.skip_config_unlink),
      ...(payload.removed_target_payload ? { removed_target_payload: payload.removed_target_payload } : {}),
      ...(typeof payload.retention_days === 'number' ? { retention_days: payload.retention_days } : {}),
    },
    signal,
  )
}

export function restoreTrashFolders(
  items: TrashFolderRef[],
  signal?: AbortSignal,
): Promise<RestoreTrashFoldersResponse> {
  return apiPost<RestoreTrashFoldersResponse>('/api/trash/folders/restore', { items }, signal)
}

export function purgeTrashFolders(
  items: TrashFolderRef[],
  forceLocal = false,
  signal?: AbortSignal,
): Promise<PurgeTrashFoldersResponse> {
  return apiPost<PurgeTrashFoldersResponse>(
    '/api/trash/folders/purge',
    { items, force_local: forceLocal },
    signal,
  )
}
