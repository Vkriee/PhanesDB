// @role: 沉浸空间有界 LRU 缓存池（项数/字节预算、可见保护与联合键隔离）纯函数模块
import type { WorkItem } from '../../types/media.ts'

export const SPATIAL_PRIORITY = {
  VIEWPORT: 0,
  NEAR: 1,
  BACKGROUND: 2,
} as const

export type SpatialLoadPriority = (typeof SPATIAL_PRIORITY)[keyof typeof SPATIAL_PRIORITY]
export type SpatialScrollDirection = -1 | 0 | 1
export type SpatialLruTaskStatus = 'hit' | 'loaded' | 'cancelled' | 'failed' | 'timeout'

export const DEFAULT_LRU_MAX_ENTRIES = 240
export const DEFAULT_LRU_MAX_CONCURRENCY = 6
export const DEFAULT_LRU_TASK_TIMEOUT_MS = 25_000

export interface SpatialLruTimerApi {
  setTimeout: (fn: () => void, delayMs: number) => unknown
  clearTimeout: (handle: unknown) => void
}

export interface SpatialLruCacheEntry<T = unknown> {
  key: string
  value: T
  bytes: number
  createdAt: number
  lastAccessAt: number
  generation: number
  pinned: boolean
}

export interface SpatialLruResult<T = unknown> {
  key: string
  status: SpatialLruTaskStatus
  value: T | undefined
  hit: boolean
  stale: boolean
  generation: number
  error?: unknown
}

export interface SpatialLruTaskValue<T = unknown> {
  value: T
  byteSize?: number
}

export interface SpatialLruEnqueueItem<T = unknown> {
  key: string
  scopeId?: string
  priority?: SpatialLoadPriority
  generation?: number
  bytes?: number
  pinned?: boolean
  directionRank?: number
  run: (signal: AbortSignal) => Promise<T | SpatialLruTaskValue<T>>
}

export interface SpatialLruQueueOptions {
  maxEntries?: number
  maxBytes?: number
  maxConcurrency?: number
  taskTimeoutMs?: number
  now?: () => number
  timers?: SpatialLruTimerApi
  onEvict?: (key: string, entry: SpatialLruCacheEntry) => void
  onLoad?: (key: string, value: unknown) => void
  onError?: (key: string, error: unknown) => void
}

export interface SpatialLruQueueStats {
  size: number
  maxEntries: number
  totalBytes: number
  maxBytes: number
  queued: number
  inFlight: number
  maxConcurrency: number
  generation: number
  paused: boolean
  fastScrolling: boolean
  direction: SpatialScrollDirection
  visibleCount: number
  bufferCount: number
  hits: number
  misses: number
  loaded: number
  evicted: number
  cancelled: number
  failed: number
  timedOut: number
}

export interface SpatialLruQueueController<T = unknown> {
  enqueue(item: SpatialLruEnqueueItem<T>): Promise<SpatialLruResult<T>>
  set(key: string, value: T, opts?: { bytes?: number; pinned?: boolean; generation?: number }): void
  get(key: string): T | undefined
  peek(key: string): T | undefined
  has(key: string): boolean
  touch(key: string): boolean
  delete(key: string): boolean
  setPinned(key: string, pinned: boolean): void
  isQueued(key: string): boolean
  isInFlight(key: string): boolean
  getPriority(key: string): SpatialLoadPriority | null
  cancelKey(key: string): boolean
  cancelScope(scopeId: string, keepKeys?: ReadonlySet<string>): number
  cancelOtherScopes(activeScopeId: string): number
  getGeneration(): number
  setGeneration(next: number): number
  cancelStale(): number
  setPaused(paused: boolean): void
  isPaused(): boolean
  setFastScrolling(active: boolean): void
  isFastScrolling(): boolean
  updateViewport(
    visibleKeys: Iterable<string>,
    bufferKeys?: Iterable<string>,
    direction?: SpatialScrollDirection,
  ): void
  flushLanding(
    visibleKeys: Iterable<string>,
    directionalBufferKeys?: Iterable<string>,
    direction?: SpatialScrollDirection,
  ): number
  drain(): void
  clear(): void
  dispose(): void
  getStats(): SpatialLruQueueStats
}

export interface SpatialLruCacheStore<T = unknown> {
  readonly maxEntries: number
  readonly maxBytes: number
  readonly size: number
  readonly totalBytes: number
  readonly hits: number
  readonly evicted: number
  getEntry(key: string): SpatialLruCacheEntry<T> | undefined
  get(key: string): T | undefined
  peek(key: string): T | undefined
  has(key: string): boolean
  touch(key: string): boolean
  write(
    key: string,
    value: T,
    opts?: { bytes?: number; pinned?: boolean; generation?: number },
  ): boolean
  delete(key: string): boolean
  setPinned(key: string, pinned: boolean): void
  promoteKeys(keys: Iterable<string>): void
  evictIfNeeded(): void
  clear(): void
}

export function normalizePositiveInt(value: number | undefined, fallback: number, min = 1): number {
  if (typeof value !== 'number' || !Number.isFinite(value)) return fallback
  return Math.max(min, Math.floor(value))
}

export function normalizeBytes(value: number | undefined): number {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return 0
  return Math.floor(value)
}

export function normalizeMaxBytes(value: number | undefined): number {
  if (typeof value !== 'number' || Number.isNaN(value)) return Number.POSITIVE_INFINITY
  if (value === Number.POSITIVE_INFINITY) return Number.POSITIVE_INFINITY
  return Math.max(0, Math.floor(value))
}

