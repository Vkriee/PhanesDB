// @role: 沉浸空间快速拖动速度/方向跟踪、落点急载状态机与方向性前瞻缓冲计算纯函数核心
import type { SpatialRailCard, SpatialRailLayoutResult } from './spatialRailLayoutCore.ts'
import type { SpatialScrollDirection } from './spatialLruCache.ts'

export type SpatialScrollSource = 'scroll' | 'drag' | 'inertia' | 'wheel' | 'timeline'
export type SpatialLandingReason =
  | 'settle'
  | 'drag-end'
  | 'inertia-stop'
  | 'timeline-release'
  | 'jump'
  | 'resume'
  | 'probe'
  | 'cancel'
  | 'manual'

export interface FastScrollConfig {
  /** 判定高速滚动的速度阈值（px/s） */
  fastVelocityPxPerSec: number
  /** 单次位移跳变直接判定为高速的最小像素 */
  jumpDeltaMinPx: number
  /** 单次位移相对视口宽度判定为高速的比例 */
  jumpViewportRatio: number
  /** 方向判定死区（px） */
  directionEpsilonPx: number
  /** 瞬时速度平滑权重（0..1，越大越灵敏） */
  velocitySmoothing: number
  /** 滚轮/滚动静止防抖时间（ms） */
  settleDelayMs: number
  /** 指向方向前瞻缓冲区相对视口宽度比例 */
  forwardBufferRatio: number
  /** 指向方向前瞻缓冲区最小像素 */
  forwardBufferMinPx: number
  /** 指向方向前瞻缓冲区最大像素 */
  forwardBufferMaxPx: number
  /** 反方向回看缓冲区相对视口宽度比例 */
  backwardBufferRatio: number
  /** 反方向回看缓冲区最小像素 */
  backwardBufferMinPx: number
  /** 反方向回看缓冲区最大像素 */
  backwardBufferMaxPx: number
  /** 无明确方向时两侧对称缓冲像素 */
  neutralOverscanPx: number
  /** 高速拖动期间方向性前瞻额外倍率 */
  fastBufferMultiplier: number
  /** 落点/跳跃触发分页补载的提前卡片数 */
  prefetchAheadCards: number
  /** 接近列表末端触发补载的像素阈值 */
  reachEndThresholdPx: number
}

export const BACKWARD_DIRECTION_RANK_OFFSET = 1_000_000

export const DEFAULT_FAST_SCROLL_CONFIG: Readonly<FastScrollConfig> = {
  fastVelocityPxPerSec: 1800,
  jumpDeltaMinPx: 240,
  jumpViewportRatio: 0.45,
  directionEpsilonPx: 0.5,
  velocitySmoothing: 0.6,
  settleDelayMs: 110,
  forwardBufferRatio: 1.25,
  forwardBufferMinPx: 680,
  forwardBufferMaxPx: 2400,
  backwardBufferRatio: 0.35,
  backwardBufferMinPx: 220,
  backwardBufferMaxPx: 600,
  neutralOverscanPx: 480,
  fastBufferMultiplier: 1.25,
  prefetchAheadCards: 120,
  reachEndThresholdPx: 520,
}

export interface FastScrollSnapshot {
  scrollLeft: number
  direction: SpatialScrollDirection
  lastDirection: SpatialScrollDirection
  instantVelocityPxPerSec: number
  velocityPxPerSec: number
  fastScrolling: boolean
  source: SpatialScrollSource
  timelineScrubbing: boolean
  pointerDragging: boolean
  inertiaCoasting: boolean
  generation: number
  lastTimeMs: number
}

export interface FastScrollUpdateResult {
  snapshot: FastScrollSnapshot
  enteredFast: boolean
  exitedFast: boolean
  isJump: boolean
  deltaPx: number
}

export interface LandingEvent {
  reason: SpatialLandingReason
  scrollLeft: number
  direction: SpatialScrollDirection
  generation: number
  snapshot: FastScrollSnapshot
}

export interface DirectionalBufferWindow {
  direction: SpatialScrollDirection
  leftPx: number
  rightPx: number
  minX: number
  maxX: number
  viewportLeft: number
  viewportRight: number
}

