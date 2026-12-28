// @role: 横向画廊空白区拖拽滚动与惯性阻尼纯函数物理核心

export interface DragSample {
  x: number
  t: number
}

export interface RailDragScrollConfig {
  deadzonePx: number
  velocityWindowMs: number
  dwellTimeoutMs: number
  stationaryDwellMs: number
  maxVelocityPxPerMs: number
  decelerationRate: number
  stopVelocityPxPerMs: number
  maxStepDtMs: number
  minSampleSpanMs: number
  moveEpsilonPx: number
  clickSuppressMs: number
}

export interface InertiaState {
  scrollLeft: number
  velocity: number
  maxScrollLeft: number
}

export interface InertiaStepResult {
  scrollLeft: number
  velocity: number
  active: boolean
  hitBoundary: boolean
}

export const RAIL_DRAG_SCROLL_DEFAULTS: Readonly<RailDragScrollConfig> = {
  deadzonePx: 3,
  velocityWindowMs: 120,
  dwellTimeoutMs: 120,
  stationaryDwellMs: 65,
  maxVelocityPxPerMs: 6.5,
  decelerationRate: 0.0019,
  stopVelocityPxPerMs: 0.02,
  maxStepDtMs: 64,
  minSampleSpanMs: 1,
  moveEpsilonPx: 0.5,
  clickSuppressMs: 120,
}

export const DEFAULT_RAIL_DRAG_IGNORE_SELECTOR = [
  '.wing-zone',
  '.select-check',
  'button',
  'a',
  'input',
  'textarea',
  'select',
  'label',
  '[role="button"]',
  '[role="checkbox"]',
  '[role="slider"]',
  '[role="menu"]',
  '[role="menuitem"]',
  '[contenteditable="true"]',
  '[data-no-drag-scroll]',
  '.work-ctx-menu',
  '.grid-hover-preview',
].join(', ')

export function isDragScrollIgnoredElement(
  el: { closest?: (selector: string) => unknown } | null | undefined,
  ignoreSelector: string = DEFAULT_RAIL_DRAG_IGNORE_SELECTOR,
): boolean {
  if (!el || !ignoreSelector || typeof el.closest !== 'function') return false
  return Boolean(el.closest(ignoreSelector))
}

function resolveConfig(overrides?: Partial<RailDragScrollConfig>): RailDragScrollConfig {
  if (!overrides) return { ...RAIL_DRAG_SCROLL_DEFAULTS }
  return { ...RAIL_DRAG_SCROLL_DEFAULTS, ...overrides }
}

export function clampScrollLeft(scrollLeft: number, maxScrollLeft: number): number {
  if (!Number.isFinite(maxScrollLeft) || maxScrollLeft <= 0) return 0
  if (!Number.isFinite(scrollLeft) || scrollLeft <= 0) return 0
  return scrollLeft >= maxScrollLeft ? maxScrollLeft : scrollLeft
}

export function shouldStartRailDrag(
  deltaX: number,
  deadzonePx: number = RAIL_DRAG_SCROLL_DEFAULTS.deadzonePx,
): boolean {
  if (!Number.isFinite(deltaX)) return false
  const safeDeadzone = Number.isFinite(deadzonePx) ? Math.max(0, deadzonePx) : RAIL_DRAG_SCROLL_DEFAULTS.deadzonePx
  return Math.abs(deltaX) >= safeDeadzone
}

export function appendDragSample(
  samples: readonly DragSample[],
  sample: DragSample,
  windowMs: number = RAIL_DRAG_SCROLL_DEFAULTS.velocityWindowMs,
): DragSample[] {
  const safeWindow =
    Number.isFinite(windowMs) && windowMs > 0 ? windowMs : RAIL_DRAG_SCROLL_DEFAULTS.velocityWindowMs
  if (!Number.isFinite(sample.x) || !Number.isFinite(sample.t)) {
    return samples.filter((s) => Number.isFinite(s.x) && Number.isFinite(s.t))
  }

  const cutoff = sample.t - safeWindow
  const next: DragSample[] = []
  let prevT = -Infinity
  let latestValidT = -Infinity

  for (let i = 0; i < samples.length; i++) {
    const s = samples[i]
    if (!Number.isFinite(s.x) || !Number.isFinite(s.t)) continue
    if (s.t > latestValidT) latestValidT = s.t
  }

  // 忽略逆序（早于既有最新样本）的时间戳，避免污染滑动窗口
  if (sample.t < latestValidT) {
    return samples.filter((s) => Number.isFinite(s.x) && Number.isFinite(s.t))
  }

  for (let i = 0; i < samples.length; i++) {
    const s = samples[i]
    if (!Number.isFinite(s.x) || !Number.isFinite(s.t)) continue
    if (s.t < cutoff || s.t < prevT || s.t > sample.t) continue
    if (s.t === prevT && next.length > 0) {
      next[next.length - 1] = { x: s.x, t: s.t }
    } else {
      next.push({ x: s.x, t: s.t })
      prevT = s.t
    }
  }

  if (next.length > 0 && sample.t === next[next.length - 1].t) {
    next[next.length - 1] = { x: sample.x, t: sample.t }
  } else {
    next.push({ x: sample.x, t: sample.t })
  }

  return next
}

