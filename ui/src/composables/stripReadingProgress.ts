// @role: 条漫阅读进度存储、LRU 淘汰与锚点还原纯函数
// 无 Vue 依赖，可由 node --test 直接自检

import { findPageAt } from './stripLayout.ts'

export const STRIP_PROGRESS_STORAGE_KEY = 'phanesdb:strip_progress:v1'
export const STRIP_PROGRESS_VERSION = 1
export const STRIP_PROGRESS_MAX_ENTRIES = 500
export const STRIP_PROGRESS_SAVE_DELAY_MS = 250
export const STRIP_PROGRESS_RESTORE_LOCK_MS = 180

export interface StripProgressTarget {
  source: string
  workId: string
  chapterKey?: string | null
}

export interface StripProgressEntry {
  mediaIndex: number
  pageOffsetRatio: number
  updatedAt: number
}

export interface StripProgressStoreData {
  version: typeof STRIP_PROGRESS_VERSION
  entries: Record<string, StripProgressEntry>
}

export interface StorageLike {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
  removeItem?(key: string): void
}

const FORBIDDEN_KEYS = new Set(['__proto__', 'constructor', 'prototype'])

function clampUnit(value: number): number {
  if (!Number.isFinite(value)) return 0
  if (value <= 0) return 0
  if (value >= 1) return 1
  return value
}

function clampNonNegInt(value: number): number {
  if (!Number.isFinite(value) || value <= 0) return 0
  return Math.trunc(value)
}

/** 构造严格包含 (source, workId[, chapterKey]) 的无冲突存储键；缺 source 或 workId 时返回 null */
export function buildStripProgressKey(target: StripProgressTarget | null | undefined): string | null {
  if (!target || typeof target.source !== 'string' || typeof target.workId !== 'string') return null
  const src = target.source.trim().toLowerCase()
  const wid = target.workId.trim()
  if (!src || !wid) return null
  const ch = typeof target.chapterKey === 'string' ? target.chapterKey.trim() : ''
  const base = `${encodeURIComponent(src)}|${encodeURIComponent(wid)}`
  return ch ? `${base}|${encodeURIComponent(ch)}` : base
}

/** 校验并裁剪单条进度记录；非对象或缺失 mediaIndex 字段时返回 null */
export function sanitizeProgressEntry(raw: unknown): StripProgressEntry | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const rec = raw as Record<string, unknown>
  if (!('mediaIndex' in rec) || typeof rec.mediaIndex !== 'number') return null
  const ratioRaw = typeof rec.pageOffsetRatio === 'number' ? rec.pageOffsetRatio : 0
  const tsRaw = typeof rec.updatedAt === 'number' ? rec.updatedAt : 0
  return {
    mediaIndex: clampNonNegInt(rec.mediaIndex),
    pageOffsetRatio: clampUnit(ratioRaw),
    updatedAt: clampNonNegInt(tsRaw),
  }
}

function emptyStore(): StripProgressStoreData {
  return { version: STRIP_PROGRESS_VERSION, entries: Object.create(null) as Record<string, StripProgressEntry> }
}