export interface RankedBufferCard {
  card: SpatialRailCard
  directionRank: number
}

export interface PartitionedDirectionalCards {
  viewportKeys: string[]
  directionalBufferKeys: string[]
  viewportCards: SpatialRailCard[]
  bufferCards: RankedBufferCard[]
  window: DirectionalBufferWindow
  effectiveDirection: SpatialScrollDirection
}

function finiteNonNeg(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : fallback
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value))
}

function normalizeDirection(value: unknown): SpatialScrollDirection {
  return value === -1 || value === 1 ? value : 0
}

export function resolveFastScrollConfig(overrides?: Partial<FastScrollConfig>): FastScrollConfig {
  if (!overrides) return { ...DEFAULT_FAST_SCROLL_CONFIG }
  return {
    fastVelocityPxPerSec: Math.max(
      100,
      finiteNonNeg(overrides.fastVelocityPxPerSec, DEFAULT_FAST_SCROLL_CONFIG.fastVelocityPxPerSec),
    ),
    jumpDeltaMinPx: Math.max(
      32,
      finiteNonNeg(overrides.jumpDeltaMinPx, DEFAULT_FAST_SCROLL_CONFIG.jumpDeltaMinPx),
    ),
    jumpViewportRatio: clamp(
      finiteNonNeg(overrides.jumpViewportRatio, DEFAULT_FAST_SCROLL_CONFIG.jumpViewportRatio),
      0.05,
      2,
    ),
    directionEpsilonPx: finiteNonNeg(
      overrides.directionEpsilonPx,
      DEFAULT_FAST_SCROLL_CONFIG.directionEpsilonPx,
    ),
    velocitySmoothing: clamp(
      finiteNonNeg(overrides.velocitySmoothing, DEFAULT_FAST_SCROLL_CONFIG.velocitySmoothing),
      0.05,
      1,
    ),
    settleDelayMs: Math.max(
      16,
      Math.round(finiteNonNeg(overrides.settleDelayMs, DEFAULT_FAST_SCROLL_CONFIG.settleDelayMs)),
    ),
    forwardBufferRatio: finiteNonNeg(
      overrides.forwardBufferRatio,
      DEFAULT_FAST_SCROLL_CONFIG.forwardBufferRatio,
    ),
    forwardBufferMinPx: finiteNonNeg(
      overrides.forwardBufferMinPx,
      DEFAULT_FAST_SCROLL_CONFIG.forwardBufferMinPx,
    ),
    forwardBufferMaxPx: Math.max(
      finiteNonNeg(overrides.forwardBufferMinPx, DEFAULT_FAST_SCROLL_CONFIG.forwardBufferMinPx),
      finiteNonNeg(overrides.forwardBufferMaxPx, DEFAULT_FAST_SCROLL_CONFIG.forwardBufferMaxPx),
    ),
    backwardBufferRatio: finiteNonNeg(
      overrides.backwardBufferRatio,
      DEFAULT_FAST_SCROLL_CONFIG.backwardBufferRatio,
    ),
    backwardBufferMinPx: finiteNonNeg(
      overrides.backwardBufferMinPx,
      DEFAULT_FAST_SCROLL_CONFIG.backwardBufferMinPx,
    ),
    backwardBufferMaxPx: Math.max(
      finiteNonNeg(overrides.backwardBufferMinPx, DEFAULT_FAST_SCROLL_CONFIG.backwardBufferMinPx),
      finiteNonNeg(overrides.backwardBufferMaxPx, DEFAULT_FAST_SCROLL_CONFIG.backwardBufferMaxPx),
    ),
    neutralOverscanPx: finiteNonNeg(
      overrides.neutralOverscanPx,
      DEFAULT_FAST_SCROLL_CONFIG.neutralOverscanPx,
    ),
    fastBufferMultiplier: clamp(
      finiteNonNeg(overrides.fastBufferMultiplier, DEFAULT_FAST_SCROLL_CONFIG.fastBufferMultiplier),
      1,
      2.5,
    ),
    prefetchAheadCards: Math.max(
      1,
      Math.round(
        finiteNonNeg(overrides.prefetchAheadCards, DEFAULT_FAST_SCROLL_CONFIG.prefetchAheadCards),
      ),
    ),
    reachEndThresholdPx: finiteNonNeg(
      overrides.reachEndThresholdPx,
      DEFAULT_FAST_SCROLL_CONFIG.reachEndThresholdPx,
    ),
  }
}

