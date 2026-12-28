// @role: 主页默认收藏夹拼图定时随机淡化替换状态机（支持定时器与随机源注入）
import type { WorkItem } from '../../types/media.ts'
import {
  assignWorksToPackedSlots,
  computeAspectMismatch,
  dedupeWorksByIdentity,
  findBestReplacementWork,
  resolveSafeAspectRatio,
  workIdentityKey,
  type PackedRectSlot,
} from './freeRectPackCore.ts'

export type MosaicSlotPhase = 'idle' | 'fading-out' | 'loading' | 'fading-in'

export interface MosaicSlotState {
  slotId: string
  itemKey: string
  work: WorkItem
  thumbUrl: string
  visible: boolean
  phase: MosaicSlotPhase
  pendingWork: WorkItem | null
  pendingItemKey: string | null
  pendingThumbUrl: string | null
  generation: number
  updatedAt: number
}

export interface MosaicTimerApi {
  setTimeout: (fn: () => void, delayMs: number) => unknown
  clearTimeout: (handle: unknown) => void
}

export interface MosaicShuffleOptions {
  random?: () => number
  now?: () => number
  timers?: MosaicTimerApi
  minIntervalMs?: number
  maxIntervalMs?: number
  minBatch?: number
  maxBatch?: number
  fadeOutMs?: number
  fadeInMs?: number
  loadTimeoutMs?: number
  reducedMotion?: () => boolean
  resolveThumbUrl: (work: WorkItem) => string
  /** 预留给任务 5 LRU 缓冲队列的统一预加载/取图接入钩子 */
  preloadImage?: (url: string, work: WorkItem, slotId: string) => Promise<boolean>
  onChange?: (slots: ReadonlyArray<MosaicSlotState>) => void
}

export interface MosaicShuffleController {
  getSlots(): ReadonlyArray<MosaicSlotState>
  getNextDelayMs(): number | null
  isPaused(): boolean
  isDisposed(): boolean
  syncLayout(
    layoutSlots: ReadonlyArray<PackedRectSlot>,
    candidates: ReadonlyArray<WorkItem>,
    ratios?: Readonly<Record<string, number>>,
  ): void
  syncCandidates(
    candidates: ReadonlyArray<WorkItem>,
    ratios?: Readonly<Record<string, number>>,
  ): { needsRelayout: boolean }
  setEnabled(enabled: boolean): void
  setPaused(paused: boolean): void
  setHidden(hidden: boolean): void
  setSlotHovered(slotId: string, hovered: boolean): void
  clearHoveredSlots(): void
  isSlotHovered(slotId: string): boolean
  triggerNow(): number
  replaceSlotOnError(slotId: string): boolean
  dispose(): void
}

export const SHUFFLE_MIN_INTERVAL_MS = 10_000
export const SHUFFLE_MAX_INTERVAL_MS = 15_000
export const SHUFFLE_MIN_BATCH = 3
export const SHUFFLE_MAX_BATCH = 5
export const DEFAULT_FADE_OUT_MS = 480
export const DEFAULT_FADE_IN_MS = 560
export const DEFAULT_LOAD_TIMEOUT_MS = 8_000
const MAX_LAYOUT_ASPECT_MISMATCH = 0.18

const DEFAULT_TIMERS: MosaicTimerApi = {
  setTimeout: (fn, delayMs) => setTimeout(fn, delayMs),
  clearTimeout: (handle) => clearTimeout(handle as ReturnType<typeof setTimeout>),
}

function clampUnit(value: number): number {
  if (!Number.isFinite(value)) return 0.5
  if (value <= 0) return 0
  if (value >= 1) return 0.999999999
  return value
}

function sampleIntInclusive(min: number, max: number, rng: () => number): number {
  if (max <= min) return min
  return min + Math.floor(clampUnit(rng()) * (max - min + 1))
}

function shuffleInPlace<T>(arr: T[], rng: () => number): void {
  for (let i = arr.length - 1; i > 0; i--) {
    const j = Math.floor(clampUnit(rng()) * (i + 1))
    const tmp = arr[i]
    arr[i] = arr[j]
    arr[j] = tmp
  }
}

