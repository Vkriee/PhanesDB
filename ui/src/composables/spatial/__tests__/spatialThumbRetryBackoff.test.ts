// @role: Spatial 缩略图阶梯退避、解码失败解耦与定时器清理单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import { computed, ref } from 'vue'
import {
  AUTO_THUMB_RETRY_COOLDOWN_MS,
  AUTO_THUMB_RETRY_DELAYS_MS,
  createSpatialCardCooldownRetry,
  createSpatialThumbFailureTracker,
  MAX_AUTO_THUMB_RETRIES,
  MAX_COOLDOWN_RETRY_CYCLES,
} from '../useSpatialThumbRetry.ts'
import { computeSpatialRailLayout, type SpatialRailCard } from '../spatialRailLayoutCore.ts'
import { useRailFastScrollBridge } from '../useRailFastScrollBridge.ts'
import { useSpatialLruQueue } from '../useSpatialLruQueue.ts'
import { createSpatialThumbPool } from '../spatialThumbTransport.ts'

function makeCard(index: number, source = 'twitter'): SpatialRailCard {
  const id = index + 1
  return {
    key: `${source}:${id}:0`,
    index,
    row: 0,
    x: index * 300,
    y: 0,
    width: 280,
    height: 420,
    item: {
      id,
      source,
      work_id: `w_${id}`,
      creator_id: 1,
      title: `Work ${id}`,
      content_text: '',
      is_favorite: false,
      published_at: 1700000000 + index,
      media_count: 1,
      has_video: false,
      cover_rel_path: `covers/${id}.jpg`,
      cover_type: 'image',
      cover_width: 800,
      cover_height: 1200,
      cover_duration_ms: 0,
      tags: [],
      author_handle: '@artist',
      author_name: 'Artist',
      like_count: 0,
      retweet_count: 0,
      view_count: 0,
    },
  }
}

test('clearFailedFlag preserves retry count so fetch-200 + img-error cannot loop infinitely', (t) => {
  assert.deepEqual([...AUTO_THUMB_RETRY_DELAYS_MS], [1_500, 4_000])
  assert.equal(MAX_AUTO_THUMB_RETRIES, 2)
  assert.equal(AUTO_THUMB_RETRY_COOLDOWN_MS, 12_000)
  assert.equal(MAX_COOLDOWN_RETRY_CYCLES, 2)

  let nowMs = 10_000
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const card = makeCard(0, 'twitter')
  const cacheKey = `${card.item.source}:${card.item.id}:0::/api/thumb/${card.item.id}/0?h=420&source=${card.item.source}`
  const tracker = createSpatialThumbFailureTracker(() => false, { now: () => nowMs })
  const blobCache = new Map<string, string>()

  let fetchCount = 0
  let markFailedCalls = 0
  let cardRetry: ReturnType<typeof createSpatialCardCooldownRetry>

  function simulateFetchAndImgDecodeError(): void {
    fetchCount += 1
    blobCache.set(cacheKey, `blob:corrupt-${fetchCount}`)
    // fetch 返回 HTTP 200 后仅清除 UI 失败标，绝不清零 failedMeta 重试计数
    tracker.clearFailedFlag(cacheKey)
    // 随后 <img> 解码该损坏 blob 失败触发 onError
    const syncRetried = cardRetry.onError(card)
    assert.equal(syncRetried, false, 'onError must never trigger 0ms synchronous retry')
  }

  cardRetry = createSpatialCardCooldownRetry({
    maxKeys: 32,
    canRetryCard: () => tracker.canRetry(cacheKey),
    getRetryDelayMs: () => tracker.getNextRetryDelayMs(cacheKey),
    markCardFailed: () => {
      markFailedCalls += 1
      tracker.markFailed(cacheKey)
      blobCache.delete(cacheKey)
    },
    retryBrokenCard: () => {
      if (!tracker.consumeRetry(cacheKey)) return false
      simulateFetchAndImgDecodeError()
      return true
    },
  })

  // 初试 #1
  simulateFetchAndImgDecodeError()
  assert.equal(fetchCount, 1)
  assert.equal(markFailedCalls, 1)
  assert.equal(blobCache.has(cacheKey), false, 'corrupt blob must be evicted immediately on img error')
  assert.equal(tracker.getNextRetryDelayMs(cacheKey), 1_500)

  // 未满 1500ms 绝不重发
  nowMs += 1_499
  t.mock.timers.tick(1_499)
  assert.equal(fetchCount, 1)

  // 推进满 1500ms (+50ms 缓冲) -> 重试 #2
  nowMs += 51
  t.mock.timers.tick(51)
  assert.equal(fetchCount, 2)
  assert.equal(blobCache.has(cacheKey), false)
  assert.equal(tracker.getNextRetryDelayMs(cacheKey), 4_000)

  // 推进满 4000ms (+50ms 缓冲) -> 重试 #3
  nowMs += 4_050
  t.mock.timers.tick(4_050)
  assert.equal(fetchCount, 3)
  assert.equal(tracker.getNextRetryDelayMs(cacheKey), 12_000)

  // 推进第 1 轮长冷却 12000ms (+50ms) -> 重试 #4
  nowMs += 12_050
  t.mock.timers.tick(12_050)
  assert.equal(fetchCount, 4)
  assert.equal(tracker.getNextRetryDelayMs(cacheKey), 12_000)

  // 推进第 2 轮长冷却 12000ms (+50ms) -> 重试 #5
  nowMs += 12_050
  t.mock.timers.tick(12_050)
  assert.equal(fetchCount, 5)
  assert.equal(markFailedCalls, 5)
  assert.equal(tracker.getNextRetryDelayMs(cacheKey), null)
  assert.equal(tracker.canRetry(cacheKey), false)
  assert.equal(tracker.tryConsumeCooldownRetry(cacheKey), false)

  // 继续等待长时间不再产生任何新请求
  nowMs += 120_000
  t.mock.timers.tick(120_000)
  assert.equal(fetchCount, 5)
  assert.equal(blobCache.has(cacheKey), false)

  cardRetry.clearAll()
})