/** 计算沿滑动方向非对称扩展的前瞻缓冲窗口（前方明显宽于反方向） */
export function computeDirectionalBufferWindow(params: {
  scrollLeft: number
  viewportWidth: number
  direction: SpatialScrollDirection
  isFastScrolling?: boolean
  config?: Partial<FastScrollConfig>
}): DirectionalBufferWindow {
  const cfg = resolveFastScrollConfig(params.config)
  const viewportLeft = finiteNonNeg(params.scrollLeft, 0)
  const viewportWidth = Math.max(0, finiteNonNeg(params.viewportWidth, 0))
  const viewportRight = viewportLeft + viewportWidth
  const dir = normalizeDirection(params.direction)

  if (dir === 0) {
    const pad = Math.round(cfg.neutralOverscanPx)
    return {
      direction: 0,
      leftPx: pad,
      rightPx: pad,
      minX: viewportLeft - pad,
      maxX: viewportRight + pad,
      viewportLeft,
      viewportRight,
    }
  }

  const mult = params.isFastScrolling ? cfg.fastBufferMultiplier : 1
  const forwardPx = Math.round(
    clamp(viewportWidth * cfg.forwardBufferRatio * mult, cfg.forwardBufferMinPx, cfg.forwardBufferMaxPx),
  )
  const backwardPx = Math.round(
    clamp(viewportWidth * cfg.backwardBufferRatio, cfg.backwardBufferMinPx, cfg.backwardBufferMaxPx),
  )

  const leftPx = dir < 0 ? forwardPx : backwardPx
  const rightPx = dir > 0 ? forwardPx : backwardPx

  return {
    direction: dir,
    leftPx,
    rightPx,
    minX: viewportLeft - leftPx,
    maxX: viewportRight + rightPx,
    viewportLeft,
    viewportRight,
  }
}

/** 计算缓冲区卡片的方向优先级 rank：沿滑动方向越近越小，反方向统一排在前方之后 */
export function computeCardDirectionRank(params: {
  card: Pick<SpatialRailCard, 'x' | 'width'>
  viewportLeft: number
  viewportWidth: number
  direction: SpatialScrollDirection
}): number {
  const viewportLeft = finiteNonNeg(params.viewportLeft, 0)
  const viewportRight = viewportLeft + Math.max(0, finiteNonNeg(params.viewportWidth, 0))
  const cardLeft = Number.isFinite(params.card.x) ? params.card.x : 0
  const cardRight = cardLeft + Math.max(0, Number.isFinite(params.card.width) ? params.card.width : 0)
  const dir = normalizeDirection(params.direction)

  if (cardLeft > viewportRight) {
    const dist = cardLeft - viewportRight
    return dir < 0 ? BACKWARD_DIRECTION_RANK_OFFSET + dist : dist
  }
  if (cardRight < viewportLeft) {
    const dist = viewportLeft - cardRight
    return dir > 0 ? BACKWARD_DIRECTION_RANK_OFFSET + dist : dist
  }
  return 0
}

/** 按非对称方向窗口对行道进行二分切片（O(L log(N/L) + V)） */
export function sliceDirectionalRailCards(
  layout: SpatialRailLayoutResult,
  window: DirectionalBufferWindow,
): SpatialRailCard[] {
  if (!layout.lanes || layout.lanes.length === 0) return []
  const result: SpatialRailCard[] = []
  for (let r = 0; r < layout.lanes.length; r++) {
    const lane = layout.lanes[r]
    const len = lane.length
    if (len === 0) continue

    let lo = 0
    let hi = len
    while (lo < hi) {
      const mid = (lo + hi) >>> 1
      if (lane[mid].x + lane[mid].width < window.minX) lo = mid + 1
      else hi = mid
    }

    for (let i = lo; i < len; i++) {
      const card = lane[i]
      if (card.x > window.maxX) break
      result.push(card)
    }
  }
  return result
}