/** 容错反序列化整份存储 JSON：损坏 JSON / 非对象 / 异常字段均安全降级为空结构 */
export function parseStripProgressStore(rawJson: string | null | undefined): StripProgressStoreData {
  const empty = emptyStore()
  if (typeof rawJson !== 'string' || !rawJson) return empty
  let parsed: unknown
  try {
    parsed = JSON.parse(rawJson)
  } catch {
    return empty
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return empty
  const rawEntries = (parsed as Record<string, unknown>).entries
  if (!rawEntries || typeof rawEntries !== 'object' || Array.isArray(rawEntries)) return empty
  const entries = empty.entries
  for (const key of Object.keys(rawEntries as Record<string, unknown>)) {
    if (FORBIDDEN_KEYS.has(key) || !key) continue
    const clean = sanitizeProgressEntry((rawEntries as Record<string, unknown>)[key])
    if (clean) entries[key] = clean
  }
  return { version: STRIP_PROGRESS_VERSION, entries }
}

/** 按 updatedAt 保留最新的 maxEntries 条记录（LRU 淘汰） */
export function pruneProgressEntries(
  entries: Record<string, StripProgressEntry>,
  maxEntries: number = STRIP_PROGRESS_MAX_ENTRIES,
): Record<string, StripProgressEntry> {
  const limit = Math.max(0, Math.trunc(maxEntries))
  const out = Object.create(null) as Record<string, StripProgressEntry>
  if (limit === 0) return out
  const keys = Object.keys(entries).filter((k) => k && !FORBIDDEN_KEYS.has(k))
  if (keys.length <= limit) {
    for (const k of keys) out[k] = entries[k]
    return out
  }
  const ranked = keys.map((key, order) => ({
    key,
    order,
    entry: entries[key],
  }))
  ranked.sort((a, b) => {
    const dt = b.entry.updatedAt - a.entry.updatedAt
    return dt !== 0 ? dt : b.order - a.order
  })
  for (let i = 0; i < limit; i++) {
    out[ranked[i].key] = ranked[i].entry
  }
  return out
}

export function resolveSafeStorage(): StorageLike | null {
  try {
    const s = (globalThis as { localStorage?: StorageLike }).localStorage
    if (s && typeof s.getItem === 'function' && typeof s.setItem === 'function') return s
  } catch {
    return null
  }
  return null
}

function readStore(storage: StorageLike | null): StripProgressStoreData {
  if (!storage) return emptyStore()
  try {
    return parseStripProgressStore(storage.getItem(STRIP_PROGRESS_STORAGE_KEY))
  } catch {
    return emptyStore()
  }
}

export function readStripProgress(
  target: StripProgressTarget | null | undefined,
  storage: StorageLike | null = resolveSafeStorage(),
): StripProgressEntry | null {
  const key = buildStripProgressKey(target)
  if (!key || !storage) return null
  const store = readStore(storage)
  return store.entries[key] ?? null
}

function tryPersistStore(
  storage: StorageLike,
  entries: Record<string, StripProgressEntry>,
  mustKeepKey: string,
): boolean {
  const payload: StripProgressStoreData = {
    version: STRIP_PROGRESS_VERSION,
    entries,
  }
  try {
    storage.setItem(STRIP_PROGRESS_STORAGE_KEY, JSON.stringify(payload))
    return true
  } catch {
    const total = Object.keys(entries).length
    if (total <= 1) return false
    const half = Math.max(1, Math.floor(total / 2))
    const shrunk = pruneProgressEntries(entries, half)
    if (!shrunk[mustKeepKey] && entries[mustKeepKey]) {
      const reduced = pruneProgressEntries(entries, Math.max(0, half - 1))
      reduced[mustKeepKey] = entries[mustKeepKey]
      return tryPersistStore(storage, reduced, mustKeepKey)
    }
    return tryPersistStore(storage, shrunk, mustKeepKey)
  }
}

export function writeStripProgress(
  target: StripProgressTarget | null | undefined,
  progress: { mediaIndex: number; pageOffsetRatio: number; updatedAt?: number },
  storage: StorageLike | null = resolveSafeStorage(),
  maxEntries: number = STRIP_PROGRESS_MAX_ENTRIES,
): boolean {
  const key = buildStripProgressKey(target)
  if (!key || !storage) return false
  const entry: StripProgressEntry = {
    mediaIndex: clampNonNegInt(progress.mediaIndex),
    pageOffsetRatio: clampUnit(progress.pageOffsetRatio),
    updatedAt: clampNonNegInt(progress.updatedAt ?? Date.now()),
  }
  const store = readStore(storage)
  store.entries[key] = entry
  let pruned = pruneProgressEntries(store.entries, maxEntries)
  if (maxEntries >= 1 && !pruned[key]) {
    pruned = pruneProgressEntries(store.entries, Math.max(0, Math.trunc(maxEntries) - 1))
    pruned[key] = entry
  }
  return tryPersistStore(storage, pruned, key)
}

/** 根据滚动位置与前缀和偏移计算当前页索引及页内相对比例 */
export function computeProgressFromScroll(
  offsets: Float64Array,
  scrollTop: number,
  inset: number,
): { pageIndex: number; pageOffsetRatio: number } | null {
  const n = offsets.length - 1
  if (n <= 0) return null
  const safeInset = Number.isFinite(inset) ? Math.max(0, inset) : 0
  const safeTop = Number.isFinite(scrollTop) ? Math.max(0, scrollTop) : 0
  if (safeTop <= safeInset) return { pageIndex: 0, pageOffsetRatio: 0 }
  const y = safeTop - safeInset
  const pageIndex = findPageAt(offsets, y)
  const pageTop = offsets[pageIndex]
  const pageHeight = Math.max(1, offsets[pageIndex + 1] - pageTop)
  return {
    pageIndex,
    pageOffsetRatio: clampUnit((y - pageTop) / pageHeight),
  }
}

/** 根据已存进度与当前布局前缀和还原目标滚动位置（自动安全裁剪越界页码与非法比例） */
export function computeScrollTopFromProgress(args: {
  offsets: Float64Array
  inset: number
  entry: StripProgressEntry
  itemMediaIndices?: ReadonlyArray<number>
}): { pageIndex: number; scrollTop: number } | null {
  const { offsets, inset, entry, itemMediaIndices } = args
  const n = offsets.length - 1
  if (n <= 0) return null
  const safeInset = Number.isFinite(inset) ? Math.max(0, inset) : 0
  const rawIndex = clampNonNegInt(entry.mediaIndex)
  let pageIndex = -1
  if (itemMediaIndices && itemMediaIndices.length > 0 && Number.isFinite(entry.mediaIndex) && entry.mediaIndex >= 0) {
    const matched = itemMediaIndices.indexOf(rawIndex)
    if (matched >= 0 && matched < n) pageIndex = matched
  }
  if (pageIndex < 0) {
    pageIndex = Math.min(n - 1, rawIndex)
  }
  const ratio = clampUnit(entry.pageOffsetRatio)
  if (pageIndex === 0 && ratio === 0) return { pageIndex: 0, scrollTop: 0 }
  const pageTop = offsets[pageIndex]
  const pageHeight = Math.max(0, offsets[pageIndex + 1] - pageTop)
  return {
    pageIndex,
    scrollTop: Math.max(0, Math.round(pageTop + ratio * pageHeight + safeInset)),
  }
}

export interface StripProgressSaver {
  isRestoring: () => boolean
  beginRestore: () => void
  scheduleUnlock: () => void
  unlockByUser: () => void
  record: (progress: { mediaIndex: number; pageOffsetRatio: number }) => void
  flush: () => boolean
  dispose: () => void
}

/** 管理恢复锁、节流保存与关键时机立即落盘的轻量控制器 */
export function createStripProgressSaver(options: {
  getTarget: () => StripProgressTarget
  storage?: StorageLike | null
  saveDelayMs?: number
  restoreLockMs?: number
  maxEntries?: number
  now?: () => number
}): StripProgressSaver {
  const delayMs = options.saveDelayMs ?? STRIP_PROGRESS_SAVE_DELAY_MS
  const lockMs = options.restoreLockMs ?? STRIP_PROGRESS_RESTORE_LOCK_MS
  const nowFn = options.now ?? (() => Date.now())

  let restoring = true
  let dirty = false
  let disposed = false
  let lastProgress: { mediaIndex: number; pageOffsetRatio: number } | null = null
  let saveTimer: ReturnType<typeof setTimeout> | null = null
  let unlockTimer: ReturnType<typeof setTimeout> | null = null

  function clearSaveTimer() {
    if (saveTimer !== null) {
      clearTimeout(saveTimer)
      saveTimer = null
    }
  }

  function clearUnlockTimer() {
    if (unlockTimer !== null) {
      clearTimeout(unlockTimer)
      unlockTimer = null
    }
  }

  function writeNow(): boolean {
    clearSaveTimer()
    if (restoring || !dirty || !lastProgress) return false
    const storage = options.storage !== undefined ? options.storage : resolveSafeStorage()
    const ok = writeStripProgress(
      options.getTarget(),
      {
        mediaIndex: lastProgress.mediaIndex,
        pageOffsetRatio: lastProgress.pageOffsetRatio,
        updatedAt: nowFn(),
      },
      storage,
      options.maxEntries ?? STRIP_PROGRESS_MAX_ENTRIES,
    )
    if (ok) dirty = false
    return ok
  }

  return {
    isRestoring: () => restoring,
    beginRestore: () => {
      clearUnlockTimer()
      clearSaveTimer()
      restoring = true
    },
    scheduleUnlock: () => {
      clearUnlockTimer()
      if (disposed) return
      unlockTimer = setTimeout(() => {
        unlockTimer = null
        restoring = false
      }, lockMs)
    },
    unlockByUser: () => {
      clearUnlockTimer()
      restoring = false
    },
    record: (progress) => {
      if (disposed || restoring) return
      lastProgress = {
        mediaIndex: clampNonNegInt(progress.mediaIndex),
        pageOffsetRatio: clampUnit(progress.pageOffsetRatio),
      }
      dirty = true
      clearSaveTimer()
      saveTimer = setTimeout(() => {
        saveTimer = null
        writeNow()
      }, delayMs)
    },
    flush: () => {
      if (restoring) return false
      return writeNow()
    },
    dispose: () => {
      disposed = true
      clearUnlockTimer()
      clearSaveTimer()
    },
  }
}