test('tracker enforces stepped backoff delays before allowing retry', () => {
  let nowMs = 5_000
  const tracker = createSpatialThumbFailureTracker(() => false, { now: () => nowMs })
  const key = 'twitter:42:0::/api/thumb/42/0?h=420&source=twitter'

  assert.equal(tracker.getNextRetryDelayMs(''), null)
  assert.equal(tracker.tryConsumeCooldownRetry('unknown:key'), false)
  assert.equal(tracker.getNextRetryDelayMs(key), 0)
  assert.equal(tracker.canRetry(key), true)

  // 初次失败
  tracker.markFailed(key)
  for (const elapsed of [0, 180, 520, 1_499]) {
    nowMs = 5_000 + elapsed
    assert.equal(tracker.canRetry(key), false)
    assert.equal(tracker.consumeRetry(key), false)
    assert.equal(tracker.tryConsumeCooldownRetry(key), false)
    assert.equal(tracker.getNextRetryDelayMs(key), 1_500 - elapsed)
  }

  // 1500ms 放行第 1 次退避重试
  nowMs = 5_000 + 1_500
  assert.equal(tracker.getNextRetryDelayMs(key), 0)
  assert.equal(tracker.canRetry(key), true)
  assert.equal(tracker.consumeRetry(key), true)

  // 再次失败，进入 4000ms 档位
  tracker.markFailed(key)
  const fail2At = nowMs
  assert.equal(tracker.getNextRetryDelayMs(key), 4_000)
  nowMs = fail2At + 3_999
  assert.equal(tracker.canRetry(key), false)
  assert.equal(tracker.consumeRetry(key), false)
  assert.equal(tracker.getNextRetryDelayMs(key), 1)

  // 4000ms 放行第 2 次退避重试
  nowMs = fail2At + 4_000
  assert.equal(tracker.getNextRetryDelayMs(key), 0)
  assert.equal(tracker.consumeRetry(key), true)

  // 再次失败，进入长冷却第 1 轮（12000ms）
  tracker.markFailed(key)
  const fail3At = nowMs
  nowMs = fail3At + 11_999
  assert.equal(tracker.canRetry(key), false)
  assert.equal(tracker.consumeRetry(key), false)
  assert.equal(tracker.tryConsumeCooldownRetry(key), false)
  assert.equal(tracker.getNextRetryDelayMs(key), 1)

  nowMs = fail3At + 12_000
  assert.equal(tracker.tryConsumeCooldownRetry(key), true)

  // 长冷却第 2 轮（12000ms）
  tracker.markFailed(key)
  const fail4At = nowMs
  nowMs = fail4At + 11_999
  assert.equal(tracker.canRetry(key), false)
  nowMs = fail4At + 12_000
  assert.equal(tracker.consumeRetry(key), true)

  // 第 2 轮后彻底耗尽
  tracker.markFailed(key)
  nowMs += 60_000
  assert.equal(tracker.getNextRetryDelayMs(key), null)
  assert.equal(tracker.canRetry(key), false)
  assert.equal(tracker.consumeRetry(key), false)
  assert.equal(tracker.tryConsumeCooldownRetry(key), false)
})

