// @role: 共享缩略图传输池、作用域抢占、VIEWPORT 屏障与 blob URL 回收单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import { createSpatialLruQueue, SPATIAL_PRIORITY } from '../spatialLruQueueCore.ts'
import {
  appendThumbPriorityParam,
  createSpatialThumbPool,
  DEFAULT_SHARED_THUMB_CONCURRENCY,
  fetchSpatialThumbWithSignal,
} from '../spatialThumbTransport.ts'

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

async function flushMicrotasks(rounds = 4): Promise<void> {
  for (let i = 0; i < rounds; i++) {
    await Promise.resolve()
  }
}

test('VIEWPORT barrier blocks NEAR dispatch while any VIEWPORT task is queued, and setFastScrolling cancels in-flight NEAR', async () => {
  const started: string[] = []
  const errors: string[] = []
  const nearGate = createDeferred<string>()
  let nearAborted = false

  const queue = createSpatialLruQueue<string>({
    maxEntries: 20,
    maxConcurrency: 2,
    taskTimeoutMs: 0,
    onError: (key) => errors.push(key),
  })

  // 1. 在途 NEAR 任务被 setFastScrolling(true) 立即取消且槽位 0ms 归还，不触发 onError
  const pNearInFlight = queue.enqueue({
    key: 'tw:near-inflight:0',
    priority: SPATIAL_PRIORITY.NEAR,
    run: (signal) => {
      signal.addEventListener('abort', () => {
        nearAborted = true
      })
      return nearGate.promise
    },
  })
  assert.equal(queue.getStats().inFlight, 1)
  queue.setFastScrolling(true)
  assert.equal(nearAborted, true)
  assert.equal(queue.getStats().inFlight, 0)
  const rNearCancelled = await pNearInFlight
  assert.equal(rNearCancelled.status, 'cancelled')
  assert.equal(errors.length, 0)

  // 被 abort 的卡重新入队可正常加载
  queue.setFastScrolling(false)
  const rNearRetry = await queue.enqueue({
    key: 'tw:near-inflight:0',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: async () => 'recovered-after-abort',
  })
  assert.equal(rNearRetry.status, 'loaded')
  assert.equal(rNearRetry.value, 'recovered-after-abort')

  // 2. VIEWPORT 屏障：并发槽为 2，排队 3 个 VIEWPORT + 2 个 NEAR，前 2 个释放时第 3 个 VIEWPORT 必须先于 NEAR 派发
  const vpGates = [createDeferred<string>(), createDeferred<string>(), createDeferred<string>()]
  const pVp1 = queue.enqueue({
    key: 'tw:vp1:0',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: () => {
      started.push('vp1')
      return vpGates[0].promise
    },
  })
  const pVp2 = queue.enqueue({
    key: 'tw:vp2:0',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: () => {
      started.push('vp2')
      return vpGates[1].promise
    },
  })
  const pNearBlocked = queue.enqueue({
    key: 'tw:near-blocked:0',
    priority: SPATIAL_PRIORITY.NEAR,
    run: async () => {
      started.push('near-blocked')
      return 'near'
    },
  })
  const pVp3 = queue.enqueue({
    key: 'tw:vp3:0',
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: () => {
      started.push('vp3')
      return vpGates[2].promise
    },
  })

  // 仅完成 vp1，此时 vp3 仍在排队，NEAR 不得趁机启动
  vpGates[0].resolve('1')
  await flushMicrotasks()
  assert.deepEqual(started, ['vp1', 'vp2', 'vp3'])
  assert.equal(queue.isQueued('tw:near-blocked:0'), true)

  vpGates[1].resolve('2')
  vpGates[2].resolve('3')
  await Promise.all([pVp1, pVp2, pVp3, pNearBlocked])
  assert.deepEqual(started, ['vp1', 'vp2', 'vp3', 'near-blocked'])
})

