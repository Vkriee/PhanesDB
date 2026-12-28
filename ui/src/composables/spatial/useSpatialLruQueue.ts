// @role: 沉浸空间统一 LRU 缓冲与视口优先图片预加载 Composable
import { onBeforeUnmount, ref, watch, type Ref } from 'vue'
import type { WorkItem } from '../../types/media.ts'
import {
  buildSpatialLruKey,
  createSpatialLruQueue,
  DEFAULT_LRU_MAX_CONCURRENCY,
  DEFAULT_LRU_MAX_ENTRIES,
  DEFAULT_LRU_TASK_TIMEOUT_MS,
  SPATIAL_PRIORITY,
  type SpatialLoadPriority,
  type SpatialLruCacheEntry,
  type SpatialLruEnqueueItem,
  type SpatialLruQueueController,
  type SpatialLruQueueOptions,
  type SpatialLruQueueStats,
  type SpatialLruResult,
  type SpatialLruTaskValue,
  type SpatialScrollDirection,
} from './spatialLruQueueCore.ts'
import {
  fetchSpatialThumbWithSignal,
  getSharedSpatialThumbPool,
  isSpatialThumbPool,
  type SpatialThumbPool,
  type SpatialThumbScopeHandle,
} from './spatialThumbTransport.ts'

export {
  buildSpatialLruKey,
  DEFAULT_LRU_MAX_CONCURRENCY,
  DEFAULT_LRU_MAX_ENTRIES,
  DEFAULT_LRU_TASK_TIMEOUT_MS,
  fetchSpatialThumbWithSignal,
  getSharedSpatialThumbPool,
  SPATIAL_PRIORITY,
  type SpatialLoadPriority,
  type SpatialLruCacheEntry,
  type SpatialLruEnqueueItem,
  type SpatialLruQueueController,
  type SpatialLruQueueOptions,
  type SpatialLruQueueStats,
  type SpatialLruResult,
  type SpatialLruTaskValue,
  type SpatialScrollDirection,
  type SpatialThumbPool,
}

export interface UseSpatialLruQueueOptions extends SpatialLruQueueOptions {
  paused?: Ref<boolean | undefined>
  /** 若为外部传入的队列或托管池实例，则仅绑定作用域控制而不在卸载时 dispose */
  externalQueue?: SpatialLruQueueController<string>
  /** 显式接入全站共享缩略图托管池（默认并发 4，作用域抢占，保留跨目录缓存） */
  useSharedPool?: boolean
  /** 自定义作用域标识 */
  scopeId?: string
  /** 自定义取图传输器（默认 fetch + blob: URL，Node 测试环境自动回退） */
  fetchThumb?: (
    url: string,
    signal: AbortSignal,
    priority?: SpatialLoadPriority,
  ) => Promise<SpatialLruTaskValue<string> | string>
}

export interface SpatialLruQueueBinding extends SpatialLruQueueController<string> {
  readonly scopeId: string | undefined
  /** 每次缓存写入或淘汰递增，用于无双份 Map 漂移的响应式视图读取 */
  cacheVersion: Ref<number>
  isScopeActive: () => boolean
  activateScope: () => number
  deactivateScope: () => number
  cancelCurrentScope: (keepKeys?: ReadonlySet<string>) => number
  fetchThumb: (
    url: string,
    signal: AbortSignal,
    priority?: SpatialLoadPriority,
  ) => Promise<SpatialLruTaskValue<string> | string>
  /** 适配 SpatialMosaicWall / useSpatialMosaicShuffle 的统一取图钩子 */
  preloadImage: (
    url: string,
    work: WorkItem,
    slotId: string,
    priority?: SpatialLoadPriority,
  ) => Promise<boolean>
  /** 将指定作品缩略图按优先级加入预加载队列 */
  enqueueWorkThumb: (
    work: WorkItem,
    url: string,
    priority?: SpatialLoadPriority,
    directionRank?: number,
  ) => Promise<SpatialLruResult<string>>
}

/** 兼容旧调用方的图片预加载器（内部委派给支持 AbortSignal 的传输层） */
export async function loadSpatialImageWithSignal(url: string, signal: AbortSignal): Promise<string> {
  const res = await fetchSpatialThumbWithSignal(url, signal, SPATIAL_PRIORITY.VIEWPORT)
  return res.value
}