test('clearFailed on genuine img load resets backoff and retry counters', () => {
  let nowMs = 1_000
  const tracker = createSpatialThumbFailureTracker(() => false, { now: () => nowMs })
  const key = 'danbooru:77:0::/api/thumb/77/0?h=420&source=danbooru'

  tracker.markFailed(key)
  nowMs += 1_500
  assert.equal(tracker.consumeRetry(key), true)
  tracker.markFailed(key)
  assert.equal(tracker.getNextRetryDelayMs(key), 4_000)

  // 真正 <img> @load 成功后彻底清空退避状态
  tracker.clearFailed(key)
  assert.equal(tracker.isFailed(key), false)
  assert.equal(tracker.getNextRetryDelayMs(key), 0)
  assert.equal(tracker.canRetry(key), true)

  // 后续若再次失败，重新从 1500ms 档位起算
  tracker.markFailed(key)
  assert.equal(tracker.getNextRetryDelayMs(key), 1_500)
})

test('duplicate onError while timer pending does not reschedule or reset lastFailedAt', (t) => {
  let nowMs = 2_000
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const card = makeCard(1, 'twitter')
  const key = `${card.item.source}:${card.item.id}:0::/api/thumb/${card.item.id}/0?h=420&source=${card.item.source}`
  const tracker = createSpatialThumbFailureTracker(() => false, { now: () => nowMs })

  let markCalls = 0
  let retryCalls = 0
  const cardRetry = createSpatialCardCooldownRetry({
    maxKeys: 32,
    canRetryCard: () => tracker.canRetry(key),
    getRetryDelayMs: () => tracker.getNextRetryDelayMs(key),
    markCardFailed: () => {
      markCalls += 1
      tracker.markFailed(key)
    },
    retryBrokenCard: () => {
      retryCalls += 1
      return tracker.consumeRetry(key)
    },
  })

  assert.equal(cardRetry.onError(card), false)
  assert.equal(markCalls, 1)

  // 500ms 后重复触发 onError 不得刷新 lastFailedAt 或推迟定时器
  nowMs += 500
  t.mock.timers.tick(500)
  assert.equal(cardRetry.onError(card), false)
  assert.equal(markCalls, 1)
  assert.equal(tracker.getNextRetryDelayMs(key), 1_000)

  // 再过 1050ms（总计 1550ms），原定时器准点触发
  nowMs += 1_050
  t.mock.timers.tick(1_050)
  assert.equal(retryCalls, 1)

  cardRetry.clearAll()
})

