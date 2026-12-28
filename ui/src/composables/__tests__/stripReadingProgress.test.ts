// @role: 条漫阅读进度存取、多库隔离、LRU 淘汰与故障注入单测（node --test）

import assert from 'node:assert/strict'
import test from 'node:test'
import { buildOffsets, resolveRatios, type StripPageMeta } from '../stripLayout.ts'
import {
  buildStripProgressKey,
  computeProgressFromScroll,
  computeScrollTopFromProgress,
  createStripProgressSaver,
  parseStripProgressStore,
  pruneProgressEntries,
  readStripProgress,
  STRIP_PROGRESS_STORAGE_KEY,
  writeStripProgress,
  type StorageLike,
  type StripProgressEntry,
} from '../stripReadingProgress.ts'

function makeMemoryStorage(): StorageLike & { data: Map<string, string> } {
  const data = new Map<string, string>()
  return {
    data,
    getItem: (key) => (data.has(key) ? data.get(key)! : null),
    setItem: (key, value) => {
      data.set(key, value)
    },
    removeItem: (key) => {
      data.delete(key)
    },
  }
}

function makeOffsets(count: number, pageH: number, width: number): Float64Array {
  const pages: StripPageMeta[] = Array.from({ length: count }, () => ({
    width,
    height: pageH,
    type: 'image',
  }))
  return buildOffsets(resolveRatios(pages), width)
}

test('round-trip save and restore preserves page and relative offset across zoom changes', () => {
  const storage = makeMemoryStorage()
  const target = { source: 'jmcomic', workId: '12345' }
  const inset = 200
  const offsets1x = makeOffsets(10, 1000, 500)
  // 第 4 页（index 3）的 35% 处：200 + 3*1000 + 350 = 3550
  const captured = computeProgressFromScroll(offsets1x, 3550, inset)
  assert.ok(captured)
  assert.equal(captured.pageIndex, 3)
  assert.ok(Math.abs(captured.pageOffsetRatio - 0.35) < 1e-6)

  const ok = writeStripProgress(target, {
    mediaIndex: captured.pageIndex,
    pageOffsetRatio: captured.pageOffsetRatio,
    updatedAt: 1000,
  }, storage)
  assert.equal(ok, true)

  const loaded = readStripProgress(target, storage)
  assert.ok(loaded)
  assert.equal(loaded.mediaIndex, 3)
  assert.ok(Math.abs(loaded.pageOffsetRatio - 0.35) < 1e-6)

  // 缩放到 2x（页高变 2000），inset 变为 240 -> 期望 240 + 3*2000 + 700 = 6940
  const offsets2x = makeOffsets(10, 2000, 1000)
  const restored = computeScrollTopFromProgress({ offsets: offsets2x, inset: 240, entry: loaded })
  assert.ok(restored)
  assert.equal(restored.pageIndex, 3)
  assert.equal(restored.scrollTop, 6940)
})

test('multi-library isolation, chapter isolation, delimiter escaping, and missing source/workId safety', () => {
  const storage = makeMemoryStorage()
  const a = { source: 'jmcomic', workId: '100' }
  const b = { source: 'ehentai', workId: '100' }
  const aCh1 = { source: 'jmcomic', workId: '100', chapterKey: '01' }
  const aCh2 = { source: 'jmcomic', workId: '100', chapterKey: '02' }

  assert.equal(writeStripProgress(a, { mediaIndex: 2, pageOffsetRatio: 0.2, updatedAt: 1 }, storage), true)
  assert.equal(writeStripProgress(b, { mediaIndex: 7, pageOffsetRatio: 0.8, updatedAt: 2 }, storage), true)
  assert.equal(writeStripProgress(aCh1, { mediaIndex: 1, pageOffsetRatio: 0.1, updatedAt: 3 }, storage), true)
  assert.equal(writeStripProgress(aCh2, { mediaIndex: 9, pageOffsetRatio: 0.9, updatedAt: 4 }, storage), true)

  assert.equal(readStripProgress(a, storage)?.mediaIndex, 2)
  assert.equal(readStripProgress(b, storage)?.mediaIndex, 7)
  assert.equal(readStripProgress(aCh1, storage)?.mediaIndex, 1)
  assert.equal(readStripProgress(aCh2, storage)?.mediaIndex, 9)

  // 分隔符转义防止伪造碰撞
  const k1 = buildStripProgressKey({ source: 'alpha', workId: 'x|y' })
  const k2 = buildStripProgressKey({ source: 'alpha', workId: 'x', chapterKey: 'y' })
  assert.ok(k1 && k2)
  assert.notEqual(k1, k2)

  // 缺 source 或 workId 必须静默跳过，不做默认回退
  assert.equal(buildStripProgressKey({ source: '', workId: '100' }), null)
  assert.equal(buildStripProgressKey({ source: '   ', workId: '100' }), null)
  assert.equal(buildStripProgressKey({ source: 'jmcomic', workId: '' }), null)
  assert.equal(writeStripProgress({ source: '', workId: '100' }, { mediaIndex: 1, pageOffsetRatio: 0.5 }, storage), false)
  assert.equal(readStripProgress({ source: '', workId: '100' }, storage), null)
})