/** 构造严格按 (source, id, media_index[, variant]) 联合隔离的缓冲键，禁止裸 work_id */
export function buildSpatialLruKey(
  item: Pick<WorkItem, 'source' | 'id' | 'media_index' | 'work_id'>,
  variant?: string,
): string {
  const source = typeof item.source === 'string' ? item.source.trim() : ''
  const rawId =
    item.id !== undefined && item.id !== null && String(item.id).length > 0
      ? String(item.id)
      : typeof item.work_id === 'string'
        ? item.work_id.trim()
        : ''
  const mediaIndex =
    typeof item.media_index === 'number' && Number.isFinite(item.media_index)
      ? item.media_index
      : 0
  const base = `${source}:${rawId}:${mediaIndex}`
  return variant ? `${base}::${variant}` : base
}

/** 创建支持项数/字节上限与可见项淘汰保护的 O(1) LRU 缓存存储 */
export function createSpatialLruCache<T = unknown>(options: {
  maxEntries: number
  maxBytes: number
  now: () => number
  visibleKeys: ReadonlySet<string>
  getGeneration: () => number
  onEvict?: (key: string, entry: SpatialLruCacheEntry) => void
}): SpatialLruCacheStore<T> {
  // JS Map 按插入顺序迭代：头部为 LRU，尾部为 MRU
  const cache = new Map<string, SpatialLruCacheEntry<T>>()
  const pinnedKeys = new Set<string>()
  let totalBytes = 0
  let hits = 0
  let evicted = 0

  function safeOnEvict(key: string, entry: SpatialLruCacheEntry<T>): void {
    if (!options.onEvict) return
    try {
      options.onEvict(key, entry as SpatialLruCacheEntry)
    } catch {
      // 隔离外部清理回调异常，避免破坏 LRU 内部账本
    }
  }

  function promoteToMru(key: string, entry: SpatialLruCacheEntry<T>): void {
    cache.delete(key)
    entry.lastAccessAt = options.now()
    cache.set(key, entry)
  }

  function isProtected(key: string, entry: SpatialLruCacheEntry<T>): boolean {
    return entry.pinned || pinnedKeys.has(key) || options.visibleKeys.has(key)
  }

  function evictIfNeeded(): void {
    while (cache.size > options.maxEntries || totalBytes > options.maxBytes) {
      let victimKey: string | null = null
      let victimEntry: SpatialLruCacheEntry<T> | null = null
      for (const [k, entry] of cache.entries()) {
        if (!isProtected(k, entry)) {
          victimKey = k
          victimEntry = entry
          break
        }
      }
      if (victimKey === null || victimEntry === null) break
      cache.delete(victimKey)
      totalBytes = Math.max(0, totalBytes - victimEntry.bytes)
      evicted += 1
      safeOnEvict(victimKey, victimEntry)
    }
  }

  return {
    get maxEntries() {
      return options.maxEntries
    },
    get maxBytes() {
      return options.maxBytes
    },
    get size() {
      return cache.size
    },
    get totalBytes() {
      return totalBytes
    },
    get hits() {
      return hits
    },
    get evicted() {
      return evicted
    },
    getEntry(key) {
      const entry = cache.get(key)
      if (!entry) return undefined
      hits += 1
      promoteToMru(key, entry)
      return entry
    },
    get(key) {
      const entry = cache.get(key)
      if (!entry) return undefined
      hits += 1
      promoteToMru(key, entry)
      return entry.value
    },
    peek: (key) => cache.get(key)?.value,
    has: (key) => cache.has(key),
    touch(key) {
      const entry = cache.get(key)
      if (!entry) return false
      promoteToMru(key, entry)
      return true
    },
    write(key, value, opts = {}) {
      const bytes = normalizeBytes(opts.bytes)
      const timestamp = options.now()
      const existing = cache.get(key)
      const gen =
        typeof opts.generation === 'number' && Number.isFinite(opts.generation)
          ? Math.floor(opts.generation)
          : options.getGeneration()
      if (existing) {
        totalBytes = Math.max(0, totalBytes - existing.bytes)
        existing.value = value
        existing.bytes = bytes
        existing.generation = gen
        existing.pinned = opts.pinned ?? existing.pinned
        existing.lastAccessAt = timestamp
        totalBytes += bytes
        cache.delete(key)
        cache.set(key, existing)
        evictIfNeeded()
        return false
      }
      cache.set(key, {
        key,
        value,
        bytes,
        createdAt: timestamp,
        lastAccessAt: timestamp,
        generation: gen,
        pinned: Boolean(opts.pinned),
      })
      totalBytes += bytes
      evictIfNeeded()
      return true
    },
    delete(key) {
      const entry = cache.get(key)
      if (!entry) return false
      cache.delete(key)
      totalBytes = Math.max(0, totalBytes - entry.bytes)
      safeOnEvict(key, entry)
      return true
    },
    setPinned(key, pinned) {
      if (pinned) pinnedKeys.add(key)
      else pinnedKeys.delete(key)
      const entry = cache.get(key)
      if (entry) entry.pinned = pinned
      if (!pinned) evictIfNeeded()
    },
    promoteKeys(keys) {
      for (const k of keys) {
        const entry = cache.get(k)
        if (entry) promoteToMru(k, entry)
      }
    },
    evictIfNeeded,
    clear() {
      const snapshot = Array.from(cache.entries())
      cache.clear()
      totalBytes = 0
      pinnedKeys.clear()
      for (const [k, entry] of snapshot) {
        safeOnEvict(k, entry)
      }
    },
  }
}
