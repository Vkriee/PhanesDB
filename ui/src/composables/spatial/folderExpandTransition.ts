// @role: 图库子文件夹展开至内容页面的过渡几何计算与防竞态状态控制器
export interface FolderExpandRect {
  left: number
  top: number
  width: number
  height: number
}

export interface FolderExpandTransitionPayload {
  seq: number
  creatorId: number
  source: string
  origin: FolderExpandRect
  createdAt: number
}

export interface FolderExpandClipKeyframes {
  fromClipPath: string
  toClipPath: string
  fromTransform: string
  toTransform: string
  fromOpacity: number
  toOpacity: number
  durationMs: number
  easing: string
}

export const FOLDER_EXPAND_DURATION_MS = 320
export const FOLDER_EXPAND_EASING = 'cubic-bezier(0.22, 1, 0.36, 1)'
export const FOLDER_EXPAND_TTL_MS = 800

function isValidRect(rect: FolderExpandRect | null | undefined): rect is FolderExpandRect {
  if (!rect) return false
  return (
    Number.isFinite(rect.left) &&
    Number.isFinite(rect.top) &&
    Number.isFinite(rect.width) &&
    Number.isFinite(rect.height) &&
    rect.width > 0 &&
    rect.height > 0
  )
}

function clamp(value: number, min: number, max: number): number {
  if (!Number.isFinite(value)) return min
  return Math.min(max, Math.max(min, value))
}

function roundPx(value: number): number {
  const rounded = Math.round(clamp(value, -10000, 10000) * 10) / 10
  return rounded === 0 ? 0 : rounded
}

export function captureElementRect(el: Element | null | undefined): FolderExpandRect | null {
  if (!el || typeof el.getBoundingClientRect !== 'function') return null
  const r = el.getBoundingClientRect()
  const rect: FolderExpandRect = {
    left: r.left,
    top: r.top,
    width: r.width,
    height: r.height,
  }
  return isValidRect(rect) ? rect : null
}

export function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches
}

export function shouldRunFolderExpandAnimation(enableAnimations = true): boolean {
  return Boolean(enableAnimations) && !prefersReducedMotion()
}

export function computeFolderExpandClip(
  origin: FolderExpandRect | null | undefined,
  target: FolderExpandRect | null | undefined,
): FolderExpandClipKeyframes | null {
  if (!isValidRect(origin) || !isValidRect(target)) return null

  const insetTop = roundPx(clamp(origin.top - target.top, 0, target.height))
  const insetLeft = roundPx(clamp(origin.left - target.left, 0, target.width))
  const insetBottom = roundPx(
    clamp(target.top + target.height - (origin.top + origin.height), 0, target.height),
  )
  const insetRight = roundPx(
    clamp(target.left + target.width - (origin.left + origin.width), 0, target.width),
  )

  // Avoid degenerate fully-clipped frame when origin sits entirely outside target
  const visibleW = target.width - insetLeft - insetRight
  const visibleH = target.height - insetTop - insetBottom
  if (visibleW < 8 || visibleH < 8) {
    return {
      fromClipPath: 'inset(0px 0px 0px 0px round 0px)',
      toClipPath: 'inset(0px 0px 0px 0px round 0px)',
      fromTransform: 'translate3d(-18px, 0px, 0px) scale(0.98)',
      toTransform: 'translate3d(0px, 0px, 0px) scale(1)',
      fromOpacity: 0.2,
      toOpacity: 1,
      durationMs: FOLDER_EXPAND_DURATION_MS,
      easing: FOLDER_EXPAND_EASING,
    }
  }

  const originCenterX = origin.left + origin.width * 0.5
  const targetCenterX = target.left + target.width * 0.5
  const dx = roundPx(clamp((originCenterX - targetCenterX) * 0.05, -20, 20))
  const dy = roundPx(clamp((origin.top - target.top) * 0.04, -14, 14))

  return {
    fromClipPath: `inset(${insetTop}px ${insetRight}px ${insetBottom}px ${insetLeft}px round 10px)`,
    toClipPath: 'inset(0px 0px 0px 0px round 0px)',
    fromTransform: `translate3d(${dx}px, ${dy}px, 0px) scale(0.985)`,
    toTransform: 'translate3d(0px, 0px, 0px) scale(1)',
    fromOpacity: 0.35,
    toOpacity: 1,
    durationMs: FOLDER_EXPAND_DURATION_MS,
    easing: FOLDER_EXPAND_EASING,
  }
}

export interface FolderExpandControllerOptions {
  now?: () => number
  ttlMs?: number
}

export function createFolderExpandController(options: FolderExpandControllerOptions = {}) {
  const now = options.now ?? (() => Date.now())
  const ttlMs = options.ttlMs ?? FOLDER_EXPAND_TTL_MS
  let seq = 0
  let current: FolderExpandTransitionPayload | null = null

  function trigger(
    origin: FolderExpandRect | null | undefined,
    creatorId: number,
    source: string,
  ): FolderExpandTransitionPayload | null {
    if (!isValidRect(origin) || !source || !Number.isFinite(creatorId)) {
      current = null
      return null
    }
    seq += 1
    current = {
      seq,
      creatorId,
      source,
      origin: { ...origin },
      createdAt: now(),
    }
    return current
  }

  function peek(): FolderExpandTransitionPayload | null {
    if (!current) return null
    if (now() - current.createdAt > ttlMs) {
      current = null
      return null
    }
    return current
  }

  function consume(expectedSeq?: number): FolderExpandTransitionPayload | null {
    const active = peek()
    if (!active) return null
    if (expectedSeq !== undefined && active.seq !== expectedSeq) return null
    current = null
    return active
  }

  function clear(): void {
    seq += 1
    current = null
  }

  return {
    trigger,
    peek,
    consume,
    clear,
  }
}