test('matches actual itemMediaIndices including non-zero-based chapters and reversed order', () => {
  const offsets = makeOffsets(4, 1000, 500)
  const entry: StripProgressEntry = { mediaIndex: 22, pageOffsetRatio: 0.5, updatedAt: 10 }
  const asc = computeScrollTopFromProgress({
    offsets,
    inset: 100,
    entry,
    itemMediaIndices: [20, 21, 22, 23],
  })
  assert.deepEqual(asc, { pageIndex: 2, scrollTop: 2600 })

  const desc = computeScrollTopFromProgress({
    offsets,
    inset: 100,
    entry,
    itemMediaIndices: [23, 22, 21, 20],
  })
  assert.deepEqual(desc, { pageIndex: 1, scrollTop: 1600 })
})

test('LRU eviction drops oldest updatedAt entries when exceeding maxEntries', () => {
  const storage = makeMemoryStorage()
  for (let i = 1; i <= 5; i++) {
    writeStripProgress(
      { source: 's1', workId: `w${i}` },
      { mediaIndex: i, pageOffsetRatio: 0, updatedAt: i * 100 },
      storage,
      3,
    )
  }
  assert.equal(readStripProgress({ source: 's1', workId: 'w1' }, storage), null)
  assert.equal(readStripProgress({ source: 's1', workId: 'w2' }, storage), null)
  assert.equal(readStripProgress({ source: 's1', workId: 'w3' }, storage)?.mediaIndex, 3)
  assert.equal(readStripProgress({ source: 's1', workId: 'w4' }, storage)?.mediaIndex, 4)
  assert.equal(readStripProgress({ source: 's1', workId: 'w5' }, storage)?.mediaIndex, 5)

  const pruned = pruneProgressEntries(
    {
      a: { mediaIndex: 1, pageOffsetRatio: 0, updatedAt: 10 },
      b: { mediaIndex: 2, pageOffsetRatio: 0, updatedAt: 30 },
      c: { mediaIndex: 3, pageOffsetRatio: 0, updatedAt: 20 },
    },
    2,
  )
  assert.deepEqual(Object.keys(pruned).sort(), ['b', 'c'])
})

test('fault injection 1: corrupted JSON, non-object payloads, missing fields, and proto keys degrade safely', () => {
  const badPayloads = [
    '{not-json',
    'null',
    '[]',
    '123',
    '"str"',
    JSON.stringify({ version: 1, entries: null }),
    JSON.stringify({ version: 1, entries: [] }),
    JSON.stringify({
      version: 1,
      entries: {
        bad1: null,
        bad2: 'oops',
        bad3: { pageOffsetRatio: 0.5 },
        bad4: { mediaIndex: '3' },
        __proto__: { mediaIndex: 99, pageOffsetRatio: 1, updatedAt: 1 },
        good: { mediaIndex: 4, pageOffsetRatio: 0.25, updatedAt: 50 },
      },
    }),
  ]
  for (const raw of badPayloads) {
    const parsed = parseStripProgressStore(raw)
    assert.equal(parsed.version, 1)
    assert.equal(typeof parsed.entries, 'object')
  }
  const last = parseStripProgressStore(badPayloads[badPayloads.length - 1])
  assert.deepEqual(Object.keys(last.entries), ['good'])
  assert.deepEqual(last.entries.good, { mediaIndex: 4, pageOffsetRatio: 0.25, updatedAt: 50 })

  const storage = makeMemoryStorage()
  storage.data.set(STRIP_PROGRESS_STORAGE_KEY, '{corrupt')
  assert.equal(readStripProgress({ source: 's1', workId: 'w1' }, storage), null)
  assert.equal(writeStripProgress({ source: 's1', workId: 'w1' }, { mediaIndex: 2, pageOffsetRatio: 0.4 }, storage), true)
  assert.equal(readStripProgress({ source: 's1', workId: 'w1' }, storage)?.mediaIndex, 2)
})

