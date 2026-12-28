// @role: 沉浸空间 LRU 缓冲池与视口优先调度队列单测与故障注入验证（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  buildSpatialLruKey,
  createSpatialLruQueue,
  SPATIAL_PRIORITY,
  type SpatialLruTimerApi,
} from '../spatialLruQueueCore.ts'

interface Deferred<T> {
  promise: Promise<T>
  resolve: (value: T) => void
  reject: (err: unknown) => void
}

function createDeferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void
  let reject!: (err: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function createFakeTimers() {
  let nextId = 1
  const pending = new Map<number, { fn: () => void; delayMs: number }>()
  const api: SpatialLruTimerApi = {
    setTimeout: (fn, delayMs) => {
      const id = nextId++
      pending.set(id, { fn, delayMs })
      return id
    },
    clearTimeout: (handle) => {
      pending.delete(handle as number)
    },
  }
  return {
    api,
    pendingCount: () => pending.size,
    flushAll: () => {
      const entries = Array.from(pending.entries())
      pending.clear()
      for (const [, item] of entries) {
        item.fn()
      }
    },
  }
}

async function flushMicrotasks(rounds = 4): Promise<void> {
  for (let i = 0; i < rounds; i++) {
    await Promise.resolve()
  }
}

test('viewport items always preempt near and background items even when enqueued last', async () => {
  const started: string[] = []
  const gate = createDeferred<string>()
  const queue = createSpatialLruQueue<string>({
    maxEntries: 32,
    maxConcurrency: 1,
    taskTimeoutMs: 0,
  })

  // 占位任务先占满唯一并发槽
  const pBlocker = queue.enqueue({
    key: 'src:blocker:0',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: () => gate.promise,
  })

  // 故意按低优 -> 中优 -> 高优顺序入队
  const pBg = queue.enqueue({
    key: 'src:bg:0',
    priority: SPATIAL_PRIORITY.BACKGROUND,
    run: async () => {
      started.push('bg')
      return 'bg'
    },
  })
  const pNear = queue.enqueue({
    key: 'src:near:0',
    priority: SPATIAL_PRIORITY.NEAR,
    run: async () => {
      started.push('near')
      return 'near'
    },
  })
  const pView = queue.enqueue({
    key: 'src:view:0',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: async () => {
      started.push('view')
      return 'view'
    },
  })

  assert.equal(queue.getStats().queued, 3)
  assert.equal(queue.getStats().inFlight, 1)

  gate.resolve('ok')
  await Promise.all([pBlocker, pBg, pNear, pView])

  assert.deepEqual(started, ['view', 'near', 'bg'])
})

test('re-enqueuing or updateViewport upgrades queued item priority to head', async () => {
  const started: string[] = []
  const gate = createDeferred<string>()
  const queue = createSpatialLruQueue<string>({ maxEntries: 16, maxConcurrency: 1, taskTimeoutMs: 0 })

  const pBlocker = queue.enqueue({
    key: 's:0:0',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: () => gate.promise,
  })
  const p1 = queue.enqueue({
    key: 's:1:0',
    priority: SPATIAL_PRIORITY.NEAR,
    run: async () => {
      started.push('s:1:0')
      return '1'
    },
  })
  const p2 = queue.enqueue({
    key: 's:2:0',
    priority: SPATIAL_PRIORITY.BACKGROUND,
    run: async () => {
      started.push('s:2:0')
      return '2'
    },
  })
  const p3 = queue.enqueue({
    key: 's:3:0',
    priority: SPATIAL_PRIORITY.BACKGROUND,
    run: async () => {
      started.push('s:3:0')
      return '3'
    },
  })

  // 通过 enqueue 将 s:3:0 升至 VIEWPORT，通过 updateViewport 将 s:2:0 升至 NEAR
  const p3Dup = queue.enqueue({
    key: 's:3:0',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: async () => {
      started.push('s:3:0-dup')
      return '3-dup'
    },
  })
  assert.equal(p3Dup, p3)
  queue.updateViewport(['s:3:0'], ['s:2:0', 's:1:0'], 1)
  assert.equal(queue.getPriority('s:3:0'), SPATIAL_PRIORITY.VIEWPORT)
  assert.equal(queue.getPriority('s:2:0'), SPATIAL_PRIORITY.NEAR)

  gate.resolve('done')
  await Promise.all([pBlocker, p1, p2, p3])
  assert.equal(started[0], 's:3:0')
})

test('bounded LRU evicts oldest non-visible item and protects visible/pinned entries', () => {
  const evicted: string[] = []
  let tick = 100
  const queue = createSpatialLruQueue<string>({
    maxEntries: 3,
    now: () => ++tick,
    onEvict: (key) => evicted.push(key),
  })

  queue.set('src:a:0', 'A')
  queue.set('src:b:0', 'B')
  queue.set('src:c:0', 'C')
  // 将 a 标记为可见保护；访问 b 使其变为 MRU；c 为最陈旧非可见项
  queue.updateViewport(['src:a:0'])
  assert.equal(queue.get('src:b:0'), 'B')

  // 插入 d 应淘汰 c（而不是更早插入但受视口保护的 a）
  queue.set('src:d:0', 'D')
  assert.deepEqual(evicted, ['src:c:0'])
  assert.equal(queue.has('src:a:0'), true)
  assert.equal(queue.has('src:b:0'), true)
  assert.equal(queue.has('src:c:0'), false)
  assert.equal(queue.has('src:d:0'), true)

  // 全部标记为可见/锁定后超过 maxEntries 也不得误淘
  queue.setPinned('src:b:0', true)
  queue.updateViewport(['src:a:0', 'src:d:0'])
  queue.set('src:e:0', 'E', { pinned: true })
  assert.equal(queue.getStats().size, 4)
  assert.deepEqual(evicted, ['src:c:0'])

  // 解除保护后立即回收至预算内
  queue.setPinned('src:b:0', false)
  queue.setPinned('src:e:0', false)
  queue.updateViewport(['src:a:0'])
  assert.equal(queue.getStats().size, 3)
  assert.equal(evicted.length, 2)
})

test('maxBytes weight budget evicts oldest entries accurately', () => {
  const evicted: string[] = []
  const queue = createSpatialLruQueue<string>({
    maxEntries: 10,
    maxBytes: 100,
    onEvict: (key) => evicted.push(key),
  })

  queue.set('src:1:0', '1', { bytes: 40 })
  queue.set('src:2:0', '2', { bytes: 40 })
  assert.equal(queue.getStats().totalBytes, 80)

  queue.set('src:3:0', '3', { bytes: 40 })
  assert.deepEqual(evicted, ['src:1:0'])
  assert.equal(queue.getStats().totalBytes, 80)
  assert.equal(queue.has('src:2:0'), true)
  assert.equal(queue.has('src:3:0'), true)
})

test('multi-library (source, id) isolation prevents cross-source collisions', async () => {
  const kTwitter = buildSpatialLruKey({ source: 'twitter', id: 42, media_index: 0, work_id: 'w42' })
  const kPixiv = buildSpatialLruKey({ source: 'pixiv', id: 42, media_index: 0, work_id: 'w42' })
  const kTwitterP1 = buildSpatialLruKey({ source: 'twitter', id: 42, media_index: 1, work_id: 'w42' })
  assert.notEqual(kTwitter, kPixiv)
  assert.notEqual(kTwitter, kTwitterP1)
  assert.notEqual(
    buildSpatialLruKey({ source: 'twitter', id: 42, media_index: 0, work_id: 'w42' }, 'h480'),
    buildSpatialLruKey({ source: 'pixiv', id: 42, media_index: 0, work_id: 'w42' }, 'h480'),
  )

  const queue = createSpatialLruQueue<string>({ maxEntries: 10, maxConcurrency: 4 })
  const [r1, r2] = await Promise.all([
    queue.enqueue({ key: kTwitter, priority: SPATIAL_PRIORITY.VIEWPORT, run: async () => 'tw-img' }),
    queue.enqueue({ key: kPixiv, priority: SPATIAL_PRIORITY.VIEWPORT, run: async () => 'px-img' }),
  ])

  assert.equal(r1.value, 'tw-img')
  assert.equal(r2.value, 'px-img')
  assert.equal(queue.get(kTwitter), 'tw-img')
  assert.equal(queue.get(kPixiv), 'px-img')
  assert.equal(queue.getStats().size, 2)
})

test('concurrency limiter never exceeds maxConcurrency under burst load', async () => {
  const maxConcurrency = 6
  let running = 0
  let peak = 0
  const queue = createSpatialLruQueue<number>({ maxEntries: 64, maxConcurrency, taskTimeoutMs: 0 })

  const tasks = Array.from({ length: 24 }, (_, idx) =>
    queue.enqueue({
      key: `src:${idx}:0`,
      priority: idx % 3 === 0 ? SPATIAL_PRIORITY.VIEWPORT : SPATIAL_PRIORITY.NEAR,
      run: async () => {
        running += 1
        peak = Math.max(peak, running)
        await flushMicrotasks(2)
        await new Promise((res) => setTimeout(res, 5))
        running -= 1
        return idx
      },
    }),
  )

  const results = await Promise.all(tasks)
  assert.equal(peak <= maxConcurrency, true, `peak concurrency ${peak} exceeded ${maxConcurrency}`)
  assert.equal(peak, maxConcurrency)
  assert.equal(results.every((r) => r.status === 'loaded'), true)
  assert.equal(queue.getStats().inFlight, 0)
  assert.equal(queue.getStats().queued, 0)
})

test('fault injection: throw, reject, abort, and timeout release slots and allow clean retry', async () => {
  const fakeTimers = createFakeTimers()
  const queue = createSpatialLruQueue<string>({
    maxEntries: 10,
    maxConcurrency: 2,
    taskTimeoutMs: 100,
    timers: fakeTimers.api,
    onEvict: () => {
      throw new Error('evict callback boom')
    },
    onLoad: () => {
      throw new Error('load callback boom')
    },
    onError: () => {
      throw new Error('error callback boom')
    },
  })

  // 1. 同步 throw
  const rThrow = await queue.enqueue({
    key: 's:throw:0',
    run: () => {
      throw new Error('sync boom')
    },
  })
  assert.equal(rThrow.status, 'failed')
  assert.equal(queue.has('s:throw:0'), false)
  assert.equal(queue.getStats().inFlight, 0)

  // 2. 异步 reject
  const rReject = await queue.enqueue({
    key: 's:reject:0',
    run: async () => {
      await Promise.resolve()
      throw new Error('async boom')
    },
  })
  assert.equal(rReject.status, 'failed')
  assert.equal(queue.has('s:reject:0'), false)
  assert.equal(queue.getStats().inFlight, 0)

  // 3. 超时 + 忽略 abort 信号时槽位与重试仍正常
  const hang = createDeferred<string>()
  let aborted = false
  const pTimeout = queue.enqueue({
    key: 's:retry:0',
    run: (signal) => {
      signal.addEventListener('abort', () => {
        aborted = true
      })
      return hang.promise
    },
  })
  assert.equal(fakeTimers.pendingCount(), 1)
  fakeTimers.flushAll()
  const rTimeout = await pTimeout
  assert.equal(rTimeout.status, 'timeout')
  assert.equal(aborted, true)
  assert.equal(queue.has('s:retry:0'), false)

  // 超时后同一 key 可立即重试且成功，并释放旧挂起承诺槽位
  hang.resolve('stale-late-value')
  await flushMicrotasks()
  assert.equal(queue.has('s:retry:0'), false)
  assert.equal(queue.getStats().inFlight, 0)

  const rRetry = await queue.enqueue({
    key: 's:retry:0',
    run: async () => 'recovered-ok',
  })
  assert.equal(rRetry.status, 'loaded')
  assert.equal(rRetry.value, 'recovered-ok')
  assert.equal(queue.get('s:retry:0'), 'recovered-ok')

  // 4. LRU 计数在抛错/超时/外部回调异常后保持精确
  const stats = queue.getStats()
  assert.equal(stats.size, 1)
  assert.equal(stats.failed, 2)
  assert.equal(stats.timedOut, 1)
  assert.equal(stats.inFlight, 0)
  assert.equal(stats.queued, 0)

  // 验证损坏的 onEvict 也不会破坏缓存清理
  assert.equal(queue.delete('s:retry:0'), true)
  assert.equal(queue.getStats().size, 0)
})

test('generation switch cancels stale queued/in-flight tasks and discards late results', async () => {
  const late = createDeferred<string>()
  let abortFired = false
  const queue = createSpatialLruQueue<string>({ maxEntries: 10, maxConcurrency: 1, taskTimeoutMs: 0 })

  const pOldInFlight = queue.enqueue({
    key: 's:old:0',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: (signal) => {
      signal.addEventListener('abort', () => {
        abortFired = true
      })
      return late.promise
    },
  })
  const pOldQueued = queue.enqueue({
    key: 's:oldq:0',
    priority: SPATIAL_PRIORITY.NEAR,
    run: async () => 'old-queued',
  })

  const cancelledCount = queue.setGeneration(queue.getGeneration() + 1)
  assert.equal(cancelledCount, 2)
  assert.equal(abortFired, true)

  const [rOldInFlight, rOldQueued] = await Promise.all([pOldInFlight, pOldQueued])
  assert.equal(rOldInFlight.status, 'cancelled')
  assert.equal(rOldInFlight.stale, true)
  assert.equal(rOldQueued.status, 'cancelled')
  assert.equal(rOldQueued.stale, true)

  // 旧代际任务即便忽略 abort 并在之后 resolve，也绝不能污染新代际缓存
  late.resolve('poison-from-gen-0')
  await flushMicrotasks()
  assert.equal(queue.has('s:old:0'), false)
  assert.equal(queue.getStats().inFlight, 0)

  // 显式传旧代际号的任务直接取消且不执行
  let ranStale = false
  const rExplicitStale = await queue.enqueue({
    key: 's:explicit-stale:0',
    generation: 0,
    run: async () => {
      ranStale = true
      return 'bad'
    },
  })
  assert.equal(rExplicitStale.status, 'cancelled')
  assert.equal(rExplicitStale.stale, true)
  assert.equal(ranStale, false)

  // 新代际任务正常入队与缓存
  const rNew = await queue.enqueue({
    key: 's:old:0',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: async () => 'fresh-gen-1',
  })
  assert.equal(rNew.status, 'loaded')
  assert.equal(rNew.value, 'fresh-gen-1')
  assert.equal(queue.get('s:old:0'), 'fresh-gen-1')
})

test('setPaused, setFastScrolling, and flushLanding follow preemption contract', async () => {
  const executed: string[] = []
  const queue = createSpatialLruQueue<string>({ maxEntries: 16, maxConcurrency: 2, taskTimeoutMs: 0 })

  // 1. 暂停状态下不派发新任务，恢复后按优先级执行
  queue.setPaused(true)
  assert.equal(queue.isPaused(), true)
  const pBg = queue.enqueue({
    key: 's:bg:0',
    priority: SPATIAL_PRIORITY.BACKGROUND,
    run: async () => {
      executed.push('bg')
      return 'bg'
    },
  })
  const pView = queue.enqueue({
    key: 's:view:0',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: async () => {
      executed.push('view')
      return 'view'
    },
  })
  await flushMicrotasks()
  assert.deepEqual(executed, [])
  assert.equal(queue.getStats().queued, 2)

  queue.setPaused(false)
  await Promise.all([pBg, pView])
  assert.deepEqual(executed, ['view', 'bg'])

  // 2. 高速滚动期间仅允许 VIEWPORT 执行，抑制 NEAR 与 BACKGROUND
  executed.length = 0
  queue.setFastScrolling(true)
  assert.equal(queue.isFastScrolling(), true)
  const pTransientNear = queue.enqueue({
    key: 's:pass-near:0',
    priority: SPATIAL_PRIORITY.NEAR,
    run: async () => {
      executed.push('pass-near')
      return 'pass-near'
    },
  })
  const pTransientBg = queue.enqueue({
    key: 's:pass-bg:0',
    priority: SPATIAL_PRIORITY.BACKGROUND,
    run: async () => {
      executed.push('pass-bg')
      return 'pass-bg'
    },
  })
  const pFastView = queue.enqueue({
    key: 's:fast-view:0',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: async () => {
      executed.push('fast-view')
      return 'fast-view'
    },
  })
  await pFastView
  await flushMicrotasks()
  assert.deepEqual(executed, ['fast-view'])
  assert.equal(queue.getStats().queued, 2)

  // 3. flushLanding 取消途经旧任务，解除 fastScrolling，抢占加载落点视口与方向缓冲
  const pLandView = queue.enqueue({
    key: 's:land-view:0',
    priority: SPATIAL_PRIORITY.BACKGROUND,
    run: async () => {
      executed.push('land-view')
      return 'land-view'
    },
  })
  const pLandBuf = queue.enqueue({
    key: 's:land-buf:0',
    priority: SPATIAL_PRIORITY.BACKGROUND,
    run: async () => {
      executed.push('land-buf')
      return 'land-buf'
    },
  })

  // 先暂停以便检验 flushLanding 后的取消/升级状态，再立刻放行执行
  const cancelled = queue.flushLanding(['s:land-view:0'], ['s:land-buf:0'], 1)
  assert.equal(cancelled, 2)
  assert.equal(queue.isFastScrolling(), false)
  assert.equal(queue.getStats().direction, 1)

  const [rTN, rTB, rLV, rLB] = await Promise.all([pTransientNear, pTransientBg, pLandView, pLandBuf])
  assert.equal(rTN.status, 'cancelled')
  assert.equal(rTB.status, 'cancelled')
  assert.equal(rLV.status, 'loaded')
  assert.equal(rLB.status, 'loaded')
  assert.deepEqual(executed, ['fast-view', 'land-view', 'land-buf'])
})

test('directionRank orders forward buffer ahead of backward buffer within same priority', async () => {
  const gate = createDeferred<string>()
  const started: string[] = []
  const queue = createSpatialLruQueue<string>({ maxEntries: 16, maxConcurrency: 1, taskTimeoutMs: 0 })

  const p0 = queue.enqueue({ key: 's:g:0', priority: SPATIAL_PRIORITY.VIEWPORT, run: () => gate.promise })
  const pBack = queue.enqueue({
    key: 's:back:0',
    priority: SPATIAL_PRIORITY.NEAR,
    directionRank: 1,
    run: async () => {
      started.push('back')
      return 'back'
    },
  })
  const pFwd = queue.enqueue({
    key: 's:fwd:0',
    priority: SPATIAL_PRIORITY.NEAR,
    directionRank: 0,
    run: async () => {
      started.push('fwd')
      return 'fwd'
    },
  })

  gate.resolve('ok')
  await Promise.all([p0, pBack, pFwd])
  assert.deepEqual(started, ['fwd', 'back'])
})

test('cache hit and in-flight deduplication avoid redundant work', async () => {
  let runs = 0
  const gate = createDeferred<string>()
  const queue = createSpatialLruQueue<string>({ maxEntries: 10, maxConcurrency: 2, taskTimeoutMs: 0 })

  const p1 = queue.enqueue({
    key: 's:dup:0',
    run: () => {
      runs += 1
      return gate.promise
    },
  })
  const p2 = queue.enqueue({
    key: 's:dup:0',
    run: async () => {
      runs += 1
      return 'should-not-run'
    },
  })
  assert.equal(p1, p2)
  gate.resolve('shared')
  const [r1, r2] = await Promise.all([p1, p2])
  assert.equal(runs, 1)
  assert.equal(r1.status, 'loaded')
  assert.equal(r2.value, 'shared')

  const rHit = await queue.enqueue({
    key: 's:dup:0',
    run: async () => {
      runs += 1
      return 'should-not-run-again'
    },
  })
  assert.equal(runs, 1)
  assert.equal(rHit.status, 'hit')
  assert.equal(rHit.hit, true)
  assert.equal(rHit.value, 'shared')
  assert.equal(queue.getStats().hits, 1)
})

test('updateViewport preserves in-flight NEAR tasks when free slots cover VIEWPORT demand and preempts only farthest on deficit', async () => {
  const aborted: string[] = []
  const queue = createSpatialLruQueue<string>({ maxEntries: 16, maxConcurrency: 3, taskTimeoutMs: 0 })
  const gates = new Map<string, Deferred<string>>()

  const spawn = (key: string, rank: number) => {
    const g = createDeferred<string>()
    gates.set(key, g)
    return queue.enqueue({
      key,
      priority: SPATIAL_PRIORITY.NEAR,
      directionRank: rank,
      run: (signal) => {
        signal.addEventListener('abort', () => aborted.push(key))
        return g.promise
      },
    })
  }

  // 1. 仅占 2/3 槽，有 1 个空槽足够容纳 1 个新视口任务 -> 不误杀在途 NEAR
  const p1 = spawn('buf:10', 10)
  const p2 = spawn('buf:20', 20)
  queue.updateViewport(['vp:1'], ['buf:10', 'buf:20'], 1)
  assert.deepEqual(aborted, [])

  // 2. 占满 3/3 槽，此时新出现 1 个视口需求（缺口=1）-> 仅取消最远的 buf:50
  const p3 = spawn('buf:50', 50)
  queue.updateViewport(['vp:1'], ['buf:10', 'buf:20', 'buf:50'], 1)
  assert.deepEqual(aborted, ['buf:50'])
  assert.equal(queue.isInFlight('buf:10'), true)
  assert.equal(queue.isInFlight('buf:20'), true)

  // 3. cancelScope 支持 keepKeys，保留视口内任务并中止其余任务
  const pScopeKeep = queue.enqueue({
    key: 'sc:keep',
    scopeId: 'folder-a',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: () => createDeferred<string>().promise,
  })
  const pScopeDrop = queue.enqueue({
    key: 'sc:drop',
    scopeId: 'folder-a',
    priority: SPATIAL_PRIORITY.NEAR,
    run: () => createDeferred<string>().promise,
  })
  const cancelledCount = queue.cancelScope('folder-a', new Set(['sc:keep']))
  assert.equal(cancelledCount, 1)
  assert.equal((await pScopeDrop).status, 'cancelled')
  assert.equal(queue.isQueued('sc:keep') || queue.isInFlight('sc:keep'), true)
  queue.cancelScope('folder-a')
  assert.equal((await pScopeKeep).status, 'cancelled')

  gates.get('buf:10')!.resolve('10')
  gates.get('buf:20')!.resolve('20')
  gates.get('buf:50')!.resolve('50')
  const [r1, r2, r3] = await Promise.all([p1, p2, p3])
  assert.equal(r1.status, 'loaded')
  assert.equal(r2.status, 'loaded')
  assert.equal(r3.status, 'cancelled')
})
