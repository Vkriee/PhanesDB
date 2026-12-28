// @role: 横向画廊缩略图失败冷却、增量失效恢复与重入视口恢复
import { ref, shallowRef, type Ref } from 'vue'
import type { SpatialRailCard } from './spatialRailLayoutCore.ts'

export const AUTO_THUMB_RETRY_DELAYS_MS = [1_500, 4_000] as const
export const MAX_AUTO_THUMB_RETRIES = AUTO_THUMB_RETRY_DELAYS_MS.length
export const AUTO_THUMB_RETRY_COOLDOWN_MS = 12_000
export const MAX_COOLDOWN_RETRY_CYCLES = 2
export const MAX_DELTA_PREFETCH_COUNT = 28
const MAX_RETRY_TOKEN_ENTRIES = 1024

interface ThumbFailureMeta {
  retries: number
  lastFailedAt: number
  cooldownCycles: number
}

export interface SpatialCacheKeyIdentity {
  source: string
  id: number
}

/** 从联合缓存键 `${source}:${id}:${mediaIndex}[::variant]` 解析小写 source 与数字 work id */
export function parseSpatialCacheKeyIdentity(cacheKey: string): SpatialCacheKeyIdentity | null {
  if (!cacheKey) return null
  const sepIdx = cacheKey.indexOf('::')
  const base = sepIdx >= 0 ? cacheKey.slice(0, sepIdx) : cacheKey
  const parts = base.split(':')
  if (parts.length < 2) return null
  const source = parts[0].trim().toLowerCase()
  if (!source) return null
  const id = Number(parts[1])
  if (!Number.isInteger(id) || id <= 0) return null
  return { source, id }
}

/** 给缩略图请求 URL 附加一次性防 404 缓存参数 `_r=<token>`（不写入 LRU cache key） */
export function appendThumbRetryParam(url: string, retryToken: number): string {
  if (!url || !Number.isFinite(retryToken) || retryToken <= 0) return url
  const token = Math.floor(retryToken)
  const hashIdx = url.indexOf('#')
  const hash = hashIdx >= 0 ? url.slice(hashIdx) : ''
  const withoutHash = hashIdx >= 0 ? url.slice(0, hashIdx) : url
  const qIdx = withoutHash.indexOf('?')
  if (qIdx < 0) return `${withoutHash}?_r=${token}${hash}`
  const base = withoutHash.slice(0, qIdx)
  const queryParts = withoutHash
    .slice(qIdx + 1)
    .split('&')
    .filter((part) => part.length > 0 && !part.startsWith('_r='))
  queryParts.push(`_r=${token}`)
  return `${base}?${queryParts.join('&')}${hash}`
}

/** 按有界预算筛选匹配 `(source, workIds)` 的卡片用于低优先级提前预热 */
export function selectDeltaPrefetchCards(
  cards: readonly SpatialRailCard[],
  source: string,
  workIds: readonly number[],
  maxCount = MAX_DELTA_PREFETCH_COUNT,
): SpatialRailCard[] {
  const srcLower = source.trim().toLowerCase()
  const limit = Math.max(0, Math.min(32, Math.floor(maxCount)))
  if (!srcLower || workIds.length === 0 || limit === 0 || cards.length === 0) return []
  const idSet = new Set<number>()
  for (let i = 0; i < workIds.length; i++) {
    const id = workIds[i]
    if (Number.isInteger(id) && id > 0) idSet.add(id)
  }
  if (idSet.size === 0) return []
  const out: SpatialRailCard[] = []
  for (let i = 0; i < cards.length && out.length < limit; i++) {
    const card = cards[i]
    if ((card.item.source || '').trim().toLowerCase() === srcLower && idSet.has(card.item.id)) {
      out.push(card)
    }
  }
  return out
}

/** 识别增量同步新增卡片（最多返回 maxCount 张），跳过大批量分页追加 */
export function selectNewlyAddedCards(
  cards: readonly SpatialRailCard[],
  prevKeys: ReadonlySet<string>,
  maxCount = MAX_DELTA_PREFETCH_COUNT,
  maxScanDiff = 64,
): SpatialRailCard[] {
  const limit = Math.max(0, Math.min(32, Math.floor(maxCount)))
  if (prevKeys.size === 0 || cards.length === 0 || limit === 0) return []
  const added: SpatialRailCard[] = []
  for (let i = 0; i < cards.length; i++) {
    const card = cards[i]
    if (!prevKeys.has(card.key)) {
      added.push(card)
      if (added.length > maxScanDiff) return []
    }
  }
  return added.length > limit ? added.slice(0, limit) : added
}

