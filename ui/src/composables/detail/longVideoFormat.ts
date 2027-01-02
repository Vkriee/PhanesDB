// @role: 长视频时间格式化、分P字幕元数据提取与缓冲区间计算纯函数

import type { SubtitleTrackMeta } from './useSubtitleTrack'
import type { WorkDetail } from '../../types'

export interface BufferedRangePct {
  startPct: number
  widthPct: number
}

export function formatVideoClock(rawSec: number, showHours = false): string {
  const total = Math.max(0, Math.floor(Number.isFinite(rawSec) ? rawSec : 0))
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  const pad = (n: number) => String(n).padStart(2, '0')
  return showHours || h > 0 ? `${pad(h)}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`
}

export function extractPartSubtitles(detail: WorkDetail, mediaIndex: number): SubtitleTrackMeta[] {
  const extra = detail.extra_metadata
  if (!extra || typeof extra !== 'object' || Array.isArray(extra)) return []
  const parts = (extra as Record<string, unknown>).parts
  if (!Array.isArray(parts)) return []
  for (let pos = 0; pos < parts.length; pos++) {
    const raw = parts[pos]
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) continue
    const rec = raw as Record<string, unknown>
    const idx = typeof rec.index === 'number' && Number.isFinite(rec.index)
      ? rec.index
      : (typeof rec.media_index === 'number' && Number.isFinite(rec.media_index) ? rec.media_index : pos)
    if (idx !== mediaIndex || !Array.isArray(rec.subtitles)) continue
    const out: SubtitleTrackMeta[] = []
    for (const s of rec.subtitles) {
      if (!s || typeof s !== 'object' || Array.isArray(s)) continue
      const sr = s as Record<string, unknown>
      const lan = typeof sr.lan === 'string' ? sr.lan.trim() : ''
      if (!lan) continue
      out.push({
        lan,
        lan_doc: typeof sr.lan_doc === 'string' ? sr.lan_doc : lan,
        is_ai: Boolean(sr.is_ai),
        rel_path: typeof sr.rel_path === 'string' ? sr.rel_path : undefined,
      })
    }
    return out
  }
  return []
}

export function computeBufferedRanges(buffered: TimeRanges | null | undefined, dur: number): BufferedRangePct[] {
  if (!buffered || dur <= 0) return []
  const out: BufferedRangePct[] = []
  for (let i = 0; i < buffered.length; i++) {
    const s = Math.max(0, buffered.start(i))
    const e = Math.min(dur, buffered.end(i))
    if (e > s) out.push({ startPct: (s / dur) * 100, widthPct: ((e - s) / dur) * 100 })
  }
  return out
}
