// @role: 长视频分P徽章、简介折叠阈值与稀疏分P标题时长对齐纯函数

export interface PartMetaInput {
  media_index: number
  duration_ms: number
}

export interface VideoPartItem {
  arrayIndex: number
  mediaIndex: number
  page: number
  label: string
  title: string
  durationText: string
}

const DESC_COLLAPSE_CHAR_LIMIT = 240
const DESC_COLLAPSE_LINE_LIMIT = 4

export function formatMediaDuration(ms: number | undefined | null): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms <= 0) return '0:00'
  const totalSec = Math.max(1, Math.round(ms / 1000))
  const h = Math.floor(totalSec / 3600)
  const m = Math.floor((totalSec % 3600) / 60)
  const s = totalSec % 60
  const ss = String(s).padStart(2, '0')
  if (h > 0) {
    return `${h}:${String(m).padStart(2, '0')}:${ss}`
  }
  return `${m}:${ss}`
}

export function formatMultiPartVideoBadge(mediaCount: number, durationMs: number): string {
  const count = Number.isFinite(mediaCount) ? Math.max(0, Math.trunc(mediaCount)) : 0
  if (typeof durationMs === 'number' && Number.isFinite(durationMs) && durationMs > 0) {
    return `${count}P · ${formatMediaDuration(durationMs)}`
  }
  return `${count}P`
}

export function shouldCollapseDescription(text: string): boolean {
  if (!text) return false
  if (text.length > DESC_COLLAPSE_CHAR_LIMIT) return true
  return text.split(/\r\n|\r|\n/).length > DESC_COLLAPSE_LINE_LIMIT
}

export function resolveVideoPartItems(
  mediaFiles: ReadonlyArray<PartMetaInput>,
  extraMetadata: unknown,
): VideoPartItem[] {
  const partMap = new Map<number, { title: string; durationMs: number; page: number }>()
  if (extraMetadata && typeof extraMetadata === 'object' && !Array.isArray(extraMetadata)) {
    const rawParts = (extraMetadata as Record<string, unknown>).parts
    if (Array.isArray(rawParts)) {
      for (let pos = 0; pos < rawParts.length; pos++) {
        const raw = rawParts[pos]
        if (!raw || typeof raw !== 'object' || Array.isArray(raw)) continue
        const rec = raw as Record<string, unknown>
        const key = typeof rec.media_index === 'number' && Number.isFinite(rec.media_index)
          ? Math.trunc(rec.media_index)
          : (typeof rec.index === 'number' && Number.isFinite(rec.index) ? Math.trunc(rec.index) : pos)
        const title = typeof rec.title === 'string' && rec.title.trim()
          ? rec.title.trim()
          : (typeof rec.part === 'string' && rec.part.trim() ? rec.part.trim() : '')
        const durationMs = typeof rec.duration_ms === 'number' && Number.isFinite(rec.duration_ms) && rec.duration_ms > 0
          ? rec.duration_ms
          : 0
        const page = typeof rec.page === 'number' && Number.isFinite(rec.page) && rec.page > 0
          ? Math.trunc(rec.page)
          : 0
        partMap.set(key, { title, durationMs, page })
      }
    }
  }

  return mediaFiles.map((mf, arrayIndex) => {
    const matched = partMap.get(mf.media_index)
    const page = matched?.page || (mf.media_index + 1)
    const label = `P${page}`
    const title = matched?.title || label
    const durMs = mf.duration_ms > 0 ? mf.duration_ms : (matched?.durationMs ?? 0)
    return {
      arrayIndex,
      mediaIndex: mf.media_index,
      page,
      label,
      title,
      durationText: durMs > 0 ? formatMediaDuration(durMs) : '',
    }
  })
}
