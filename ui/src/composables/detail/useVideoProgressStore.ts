// @role: 长视频播放进度本地持久化与 LRU 淘汰存储（无 Vue 依赖，可由 node --test 自检）

export const VIDEO_PROGRESS_STORAGE_KEY = 'phanes_video_progress_v1'
export const VIDEO_PROGRESS_MAX_ENTRIES = 300
export const VIDEO_PROGRESS_MIN_SEC = 5
export const VIDEO_PROGRESS_COMPLETE_RATIO = 0.95

export interface VideoProgressEntry {
  sec: number
  duration: number
  updatedAt: number
}

export interface VideoProgressStorageLike {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
  removeItem?(key: string): void
}

export interface VideoProgressStore {
  get: (source: string, workId: number | string, mediaIndex: number) => VideoProgressEntry | null
  set: (
    source: string,
    workId: number | string,
    mediaIndex: number,
    sec: number,
    duration?: number,
    updatedAt?: number,
  ) => boolean
  remove: (source: string, workId: number | string, mediaIndex: number) => void
  size: () => number
}

const FORBIDDEN_KEYS = new Set(['__proto__', 'constructor', 'prototype'])

function buildKey(source: string, workId: number | string, mediaIndex: number): string | null {
  const src = String(source || '').trim().toLowerCase()
  const wid = String(workId ?? '').trim()
  if (!src || !wid) return null
  const idx = Number.isFinite(mediaIndex) ? Math.max(0, Math.trunc(mediaIndex)) : 0
  const key = `${src}:${wid}:${idx}`
  return FORBIDDEN_KEYS.has(key) ? null : key
}

function shouldAutoClear(sec: number, duration: number): boolean {
  if (!Number.isFinite(sec) || sec < VIDEO_PROGRESS_MIN_SEC) return true
  if (Number.isFinite(duration) && duration > 0 && sec / duration > VIDEO_PROGRESS_COMPLETE_RATIO) {
    return true
  }
  return false
}

function sanitizeEntry(raw: unknown): VideoProgressEntry | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const rec = raw as Record<string, unknown>
  const sec = typeof rec.sec === 'number' && Number.isFinite(rec.sec) ? rec.sec : -1
  const duration = typeof rec.duration === 'number' && Number.isFinite(rec.duration) && rec.duration > 0
    ? rec.duration
    : 0
  const updatedAt = typeof rec.updatedAt === 'number' && Number.isFinite(rec.updatedAt) && rec.updatedAt >= 0
    ? Math.trunc(rec.updatedAt)
    : 0
  if (shouldAutoClear(sec, duration)) return null
  return { sec, duration, updatedAt }
}

function parseEntries(storage: VideoProgressStorageLike | null): Record<string, VideoProgressEntry> {
  const out = Object.create(null) as Record<string, VideoProgressEntry>
  if (!storage) return out
  let raw: string | null = null
  try {
    raw = storage.getItem(VIDEO_PROGRESS_STORAGE_KEY)
  } catch {
    return out
  }
  if (typeof raw !== 'string' || !raw) return out
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return out
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return out
  const srcObj = parsed as Record<string, unknown>
  for (const k of Object.keys(srcObj)) {
    if (!k || FORBIDDEN_KEYS.has(k)) continue
    const clean = sanitizeEntry(srcObj[k])
    if (clean) out[k] = clean
  }
  return out
}

function pruneEntries(
  entries: Record<string, VideoProgressEntry>,
  maxEntries: number,
  mustKeepKey?: string,
): Record<string, VideoProgressEntry> {
  const limit = Math.max(0, Math.trunc(maxEntries))
  const out = Object.create(null) as Record<string, VideoProgressEntry>
  if (limit === 0) return out

  const keys = Object.keys(entries).filter((k) => k && !FORBIDDEN_KEYS.has(k))
  if (keys.length <= limit) {
    for (const k of keys) out[k] = entries[k]
    return out
  }

  const ranked = keys.map((key, order) => ({ key, order, updatedAt: entries[key].updatedAt }))
  ranked.sort((a, b) => {
    const dt = b.updatedAt - a.updatedAt
    return dt !== 0 ? dt : b.order - a.order
  })

  for (let i = 0; i < limit; i++) {
    const k = ranked[i].key
    out[k] = entries[k]
  }
  if (mustKeepKey && entries[mustKeepKey] && !out[mustKeepKey]) {
    const dropKey = ranked[limit - 1]?.key
    if (dropKey) delete out[dropKey]
    out[mustKeepKey] = entries[mustKeepKey]
  }
  return out
}

function persistEntries(
  storage: VideoProgressStorageLike | null,
  entries: Record<string, VideoProgressEntry>,
  mustKeepKey?: string,
): boolean {
  if (!storage) return false
  let current = entries
  while (true) {
    try {
      storage.setItem(VIDEO_PROGRESS_STORAGE_KEY, JSON.stringify(current))
      return true
    } catch {
      const total = Object.keys(current).length
      if (total <= 1) return false
      const half = Math.max(1, Math.floor(total / 2))
      current = pruneEntries(current, half, mustKeepKey)
    }
  }
}

export function resolveSafeProgressStorage(): VideoProgressStorageLike | null {
  try {
    const s = (globalThis as { localStorage?: VideoProgressStorageLike }).localStorage
    if (s && typeof s.getItem === 'function' && typeof s.setItem === 'function') return s
  } catch {
    return null
  }
  return null
}

export function createVideoProgressStore(
  storage: VideoProgressStorageLike | null = resolveSafeProgressStorage(),
  maxEntries: number = VIDEO_PROGRESS_MAX_ENTRIES,
): VideoProgressStore {
  return {
    get(source, workId, mediaIndex) {
      const key = buildKey(source, workId, mediaIndex)
      if (!key || !storage) return null
      const entries = parseEntries(storage)
      const entry = entries[key]
      if (!entry) return null
      if (shouldAutoClear(entry.sec, entry.duration)) {
        delete entries[key]
        persistEntries(storage, entries)
        return null
      }
      return entry
    },
    set(source, workId, mediaIndex, sec, duration = 0, updatedAt = Date.now()) {
      const key = buildKey(source, workId, mediaIndex)
      if (!key || !storage) return false
      const safeDuration = Number.isFinite(duration) && duration > 0 ? duration : 0
      const entries = parseEntries(storage)
      if (shouldAutoClear(sec, safeDuration)) {
        if (entries[key]) {
          delete entries[key]
          persistEntries(storage, entries)
        }
        return false
      }
      entries[key] = {
        sec,
        duration: safeDuration,
        updatedAt: Number.isFinite(updatedAt) && updatedAt >= 0 ? Math.trunc(updatedAt) : Date.now(),
      }
      const pruned = pruneEntries(entries, maxEntries, key)
      return persistEntries(storage, pruned, key)
    },
    remove(source, workId, mediaIndex) {
      const key = buildKey(source, workId, mediaIndex)
      if (!key || !storage) return
      const entries = parseEntries(storage)
      if (!(key in entries)) return
      delete entries[key]
      persistEntries(storage, entries)
    },
    size() {
      return Object.keys(parseEntries(storage)).length
    },
  }
}

let singletonStore: VideoProgressStore | null = null

export function useVideoProgressStore(): VideoProgressStore {
  if (!singletonStore) {
    singletonStore = createVideoProgressStore()
  }
  return singletonStore
}