test('shared thumb pool switches scopes 3 times, aborts old in-flight, preserves cache, and revokes evicted blob URLs', async () => {
  const revoked: string[] = []
  const evictedByListenerA: string[] = []
  const evictedByListenerB: string[] = []
  const pool = createSpatialThumbPool({
    maxEntries: 3,
    maxConcurrency: DEFAULT_SHARED_THUMB_CONCURRENCY,
    taskTimeoutMs: 0,
    revokeObjectUrl: (url) => revoked.push(url),
  })

  const scope1 = pool.registerScope({
    scopeId: 'folder-1',
    onEvict: (key) => evictedByListenerA.push(key),
  })
  const scope2 = pool.registerScope({
    scopeId: 'folder-2',
    onEvict: (key) => evictedByListenerB.push(key),
  })
  const scope3 = pool.registerScope({ scopeId: 'folder-3' })

  // 1. Scope1 先完成一张图，并挂起一张在途图
  scope1.activate()
  assert.equal(pool.isScopeActive('folder-1'), true)
  const rCached = await pool.enqueue({
    key: 'twitter:1:0::/api/thumb/1/0?h=420&source=twitter',
    scopeId: scope1.scopeId,
    priority: SPATIAL_PRIORITY.NEAR,
    run: async () => ({ value: 'blob:folder1-img1', byteSize: 1024 }),
  })
  assert.equal(rCached.status, 'loaded')
  assert.equal(pool.getStats().totalBytes, 1024)

  const g1 = createDeferred<{ value: string; byteSize: number }>()
  let s1Aborted = false
  const pS1InFlight = pool.enqueue({
    key: 'twitter:2:0::/api/thumb/2/0?h=420&source=twitter',
    scopeId: scope1.scopeId,
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: (signal) => {
      signal.addEventListener('abort', () => {
        s1Aborted = true
      })
      return g1.promise
    },
  })

  // 2. 切到 Scope2 -> 立即中止 Scope1 在途
  scope2.activate()
  assert.equal(pool.isScopeActive('folder-1'), false)
  assert.equal(pool.isScopeActive('folder-2'), true)
  assert.equal(s1Aborted, true)
  const g2 = createDeferred<{ value: string; byteSize: number }>()
  let s2Aborted = false
  const pS2InFlight = pool.enqueue({
    key: 'pixiv:10:0::/api/thumb/10/0?h=420&source=pixiv',
    scopeId: scope2.scopeId,
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: (signal) => {
      signal.addEventListener('abort', () => {
        s2Aborted = true
      })
      return g2.promise
    },
  })

  // 3. 切到 Scope3 -> 立即中止 Scope2 在途，并保留 Scope1 已完成缓存
  scope3.activate()
  assert.equal(pool.isScopeActive('folder-3'), true)
  assert.equal(s2Aborted, true)
  assert.equal((await pS1InFlight).status, 'cancelled')
  assert.equal((await pS2InFlight).status, 'cancelled')

  // 4. 切回 Scope1 -> 已完成缓存（原以 NEAR 预热）以 VIEWPORT 0ms 命中
  scope1.activate()
  let ranAgain = false
  const rHit = await pool.enqueue({
    key: 'twitter:1:0::/api/thumb/1/0?h=420&source=twitter',
    scopeId: scope1.scopeId,
    priority: SPATIAL_PRIORITY.VIEWPORT,
    run: async () => {
      ranAgain = true
      return { value: 'blob:should-not-run', byteSize: 512 }
    },
  })
  assert.equal(rHit.status, 'hit')
  assert.equal(rHit.value, 'blob:folder1-img1')
  assert.equal(ranAgain, false)

  // 5. 验证优先级查询参数附加不影响无 p= 缓存键
  assert.equal(
    appendThumbPriorityParam('/api/thumb/1/0?h=420&source=twitter', SPATIAL_PRIORITY.VIEWPORT),
    '/api/thumb/1/0?h=420&source=twitter&p=0',
  )
  assert.equal(
    appendThumbPriorityParam('/api/thumb/1/0?h=420&p=2&source=twitter', SPATIAL_PRIORITY.NEAR),
    '/api/thumb/1/0?h=420&source=twitter&p=1',
  )

  // 6. Node fallback 返回原始 url 且不崩溃
  const fallbackRes = await fetchSpatialThumbWithSignal(
    '/api/thumb/9/0?h=420&source=twitter',
    new AbortController().signal,
    SPATIAL_PRIORITY.NEAR,
  )
  assert.equal(fallbackRes.value, '/api/thumb/9/0?h=420&source=twitter')

  // 7. 填满超出 maxEntries=3 触发 LRU 淘汰 -> 自动调用 revokeObjectURL 且多个订阅者均收到通知
  pool.set('k:2', 'blob:img2', { bytes: 100 })
  pool.set('k:3', 'blob:img3', { bytes: 100 })
  pool.set('k:4', 'blob:img4', { bytes: 100 })
  assert.deepEqual(revoked, ['blob:folder1-img1'])
  assert.deepEqual(evictedByListenerA, ['twitter:1:0::/api/thumb/1/0?h=420&source=twitter'])
  assert.deepEqual(evictedByListenerB, ['twitter:1:0::/api/thumb/1/0?h=420&source=twitter'])

  scope1.dispose()
  scope2.dispose()
  scope3.dispose()
  g1.resolve({ value: 'blob:late1', byteSize: 1 })
  g2.resolve({ value: 'blob:late2', byteSize: 1 })
})