function bumpBoundedToken(map: Map<string, number>, key: string): number {
  const next = (map.get(key) ?? 0) + 1
  if (map.has(key)) map.delete(key)
  map.set(key, next)
  while (map.size > MAX_RETRY_TOKEN_ENTRIES) {
    const oldest = map.keys().next().value
    if (oldest === undefined) break
    map.delete(oldest)
  }
  return next
}

export interface SpatialThumbFailureTrackerOptions {
  now?: () => number
  retryDelaysMs?: readonly number[]
  cooldownMs?: number
  maxCooldownCycles?: number
}

export interface SpatialThumbFailureTracker {
  failedKeySet: Ref<Set<string>>
  recoveryVersion: Ref<number>
  isFailed: (cacheKey: string) => boolean
  markFailed: (cacheKey: string) => void
  clearFailedFlag: (cacheKey: string) => void
  clearFailed: (cacheKey: string) => void
  clearFailedByWorkIds: (source: string, workIds: readonly number[]) => string[]
  getRetryToken: (cacheKey: string) => number
  getNextRetryDelayMs: (cacheKey: string) => number | null
  canRetry: (cacheKey: string) => boolean
  consumeRetry: (cacheKey: string) => boolean
  tryConsumeCooldownRetry: (cacheKey: string) => boolean
  reset: () => void
}

