// @role: 沉浸空间有界 LRU 缓冲池与视口优先并发调度队列纯函数核心
import {
  buildSpatialLruKey,
  createSpatialLruCache,
  DEFAULT_LRU_MAX_CONCURRENCY,
  DEFAULT_LRU_MAX_ENTRIES,
  DEFAULT_LRU_TASK_TIMEOUT_MS,
  normalizeBytes,
  normalizeMaxBytes,
  normalizePositiveInt,
  SPATIAL_PRIORITY,
  type SpatialLoadPriority,
  type SpatialLruCacheEntry,
  type SpatialLruEnqueueItem,
  type SpatialLruQueueController,
  type SpatialLruQueueOptions,
  type SpatialLruQueueStats,
  type SpatialLruResult,
  type SpatialLruTaskStatus,
  type SpatialLruTaskValue,
  type SpatialLruTimerApi,
  type SpatialScrollDirection,
} from './spatialLruCache.ts'

export {
  buildSpatialLruKey,
  createSpatialLruCache,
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
  type SpatialLruTaskStatus,
  type SpatialLruTaskValue,
  type SpatialLruTimerApi,
  type SpatialScrollDirection,
}

interface InternalTask<T> {
  key: string
  scopeId: string | undefined
  priority: SpatialLoadPriority
  directionRank: number
  seq: number
  generation: number
  bytes: number
  pinned: boolean
  run: (signal: AbortSignal) => Promise<T | SpatialLruTaskValue<T>>
  abortController: AbortController
  promise: Promise<SpatialLruResult<T>>
  resolve: (result: SpatialLruResult<T>) => void
  settled: boolean
  cancelled: boolean
  timedOut: boolean
  started: boolean
  slotReleased: boolean
  timer: unknown
}

function unwrapTaskResult<T>(
  raw: T | SpatialLruTaskValue<T>,
  fallbackBytes: number,
): { value: T; bytes: number } {
  if (raw !== null && typeof raw === 'object' && 'value' in raw) {
    const rec = raw as unknown as Record<string, unknown>
    const hasValidByteSize =
      'byteSize' in rec && (rec.byteSize === undefined || typeof rec.byteSize === 'number')
    if (hasValidByteSize) {
      const parsedBytes =
        typeof rec.byteSize === 'number' ? normalizeBytes(rec.byteSize) : fallbackBytes
      return { value: rec.value as T, bytes: parsedBytes }
    }
  }
  return { value: raw as T, bytes: fallbackBytes }
}

const DEFAULT_TIMERS: SpatialLruTimerApi = {
  setTimeout: (fn, delayMs) => setTimeout(fn, delayMs),
  clearTimeout: (handle) => clearTimeout(handle as ReturnType<typeof setTimeout>),
}

function normalizePriority(value: SpatialLoadPriority | undefined): SpatialLoadPriority {
  if (
    value === SPATIAL_PRIORITY.VIEWPORT ||
    value === SPATIAL_PRIORITY.NEAR ||
    value === SPATIAL_PRIORITY.BACKGROUND
  ) {
    return value
  }
  return SPATIAL_PRIORITY.NEAR
}

function normalizeDirection(value: SpatialScrollDirection | undefined): SpatialScrollDirection {
  return value === -1 || value === 1 ? value : 0
}

