// @role: 沉浸空间快速拖动速度/方向跟踪与落点急载状态机核心（并重导出窗口纯函数）
import type { SpatialScrollDirection } from './spatialLruCache.ts'
import {
  BACKWARD_DIRECTION_RANK_OFFSET,
  computeCardDirectionRank,
  computeDirectionalBufferWindow,
  DEFAULT_FAST_SCROLL_CONFIG,
  estimateLandingNeedMoreIndex,
  estimateTargetIndexForRatio,
  finiteNonNeg,
  partitionDirectionalCards,
  resolveFastScrollConfig,
  sliceDirectionalRailCards,
  type DirectionalBufferWindow,
  type FastScrollConfig,
  type PartitionedDirectionalCards,
  type RankedBufferCard,
} from './spatialFastScrollWindow.ts'

export {
  BACKWARD_DIRECTION_RANK_OFFSET,
  computeCardDirectionRank,
  computeDirectionalBufferWindow,
  DEFAULT_FAST_SCROLL_CONFIG,
  estimateLandingNeedMoreIndex,
  estimateTargetIndexForRatio,
  partitionDirectionalCards,
  resolveFastScrollConfig,
  sliceDirectionalRailCards,
  type DirectionalBufferWindow,
  type FastScrollConfig,
  type PartitionedDirectionalCards,
  type RankedBufferCard,
}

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
  let lastFastTimeMs = 0
  let hasSample = false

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
    const deltaRaw = safeLeft - scrollLeft
    const deltaPx = Math.abs(deltaRaw)
    const rawDtMs = hasSample && safeNow > lastTimeMs ? safeNow - lastTimeMs : 0

    applyDirectionDelta(deltaRaw)
    if (options?.source) source = options.source

    // 忽略拖拽与原生 scroll 紧邻重复派发的零位移采样，防止误削速度或误退快滚
    const isDuplicateSample =
      hasSample && deltaPx <= cfg.directionEpsilonPx && rawDtMs < 24 && !timelineScrubbing

    const viewportW = Math.max(0, finiteNonNeg(options?.viewportWidth, 0))
    const jumpThreshold = Math.max(cfg.jumpDeltaMinPx, viewportW * cfg.jumpViewportRatio)
    const isJump = deltaPx > jumpThreshold

    if (!hasSample) {
      // 冷启动/落点后首帧没有真实间隔，避免按 16ms 假算出高速尖峰
      instantVelocityPxPerSec = 0
      velocityPxPerSec = 0
    } else if (!isDuplicateSample) {
      const dtMs = Math.max(1, rawDtMs > 0 ? rawDtMs : 16)
      instantVelocityPxPerSec = (deltaPx / dtMs) * 1000
      velocityPxPerSec =
        cfg.velocitySmoothing * instantVelocityPxPerSec +
        (1 - cfg.velocitySmoothing) * velocityPxPerSec
    }

    const wasFast = fastScrolling
    const stillFast =
      timelineScrubbing ||
      isJump ||
      velocityPxPerSec >= cfg.fastVelocityPxPerSec

    if (stillFast) {
      fastScrolling = true
      lastFastTimeMs = safeNow
    } else if (
      fastScrolling &&
      !isDuplicateSample &&
      velocityPxPerSec < cfg.slowExitVelocityPxPerSec &&
      safeNow - lastFastTimeMs >= cfg.fastExitHoldMs
    ) {
      fastScrolling = false
    }

    scrollLeft = safeLeft
    if (!isDuplicateSample || !hasSample) lastTimeMs = safeNow
    hasSample = true

    return {
      snapshot: getSnapshot(),
      enteredFast: !wasFast && fastScrolling,
      exitedFast: wasFast && !fastScrolling,
      isJump,
      deltaPx,
    }
  }

  function tryExitFastScrolling(nowMs: number): {
    snapshot: FastScrollSnapshot
    exitedFast: boolean
  } {
    if (!fastScrolling || timelineScrubbing) {
      return { snapshot: getSnapshot(), exitedFast: false }
    }
    const safeNow = Number.isFinite(nowMs) ? nowMs : lastTimeMs
    if (safeNow - lastFastTimeMs < cfg.fastExitHoldMs) {
      return { snapshot: getSnapshot(), exitedFast: false }
    }
    fastScrolling = false
    instantVelocityPxPerSec = 0
    velocityPxPerSec = 0
    if (safeNow > lastTimeMs) lastTimeMs = safeNow
    return { snapshot: getSnapshot(), exitedFast: true }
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
    lastFastTimeMs = 0
    hasSample = false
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
      if (typeof nowMs === 'number' && Number.isFinite(nowMs)) {
        lastTimeMs = nowMs
        lastFastTimeMs = nowMs
        hasSample = true
      }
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
    lastFastTimeMs = 0
    hasSample = false
    generation += 1
    return getSnapshot()
  }

  return {
    config: cfg,
    getSnapshot,
    recordScroll,
    tryExitFastScrolling,
    setDirectionHint,
    setTimelineScrubbing,
    setPointerDragging,
    setInertiaCoasting,
    clearInteractionFlags,
    recordLanding,
    reset,
  }
}