export function createSpatialThumbFailureTracker(
  isUnmounted: () => boolean,
  options: SpatialThumbFailureTrackerOptions = {},
): SpatialThumbFailureTracker {
  const nowFn = options.now ?? Date.now
  const retryDelaysMs = options.retryDelaysMs ?? AUTO_THUMB_RETRY_DELAYS_MS
  const cooldownMs = options.cooldownMs ?? AUTO_THUMB_RETRY_COOLDOWN_MS
  const maxCooldownCycles = options.maxCooldownCycles ?? MAX_COOLDOWN_RETRY_CYCLES
  const failedKeySet = shallowRef<Set<string>>(new Set())
  const recoveryVersion = ref(0)
  const failedMeta = new Map<string, ThumbFailureMeta>()
  const retryTokens = new Map<string, number>()
  const workRetryTokens = new Map<string, number>()

  function removeFailedOnly(cacheKey: string): void {
    if (isUnmounted() || !cacheKey || !failedKeySet.value.has(cacheKey)) return
    const next = new Set(failedKeySet.value)
    next.delete(cacheKey)
    failedKeySet.value = next
  }

  function markFailed(cacheKey: string): void {
    if (isUnmounted() || !cacheKey) return
    const now = nowFn()
    const existing = failedMeta.get(cacheKey)
    if (existing) {
      existing.lastFailedAt = now
    } else {
      failedMeta.set(cacheKey, { retries: 0, lastFailedAt: now, cooldownCycles: 0 })
    }
    if (failedKeySet.value.has(cacheKey)) return
    const next = new Set(failedKeySet.value)
    next.add(cacheKey)
    failedKeySet.value = next
  }

  function clearFailedFlag(cacheKey: string): void {
    removeFailedOnly(cacheKey)
  }

  function clearFailed(cacheKey: string): void {
    if (isUnmounted() || !cacheKey) return
    failedMeta.delete(cacheKey)
    if (!failedKeySet.value.has(cacheKey)) return
    const next = new Set(failedKeySet.value)
    next.delete(cacheKey)
    failedKeySet.value = next
  }

  function getNextRetryDelayMs(cacheKey: string): number | null {
    if (!cacheKey) return null
    const meta = failedMeta.get(cacheKey)
    if (!meta) return 0
    if (meta.retries < retryDelaysMs.length) {
      const waitMs = retryDelaysMs[meta.retries]
      return Math.max(0, waitMs - (nowFn() - meta.lastFailedAt))
    }
    if (meta.cooldownCycles < maxCooldownCycles) {
      return Math.max(0, cooldownMs - (nowFn() - meta.lastFailedAt))
    }
    return null
  }

  function canRetry(cacheKey: string): boolean {
    return getNextRetryDelayMs(cacheKey) === 0
  }

  function consumeRetry(cacheKey: string): boolean {
    if (isUnmounted() || !cacheKey) return false
    const ts = nowFn()
    const meta = failedMeta.get(cacheKey)
    if (!meta) {
      failedMeta.set(cacheKey, { retries: 1, lastFailedAt: ts, cooldownCycles: 0 })
      removeFailedOnly(cacheKey)
      return true
    }
    if (meta.retries < retryDelaysMs.length) {
      const waitMs = retryDelaysMs[meta.retries]
      if (ts - meta.lastFailedAt < waitMs) return false
      meta.retries += 1
      meta.lastFailedAt = ts
      removeFailedOnly(cacheKey)
      return true
    }
    if (meta.cooldownCycles < maxCooldownCycles && ts - meta.lastFailedAt >= cooldownMs) {
      meta.cooldownCycles += 1
      meta.retries = retryDelaysMs.length
      meta.lastFailedAt = ts
      removeFailedOnly(cacheKey)
      return true
    }
    return false
  }

  function tryConsumeCooldownRetry(cacheKey: string): boolean {
    if (isUnmounted() || !cacheKey || !failedMeta.has(cacheKey)) return false
    return consumeRetry(cacheKey)
  }

  function clearFailedByWorkIds(source: string, workIds: readonly number[]): string[] {
    const srcLower = typeof source === 'string' ? source.trim().toLowerCase() : ''
    if (isUnmounted() || !srcLower || workIds.length === 0) return []
    const idSet = new Set<number>()
    for (let i = 0; i < workIds.length; i++) {
      const id = workIds[i]
      if (Number.isInteger(id) && id > 0) idSet.add(id)
    }
    if (idSet.size === 0) return []

    for (const id of idSet) {
      bumpBoundedToken(workRetryTokens, `${srcLower}:${id}`)
    }

    const cleared = new Set<string>()
    for (const key of Array.from(failedMeta.keys())) {
      const ident = parseSpatialCacheKeyIdentity(key)
      if (ident && ident.source === srcLower && idSet.has(ident.id)) {
        failedMeta.delete(key)
        bumpBoundedToken(retryTokens, key)
        cleared.add(key)
      }
    }

    let nextSet: Set<string> | null = null
    for (const key of failedKeySet.value) {
      const ident = parseSpatialCacheKeyIdentity(key)
      if (ident && ident.source === srcLower && idSet.has(ident.id)) {
        if (!nextSet) nextSet = new Set(failedKeySet.value)
        nextSet.delete(key)
        if (!cleared.has(key)) {
          bumpBoundedToken(retryTokens, key)
          cleared.add(key)
        }
      }
    }
    if (nextSet) failedKeySet.value = nextSet
    if (cleared.size > 0) recoveryVersion.value += 1
    return Array.from(cleared)
  }

  function getRetryToken(cacheKey: string): number {
    if (!cacheKey) return 0
    const keyToken = retryTokens.get(cacheKey) ?? 0
    const ident = parseSpatialCacheKeyIdentity(cacheKey)
    const workToken = ident ? (workRetryTokens.get(`${ident.source}:${ident.id}`) ?? 0) : 0
    return Math.max(keyToken, workToken)
  }

  function reset(): void {
    if (failedKeySet.value.size > 0) {
      failedKeySet.value = new Set()
    }
    failedMeta.clear()
    retryTokens.clear()
    workRetryTokens.clear()
  }

  return {
    failedKeySet,
    recoveryVersion,
    isFailed: (cacheKey: string) => failedKeySet.value.has(cacheKey),
    markFailed,
    clearFailedFlag,
    clearFailed,
    clearFailedByWorkIds,
    getRetryToken,
    getNextRetryDelayMs,
    canRetry,
    consumeRetry,
    tryConsumeCooldownRetry,
    reset,
  }
}

export interface SpatialCardCooldownRetryOptions {
  maxKeys: number
  canRetryCard: (card: SpatialRailCard) => boolean
  retryBrokenCard: (card: SpatialRailCard) => boolean
  cooldownMs?: number
  markCardFailed?: (card: SpatialRailCard) => void
  getRetryDelayMs?: (card: SpatialRailCard) => number | null
  isCardVisible?: (cardKey: string) => boolean
  shouldClearStaleFailed?: (card: SpatialRailCard) => boolean
}

