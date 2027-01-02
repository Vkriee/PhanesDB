// @role: 沉浸空间横向画廊无框矩形框选与边缘滚动纯函数核心

export interface MarqueeCardBox<TItem = unknown> {
  item: TItem
  x: number
  y: number
  width: number
  height: number
}

export interface MarqueeRect {
  minX: number
  minY: number
  maxX: number
  maxY: number
}

export interface EdgeScrollDecision {
  dir: -1 | 0 | 1
  edgeFactor: number
}

export type MarqueeTriggerMode = 'add' | 'invert' | null

export const MARQUEE_DRAG_ACTIVATE_PX = 6
export const MARQUEE_EDGE_ZONE_PX = 84
export const MARQUEE_CLICK_SUPPRESS_MS = 120
export const MARQUEE_SCROLL_BASE_SPEED_PX_S = 180
export const MARQUEE_SCROLL_MAX_SPEED_PX_S = 1600
export const MARQUEE_SCROLL_ACCEL_DELAY_MS = 400
export const MARQUEE_SCROLL_RAMP_DURATION_MS = 2000

export const DEFAULT_MARQUEE_IGNORE_SELECTOR = [
  '.wing-zone',
  '.heart-btn',
  'button',
  'a',
  'input',
  'textarea',
  'select',
  'label',
  '[role="button"]',
  '[role="menu"]',
  '[role="menuitem"]',
  '[contenteditable="true"]',
  '[data-no-marquee-select]',
  '.work-ctx-menu',
  '.grid-hover-preview',
].join(', ')

export function isMarqueeIgnoredElement(
  el: { closest?: (selector: string) => unknown } | null | undefined,
  ignoreSelector: string = DEFAULT_MARQUEE_IGNORE_SELECTOR,
): boolean {
  if (!el || !ignoreSelector || typeof el.closest !== 'function') return false
  return Boolean(el.closest(ignoreSelector))
}

export function resolveMarqueeTriggerMode(ev: {
  button: number
  pointerType?: string
  shiftKey?: boolean
  ctrlKey?: boolean
  metaKey?: boolean
  altKey?: boolean
}): MarqueeTriggerMode {
  if (ev.button !== 0 || ev.pointerType === 'touch') return null
  if (!ev.shiftKey || ev.altKey) return null
  return ev.ctrlKey || ev.metaKey ? 'invert' : 'add'
}

export function shouldActivateMarqueeDrag(
  dx: number,
  dy: number,
  deadzonePx: number = MARQUEE_DRAG_ACTIVATE_PX,
): boolean {
  return Math.hypot(dx, dy) >= deadzonePx
}

export function normalizeMarqueeRect(x1: number, y1: number, x2: number, y2: number): MarqueeRect {
  return {
    minX: Math.min(x1, x2),
    minY: Math.min(y1, y2),
    maxX: Math.max(x1, x2),
    maxY: Math.max(y1, y2),
  }
}

export function rectsIntersectInclusive(
  card: { x: number; y: number; width: number; height: number },
  rect: MarqueeRect,
): boolean {
  return (
    card.x <= rect.maxX &&
    card.x + card.width >= rect.minX &&
    card.y <= rect.maxY &&
    card.y + card.height >= rect.minY
  )
}

/**
 * 基于框选开始时的快照计算最新选中集合：
 * - Shift+左键框选 (invert=false)：矩形内一律选中，矩形外保持快照原状（支持多次累加框选）
 * - Ctrl+Shift+左键反选框选 (invert=true)：矩形内按快照取反，矩形外保持快照原状
 */
export function computeMarqueeSelection<TItem, TKey>(
  cards: readonly MarqueeCardBox<TItem>[],
  rect: MarqueeRect,
  baseline: ReadonlySet<TKey>,
  invert: boolean,
  getKey: (item: TItem) => TKey | null,
): Set<TKey> {
  const next = new Set<TKey>(baseline)
  for (let i = 0; i < cards.length; i++) {
    const card = cards[i]
    if (!rectsIntersectInclusive(card, rect)) continue
    const key = getKey(card.item)
    if (key === null) continue
    if (invert) {
      if (baseline.has(key)) next.delete(key)
      else next.add(key)
    } else {
      next.add(key)
    }
  }
  return next
}

export function areSetsEqual<TKey>(a: ReadonlySet<TKey>, b: ReadonlySet<TKey>): boolean {
  if (a === b) return true
  if (a.size !== b.size) return false
  for (const v of a) {
    if (!b.has(v)) return false
  }
  return true
}

export function computeHorizontalEdgeScroll(
  pointerClientX: number,
  viewportLeft: number,
  viewportRight: number,
  edgeZonePx: number = MARQUEE_EDGE_ZONE_PX,
): EdgeScrollDecision {
  if (viewportRight <= viewportLeft || edgeZonePx <= 0) {
    return { dir: 0, edgeFactor: 0 }
  }
  const distFromRight = viewportRight - pointerClientX
  if (distFromRight < edgeZonePx) {
    const raw = (edgeZonePx - distFromRight) / edgeZonePx
    return { dir: 1, edgeFactor: Math.max(0.25, Math.min(1.35, raw)) }
  }
  const distFromLeft = pointerClientX - viewportLeft
  if (distFromLeft < edgeZonePx) {
    const raw = (edgeZonePx - distFromLeft) / edgeZonePx
    return { dir: -1, edgeFactor: Math.max(0.25, Math.min(1.35, raw)) }
  }
  return { dir: 0, edgeFactor: 0 }
}

export function computeEdgeScrollSpeed(elapsedMs: number): number {
  if (elapsedMs <= MARQUEE_SCROLL_ACCEL_DELAY_MS) {
    return MARQUEE_SCROLL_BASE_SPEED_PX_S
  }
  const ramp = Math.min(1, (elapsedMs - MARQUEE_SCROLL_ACCEL_DELAY_MS) / MARQUEE_SCROLL_RAMP_DURATION_MS)
  return (
    MARQUEE_SCROLL_BASE_SPEED_PX_S +
    (MARQUEE_SCROLL_MAX_SPEED_PX_S - MARQUEE_SCROLL_BASE_SPEED_PX_S) * (ramp * ramp)
  )
}