/**
 * 在 pointerup / 释放时按需补齐释放坐标样本：
 * - 若释放坐标相对上一有效样本有显著位移，则追加以保住短促快甩（避免 samples < 2）
 * - 若无显著位移，则不追加零位移尾样本，避免在单帧卡顿后误触发静止停顿判定
 */
export function appendReleaseSample(
  samples: readonly DragSample[],
  releaseSample: DragSample,
  config?: Partial<RailDragScrollConfig>,
): DragSample[] {
  const cfg = resolveConfig(config)
  const valid = samples.filter((s) => Number.isFinite(s.x) && Number.isFinite(s.t))
  if (!Number.isFinite(releaseSample.x) || !Number.isFinite(releaseSample.t)) {
    return valid
  }
  let latest: DragSample | null = null
  for (let i = 0; i < valid.length; i++) {
    if (!latest || valid[i].t >= latest.t) latest = valid[i]
  }
  if (!latest) return [{ x: releaseSample.x, t: releaseSample.t }]
  if (releaseSample.t < latest.t) return valid
  if (Math.abs(releaseSample.x - latest.x) <= cfg.moveEpsilonPx) return valid
  return appendDragSample(valid, releaseSample, cfg.velocityWindowMs)
}

/**
 * 计算惯性 rAF 单步 dt（毫秒）：
 * - 首帧使用 rAF 自身时钟与释放时刻比对；若 Chromium/WebView2 出现 vsync frameTime 早于 performance.now()，
 *   回退为 fallbackDtMs 并锚定 rAF 时钟，防止首帧 dt <= 0 直接杀死惯性
 * - 后续帧若出现非有限/非单调时间戳返回 null，调用方跳过该帧并保持惯性
 */
export function resolveInertiaStepDt(
  frameTimeMs: number,
  lastFrameTimeMs: number,
  startWallTimeMs: number,
  fallbackDtMs = 16,
): number | null {
  if (!Number.isFinite(frameTimeMs)) return null
  if (lastFrameTimeMs <= 0) {
    const elapsed = frameTimeMs - startWallTimeMs
    return Number.isFinite(elapsed) && elapsed > 0 ? elapsed : fallbackDtMs
  }
  const dt = frameTimeMs - lastFrameTimeMs
  if (!Number.isFinite(dt) || dt <= 0) return null
  return dt
}

/**
 * 计算松手时的滚动轴瞬时速度（px/ms）：
 * - 向左拖动指针（x 减小）对应 scrollLeft 增大（返回值 > 0）
 * - 不设人为触发阈值；只要存在有效水平位移且未在松手前停顿，均返回对应速度并平滑滑行
 * - 松手前真正停顿（无事件超 dwellTimeoutMs，或持续收到静止事件超 stationaryDwellMs）、
 *   时间差异常/逆序/非有限值均返回 0
 * - 快速甩动会被钳制在 [-maxVelocityPxPerMs, maxVelocityPxPerMs]
 */
export function computeReleaseScrollVelocity(
  samples: readonly DragSample[],
  releaseTimeMs: number,
  config?: Partial<RailDragScrollConfig>,
): number {
  const cfg = resolveConfig(config)
  if (!Number.isFinite(releaseTimeMs) || samples.length < 2) return 0

  const cutoff = releaseTimeMs - Math.max(0, cfg.velocityWindowMs)
  const windowed: DragSample[] = []
  let prevT = -Infinity

  for (let i = 0; i < samples.length; i++) {
    const s = samples[i]
    if (!Number.isFinite(s.x) || !Number.isFinite(s.t)) continue
    if (s.t > releaseTimeMs || s.t < cutoff || s.t < prevT) continue
    if (s.t === prevT && windowed.length > 0) {
      windowed[windowed.length - 1] = { x: s.x, t: s.t }
    } else {
      windowed.push({ x: s.x, t: s.t })
      prevT = s.t
    }
  }

  if (windowed.length < 2) return 0

  const last = windowed[windowed.length - 1]
  // 以末样本为基准累计回溯有效位移，避免高回报率鼠标相邻采样位移 <= moveEpsilonPx 被误判为静止
  let movedEndIdx = -1
  for (let i = windowed.length - 2; i >= 0; i--) {
    if (Math.abs(last.x - windowed[i].x) > cfg.moveEpsilonPx) {
      movedEndIdx = i + 1
      break
    }
  }

  if (movedEndIdx < 1) return 0

  const movedEnd = windowed[movedEndIdx]
  if (releaseTimeMs - movedEnd.t > cfg.dwellTimeoutMs) return 0
  const maxStationaryTail = Math.min(cfg.dwellTimeoutMs, cfg.stationaryDwellMs)
  if (last.t - movedEnd.t > maxStationaryTail) return 0

  // 若窗口内先向某方向移动后折返甩动，仅取末次连续同向甩动段，避免位移正负抵消
  let movedStartIdx = 0
  let tailDir = 0
  for (let i = movedEndIdx - 1; i >= 0; i--) {
    const segDx = windowed[i + 1].x - windowed[i].x
    if (Math.abs(segDx) <= cfg.moveEpsilonPx) continue
    const dir = segDx > 0 ? 1 : -1
    if (tailDir === 0) {
      tailDir = dir
    } else if (dir !== tailDir) {
      movedStartIdx = i + 1
      break
    }
  }

  const movedStart = windowed[movedStartIdx]
  const spanMs = movedEnd.t - movedStart.t
  if (!Number.isFinite(spanMs) || spanMs <= 0 || spanMs < cfg.minSampleSpanMs) return 0

  const pointerVelocity = (movedEnd.x - movedStart.x) / spanMs
  if (!Number.isFinite(pointerVelocity)) return 0

  const scrollVelocity = -pointerVelocity
  const speed = Math.abs(scrollVelocity)
  if (speed === 0) return 0

  const clampedSpeed = Math.min(speed, cfg.maxVelocityPxPerMs)
  return scrollVelocity < 0 ? -clampedSpeed : clampedSpeed
}