export function createSpatialCardCooldownRetry(options: SpatialCardCooldownRetryOptions) {
  const { maxKeys, canRetryCard, retryBrokenCard, markCardFailed, getRetryDelayMs, isCardVisible, shouldClearStaleFailed } = options
  const cooldownMs = options.cooldownMs ?? AUTO_THUMB_RETRY_COOLDOWN_MS + 200
  const failedKeys = shallowRef<Set<string>>(new Set())
  const timers = new Map<string, ReturnType<typeof setTimeout>>()

  function clearTimer(key: string): void {
    const timer = timers.get(key)
    if (timer !== undefined) {
      clearTimeout(timer)
      timers.delete(key)
    }
  }

  function clearAll(): void {
    for (const timer of timers.values()) clearTimeout(timer)
    timers.clear()
  }

  function removeFailed(key: string): void {
    if (!failedKeys.value.has(key)) return
    const next = new Set(failedKeys.value)
    next.delete(key)
    failedKeys.value = next
  }

  function schedule(card: SpatialRailCard): void {
    if (timers.has(card.key)) return
    const rawDelay = getRetryDelayMs ? getRetryDelayMs(card) : cooldownMs
    if (rawDelay === null) return
    const delayMs = Math.max(50, rawDelay) + 50
    timers.set(
      card.key,
      setTimeout(() => {
        timers.delete(card.key)
        if (isCardVisible && !isCardVisible(card.key)) {
          removeFailed(card.key)
          return
        }
        if (!canRetryCard(card)) return
        removeFailed(card.key)
        retryBrokenCard(card)
      }, delayMs),
    )
  }

  function onLoad(card: SpatialRailCard): void {
    clearTimer(card.key)
    removeFailed(card.key)
  }

  function onError(card: SpatialRailCard): boolean {
    if (timers.has(card.key)) return false
    markCardFailed?.(card)
    if (!failedKeys.value.has(card.key)) {
      const next = failedKeys.value.size >= maxKeys ? new Set<string>() : new Set(failedKeys.value)
      next.add(card.key)
      failedKeys.value = next
    }
    schedule(card)
    return false
  }

  function sweepVisible(cards: readonly SpatialRailCard[]): void {
    if (failedKeys.value.size === 0) return
    for (let i = 0; i < cards.length; i++) {
      const card = cards[i]
      if (!failedKeys.value.has(card.key)) continue
      if (shouldClearStaleFailed?.(card)) {
        clearTimer(card.key)
        removeFailed(card.key)
        continue
      }
      if (canRetryCard(card)) {
        clearTimer(card.key)
        removeFailed(card.key)
        retryBrokenCard(card)
      }
    }
  }

  function clearFailedByWorkIds(source: string, workIds: readonly number[]): string[] {
    const srcLower = typeof source === 'string' ? source.trim().toLowerCase() : ''
    if (!srcLower || workIds.length === 0) return []
    const idSet = new Set<number>()
    for (let i = 0; i < workIds.length; i++) {
      const id = workIds[i]
      if (Number.isInteger(id) && id > 0) idSet.add(id)
    }
    if (idSet.size === 0) return []
    const cleared = new Set<string>()
    for (const [key, timer] of Array.from(timers.entries())) {
      const ident = parseSpatialCacheKeyIdentity(key)
      if (ident && ident.source === srcLower && idSet.has(ident.id)) {
        clearTimeout(timer)
        timers.delete(key)
        cleared.add(key)
      }
    }
    let nextSet: Set<string> | null = null
    for (const key of failedKeys.value) {
      const ident = parseSpatialCacheKeyIdentity(key)
      if (ident && ident.source === srcLower && idSet.has(ident.id)) {
        if (!nextSet) nextSet = new Set(failedKeys.value)
        nextSet.delete(key)
        cleared.add(key)
      }
    }
    if (nextSet) failedKeys.value = nextSet
    return Array.from(cleared)
  }

  function reset(): void {
    clearAll()
    failedKeys.value = new Set()
  }

  function isFailed(key: string): boolean {
    return failedKeys.value.has(key)
  }

  return { failedKeys, isFailed, clearTimer, clearAll, clearFailedByWorkIds, reset, removeFailed, schedule, onLoad, onError, sweepVisible }
}
