// @role: 动态壁纸媒体流 URL 构造与本地文件选择接口封装
import { apiPost } from '../api'
import type { WallpaperMediaKind } from '../types'

export interface PickFileOptions {
  initial_dir?: string
  title?: string
  kind?: 'wallpaper' | string
}

export interface PickFileResponse {
  ok: boolean
  path: string
  media_kind: WallpaperMediaKind
  cancelled: boolean
}

let wallpaperReloadNonce = 0
const wallpaperReloadListeners = new Set<() => void>()

/**
 * 获取壁纸强制重载递增序号。
 */
export function getWallpaperReloadNonce(): number {
  return wallpaperReloadNonce
}

/**
 * 订阅壁纸重新选择后的强制重载信号，返回注销函数。
 */
export function onWallpaperReload(cb: () => void): () => void {
  wallpaperReloadListeners.add(cb)
  return () => {
    wallpaperReloadListeners.delete(cb)
  }
}

function notifyWallpaperReload(): void {
  wallpaperReloadNonce += 1
  for (const cb of wallpaperReloadListeners) {
    try {
      cb()
    } catch {
      // 单个监听器异常不应阻断其余订阅者重载
    }
  }
}

/**
 * 调用后端本地文件选择对话框（默认筛选壁纸媒体）。
 */
export async function pickWallpaperFile(
  options: PickFileOptions = {},
  signal?: AbortSignal,
): Promise<PickFileResponse> {
  const res = await apiPost<PickFileResponse>(
    '/api/system/pick-file',
    { kind: 'wallpaper', ...options },
    signal,
  )
  if (!res.cancelled && res.path) {
    notifyWallpaperReload()
  }
  return res
}

/**
 * 生成确定性 FNV-1a 32 位十六进制版本令牌，避免在 URL 中暴露本地路径。
 */
export function createWallpaperVersionToken(mediaPath: string, salt?: number): string {
  const input = salt === undefined ? mediaPath : `${mediaPath}\0${salt}`
  let hash = 0x811c9dc5
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i)
    hash = Math.imul(hash, 0x01000193)
  }
  return (hash >>> 0).toString(16).padStart(8, '0')
}

/**
 * 构造壁纸媒体流地址，仅附带非空版本令牌查询参数。
 */
export function buildWallpaperMediaUrl(versionToken?: string | number): string {
  const base = '/api/wallpaper/media'
  if (versionToken === undefined || versionToken === null) return base
  const token = String(versionToken).trim()
  if (!token) return base
  return `${base}?v=${encodeURIComponent(token)}`
}