function createMockThumbResponse(status: number, contentType: string): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers(contentType ? { 'content-type': contentType } : undefined),
    blob: async () =>
      new Blob([new Uint8Array([1, 2, 3, 4])], {
        type: contentType || 'application/octet-stream',
      }),
  } as unknown as Response
}

async function withMockedBrowserThumbEnv(
  mockFetch: typeof fetch,
  run: (getCreateCount: () => number) => Promise<void>,
): Promise<void> {
  const g = globalThis as Record<string, unknown>
  const hadWindow = Object.prototype.hasOwnProperty.call(g, 'window')
  const prevWindow = g.window
  const hadDocument = Object.prototype.hasOwnProperty.call(g, 'document')
  const prevDocument = g.document
  const prevFetch = g.fetch
  const prevCreateObjectUrl = URL.createObjectURL
  let createCount = 0

  g.window = {}
  g.document = {}
  g.fetch = mockFetch
  URL.createObjectURL = () => {
    createCount += 1
    return `blob:mock-${createCount}`
  }
  try {
    await run(() => createCount)
  } finally {
    if (hadWindow) g.window = prevWindow
    else delete g.window
    if (hadDocument) g.document = prevDocument
    else delete g.document
    g.fetch = prevFetch
    URL.createObjectURL = prevCreateObjectUrl
  }
}

test('fetchSpatialThumbWithSignal retries once with cache=reload when stale HTTP cache returns video/mp4', async () => {
  const calls: Array<{ url: string; cache: RequestCache | undefined }> = []
  const mockFetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ url: String(input), cache: init?.cache })
    if (calls.length === 1) {
      return createMockThumbResponse(200, 'video/mp4')
    }
    assert.equal(init?.cache, 'reload')
    return createMockThumbResponse(200, 'image/webp')
  }) as typeof fetch

  await withMockedBrowserThumbEnv(mockFetch, async (getCreateCount) => {
    const res = await fetchSpatialThumbWithSignal(
      '/api/thumb/2132644572241289625/0?h=420&source=twitter',
      new AbortController().signal,
      SPATIAL_PRIORITY.VIEWPORT,
    )
    assert.equal(calls.length, 2)
    assert.equal(calls[0].cache, undefined)
    assert.equal(calls[1].cache, 'reload')
    assert.equal(getCreateCount(), 1)
    assert.equal(res.value, 'blob:mock-1')
  })
})

test('fetchSpatialThumbWithSignal throws and never creates blob URL when response remains non-image', async () => {
  let fetchCount = 0
  const mockFetch = (async () => {
    fetchCount += 1
    return createMockThumbResponse(200, 'video/mp4')
  }) as typeof fetch

  await withMockedBrowserThumbEnv(mockFetch, async (getCreateCount) => {
    await assert.rejects(
      () =>
        fetchSpatialThumbWithSignal(
          '/api/thumb/2132644572241289625/0?h=420&source=twitter',
          new AbortController().signal,
          SPATIAL_PRIORITY.VIEWPORT,
        ),
      /non-image/,
    )
    assert.equal(fetchCount, 2)
    assert.equal(getCreateCount(), 0)
  })
})