/** 将落点卡片划分为视口急载集合与按 directionRank 升序排列的方向性前瞻缓冲区 */
export function partitionDirectionalCards(params: {
  layout: SpatialRailLayoutResult
  scrollLeft: number
  viewportWidth: number
  direction: SpatialScrollDirection
  isFastScrolling?: boolean
  config?: Partial<FastScrollConfig>
}): PartitionedDirectionalCards {
  const effectiveDirection = normalizeDirection(params.direction)
  const win = computeDirectionalBufferWindow({
    scrollLeft: params.scrollLeft,
    viewportWidth: params.viewportWidth,
    direction: effectiveDirection,
    isFastScrolling: params.isFastScrolling,
    config: params.config,
  })
  const sliced = sliceDirectionalRailCards(params.layout, win)
  const viewportKeys: string[] = []
  const viewportCards: SpatialRailCard[] = []
  const bufferCards: RankedBufferCard[] = []

  for (let i = 0; i < sliced.length; i++) {
    const card = sliced[i]
    const inViewport = card.x + card.width >= win.viewportLeft && card.x <= win.viewportRight
    if (inViewport) {
      viewportKeys.push(card.key)
      viewportCards.push(card)
    } else {
      bufferCards.push({
        card,
        directionRank: computeCardDirectionRank({
          card,
          viewportLeft: win.viewportLeft,
          viewportWidth: win.viewportRight - win.viewportLeft,
          direction: effectiveDirection,
        }),
      })
    }
  }

  bufferCards.sort((a, b) => a.directionRank - b.directionRank || a.card.index - b.card.index)
  const directionalBufferKeys = bufferCards.map((entry) => entry.card.key)

  return {
    viewportKeys,
    directionalBufferKeys,
    viewportCards,
    bufferCards,
    window: win,
    effectiveDirection,
  }
}

/** 估算时间轴跳转比例对应的目标加载索引（超出已加载数量时返回补页目标） */
export function estimateTargetIndexForRatio(params: {
  ratio: number
  totalCount: number
  loadedCount: number
  prefetchAheadCards?: number
}): number | null {
  const total = Math.max(0, Math.floor(Number.isFinite(params.totalCount) ? params.totalCount : 0))
  const loaded = Math.max(0, Math.floor(Number.isFinite(params.loadedCount) ? params.loadedCount : 0))
  if (total <= 0 || loaded >= total) return null

  const safeRatio = clamp(Number.isFinite(params.ratio) ? params.ratio : 0, 0, 1)
  const ahead = Math.max(
    0,
    Math.round(
      finiteNonNeg(params.prefetchAheadCards, DEFAULT_FAST_SCROLL_CONFIG.prefetchAheadCards),
    ),
  )
  const estimated = Math.min(total, Math.round(safeRatio * total) + ahead)
  return estimated > loaded ? estimated : null
}

/** 估算落点位置是否需要提前补载更多分页数据 */
export function estimateLandingNeedMoreIndex(params: {
  scrollLeft: number
  viewportWidth: number
  maxScrollLeft: number
  loadedCount: number
  totalCount: number
  direction: SpatialScrollDirection
  config?: Partial<FastScrollConfig>
}): number | null {
  const total = Math.max(0, Math.floor(Number.isFinite(params.totalCount) ? params.totalCount : 0))
  const loaded = Math.max(0, Math.floor(Number.isFinite(params.loadedCount) ? params.loadedCount : 0))
  if (total <= 0 || loaded >= total) return null

  const cfg = resolveFastScrollConfig(params.config)
  const dir = normalizeDirection(params.direction)
  if (dir < 0) return null

  const maxScroll = Math.max(0, finiteNonNeg(params.maxScrollLeft, 0))
  const left = Math.min(maxScroll, finiteNonNeg(params.scrollLeft, 0))
  const viewportW = Math.max(0, finiteNonNeg(params.viewportWidth, 0))
  const threshold = Math.max(cfg.reachEndThresholdPx, viewportW * 0.85)
  if (maxScroll - left <= threshold) {
    return Math.min(total, loaded + cfg.prefetchAheadCards)
  }
  return null
}