test('offscreen card skips timer retry, clearAll cancels timers, and file_saved revives exhausted card', (t) => {
  let nowMs = 0
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const cardA = makeCard(0, 'alpha')
  const cardB = makeCard(1, 'alpha')
  const keyA = `${cardA.item.source}:${cardA.item.id}:0::/api/thumb/${cardA.item.id}/0?h=420&source=${cardA.item.source}`
  const keyB = `${cardB.item.source}:${cardB.item.id}:0::/api/thumb/${cardB.item.id}/0?h=420&source=${cardB.item.source}`
  const tracker = createSpatialThumbFailureTracker(() => false, { now: () => nowMs })
  const visible = new Set<string>([cardA.key, cardB.key])
  const retried: string[] = []

  const cardRetry = createSpatialCardCooldownRetry({
    maxKeys: 32,
    canRetryCard: (c) => tracker.canRetry(c.key === cardA.key ? keyA : keyB),
    getRetryDelayMs: (c) => tracker.getNextRetryDelayMs(c.key === cardA.key ? keyA : keyB),
    markCardFailed: (c) => tracker.markFailed(c.key === cardA.key ? keyA : keyB),
    isCardVisible: (k) => visible.has(k),
    retryBrokenCard: (c) => {
      retried.push(c.key)
      return tracker.consumeRetry(c.key === cardA.key ? keyA : keyB)
    },
  })

  // cardA 退避期间滚出视口 -> 到期跳过并清除过期 failedKeys
  cardRetry.onError(cardA)
  assert.equal(cardRetry.isFailed(cardA.key), true)
  visible.delete(cardA.key)
  nowMs += 1_550
  t.mock.timers.tick(1_550)
  assert.deepEqual(retried, [])
  assert.equal(cardRetry.isFailed(cardA.key), false)

  // cardB 在 clearAll 后不得再触发定时器
  visible.add(cardB.key)
  cardRetry.onError(cardB)
  cardRetry.clearAll()
  nowMs += 2_000
  t.mock.timers.tick(2_000)
  assert.deepEqual(retried, [])

  // cardA 耗尽全部自动重试后彻底锁死
  for (const wait of [1_500, 4_000, 12_000, 12_000]) {
    nowMs += wait
    assert.equal(tracker.consumeRetry(keyA), true)
    tracker.markFailed(keyA)
  }
  assert.equal(tracker.getNextRetryDelayMs(keyA), null)
  assert.equal(tracker.canRetry(keyA), false)
  assert.equal(tracker.getRetryToken(keyA), 0)

  // WS file_saved 增量事件到达 -> 立即复活并递增 retryToken
  const cleared = tracker.clearFailedByWorkIds('ALPHA', [cardA.item.id])
  assert.deepEqual(cleared, [keyA])
  assert.equal(tracker.canRetry(keyA), true)
  assert.equal(tracker.getNextRetryDelayMs(keyA), 0)
  assert.ok(tracker.getRetryToken(keyA) >= 1)

  cardRetry.clearAll()
})

test('retrying one broken card via healViewportCards without allowClearFailed does not retry sibling failed cards', async () => {
  let nowMs = 1_000
  const cardAItem = makeCard(0, 'twitter').item
  const cardBItem = makeCard(1, 'twitter').item
  const items = ref([cardAItem, cardBItem])
  const scrollLeft = ref(0)
  const viewportWidth = ref(1_200)
  const paused = ref(false)
  const layout = computed(() =>
    computeSpatialRailLayout(items.value, {}, {
      viewportWidth: viewportWidth.value,
      viewportHeight: 600,
      density: 'active',
    }),
  )
  const maxScrollLeft = computed(() => Math.max(0, layout.value.totalWidth - viewportWidth.value))
  const [cardA, cardB] = layout.value.cards
  const resolveThumbUrl = (it: typeof cardAItem) => `/api/thumb/${it.id}/0?h=420&source=${it.source}`
  const keyA = `${cardA.item.source}:${cardA.item.id}:0::${resolveThumbUrl(cardA.item)}`
  const keyB = `${cardB.item.source}:${cardB.item.id}:0::${resolveThumbUrl(cardB.item)}`

  const tracker = createSpatialThumbFailureTracker(() => false, { now: () => nowMs })
  tracker.markFailed(keyA)
  tracker.markFailed(keyB)
  // 推进满退避等待时间：A、B 均已允许重试
  nowMs += AUTO_THUMB_RETRY_DELAYS_MS[0]
  assert.equal(tracker.canRetry(keyA), true)
  assert.equal(tracker.canRetry(keyB), true)

  const fetchedUrls: string[] = []
  const pool = createSpatialThumbPool({ maxEntries: 16, maxConcurrency: 4, taskTimeoutMs: 0 })
  const lruQueue = useSpatialLruQueue({
    externalQueue: pool,
    paused,
    scopeId: 'single-card-isolation-test',
    fetchThumb: async (url, signal) => {
      if (signal.aborted) throw new Error('aborted')
      fetchedUrls.push(url)
      return { value: `blob:${url}`, byteSize: 32 }
    },
  })

  const bridge = useRailFastScrollBridge({
    scrollLeft,
    viewportWidth,
    maxScrollLeft,
    layout,
    items,
    paused,
    resolveThumbUrl,
    lruQueue,
    isThumbFailed: tracker.isFailed,
    getThumbRetryToken: tracker.getRetryToken,
    onThumbRetryCooldown: tracker.tryConsumeCooldownRetry,
    onThumbLoadFailed: tracker.markFailed,
    onThumbLoadSuccess: tracker.clearFailedFlag,
  })

  // 仅对卡片 A 执行单卡重试，不传 allowClearFailed
  assert.equal(tracker.consumeRetry(keyA), true)
  bridge.healViewportCards({
    forceIndices: [cardA.index],
    currentScrollLeft: scrollLeft.value,
    reason: 'probe',
  })
  for (let i = 0; i < 12; i++) await Promise.resolve()

  assert.deepEqual(fetchedUrls, [resolveThumbUrl(cardA.item)])
  assert.equal(tracker.isFailed(keyA), false)
  assert.equal(tracker.isFailed(keyB), true)
  assert.equal(pool.has(keyA), true)
  assert.equal(pool.has(keyB), false)
  // 确认卡片 B 仍可后续独立重试（未被连带消耗）
  assert.equal(tracker.canRetry(keyB), true)
})

