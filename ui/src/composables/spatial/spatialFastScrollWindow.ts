// @role: 沉浸空间快滚配置规范化、方向性前瞻缓冲窗口与分页目标估算纯函数内核
import type { SpatialRailCard, SpatialRailLayoutResult } from './spatialRailLayoutCore.ts'
import type { SpatialScrollDirection } from './spatialLruCache.ts'

export interface FastScrollConfig {
  /** 判定高速滚动的速度阈值（px/s） */
  fastVelocityPxPerSec: number
  /** 退出高速滚动的速度滞回阈值（px/s） */
  slowExitVelocityPxPerSec: number
  /** 速度持续低于滞回阈值后退出快滚的保持时间（ms） */
  fastExitHoldMs: number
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
  fastVelocityPxPerSec: 2600,
  slowExitVelocityPxPerSec: 1100,
  fastExitHoldMs: 90,
  jumpDeltaMinPx: 240,
  jumpViewportRatio: 0.45,
  directionEpsilonPx: 0.5,
  velocitySmoothing: 0.5,
  settleDelayMs: 110,
  forwardBufferRatio: 1.35,
  forwardBufferMinPx: 760,
  forwardBufferMaxPx: 3400,
  backwardBufferRatio: 0.35,
  backwardBufferMinPx: 220,
  backwardBufferMaxPx: 600,
  neutralOverscanPx: 960,
  fastBufferMultiplier: 1.25,
  prefetchAheadCards: 120,
  reachEndThresholdPx: 520,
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

export function finiteNonNeg(value: unknown, fallback: number): number {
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
  const fastVelocityPxPerSec = Math.max(
    100,
    finiteNonNeg(overrides.fastVelocityPxPerSec, DEFAULT_FAST_SCROLL_CONFIG.fastVelocityPxPerSec),
  )
  const rawExitVelocity = finiteNonNeg(
    overrides.slowExitVelocityPxPerSec,
    DEFAULT_FAST_SCROLL_CONFIG.slowExitVelocityPxPerSec,
  )
  return {
    fastVelocityPxPerSec,
    slowExitVelocityPxPerSec: Math.min(rawExitVelocity, Math.round(fastVelocityPxPerSec * 0.85)),
    fastExitHoldMs: Math.max(
      16,
      Math.round(finiteNonNeg(overrides.fastExitHoldMs, DEFAULT_FAST_SCROLL_CONFIG.fastExitHoldMs)),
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
