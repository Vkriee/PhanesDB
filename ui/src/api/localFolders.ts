// @role: 本地文件夹图库管理接口封装
import { apiGet, apiPost } from '../api'
import type { LocalFoldersResponse } from '../types'

export interface PickFolderResponse {
  ok: boolean
  path: string
  cancelled: boolean
}

const localFoldersChangedListeners = new Set<() => void>()

export function onLocalFoldersChanged(cb: () => void): () => void {
  localFoldersChangedListeners.add(cb)
  return () => {
    localFoldersChangedListeners.delete(cb)
  }
}

function notifyLocalFoldersChanged(): void {
  for (const cb of localFoldersChangedListeners) {
    try {
      cb()
    } catch {
      // 单个监听器异常不应阻断其余订阅者刷新
    }
  }
}

export function pickLocalFolder(
  initialDir = '',
  title = '选择要添加到图库的本地文件夹',
  signal?: AbortSignal,
): Promise<PickFolderResponse> {
  return apiPost<PickFolderResponse>(
    '/api/system/pick-folder',
    { initial_dir: initialDir, title },
    signal,
  )
}

export function fetchLocalFolders(signal?: AbortSignal): Promise<LocalFoldersResponse> {
  return apiGet<LocalFoldersResponse>('/api/local-folders', signal)
}

export async function addLocalFolder(
  path: string,
  signal?: AbortSignal,
): Promise<LocalFoldersResponse> {
  const res = await apiPost<LocalFoldersResponse>('/api/local-folders/add', { path }, signal)
  if (res.ok !== false) notifyLocalFoldersChanged()
  return res
}

export async function pickAndAddLocalFolder(
  title = '选择要添加到图库的本地文件夹',
  signal?: AbortSignal,
): Promise<{ added: boolean; path: string }> {
  const picked = await pickLocalFolder('', title, signal)
  if (picked.cancelled || !picked.path) return { added: false, path: '' }
  await addLocalFolder(picked.path, signal)
  return { added: true, path: picked.path }
}

export async function removeLocalFolder(
  path: string,
  signal?: AbortSignal,
): Promise<LocalFoldersResponse> {
  const res = await apiPost<LocalFoldersResponse>('/api/local-folders/remove', { path }, signal)
  if (res.ok !== false) notifyLocalFoldersChanged()
  return res
}

export async function restoreAutoLocalFolders(
  path?: string,
  signal?: AbortSignal,
): Promise<LocalFoldersResponse> {
  const res = await apiPost<LocalFoldersResponse>(
    '/api/local-folders/restore-auto',
    path ? { path } : {},
    signal,
  )
  if (res.ok !== false) notifyLocalFoldersChanged()
  return res
}