export function useSpatialLruQueue(
  options: UseSpatialLruQueueOptions = {},
): SpatialLruQueueBinding {
  const cacheVersion = ref(0)
  const useExternal = Boolean(options.externalQueue)
  const useShared = !useExternal && Boolean(options.useSharedPool)
  const pool: SpatialThumbPool | null = useExternal
    ? isSpatialThumbPool(options.externalQueue)
      ? options.externalQueue
      : null
    : useShared
      ? getSharedSpatialThumbPool()
      : null
  const ownsQueue = !useExternal && !useShared

  const bumpVersion = () => {
    cacheVersion.value += 1
  }

  let scopeHandle: SpatialThumbScopeHandle | null = null
  const queue: SpatialLruQueueController<string> = pool
    ? pool
    : options.externalQueue
      ? options.externalQueue
      : createSpatialLruQueue<string>({
          maxEntries: options.maxEntries ?? DEFAULT_LRU_MAX_ENTRIES,
          maxBytes: options.maxBytes,
          maxConcurrency: options.maxConcurrency ?? DEFAULT_LRU_MAX_CONCURRENCY,
          taskTimeoutMs: options.taskTimeoutMs ?? DEFAULT_LRU_TASK_TIMEOUT_MS,
          now: options.now,
          timers: options.timers,
          onEvict: (key, entry) => {
            bumpVersion()
            options.onEvict?.(key, entry)
          },
          onLoad: (key, value) => {
            bumpVersion()
            options.onLoad?.(key, value)
          },
          onError: options.onError,
        })

  if (pool) {
    scopeHandle = pool.registerScope({
      scopeId: options.scopeId,
      onEvict: (key, entry) => {
        bumpVersion()
        options.onEvict?.(key, entry)
      },
      onLoad: (key, value) => {
        bumpVersion()
        options.onLoad?.(key, value)
      },
      onError: options.onError,
    })
  }

  const scopeId = scopeHandle?.scopeId
  const fetchThumb =
    options.fetchThumb ??
    ((url: string, signal: AbortSignal, priority: SpatialLoadPriority = SPATIAL_PRIORITY.VIEWPORT) =>
      fetchSpatialThumbWithSignal(url, signal, priority))

  function enqueueWorkThumb(
    work: WorkItem,
    url: string,
    priority: SpatialLoadPriority = SPATIAL_PRIORITY.VIEWPORT,
    directionRank = 0,
  ): Promise<SpatialLruResult<string>> {
    const key = buildSpatialLruKey(work, url)
    const cached = queue.peek(key)
    if (cached !== undefined) {
      queue.touch(key)
      return Promise.resolve({
        key,
        status: 'hit',
        value: cached,
        hit: true,
        stale: false,
        generation: queue.getGeneration(),
      })
    }
    if (options.paused?.value) {
      return Promise.resolve({
        key,
        status: 'cancelled',
        value: undefined,
        hit: false,
        stale: false,
        generation: queue.getGeneration(),
      })
    }
    return queue.enqueue({
      key,
      scopeId,
      priority,
      directionRank,
      run: (signal) => fetchThumb(url, signal, priority),
    })
  }

  async function preloadImage(
    url: string,
    work: WorkItem,
    _slotId: string,
    priority: SpatialLoadPriority = SPATIAL_PRIORITY.VIEWPORT,
  ): Promise<boolean> {
    if (!url) return false
    const res = await enqueueWorkThumb(work, url, priority)
    return res.status === 'hit' || res.status === 'loaded'
  }

  function activateScope(): number {
    if (scopeHandle) return scopeHandle.activate()
    queue.setPaused(false)
    return 0
  }

  function deactivateScope(): number {
    if (scopeHandle) return scopeHandle.deactivate()
    if (ownsQueue) queue.setPaused(true)
    return 0
  }

  function cancelCurrentScope(keepKeys?: ReadonlySet<string>): number {
    if (scopeId) return queue.cancelScope(scopeId, keepKeys)
    return queue.cancelStale()
  }

  function isScopeActive(): boolean {
    if (scopeHandle) return scopeHandle.isActive()
    return !options.paused?.value && !queue.isPaused()
  }

  if (options.paused) {
    watch(
      () => Boolean(options.paused?.value),
      (isPaused) => {
        if (scopeHandle) {
          // 共享池严禁调用全局 setPaused，避免隐藏舞台冻结活跃舞台
          if (isPaused) scopeHandle.deactivate()
          else scopeHandle.activate()
        } else if (ownsQueue) {
          queue.setPaused(isPaused)
        }
      },
      { immediate: true },
    )
  } else if (scopeHandle) {
    scopeHandle.activate()
  }

  onBeforeUnmount(() => {
    if (scopeHandle) {
      scopeHandle.dispose()
      scopeHandle = null
    }
    if (ownsQueue) {
      queue.dispose()
    }
  })

  return {
    ...queue,
    scopeId,
    cacheVersion,
    isScopeActive,
    activateScope,
    deactivateScope,
    cancelCurrentScope,
    fetchThumb,
    preloadImage,
    enqueueWorkThumb,
  }
}