test('sweepVisible clears stale failedKeys when retry is already in-flight/queued/cached without double retrying', (t) => {
  let nowMs = 1_000
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const card = makeCard(0, 'twitter')
  const key = `${card.item.source}:${card.item.id}:0::/api/thumb/${card.item.id}/0?h=420&source=${card.item.source}`
  const tracker = createSpatialThumbFailureTracker(() => false, { now: () => nowMs })
  let retryState = { inFlight: false, queued: false, cached: false }
  let retryBrokenCalls = 0

  const cardRetry = createSpatialCardCooldownRetry({
    maxKeys: 32,
    canRetryCard: () => tracker.canRetry(key),
    getRetryDelayMs: () => tracker.getNextRetryDelayMs(key),
    markCardFailed: () => tracker.markFailed(key),
    shouldClearStaleFailed: () => retryState.inFlight || retryState.queued || retryState.cached,
    retryBrokenCard: () => {
      retryBrokenCalls += 1
      return tracker.consumeRetry(key)
    },
  })

  // 模拟：卡片失败后进入 failedKeys（此时未满 1500ms）
  cardRetry.onError(card)
  assert.equal(cardRetry.isFailed(card.key), true)

  // 推进满退避时间；模拟滚回视口时 syncViewportQueue 先抢跑 tryConsumeCooldownRetry 并入队
  nowMs += AUTO_THUMB_RETRY_DELAYS_MS[0]
  assert.equal(tracker.tryConsumeCooldownRetry(key), true)
  assert.equal(tracker.canRetry(key), false)
  retryState = { inFlight: true, queued: false, cached: false }

  // 紧随其后的 sweepVisible 须清理过期 failedKeys（让 <img> 可展示），且不得重复调用 retryBrokenCard
  cardRetry.sweepVisible([card])
  assert.equal(cardRetry.isFailed(card.key), false)
  assert.equal(retryBrokenCalls, 0)

  // 同理验证 queued 与 cached 场景
  for (const state of [
    { inFlight: false, queued: true, cached: false },
    { inFlight: false, queued: false, cached: true },
  ]) {
    retryState = state
    cardRetry.onError(card)
    assert.equal(cardRetry.isFailed(card.key), true)
    cardRetry.sweepVisible([card])
    assert.equal(cardRetry.isFailed(card.key), false)
    assert.equal(retryBrokenCalls, 0)
  }

  cardRetry.clearAll()
})