test('fault injection 2: QuotaExceededError triggers prune-and-retry; unavailable storage never throws', () => {
  const backing = new Map<string, string>()
  let attempts = 0
  const quotaStorage: StorageLike = {
    getItem: (k) => backing.get(k) ?? null,
    setItem: (k, v) => {
      attempts++
      const parsed = JSON.parse(v) as { entries: Record<string, StripProgressEntry> }
      if (Object.keys(parsed.entries).length > 2) {
        const err = new Error('QuotaExceededError')
        err.name = 'QuotaExceededError'
        throw err
      }
      backing.set(k, v)
    },
  }
  // 预置 5 条旧记录
  const seed: Record<string, StripProgressEntry> = {}
  for (let i = 1; i <= 5; i++) {
    seed[`s1|old${i}`] = { mediaIndex: i, pageOffsetRatio: 0, updatedAt: i * 10 }
  }
  backing.set(STRIP_PROGRESS_STORAGE_KEY, JSON.stringify({ version: 1, entries: seed }))

  const ok = writeStripProgress(
    { source: 's1', workId: 'fresh' },
    { mediaIndex: 6, pageOffsetRatio: 0.6, updatedAt: 999 },
    quotaStorage,
    500,
  )
  assert.equal(ok, true)
  assert.ok(attempts > 1, 'should retry after shrinking entries on QuotaExceededError')
  assert.equal(readStripProgress({ source: 's1', workId: 'fresh' }, quotaStorage)?.mediaIndex, 6)

  const deadStorage: StorageLike = {
    getItem: () => {
      throw new Error('SecurityError')
    },
    setItem: () => {
      throw new Error('SecurityError')
    },
  }
  assert.equal(readStripProgress({ source: 's1', workId: 'w1' }, deadStorage), null)
  assert.equal(writeStripProgress({ source: 's1', workId: 'w1' }, { mediaIndex: 1, pageOffsetRatio: 0.1 }, deadStorage), false)
})

test('fault injection 3: out-of-bounds, negative, NaN mediaIndex and invalid ratios clamp safely', () => {
  const offsets = makeOffsets(5, 1000, 500)
  const over = computeScrollTopFromProgress({
    offsets,
    inset: 100,
    entry: { mediaIndex: 99, pageOffsetRatio: 2.5, updatedAt: 1 },
  })
  assert.deepEqual(over, { pageIndex: 4, scrollTop: 5100 })

  const neg = computeScrollTopFromProgress({
    offsets,
    inset: 100,
    entry: { mediaIndex: -5, pageOffsetRatio: -0.8, updatedAt: 1 },
  })
  assert.deepEqual(neg, { pageIndex: 0, scrollTop: 0 })

  const nan = computeScrollTopFromProgress({
    offsets,
    inset: 100,
    entry: { mediaIndex: Number.NaN, pageOffsetRatio: Number.NaN, updatedAt: 1 },
  })
  assert.deepEqual(nan, { pageIndex: 0, scrollTop: 0 })
})

test('actively scrolling back to top overwrites old progress and restore lock prevents race overwrite', async () => {
  const storage = makeMemoryStorage()
  const target = { source: 'jmcomic', workId: '777' }
  writeStripProgress(target, { mediaIndex: 8, pageOffsetRatio: 0.75, updatedAt: 100 }, storage)

  let now = 200
  const saver = createStripProgressSaver({
    getTarget: () => target,
    storage,
    saveDelayMs: 40,
    restoreLockMs: 50,
    now: () => now,
  })

  // 恢复锁期间：record 和 flush 都不得覆写旧进度
  saver.beginRestore()
  saver.record({ mediaIndex: 0, pageOffsetRatio: 0 })
  assert.equal(saver.flush(), false)
  assert.equal(readStripProgress(target, storage)?.mediaIndex, 8)

  // 用户主动交互解锁后滚回顶部（0 值必须正常覆写旧进度）
  saver.unlockByUser()
  now = 300
  saver.record({ mediaIndex: 0, pageOffsetRatio: 0 })
  assert.equal(saver.flush(), true)
  const top = readStripProgress(target, storage)
  assert.deepEqual(top, { mediaIndex: 0, pageOffsetRatio: 0, updatedAt: 300 })

  saver.dispose()
})