/** 创建统一覆盖拖拽/惯性/滚轮/时间轴的快速拖动状态机 */
export function createFastScrollTracker(overrides?: Partial<FastScrollConfig>) {
  const cfg = resolveFastScrollConfig(overrides)

  let scrollLeft = 0
  let direction: SpatialScrollDirection = 0
  let lastDirection: SpatialScrollDirection = 0
  let instantVelocityPxPerSec = 0
  let velocityPxPerSec = 0
  let fastScrolling = false
  let source: SpatialScrollSource = 'scroll'
  let timelineScrubbing = false
  let pointerDragging = false
  let inertiaCoasting = false
  let generation = 0
  let lastTimeMs = 0

  function getSnapshot(): FastScrollSnapshot {
    return {
      scrollLeft,
      direction,
      lastDirection,
      instantVelocityPxPerSec,
      velocityPxPerSec,
      fastScrolling,
      source,
      timelineScrubbing,
      pointerDragging,
      inertiaCoasting,
      generation,
      lastTimeMs,
    }
  }

  function applyDirectionDelta(deltaRaw: number): void {
    if (Math.abs(deltaRaw) > cfg.directionEpsilonPx) {
      const nextDir: SpatialScrollDirection = deltaRaw > 0 ? 1 : -1
      direction = nextDir
      lastDirection = nextDir
    }
  }

  function recordScroll(
    nextScrollLeft: number,
    nowMs: number,
    options?: { viewportWidth?: number; source?: SpatialScrollSource },
  ): FastScrollUpdateResult {
    const safeLeft = finiteNonNeg(nextScrollLeft, scrollLeft)
    const safeNow = Number.isFinite(nowMs) ? nowMs : lastTimeMs
    const dtMs = lastTimeMs > 0 && safeNow > lastTimeMs ? Math.max(1, safeNow - lastTimeMs) : 16
    const deltaRaw = safeLeft - scrollLeft
    const deltaPx = Math.abs(deltaRaw)

    applyDirectionDelta(deltaRaw)
    if (options?.source) source = options.source

    instantVelocityPxPerSec = (deltaPx / dtMs) * 1000
    velocityPxPerSec =
      lastTimeMs === 0
        ? instantVelocityPxPerSec
        : cfg.velocitySmoothing * instantVelocityPxPerSec +
          (1 - cfg.velocitySmoothing) * velocityPxPerSec

    const viewportW = Math.max(0, finiteNonNeg(options?.viewportWidth, 0))
    const jumpThreshold = Math.max(cfg.jumpDeltaMinPx, viewportW * cfg.jumpViewportRatio)
    const isJump = deltaPx > jumpThreshold

    const wasFast = fastScrolling
    if (
      timelineScrubbing ||
      isJump ||
      velocityPxPerSec >= cfg.fastVelocityPxPerSec ||
      instantVelocityPxPerSec >= cfg.fastVelocityPxPerSec
    ) {
      fastScrolling = true
    }

    scrollLeft = safeLeft
    lastTimeMs = safeNow

    return {
      snapshot: getSnapshot(),
      enteredFast: !wasFast && fastScrolling,
      exitedFast: wasFast && !fastScrolling,
      isJump,
      deltaPx,
    }
  }

  function setDirectionHint(delta: number, nextSource?: SpatialScrollSource): FastScrollSnapshot {
    if (Number.isFinite(delta)) applyDirectionDelta(delta)
    if (nextSource) source = nextSource
    return getSnapshot()
  }

  function recordLanding(
    reason: SpatialLandingReason,
    landingScrollLeft?: number,
    nowMs?: number,
  ): LandingEvent {
    if (typeof landingScrollLeft === 'number' && Number.isFinite(landingScrollLeft)) {
      const nextLeft = Math.max(0, landingScrollLeft)
      applyDirectionDelta(nextLeft - scrollLeft)
      scrollLeft = nextLeft
    }
    if (typeof nowMs === 'number' && Number.isFinite(nowMs)) {
      lastTimeMs = nowMs
    }
    fastScrolling = false
    instantVelocityPxPerSec = 0
    velocityPxPerSec = 0
    direction = 0
    generation += 1
    const snapshot = getSnapshot()
    return {
      reason,
      scrollLeft,
      direction: lastDirection,
      generation,
      snapshot,
    }
  }

  function setTimelineScrubbing(
    active: boolean,
    nextScrollLeft?: number,
    nowMs?: number,
  ): { snapshot: FastScrollSnapshot; landing: LandingEvent | null } {
    const flag = Boolean(active)
    if (flag) {
      timelineScrubbing = true
      fastScrolling = true
      source = 'timeline'
      if (typeof nextScrollLeft === 'number' && Number.isFinite(nextScrollLeft)) {
        const safeLeft = Math.max(0, nextScrollLeft)
        applyDirectionDelta(safeLeft - scrollLeft)
        scrollLeft = safeLeft
      }
      if (typeof nowMs === 'number' && Number.isFinite(nowMs)) lastTimeMs = nowMs
      return { snapshot: getSnapshot(), landing: null }
    }
    const wasScrubbing = timelineScrubbing
    timelineScrubbing = false
    if (!wasScrubbing) return { snapshot: getSnapshot(), landing: null }
    const landing = recordLanding('timeline-release', nextScrollLeft, nowMs)
    return { snapshot: landing.snapshot, landing }
  }

  function setPointerDragging(
    active: boolean,
    nextScrollLeft?: number,
    nowMs?: number,
  ): { snapshot: FastScrollSnapshot; landing: LandingEvent | null } {
    const flag = Boolean(active)
    pointerDragging = flag
    if (flag) {
      source = 'drag'
      if (typeof nextScrollLeft === 'number' && Number.isFinite(nextScrollLeft)) {
        const safeLeft = Math.max(0, nextScrollLeft)
        applyDirectionDelta(safeLeft - scrollLeft)
        scrollLeft = safeLeft
      }
      if (typeof nowMs === 'number' && Number.isFinite(nowMs)) lastTimeMs = nowMs
    }
    return { snapshot: getSnapshot(), landing: null }
  }

  function setInertiaCoasting(
    active: boolean,
    nextScrollLeft?: number,
    nowMs?: number,
  ): { snapshot: FastScrollSnapshot; landing: LandingEvent | null } {
    const flag = Boolean(active)
    if (flag) {
      inertiaCoasting = true
      source = 'inertia'
      if (typeof nextScrollLeft === 'number' && Number.isFinite(nextScrollLeft)) {
        const safeLeft = Math.max(0, nextScrollLeft)
        applyDirectionDelta(safeLeft - scrollLeft)
        scrollLeft = safeLeft
      }
      if (typeof nowMs === 'number' && Number.isFinite(nowMs)) lastTimeMs = nowMs
      return { snapshot: getSnapshot(), landing: null }
    }
    const wasCoasting = inertiaCoasting
    inertiaCoasting = false
    if (!wasCoasting) return { snapshot: getSnapshot(), landing: null }
    const landing = recordLanding('inertia-stop', nextScrollLeft, nowMs)
    return { snapshot: landing.snapshot, landing }
  }

  function clearInteractionFlags(nextScrollLeft?: number, nowMs?: number): FastScrollSnapshot {
    timelineScrubbing = false
    pointerDragging = false
    inertiaCoasting = false
    if (typeof nextScrollLeft === 'number' && Number.isFinite(nextScrollLeft)) {
      scrollLeft = Math.max(0, nextScrollLeft)
    }
    if (typeof nowMs === 'number' && Number.isFinite(nowMs)) {
      lastTimeMs = nowMs
    }
    return getSnapshot()
  }

  function reset(initialScrollLeft = 0): FastScrollSnapshot {
    scrollLeft = finiteNonNeg(initialScrollLeft, 0)
    direction = 0
    lastDirection = 0
    instantVelocityPxPerSec = 0
    velocityPxPerSec = 0
    fastScrolling = false
    source = 'scroll'
    timelineScrubbing = false
    pointerDragging = false
    inertiaCoasting = false
    lastTimeMs = 0
    generation += 1
    return getSnapshot()
  }

  return {
    config: cfg,
    getSnapshot,
    recordScroll,
    setDirectionHint,
    setTimelineScrubbing,
    setPointerDragging,
    setInertiaCoasting,
    clearInteractionFlags,
    recordLanding,
    reset,
  }
}
