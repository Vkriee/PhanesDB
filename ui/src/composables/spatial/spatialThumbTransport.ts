// @role: 沉浸空间全局共享缩略图传输池（受控并发、blob URL 回收与作用域抢占）
import {
  createSpatialLruQueue,
  DEFAULT_LRU_TASK_TIMEOUT_MS,
  SPATIAL_PRIORITY,
  type SpatialLoadPriority,
  type SpatialLruCacheEntry,
  type SpatialLruQueueController,
  type SpatialLruQueueOptions,
  type SpatialLruTaskValue,
} from './spatialLruQueueCore.ts'

export const DEFAULT_SHARED_THUMB_CONCURRENCY = 4
export const DEFAULT_SHARED_THUMB_MAX_ENTRIES = 320
export const DEFAULT_SHARED_THUMB_MAX_BYTES = 64 * 1024 * 1024

export type SpatialEvictListener = (key: string, entry: SpatialLruCacheEntry) => void
export type SpatialLoadListener = (key: string, value: unknown) => void
export type SpatialErrorListener = (key: string, error: unknown) => void

export interface SpatialThumbScopeOptions {
  scopeId?: string
  onEvict?: SpatialEvictListener
  onLoad?: SpatialLoadListener
  onError?: SpatialErrorListener
}

export interface SpatialThumbScopeHandle {
  readonly scopeId: string
  activate: () => number
  deactivate: () => number
  isActive: () => boolean
  dispose: () => void
}

export interface CreateSpatialThumbPoolOptions extends SpatialLruQueueOptions {
  revokeObjectUrl?: (url: string) => void
}

export interface SpatialThumbPool extends SpatialLruQueueController<string> {
  readonly isSpatialThumbPool: true
  registerScope: (options?: SpatialThumbScopeOptions) => SpatialThumbScopeHandle
  getActiveScopeId: () => string | null
  isScopeActive: (scopeId: string) => boolean
  subscribeEvict: (listener: SpatialEvictListener) => () => void
  subscribeLoad: (listener: SpatialLoadListener) => () => void
  subscribeError: (listener: SpatialErrorListener) => () => void
  fetchThumb: (
    url: string,
    signal: AbortSignal,
    priority?: SpatialLoadPriority,
  ) => Promise<SpatialLruTaskValue<string>>
}

function createAbortError(message: string): Error {
  const err = new Error(message)
  err.name = 'AbortError'
  return err
}

/** 给 /api/thumb/ URL 附加后端优先级参数 p=0|1|2（绝不写入 LRU cache key） */
export function appendThumbPriorityParam(
  url: string,
  priority: SpatialLoadPriority = SPATIAL_PRIORITY.VIEWPORT,
): string {
  if (!url || !url.includes('/api/thumb/')) return url
  const safePriority =
    priority === SPATIAL_PRIORITY.VIEWPORT ||
    priority === SPATIAL_PRIORITY.NEAR ||
    priority === SPATIAL_PRIORITY.BACKGROUND
      ? priority
      : SPATIAL_PRIORITY.VIEWPORT
  const hashIdx = url.indexOf('#')
  const hash = hashIdx >= 0 ? url.slice(hashIdx) : ''
  const withoutHash = hashIdx >= 0 ? url.slice(0, hashIdx) : url
  const qIdx = withoutHash.indexOf('?')
  if (qIdx < 0) return `${withoutHash}?p=${safePriority}${hash}`
  const base = withoutHash.slice(0, qIdx)
  const queryParts = withoutHash
    .slice(qIdx + 1)
    .split('&')
    .filter((part) => part.length > 0 && !part.startsWith('p='))
  queryParts.push(`p=${safePriority}`)
  return `${base}?${queryParts.join('&')}${hash}`
}

function isInvalidThumbContentType(resp: Response): string | null {
  const ct = (resp.headers?.get?.('content-type') || '').trim().toLowerCase()
  return ct && !ct.startsWith('image/') ? ct : null
}

/** 通过 fetch + AbortSignal 拉取缩略图并转成受控 blob: URL；纯 Node 环境安全回退 */
export async function fetchSpatialThumbWithSignal(
  url: string,
  signal: AbortSignal,
  priority: SpatialLoadPriority = SPATIAL_PRIORITY.VIEWPORT,
): Promise<SpatialLruTaskValue<string>> {
  if (!url) throw new Error('Empty thumb URL')
  if (signal.aborted) throw createAbortError(`Thumb fetch aborted: ${url}`)

  const canUseFetchBlob =
    typeof window !== 'undefined' &&
    typeof document !== 'undefined' &&
    typeof fetch === 'function' &&
    typeof URL !== 'undefined' &&
    typeof URL.createObjectURL === 'function'

  if (!canUseFetchBlob) {
    return { value: url, byteSize: 1 }
  }

  const reqUrl = appendThumbPriorityParam(url, priority)
  const fetchInit = {
    signal,
    priority: priority === SPATIAL_PRIORITY.VIEWPORT ? 'high' : 'low',
  } as RequestInit

  let resp = await fetch(reqUrl, fetchInit)
  if (!resp.ok) {
    throw new Error(`Thumb fetch failed (${resp.status}): ${url}`)
  }
  if (isInvalidThumbContentType(resp)) {
    if (signal.aborted) throw createAbortError(`Thumb fetch aborted: ${url}`)
    resp = await fetch(reqUrl, { ...fetchInit, cache: 'reload' })
    if (!resp.ok) {
      throw new Error(`Thumb fetch failed (${resp.status}): ${url}`)
    }
    const retryInvalidCt = isInvalidThumbContentType(resp)
    if (retryInvalidCt) {
      throw new Error(`Thumb fetch returned non-image (${retryInvalidCt}): ${url}`)
    }
  }
  const blob = await resp.blob()
  // 二次检查 abort：防止 fetch 已完成但等待 blob 期间任务已被抢占取消而泄漏 blob URL
  if (signal.aborted) {
    throw createAbortError(`Thumb fetch aborted after blob: ${url}`)
  }
  const blobUrl = URL.createObjectURL(blob)
  return { value: blobUrl, byteSize: blob.size || 1 }
}