/** 创建沉浸空间有界 LRU 缓冲与视口优先调度队列实例 */
export function createSpatialLruQueue<T = unknown>(
  options: SpatialLruQueueOptions = {},
): SpatialLruQueueController<T> {
  const maxEntries = normalizePositiveInt(options.maxEntries, DEFAULT_LRU_MAX_ENTRIES, 1)
  const maxBytes = normalizeMaxBytes(options.maxBytes)
  const maxConcurrency = normalizePositiveInt(options.maxConcurrency, DEFAULT_LRU_MAX_CONCURRENCY, 1)
  const taskTimeoutMs =
    typeof options.taskTimeoutMs === 'number' && Number.isFinite(options.taskTimeoutMs)
      ? Math.max(0, Math.floor(options.taskTimeoutMs))
      : DEFAULT_LRU_TASK_TIMEOUT_MS
  const now = options.now ?? (() => Date.now())
  const timers = options.timers ?? DEFAULT_TIMERS

  const visibleKeys = new Set<string>()
  const bufferKeys = new Set<string>()
  const pendingQueue: InternalTask<T>[] = []
  const pendingByKey = new Map<string, InternalTask<T>>()
  const inFlightByKey = new Map<string, InternalTask<T>>()

  let activeCount = 0
  let seqCounter = 0
  let currentGeneration = 0
  let paused = false
  let fastScrolling = false
  let direction: SpatialScrollDirection = 0
  let disposed = false
  let misses = 0
  let loaded = 0
  let cancelled = 0
  let failed = 0
  let timedOut = 0

  const store = createSpatialLruCache<T>({
    maxEntries,
    maxBytes,
    now,
    visibleKeys,
    getGeneration: () => currentGeneration,
    onEvict: options.onEvict,
  })

  function safeNotify<A>(cb: ((key: string, arg: A) => void) | undefined, key: string, arg: A): void {
    if (!cb) return
    try {
      cb(key, arg)
    } catch {
      // 隔离外部监听异常，防止破坏队列账本
    }
  }

  function clearTaskTimer(task: InternalTask<T>): void {
    if (task.timer !== null) {
      timers.clearTimeout(task.timer)
      task.timer = null
    }
  }

  function releaseSlot(task: InternalTask<T>): void {
    if (!task.started || task.slotReleased) return
    task.slotReleased = true
    clearTaskTimer(task)
    if (inFlightByKey.get(task.key) === task) inFlightByKey.delete(task.key)
    activeCount = Math.max(0, activeCount - 1)
  }

  function settleCancelled(task: InternalTask<T>, stale: boolean): void {
    if (task.settled) return
    task.settled = true
    task.cancelled = true
    clearTaskTimer(task)
    releaseSlot(task)
    cancelled += 1
    if (task.started) {
      try {
        task.abortController.abort()
      } catch {
        // 忽略 AbortController 边界异常
      }
    }
    task.resolve({
      key: task.key,
      status: 'cancelled',
      value: undefined,
      hit: false,
      stale,
      generation: task.generation,
    })
  }

  function removePendingAt(index: number): InternalTask<T> {
    const task = pendingQueue.splice(index, 1)[0]
    if (pendingByKey.get(task.key) === task) pendingByKey.delete(task.key)
    return task
  }

  function hasQueuedViewportTask(): boolean {
    for (let i = 0; i < pendingQueue.length; i++) {
      if (pendingQueue[i].priority === SPATIAL_PRIORITY.VIEWPORT) return true
    }
    return false
  }

  function countPendingViewportNeed(): number {
    let count = 0
    for (const key of visibleKeys) {
      if (!store.has(key) && !inFlightByKey.has(key)) count += 1
    }
    return count
  }

  function hasPendingViewportNeed(): boolean {
    if (hasQueuedViewportTask()) return true
    return countPendingViewportNeed() > 0
  }

  function preemptInFlightForViewport(keepOutsideBuffer = false): number {
    if (!hasPendingViewportNeed()) return 0
    let count = cancelInFlight(
      (t) => !visibleKeys.has(t.key) && (keepOutsideBuffer ? !bufferKeys.has(t.key) : true),
      true,
    )
    if (!keepOutsideBuffer) return count
    const neededVp = countPendingViewportNeed()
    const freeSlots = Math.max(0, maxConcurrency - activeCount)
    const deficit = neededVp - freeSlots
    if (deficit <= 0) return count
    // 仅当并发槽不足以容纳全部待载视口图时，按最低优/最远距离/最新启动顺序让邻近缓冲让路
    const victims = Array.from(inFlightByKey.values())
      .filter((t) => !visibleKeys.has(t.key))
      .sort((a, b) => b.priority - a.priority || b.directionRank - a.directionRank || b.seq - a.seq)
      .slice(0, deficit)
    if (victims.length > 0) {
      const victimSet = new Set(victims.map((t) => t.key))
      count += cancelInFlight((t) => victimSet.has(t.key), true)
    }
    return count
  }

  function pickNextTaskIndex(): number {
    const blockLower = fastScrolling || hasQueuedViewportTask()
    let bestIdx = -1
    let bestTask: InternalTask<T> | null = null
    for (let i = 0; i < pendingQueue.length; i++) {
      const task = pendingQueue[i]
      if (blockLower && task.priority > SPATIAL_PRIORITY.VIEWPORT) continue
      if (
        bestTask === null ||
        task.priority < bestTask.priority ||
        (task.priority === bestTask.priority && task.directionRank < bestTask.directionRank) ||
        (task.priority === bestTask.priority &&
          task.directionRank === bestTask.directionRank &&
          task.seq < bestTask.seq)
      ) {
        bestTask = task
        bestIdx = i
      }
    }
    return bestIdx
  }

  function startTask(task: InternalTask<T>): void {
    task.started = true
    activeCount += 1
    inFlightByKey.set(task.key, task)

    if (taskTimeoutMs > 0) {
      task.timer = timers.setTimeout(() => {
        task.timer = null
        if (task.settled || task.cancelled) return
        task.settled = true
        task.timedOut = true
        releaseSlot(task)
        timedOut += 1
        try {
          task.abortController.abort()
        } catch {
          // 忽略 AbortController 边界异常
        }
        task.resolve({
          key: task.key,
          status: 'timeout',
          value: undefined,
          hit: false,
          stale: task.generation !== currentGeneration,
          generation: task.generation,
          error: new Error(`Spatial LRU task timed out after ${taskTimeoutMs}ms: ${task.key}`),
        })
        if (!disposed) pump()
      }, taskTimeoutMs)
    }

    let execPromise: Promise<T | SpatialLruTaskValue<T>>
    try {
      execPromise = Promise.resolve(task.run(task.abortController.signal))
    } catch (err) {
      execPromise = Promise.reject(err)
    }

    execPromise
      .then(
        (raw) => {
          releaseSlot(task)
          if (task.settled || task.cancelled || task.timedOut) return
          if (disposed || task.generation !== currentGeneration) {
            settleCancelled(task, true)
            return
          }
          task.settled = true
          const { value, bytes } = unwrapTaskResult(raw, task.bytes)
          store.write(task.key, value, {
            bytes,
            pinned: task.pinned,
            generation: task.generation,
          })
          loaded += 1
          safeNotify(options.onLoad, task.key, value)
          task.resolve({
            key: task.key,
            status: 'loaded',
            value,
            hit: false,
            stale: false,
            generation: task.generation,
          })
        },
        (error) => {
          releaseSlot(task)
          if (task.settled || task.cancelled || task.timedOut) return
          if (disposed || task.generation !== currentGeneration) {
            settleCancelled(task, true)
            return
          }
          task.settled = true
          failed += 1
          safeNotify(options.onError, task.key, error)
          task.resolve({
            key: task.key,
            status: 'failed',
            value: undefined,
            hit: false,
            stale: false,
            generation: task.generation,
            error,
          })
        },
      )
      .finally(() => {
        releaseSlot(task)
        if (!disposed) pump()
      })
  }

  function pump(): void {
    if (disposed || paused) return
    while (activeCount < maxConcurrency) {
      const idx = pickNextTaskIndex()
      if (idx < 0) break
      const task = removePendingAt(idx)
      if (task.generation !== currentGeneration) {
        settleCancelled(task, true)
        continue
      }
      startTask(task)
    }
  }

  function cancelInFlight(predicate: (task: InternalTask<T>) => boolean, stale: boolean): number {
    let count = 0
    for (const [k, task] of Array.from(inFlightByKey.entries())) {
      if (!predicate(task)) continue
      inFlightByKey.delete(k)
      settleCancelled(task, stale)
      count += 1
    }
    return count
  }

  function cancelPending(predicate: (task: InternalTask<T>) => boolean, stale: boolean): number {
    let count = 0
    for (let i = pendingQueue.length - 1; i >= 0; i--) {
      if (!predicate(pendingQueue[i])) continue
      settleCancelled(removePendingAt(i), stale)
      count += 1
    }
    return count
  }

  function applyViewportSets(
    nextVisible: Iterable<string>,
    nextBuffer?: Iterable<string>,
    nextDirection?: SpatialScrollDirection,
  ): void {
    visibleKeys.clear()
    for (const k of nextVisible) if (k) visibleKeys.add(k)
    bufferKeys.clear()
    if (nextBuffer) {
      for (const k of nextBuffer) if (k && !visibleKeys.has(k)) bufferKeys.add(k)
    }
    if (nextDirection !== undefined) direction = normalizeDirection(nextDirection)
    store.promoteKeys(visibleKeys)
  }

  function reprioritizeActiveTasks(demoteOtherToBackground: boolean): void {
    for (let i = 0; i < pendingQueue.length; i++) {
      const task = pendingQueue[i]
      if (visibleKeys.has(task.key)) task.priority = SPATIAL_PRIORITY.VIEWPORT
      else if (bufferKeys.has(task.key)) task.priority = SPATIAL_PRIORITY.NEAR
      else if (demoteOtherToBackground && task.priority < SPATIAL_PRIORITY.BACKGROUND) {
        task.priority = SPATIAL_PRIORITY.BACKGROUND
      }
    }
    for (const task of inFlightByKey.values()) {
      if (visibleKeys.has(task.key)) task.priority = SPATIAL_PRIORITY.VIEWPORT
      else if (bufferKeys.has(task.key)) task.priority = SPATIAL_PRIORITY.NEAR
    }
  }

  function enqueue(item: SpatialLruEnqueueItem<T>): Promise<SpatialLruResult<T>> {
    const key = item.key
    const priority = normalizePriority(item.priority)
    const gen =
      typeof item.generation === 'number' && Number.isFinite(item.generation)
        ? Math.floor(item.generation)
        : currentGeneration
    const bytes = normalizeBytes(item.bytes)
    const directionRank =
      typeof item.directionRank === 'number' && Number.isFinite(item.directionRank)
        ? item.directionRank
        : 0

    if (disposed || gen !== currentGeneration) {
      cancelled += 1
      return Promise.resolve({
        key,
        status: 'cancelled',
        value: undefined,
        hit: false,
        stale: true,
        generation: gen,
      })
    }

    const cached = store.getEntry(key)
    if (cached) {
      if (item.pinned) cached.pinned = true
      return Promise.resolve({
        key,
        status: 'hit',
        value: cached.value,
        hit: true,
        stale: false,
        generation: cached.generation,
      })
    }

    const inFlight = inFlightByKey.get(key)
    if (inFlight && !inFlight.cancelled && inFlight.generation === gen) {
      if (priority < inFlight.priority) inFlight.priority = priority
      if (item.scopeId && !inFlight.scopeId) inFlight.scopeId = item.scopeId
      if (item.pinned) inFlight.pinned = true
      return inFlight.promise
    }

    const queued = pendingByKey.get(key)
    if (queued && !queued.cancelled && queued.generation === gen) {
      if (priority < queued.priority) {
        queued.priority = priority
        queued.seq = ++seqCounter
      }
      if (item.scopeId && !queued.scopeId) queued.scopeId = item.scopeId
      if (directionRank < queued.directionRank) queued.directionRank = directionRank
      if (item.pinned) queued.pinned = true
      if (bytes > 0) queued.bytes = bytes
      pump()
      return queued.promise
    }

    misses += 1
    let resolveFn!: (result: SpatialLruResult<T>) => void
    const promise = new Promise<SpatialLruResult<T>>((resolve) => {
      resolveFn = resolve
    })
    const task: InternalTask<T> = {
      key,
      scopeId: item.scopeId,
      priority,
      directionRank,
      seq: ++seqCounter,
      generation: gen,
      bytes,
      pinned: Boolean(item.pinned),
      run: item.run,
      abortController: new AbortController(),
      promise,
      resolve: resolveFn,
      settled: false,
      cancelled: false,
      timedOut: false,
      started: false,
      slotReleased: false,
      timer: null,
    }
    pendingQueue.push(task)
    pendingByKey.set(key, task)
    pump()
    return promise
  }

  function cancelStale(): number {
    return (
      cancelPending((t) => t.generation !== currentGeneration, true) +
      cancelInFlight((t) => t.generation !== currentGeneration, true)
    )
  }

  function clear(): void {
    cancelPending(() => true, true)
    cancelInFlight(() => true, true)
    store.clear()
    visibleKeys.clear()
    bufferKeys.clear()
  }

  return {
    enqueue,
    set(key, value, opts) {
      if (disposed || !key) return
      if (store.write(key, value, opts)) loaded += 1
    },
    get: (key) => store.get(key),
    peek: (key) => store.peek(key),
    has: (key) => store.has(key),
    touch: (key) => store.touch(key),
    delete: (key) => store.delete(key),
    setPinned: (key, pinned) => store.setPinned(key, pinned),
    isQueued: (key) => pendingByKey.has(key),
    isInFlight: (key) => inFlightByKey.has(key),
    getPriority: (key) =>
      pendingByKey.get(key)?.priority ?? inFlightByKey.get(key)?.priority ?? null,
    cancelKey(key) {
      let didCancel = false
      const idx = pendingQueue.findIndex((t) => t.key === key)
      if (idx >= 0) {
        settleCancelled(removePendingAt(idx), false)
        didCancel = true
      }
      const active = inFlightByKey.get(key)
      if (active) {
        inFlightByKey.delete(key)
        settleCancelled(active, false)
        didCancel = true
      }
      if (didCancel) pump()
      return didCancel
    },
    cancelScope(scopeId, keepKeys) {
      if (!scopeId) return 0
      const shouldCancel = (t: InternalTask<T>) =>
        t.scopeId === scopeId && (!keepKeys || !keepKeys.has(t.key))
      const count =
        cancelPending(shouldCancel, true) +
        cancelInFlight(shouldCancel, true)
      if (count > 0) pump()
      return count
    },
    cancelOtherScopes(activeScopeId) {
      const count =
        cancelPending((t) => t.scopeId !== activeScopeId, true) +
        cancelInFlight((t) => t.scopeId !== activeScopeId, true)
      if (count > 0) pump()
      return count
    },
    getGeneration: () => currentGeneration,
    setGeneration(next) {
      currentGeneration = Number.isFinite(next) ? Math.floor(next) : currentGeneration + 1
      return cancelStale()
    },
    cancelStale,
    setPaused(nextPaused) {
      const flag = Boolean(nextPaused)
      if (paused === flag) return
      paused = flag
      if (paused) cancelInFlight((t) => t.priority >= SPATIAL_PRIORITY.NEAR, false)
      else pump()
    },
    isPaused: () => paused,
    setFastScrolling(active) {
      const flag = Boolean(active)
      if (fastScrolling === flag) return
      fastScrolling = flag
      if (fastScrolling) {
        cancelPending((t) => t.priority >= SPATIAL_PRIORITY.NEAR, false)
        cancelInFlight((t) => t.priority >= SPATIAL_PRIORITY.NEAR, false)
      } else {
        pump()
      }
    },
    isFastScrolling: () => fastScrolling,
    updateViewport(nextVisible, nextBuffer, nextDirection) {
      applyViewportSets(nextVisible, nextBuffer, nextDirection)
      reprioritizeActiveTasks(true)
      preemptInFlightForViewport(true)
      store.evictIfNeeded()
      pump()
    },
    flushLanding(nextVisible, directionalBufferKeys, nextDirection) {
      applyViewportSets(nextVisible, directionalBufferKeys, nextDirection)
      fastScrolling = false
      const keep = (t: InternalTask<T>) => visibleKeys.has(t.key) || bufferKeys.has(t.key)
      const count =
        cancelPending((t) => !keep(t), true) +
        cancelInFlight((t) => !keep(t), true) +
        preemptInFlightForViewport(true)
      reprioritizeActiveTasks(false)
      store.evictIfNeeded()
      pump()
      return count
    },
    drain: pump,
    clear,
    dispose() {
      if (disposed) return
      disposed = true
      clear()
    },
    getStats: () => ({
      size: store.size,
      maxEntries: store.maxEntries,
      totalBytes: store.totalBytes,
      maxBytes: store.maxBytes,
      queued: pendingQueue.length,
      inFlight: activeCount,
      maxConcurrency,
      generation: currentGeneration,
      paused,
      fastScrolling,
      direction,
      visibleCount: visibleKeys.size,
      bufferCount: bufferKeys.size,
      hits: store.hits,
      misses,
      loaded,
      evicted: store.evicted,
      cancelled,
      failed,
      timedOut,
    }),
  }
}
