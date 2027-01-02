// @role: 长视频外挂字幕懒加载与当前时间台词匹配

import { onUnmounted, ref, type Ref } from 'vue'
import { fetchWorkSubtitle, type SubtitleCueTuple } from '../../api/videoSidecars.ts'
import { binarySearchSubtitleCue, createLatestRequestGuard } from './danmakuScheduler.ts'

export interface SubtitleTrackMeta {
  lan: string
  lan_doc: string
  is_ai: boolean
  rel_path?: string
}

export interface UseSubtitleTrackOptions {
  enabled: Ref<boolean>
  preferredLan: Ref<string>
}

export function pickPreferredSubtitleLan(
  available: ReadonlyArray<SubtitleTrackMeta>,
  preferredLan: string,
): string {
  if (available.length === 0) return ''
  const pref = String(preferredLan || '').trim().toLowerCase()
  if (pref) {
    const exact = available.find((t) => t.lan.toLowerCase() === pref)
    if (exact) return exact.lan
    const base = pref.split('-')[0]
    if (base) {
      const partial = available.find(
        (t) => t.lan.toLowerCase().startsWith(base) || t.lan.toLowerCase().endsWith(`-${base}`),
      )
      if (partial) return partial.lan
    }
  }
  const human = available.find((t) => !t.is_ai)
  return (human ?? available[0]).lan
}

export function useSubtitleTrack(options: UseSubtitleTrackOptions) {
  const { enabled, preferredLan } = options

  const tracks = ref<SubtitleTrackMeta[]>([])
  const activeLan = ref('')
  const cues = ref<SubtitleCueTuple[]>([])
  const loading = ref(false)

  const requestGuard = createLatestRequestGuard()

  async function selectTrack(workId: number, mediaIndex: number, source: string, lan: string): Promise<void> {
    const cleanLan = String(lan || '').trim()
    activeLan.value = cleanLan
    cues.value = []

    if (!cleanLan || !enabled.value) {
      requestGuard.abort()
      loading.value = false
      return
    }

    const req = requestGuard.next()
    loading.value = true
    try {
      const res = await fetchWorkSubtitle(workId, cleanLan, mediaIndex, source, req.signal)
      if (!req.isCurrent()) return
      cues.value = Array.isArray(res?.cues) ? res.cues : []
    } catch (err) {
      if ((err as { name?: string })?.name === 'AbortError' || !req.isCurrent()) return
      cues.value = []
    } finally {
      if (req.isCurrent()) {
        loading.value = false
      }
    }
  }

  async function setTracks(
    nextTracks: ReadonlyArray<SubtitleTrackMeta>,
    workId: number,
    mediaIndex: number,
    source: string,
  ): Promise<void> {
    tracks.value = [...nextTracks]
    if (tracks.value.length === 0 || !enabled.value) {
      activeLan.value = tracks.value.length > 0 ? pickPreferredSubtitleLan(tracks.value, preferredLan.value) : ''
      cues.value = []
      requestGuard.abort()
      loading.value = false
      return
    }
    const targetLan = pickPreferredSubtitleLan(tracks.value, preferredLan.value)
    await selectTrack(workId, mediaIndex, source, targetLan)
  }

  function getActiveText(timeMs: number): string {
    if (!enabled.value || !activeLan.value || cues.value.length === 0) return ''
    return binarySearchSubtitleCue(cues.value, timeMs)
  }

  function clear(): void {
    requestGuard.abort()
    loading.value = false
    tracks.value = []
    activeLan.value = ''
    cues.value = []
  }

  onUnmounted(() => {
    clear()
  })

  return {
    tracks,
    activeLan,
    cues,
    loading,
    setTracks,
    selectTrack,
    getActiveText,
    clear,
  }
}