function defaultRevokeObjectUrl(url: string): void {
  if (typeof URL !== 'undefined' && typeof URL.revokeObjectURL === 'function') {
    try {
      URL.revokeObjectURL(url)
    } catch {
      // 忽略无效或已释放的 blob URL
    }
  }
}

export function isSpatialThumbPool(value: unknown): value is SpatialThumbPool {
  return (
    value !== null &&
    typeof value === 'object' &&
    (value as { isSpatialThumbPool?: unknown }).isSpatialThumbPool === true &&
    typeof (value as { registerScope?: unknown }).registerScope === 'function'
  )
}

/** 创建可注入的缩略图托管池实例（供全局单例与单测隔离使用） */
export function createSpatialThumbPool(
  options: CreateSpatialThumbPoolOptions = {},
): SpatialThumbPool {
  const revokeObjectUrl = options.revokeObjectUrl ?? defaultRevokeObjectUrl
  const evictListeners = new Set<SpatialEvictListener>()
  const loadListeners = new Set<SpatialLoadListener>()
  const errorListeners = new Set<SpatialErrorListener>()

  if (options.onEvict) evictListeners.add(options.onEvict)
  if (options.onLoad) loadListeners.add(options.onLoad)
  if (options.onError) errorListeners.add(options.onError)

  let scopeSeq = 0
  let activeScopeId: string | null = null

  function notifyEvict(key: string, entry: SpatialLruCacheEntry): void {
    if (typeof entry.value === 'string' && entry.value.startsWith('blob:')) {
      revokeObjectUrl(entry.value)
    }
    for (const listener of evictListeners) {
      try {
        listener(key, entry)
      } catch {
        // 隔离外部监听器异常
      }
    }
  }

  function notifyLoad(key: string, value: unknown): void {
    for (const listener of loadListeners) {
      try {
        listener(key, value)
      } catch {
        // 隔离外部监听器异常
      }
    }
  }

  function notifyError(key: string, error: unknown): void {
    for (const listener of errorListeners) {
      try {
        listener(key, error)
      } catch {
        // 隔离外部监听器异常
      }
    }
  }

  const queue = createSpatialLruQueue<string>({
    maxEntries: options.maxEntries ?? DEFAULT_SHARED_THUMB_MAX_ENTRIES,
    maxBytes: options.maxBytes ?? DEFAULT_SHARED_THUMB_MAX_BYTES,
    maxConcurrency: options.maxConcurrency ?? DEFAULT_SHARED_THUMB_CONCURRENCY,
    taskTimeoutMs: options.taskTimeoutMs ?? DEFAULT_LRU_TASK_TIMEOUT_MS,
    now: options.now,
    timers: options.timers,
    onEvict: notifyEvict,
    onLoad: notifyLoad,
    onError: notifyError,
  })

  function subscribeEvict(listener: SpatialEvictListener): () => void {
    evictListeners.add(listener)
    return () => {
      evictListeners.delete(listener)
    }
  }

  function subscribeLoad(listener: SpatialLoadListener): () => void {
    loadListeners.add(listener)
    return () => {
      loadListeners.delete(listener)
    }
  }

  function subscribeError(listener: SpatialErrorListener): () => void {
    errorListeners.add(listener)
    return () => {
      errorListeners.delete(listener)
    }
  }

  function registerScope(scopeOptions: SpatialThumbScopeOptions = {}): SpatialThumbScopeHandle {
    const scopeId = scopeOptions.scopeId?.trim() || `spatial-scope-${++scopeSeq}`
    const unsubs: Array<() => void> = []
    if (scopeOptions.onEvict) unsubs.push(subscribeEvict(scopeOptions.onEvict))
    if (scopeOptions.onLoad) unsubs.push(subscribeLoad(scopeOptions.onLoad))
    if (scopeOptions.onError) unsubs.push(subscribeError(scopeOptions.onError))
    let scopeDisposed = false

    return {
      scopeId,
      activate() {
        if (scopeDisposed) return 0
        activeScopeId = scopeId
        return queue.cancelOtherScopes(scopeId)
      },
      deactivate() {
        if (activeScopeId === scopeId) activeScopeId = null
        return queue.cancelScope(scopeId)
      },
      isActive: () => !scopeDisposed && activeScopeId === scopeId,
      dispose() {
        if (scopeDisposed) return
        scopeDisposed = true
        if (activeScopeId === scopeId) activeScopeId = null
        queue.cancelScope(scopeId)
        for (const unsub of unsubs) unsub()
        unsubs.length = 0
      },
    }
  }

  return {
    ...queue,
    isSpatialThumbPool: true,
    registerScope,
    getActiveScopeId: () => activeScopeId,
    isScopeActive: (scopeId: string) => activeScopeId === scopeId,
    subscribeEvict,
    subscribeLoad,
    subscribeError,
    fetchThumb: (url, signal, priority = SPATIAL_PRIORITY.VIEWPORT) =>
      fetchSpatialThumbWithSignal(url, signal, priority),
  }
}

let sharedThumbPool: SpatialThumbPool | null = null

/** 获取全站沉浸空间共享缩略图托管池单例（并发 4，保留 2 条浏览器连接给 API） */
export function getSharedSpatialThumbPool(): SpatialThumbPool {
  if (!sharedThumbPool) {
    sharedThumbPool = createSpatialThumbPool()
  }
  return sharedThumbPool
}