export function createMosaicShuffleController(
  options: MosaicShuffleOptions,
): MosaicShuffleController {
  const rng = options.random ?? Math.random
  const now = options.now ?? Date.now
  const timers = options.timers ?? DEFAULT_TIMERS
  const minIntervalMs = Math.max(1, Math.round(options.minIntervalMs ?? SHUFFLE_MIN_INTERVAL_MS))
  const maxIntervalMs = Math.max(
    minIntervalMs,
    Math.round(options.maxIntervalMs ?? SHUFFLE_MAX_INTERVAL_MS),
  )
  const minBatch = Math.max(1, Math.round(options.minBatch ?? SHUFFLE_MIN_BATCH))
  const maxBatch = Math.max(minBatch, Math.round(options.maxBatch ?? SHUFFLE_MAX_BATCH))
  const fadeOutMs = Math.max(0, Math.round(options.fadeOutMs ?? DEFAULT_FADE_OUT_MS))
  const fadeInMs = Math.max(0, Math.round(options.fadeInMs ?? DEFAULT_FADE_IN_MS))
  const loadTimeoutMs = Math.max(100, Math.round(options.loadTimeoutMs ?? DEFAULT_LOAD_TIMEOUT_MS))
  const reducedMotion = options.reducedMotion ?? (() => false)

  let slots: MosaicSlotState[] = []
  let layoutAspectById = new Map<string, number>()
  let candidatePool: WorkItem[] = []
  let ratioMap: Readonly<Record<string, number>> | undefined
  let enabled = true
  let paused = false
  let hidden = false
  let disposed = false

  let scheduleTimer: unknown = null
  let nextDelayMs: number | null = null
  const slotTimers = new Map<string, unknown>()
  const slotLoadTimers = new Map<string, unknown>()
  const hoveredSlotIds = new Set<string>()

  function effectivePaused(): boolean {
    return disposed || !enabled || paused || hidden
  }

  function snapshot(): ReadonlyArray<MosaicSlotState> {
    return slots.map((s) => ({ ...s }))
  }

  function emitChange(): void {
    if (disposed) return
    options.onChange?.(snapshot())
  }

  function clearScheduleTimer(): void {
    if (scheduleTimer !== null) {
      timers.clearTimeout(scheduleTimer)
      scheduleTimer = null
    }
    nextDelayMs = null
  }

  function clearSlotTimers(slotId: string): void {
    const t = slotTimers.get(slotId)
    if (t !== undefined) {
      timers.clearTimeout(t)
      slotTimers.delete(slotId)
    }
    const lt = slotLoadTimers.get(slotId)
    if (lt !== undefined) {
      timers.clearTimeout(lt)
      slotLoadTimers.delete(slotId)
    }
  }

  function clearAllSlotTimers(): void {
    for (const t of slotTimers.values()) timers.clearTimeout(t)
    slotTimers.clear()
    for (const lt of slotLoadTimers.values()) timers.clearTimeout(lt)
    slotLoadTimers.clear()
  }

  /** 将正在进行动画/加载的槽位安全收敛为 idle，防止暂停恢复后卡在半透明态 */
  function settleInFlightSlots(): void {
    let changed = false
    for (let i = 0; i < slots.length; i++) {
      const slot = slots[i]
      clearSlotTimers(slot.slotId)
      if (slot.phase !== 'idle' || slot.pendingWork !== null) {
        slot.generation += 1
        slot.phase = 'idle'
        slot.pendingWork = null
        slot.pendingItemKey = null
        slot.pendingThumbUrl = null
        changed = true
      }
    }
    if (changed) emitChange()
  }

  function scheduleNextTick(): void {
    clearScheduleTimer()
    if (effectivePaused() || slots.length === 0) return
    const delay = sampleIntInclusive(minIntervalMs, maxIntervalMs, rng)
    nextDelayMs = delay
    scheduleTimer = timers.setTimeout(() => {
      scheduleTimer = null
      nextDelayMs = null
      if (effectivePaused()) return
      runShuffleRound()
      scheduleNextTick()
    }, delay)
  }

  function collectExcludedKeys(): Set<string> {
    const excluded = new Set<string>()
    for (let i = 0; i < slots.length; i++) {
      const s = slots[i]
      excluded.add(s.itemKey)
      if (s.pendingItemKey) excluded.add(s.pendingItemKey)
    }
    return excluded
  }

  function countAvailableOffscreen(excluded: ReadonlySet<string>): number {
    let count = 0
    const seen = new Set<string>()
    for (let i = 0; i < candidatePool.length; i++) {
      const key = workIdentityKey(candidatePool[i])
      if (excluded.has(key) || seen.has(key)) continue
      seen.add(key)
      count++
    }
    return count
  }

  function revertSlotToIdle(slot: MosaicSlotState, expectedGen: number): void {
    if (disposed || slot.generation !== expectedGen) return
    clearSlotTimers(slot.slotId)
    slot.generation += 1
    slot.phase = 'idle'
    slot.pendingWork = null
    slot.pendingItemKey = null
    slot.pendingThumbUrl = null
    emitChange()
  }

  function commitFadeSwap(slot: MosaicSlotState, expectedGen: number, allowHovered = false): void {
    if (disposed || slot.generation !== expectedGen || !slot.pendingWork || !slot.pendingItemKey) {
      return
    }
    clearSlotTimers(slot.slotId)
    if (effectivePaused() || (!allowHovered && hoveredSlotIds.has(slot.slotId))) {
      revertSlotToIdle(slot, expectedGen)
      return
    }

    const doSwapAndFadeIn = () => {
      if (disposed || slot.generation !== expectedGen || !slot.pendingWork || !slot.pendingItemKey) {
        return
      }
      if (effectivePaused() || (!allowHovered && hoveredSlotIds.has(slot.slotId))) {
        revertSlotToIdle(slot, expectedGen)
        return
      }
      slot.work = slot.pendingWork
      slot.itemKey = slot.pendingItemKey
      slot.thumbUrl = slot.pendingThumbUrl ?? options.resolveThumbUrl(slot.pendingWork)
      slot.pendingWork = null
      slot.pendingItemKey = null
      slot.pendingThumbUrl = null
      slot.updatedAt = now()

      if (reducedMotion() || fadeInMs <= 0) {
        slot.phase = 'idle'
        emitChange()
        return
      }

      slot.phase = 'fading-in'
      emitChange()
      slotTimers.set(
        slot.slotId,
        timers.setTimeout(() => {
          slotTimers.delete(slot.slotId)
          if (disposed || slot.generation !== expectedGen) return
          slot.phase = 'idle'
          emitChange()
        }, fadeInMs),
      )
    }

    if (reducedMotion() || fadeOutMs <= 0) {
      doSwapAndFadeIn()
      return
    }

    slot.phase = 'fading-out'
    emitChange()
    slotTimers.set(
      slot.slotId,
      timers.setTimeout(() => {
        slotTimers.delete(slot.slotId)
        doSwapAndFadeIn()
      }, fadeOutMs),
    )
  }

  function startSlotTransition(
    slot: MosaicSlotState,
    nextWork: WorkItem,
    allowHovered = false,
  ): boolean {
    if (!allowHovered && hoveredSlotIds.has(slot.slotId)) {
      return false
    }
    clearSlotTimers(slot.slotId)
    const nextGen = slot.generation + 1
    const nextKey = workIdentityKey(nextWork)
    const nextUrl = options.resolveThumbUrl(nextWork)

    slot.generation = nextGen
    slot.pendingWork = nextWork
    slot.pendingItemKey = nextKey
    slot.pendingThumbUrl = nextUrl

    if (!options.preloadImage) {
      commitFadeSwap(slot, nextGen, allowHovered)
      return true
    }

    slot.phase = 'loading'
    emitChange()

    let settled = false
    const finishLoad = (ok: boolean) => {
      if (settled) return
      settled = true
      const lt = slotLoadTimers.get(slot.slotId)
      if (lt !== undefined) {
        timers.clearTimeout(lt)
        slotLoadTimers.delete(slot.slotId)
      }
      if (disposed || slot.generation !== nextGen) return
      if (!ok || effectivePaused() || (!allowHovered && hoveredSlotIds.has(slot.slotId))) {
        revertSlotToIdle(slot, nextGen)
        return
      }
      commitFadeSwap(slot, nextGen, allowHovered)
    }

    slotLoadTimers.set(
      slot.slotId,
      timers.setTimeout(() => finishLoad(false), loadTimeoutMs),
    )

    let promise: Promise<boolean>
    try {
      promise = Promise.resolve(options.preloadImage(nextUrl, nextWork, slot.slotId))
    } catch {
      finishLoad(false)
      return true
    }
    promise.then(
      (ok) => finishLoad(Boolean(ok)),
      () => finishLoad(false),
    )
    return true
  }

  function runShuffleRound(): number {
    if (disposed || slots.length === 0 || candidatePool.length === 0) return 0
    const idleSlots = slots.filter((s) => s.phase === 'idle' && !hoveredSlotIds.has(s.slotId))
    if (idleSlots.length === 0) return 0

    const excluded = collectExcludedKeys()
    const availableOffscreen = countAvailableOffscreen(excluded)
    if (availableOffscreen <= 0) return 0

    const desiredBatch = sampleIntInclusive(minBatch, maxBatch, rng)
    const actualBatch = Math.min(desiredBatch, idleSlots.length, availableOffscreen)
    if (actualBatch <= 0) return 0

    const picked = idleSlots.slice()
    shuffleInPlace(picked, rng)

    let started = 0
    for (let i = 0; i < picked.length && started < actualBatch; i++) {
      const slot = picked[i]
      if (hoveredSlotIds.has(slot.slotId)) continue
      const aspect = layoutAspectById.get(slot.slotId) ?? 1
      const replacement = findBestReplacementWork(
        aspect,
        candidatePool,
        excluded,
        ratioMap,
        rng,
      )
      if (!replacement) continue
      const repKey = workIdentityKey(replacement)
      if (!startSlotTransition(slot, replacement)) continue
      excluded.add(repKey)
      started++
    }
    return started
  }

  function syncLayout(
    layoutSlots: ReadonlyArray<PackedRectSlot>,
    candidates: ReadonlyArray<WorkItem>,
    ratios?: Readonly<Record<string, number>>,
  ): void {
    if (disposed) return
    ratioMap = ratios
    candidatePool = dedupeWorksByIdentity(candidates)
    layoutAspectById = new Map(layoutSlots.map((s) => [s.slotId, s.aspect]))

    if (layoutSlots.length === 0 || candidatePool.length === 0) {
      clearAllSlotTimers()
      clearScheduleTimer()
      slots = []
      emitChange()
      return
    }

    const prevById = new Map<string, MosaicSlotState>()
    const prevByKey = new Map<string, MosaicSlotState>()
    for (let i = 0; i < slots.length; i++) {
      prevById.set(slots[i].slotId, slots[i])
      prevByKey.set(slots[i].itemKey, slots[i])
    }
    const candidateByKey = new Map<string, WorkItem>()
    for (let i = 0; i < candidatePool.length; i++) {
      candidateByKey.set(workIdentityKey(candidatePool[i]), candidatePool[i])
    }
    const usedKeys = new Set<string>()
    const nextSlots: Array<MosaicSlotState | null> = new Array(layoutSlots.length).fill(null)
    const missingLayoutSlots: Array<{ idx: number; meta: PackedRectSlot }> = []
    const canKeep = (meta: PackedRectSlot, work: WorkItem): boolean =>
      computeAspectMismatch(meta.aspect, resolveSafeAspectRatio(work, ratioMap)) <= MAX_LAYOUT_ASPECT_MISMATCH
    const reuse = (prev: MosaicSlotState, slotId: string, work: WorkItem): MosaicSlotState => ({
      ...prev, slotId, work, thumbUrl: options.resolveThumbUrl(work), visible: true,
    })
    // 第一优先级：按 preferredItemKey 复用在屏旧槽位状态（严格校验比例失配 <= 0.18）
    for (let i = 0; i < layoutSlots.length; i++) {
      const meta = layoutSlots[i]
      const prefKey = meta.preferredItemKey
      if (!prefKey || usedKeys.has(prefKey)) continue
      const prev = prevByKey.get(prefKey)
      const freshWork = candidateByKey.get(prefKey)
      if (!prev || !freshWork || !canKeep(meta, freshWork)) continue
      usedKeys.add(prefKey)
      nextSlots[i] = reuse(prev, meta.slotId, freshWork)
    }
    // 第二优先级：按旧 slotId 保底保留（校验比例失配 <= 0.18），其余交由按比例重配
    for (let i = 0; i < layoutSlots.length; i++) {
      if (nextSlots[i] !== null) continue
      const meta = layoutSlots[i]
      const prev = prevById.get(meta.slotId)
      const freshWork = prev ? candidateByKey.get(prev.itemKey) : undefined
      if (prev && freshWork && !usedKeys.has(prev.itemKey) && canKeep(meta, freshWork)) {
        usedKeys.add(prev.itemKey)
        nextSlots[i] = reuse(prev, meta.slotId, freshWork)
      } else {
        missingLayoutSlots.push({ idx: i, meta })
      }
    }

    // 第二轮：对新增/失效槽位，按比例匹配从剩余未上屏作品补齐
    if (missingLayoutSlots.length > 0) {
      const remaining = candidatePool.filter((w) => !usedKeys.has(workIdentityKey(w)))
      const assigned = assignWorksToPackedSlots(
        missingLayoutSlots.map((m) => m.meta),
        remaining,
        ratioMap,
        Math.floor(clampUnit(rng()) * 1_000_000),
      )
      const ts = now()
      for (let i = 0; i < missingLayoutSlots.length; i++) {
        const { idx, meta } = missingLayoutSlots[i]
        const work = assigned.get(meta.slotId)
        if (!work) continue
        const key = workIdentityKey(work)
        usedKeys.add(key)
        nextSlots[idx] = {
          slotId: meta.slotId,
          itemKey: key,
          work,
          thumbUrl: options.resolveThumbUrl(work),
          visible: true,
          phase: 'idle',
          pendingWork: null,
          pendingItemKey: null,
          pendingThumbUrl: null,
          generation: 1,
          updatedAt: ts,
        }
      }
    }

    // 清理被移除的旧槽位定时器与悬停锁
    const nextIds = new Set(
      nextSlots.filter((s): s is MosaicSlotState => s !== null).map((s) => s.slotId),
    )
    for (const oldId of Array.from(slotTimers.keys())) {
      if (!nextIds.has(oldId)) clearSlotTimers(oldId)
    }
    for (const oldId of Array.from(slotLoadTimers.keys())) {
      if (!nextIds.has(oldId)) clearSlotTimers(oldId)
    }
    for (const hoveredId of Array.from(hoveredSlotIds)) {
      if (!nextIds.has(hoveredId)) hoveredSlotIds.delete(hoveredId)
    }

    slots = nextSlots.filter((s): s is MosaicSlotState => s !== null)
    emitChange()

    if (!effectivePaused() && scheduleTimer === null && slots.length > 0) {
      scheduleNextTick()
    }
  }

  function syncCandidates(
    candidates: ReadonlyArray<WorkItem>,
    ratios?: Readonly<Record<string, number>>,
  ): { needsRelayout: boolean } {
    if (disposed) return { needsRelayout: false }
    ratioMap = ratios
    candidatePool = dedupeWorksByIdentity(candidates)

    if (candidatePool.length === 0) {
      clearAllSlotTimers()
      clearScheduleTimer()
      slots = []
      emitChange()
      return { needsRelayout: false }
    }

    const candidateByKey = new Map<string, WorkItem>()
    for (let i = 0; i < candidatePool.length; i++) {
      candidateByKey.set(workIdentityKey(candidatePool[i]), candidatePool[i])
    }

    let changed = false
    let needsRelayout = false
    const excluded = collectExcludedKeys()
    for (let i = 0; i < slots.length; i++) {
      const slot = slots[i]
      const fresh = candidateByKey.get(slot.itemKey)
      if (fresh) {
        if (fresh !== slot.work) {
          slot.work = fresh
          changed = true
        }
        continue
      }
      // 当前槽位作品已被移除（如取消收藏），仅接受比例兼容替代品，否则反馈上层重装箱
      const aspect = layoutAspectById.get(slot.slotId) ?? 1
      const replacement = findBestReplacementWork(aspect, candidatePool, excluded, ratioMap, rng)
      if (replacement) {
        clearSlotTimers(slot.slotId)
        const repKey = workIdentityKey(replacement)
        excluded.add(repKey)
        slot.generation += 1
        slot.work = replacement
        slot.itemKey = repKey
        slot.thumbUrl = options.resolveThumbUrl(replacement)
        slot.phase = 'idle'
        slot.pendingWork = null
        slot.pendingItemKey = null
        slot.pendingThumbUrl = null
        slot.updatedAt = now()
        changed = true
      } else {
        needsRelayout = true
      }
    }

    if (changed) emitChange()
    if (!effectivePaused() && scheduleTimer === null && slots.length > 0) {
      scheduleNextTick()
    }
    return { needsRelayout }
  }

  function applyPauseState(wasPaused: boolean): void {
    const nowPaused = effectivePaused()
    if (nowPaused === wasPaused) return
    if (nowPaused) {
      clearScheduleTimer()
      settleInFlightSlots()
    } else {
      scheduleNextTick()
    }
  }

  return {
    getSlots: snapshot,
    getNextDelayMs: () => nextDelayMs,
    isPaused: effectivePaused,
    isDisposed: () => disposed,
    syncLayout,
    syncCandidates,
    setEnabled(nextEnabled: boolean): void {
      const wasPaused = effectivePaused()
      enabled = Boolean(nextEnabled)
      applyPauseState(wasPaused)
    },
    setPaused(nextPaused: boolean): void {
      const wasPaused = effectivePaused()
      paused = Boolean(nextPaused)
      applyPauseState(wasPaused)
    },
    setHidden(nextHidden: boolean): void {
      const wasPaused = effectivePaused()
      hidden = Boolean(nextHidden)
      applyPauseState(wasPaused)
    },
    setSlotHovered(slotId: string, hovered: boolean): void {
      if (disposed || !slotId) return
      if (hovered) {
        hoveredSlotIds.add(slotId)
        const slot = slots.find((s) => s.slotId === slotId)
        if (slot && (slot.phase === 'loading' || slot.phase === 'fading-out')) {
          revertSlotToIdle(slot, slot.generation)
        }
      } else {
        hoveredSlotIds.delete(slotId)
      }
    },
    clearHoveredSlots(): void {
      hoveredSlotIds.clear()
    },
    isSlotHovered(slotId: string): boolean {
      return hoveredSlotIds.has(slotId)
    },
    triggerNow(): number {
      if (effectivePaused()) return 0
      const count = runShuffleRound()
      scheduleNextTick()
      return count
    },
    replaceSlotOnError(slotId: string): boolean {
      if (disposed) return false
      const slot = slots.find((s) => s.slotId === slotId)
      if (!slot) return false
      const excluded = collectExcludedKeys()
      const aspect = layoutAspectById.get(slot.slotId) ?? 1
      const replacement = findBestReplacementWork(
        aspect,
        candidatePool,
        excluded,
        ratioMap,
        rng,
      )
      if (!replacement) return false
      return startSlotTransition(slot, replacement, true)
    },
    dispose(): void {
      if (disposed) return
      disposed = true
      clearScheduleTimer()
      clearAllSlotTimers()
      hoveredSlotIds.clear()
      slots = []
      candidatePool = []
    },
  }
}