/**
 * 惯性指数阻尼解析积分单步（帧率无关）：
 * v(t) = v0 * exp(-k * t)，位移 dx = (v - v_next) / k
 */
export function stepRailInertia(
  state: InertiaState,
  dtMs: number,
  config?: Partial<RailDragScrollConfig>,
): InertiaStepResult {
  const cfg = resolveConfig(config)
  const clampedStart = clampScrollLeft(state.scrollLeft, state.maxScrollLeft)

  if (
    !Number.isFinite(state.maxScrollLeft) ||
    state.maxScrollLeft <= 0 ||
    !Number.isFinite(state.velocity) ||
    !Number.isFinite(dtMs) ||
    dtMs <= 0 ||
    Math.abs(state.velocity) < cfg.stopVelocityPxPerMs
  ) {
    return {
      scrollLeft: clampedStart,
      velocity: 0,
      active: false,
      hitBoundary: false,
    }
  }

  const dt = Math.min(dtMs, Math.max(1, cfg.maxStepDtMs))
  const rate = Math.max(0.0001, cfg.decelerationRate)
  const safeVelocity = Math.max(
    -cfg.maxVelocityPxPerMs,
    Math.min(cfg.maxVelocityPxPerMs, state.velocity),
  )

  const decay = Math.exp(-rate * dt)
  const nextVelocity = safeVelocity * decay
  const displacement = (safeVelocity - nextVelocity) / rate
  const rawNext = clampedStart + displacement
  const nextScrollLeft = clampScrollLeft(rawNext, state.maxScrollLeft)

  const hitLeft = rawNext <= 0 && safeVelocity < 0
  const hitRight = rawNext >= state.maxScrollLeft && safeVelocity > 0
  const hitBoundary = hitLeft || hitRight

  if (hitBoundary || Math.abs(nextVelocity) < cfg.stopVelocityPxPerMs) {
    return {
      scrollLeft: nextScrollLeft,
      velocity: 0,
      active: false,
      hitBoundary,
    }
  }

  return {
    scrollLeft: nextScrollLeft,
    velocity: nextVelocity,
    active: true,
    hitBoundary: false,
  }
}

export interface PointerDownBrakeInput {
  isCoasting: boolean
  hasActiveInertiaVelocity: boolean
  isExternalInertiaActive?: boolean
  button: number
  pointerType?: string
}

export interface PointerDownBrakeDecision {
  shouldStopInertia: boolean
  shouldSuppressClick: boolean
}

/**
 * 判定 pointerdown 是否承担“刹停惯性”语义：
 * - 只要存在活跃惯性滚动或尚未衰减的滚动速度，按下即刹停惯性；
 * - 左键按下刹停时，无论目标是否为图片卡片/按钮，也不论是否产生位移，松开后均必须屏蔽 click。
 */
export function resolvePointerDownBrakeDecision(
  input: PointerDownBrakeInput,
): PointerDownBrakeDecision {
  const hasInertia = Boolean(
    input.isCoasting || input.hasActiveInertiaVelocity || input.isExternalInertiaActive,
  )
  const isPrimaryMouseLike = input.button === 0 && input.pointerType !== 'touch'
  return {
    shouldStopInertia: Boolean(input.isCoasting || input.hasActiveInertiaVelocity),
    shouldSuppressClick: hasInertia && isPrimaryMouseLike,
  }
}

export interface ClickSuppressionState {
  isDragging: boolean
  holdingBrakeClick: boolean
  armed: boolean
  untilMs: number
  nowMs: number
}

/** 判断当前时刻是否仍应屏蔽卡片/按钮的 click 回调 */
export function isGestureClickSuppressed(state: ClickSuppressionState): boolean {
  if (state.isDragging || state.holdingBrakeClick) return true
  if (!state.armed) return false
  return Number.isFinite(state.nowMs) && Number.isFinite(state.untilMs) && state.nowMs <= state.untilMs
}
