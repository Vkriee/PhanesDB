// @role: 大图视频播放器长/短视频自适应模式分流判定纯函数

import type { MediaFileItem, PluginManifest, WorkDetail } from '../../types.ts'

export const LONG_VIDEO_MIN_DURATION_MS = 90_000

export function hasVideoSidecarMeta(detail: WorkDetail | null): boolean {
  const extra = detail?.extra_metadata
  if (!extra || typeof extra !== 'object' || Array.isArray(extra)) return false
  const rec = extra as Record<string, unknown>

  if (Array.isArray(rec.parts) && rec.parts.length > 0) return true

  if (typeof rec.comments === 'object' && rec.comments !== null && !Array.isArray(rec.comments)) {
    const rel = (rec.comments as Record<string, unknown>).rel_path
    if (typeof rel === 'string' && rel.trim().length > 0) return true
  }

  if (typeof rec.danmaku_rel_path === 'string' && rec.danmaku_rel_path.trim().length > 0) {
    return true
  }

  if (Array.isArray(rec.subtitles) && rec.subtitles.length > 0) {
    return true
  }

  return false
}

export function isPureVideoWork(detail: WorkDetail | null): boolean {
  const files = detail?.media_files
  if (!Array.isArray(files) || files.length === 0) return false
  return files.every((item) => item.media_type === 'video')
}

export function shouldUseLongVideoPlayer(
  detail: WorkDetail | null,
  currentMedia: MediaFileItem | null,
  manifest: PluginManifest | null,
  hasCompanionAudio: boolean,
): boolean {
  if (currentMedia?.media_type !== 'video' || hasCompanionAudio) return false
  if (manifest?.supports_long_video_ui) return true
  if (hasVideoSidecarMeta(detail)) return true
  return isPureVideoWork(detail) && (currentMedia.duration_ms ?? 0) >= LONG_VIDEO_MIN_DURATION_MS
}
