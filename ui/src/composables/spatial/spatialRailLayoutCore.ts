// @role: 横向多行不等高不等宽网格纯函数排版与虚拟切片引擎
import type { WorkItem } from '../../types/media.ts'
import type { SpatialRailLayoutMode, SpatialRailPreferences } from '../../types/system.ts'
import { computeInterlockedRailLayout } from './spatialRailInterlocked.ts'

export type { SpatialRailLayoutMode, SpatialRailPreferences }
export type SpatialRailDensity = 'ambient' | 'active'

export const SPATIAL_RAIL_LIMITS = {
  rows: { min: 1, max: 6 },
  row_gap: { min: 0, max: 64 },
  col_gap: { min: 0, max: 64 },
  padding_top: { min: 0, max: 160 },
  padding_bottom: { min: 0, max: 160 },
  padding_left: { min: 0, max: 240 },
  padding_right: { min: 0, max: 240 },
  mosaic_edge_padding: { min: 0, max: 160 },
} as const

/**
 * 沉浸空间横向图片网格默认设置：
 * - rows: 3（默认 3 行）
 * - row_gap: 10（行间距默认值，紧凑统一 10px）
 * - col_gap: 10（列间距默认值，紧凑统一 10px）
 * - padding_top: 16（旧 favorites stage-ribbon padding-top = 18px × 0.9 = 16.2 ≈ 16px）
 * - padding_bottom: 11（旧 rail/folder bottom留白 = 12px × 0.9 = 10.8 ≈ 11px）
 * - padding_left / padding_right: 97（旧 ambient.paddingX = 88px × 1.1 = 96.8 ≈ 97px）
 * - layout_mode: 'interlocked'（嵌合）
 */
export const DEFAULT_SPATIAL_RAIL_PREFS: SpatialRailPreferences = {
  rows: 3,
  row_gap: 10,
  col_gap: 10,
  padding_top: 16,
  padding_bottom: 11,
  padding_left: 97,
  padding_right: 97,
  mosaic_edge_padding: 36,
  layout_mode: 'interlocked',
}

export interface SpatialRailLayoutConfig {
  viewportWidth: number
  viewportHeight: number
  density: SpatialRailDensity
  targetRowHeight?: number
  rows?: number
  gapX?: number
  gapY?: number
  paddingX?: number
  paddingTop?: number
  paddingBottom?: number
  paddingLeft?: number
  paddingRight?: number
  heightJitter?: number
  layoutMode?: SpatialRailLayoutMode
}

export interface SpatialRailCard {
  item: WorkItem
  key: string
  index: number
  lane: number
  x: number
  y: number
  width: number
  height: number
}

export interface SpatialRailLayoutResult {
  cards: SpatialRailCard[]
  lanes: SpatialRailCard[][]
  itemXByIndex: Float64Array
  itemWidthByIndex: Float64Array
  totalWidth: number
  contentHeight: number
  laneCount: number
}

interface DensityPreset {
  gapX: number
  gapY: number
  paddingX: number
  paddingTop: number
  paddingBottom: number
  heightJitter: number
  baseRowHeight: number
  stagger: readonly number[]
}

const MIN_ASPECT_RATIO = 0.45
const MAX_ASPECT_RATIO = 2.4
const MIN_CARD_HEIGHT = 48
const MIN_CARD_WIDTH = 54
const MAX_LANES = 4
const DEFAULT_OVERSCAN_PX = 480
const DEFAULT_STEP_RATIO = 0.72
const AMBIENT_HEIGHT_RATIO = 155 / 190
export const MIN_RAIL_VIEWPORT_WIDTH = 240

const DENSITY_PRESETS: Record<SpatialRailDensity, DensityPreset> = {
  ambient: {
    gapX: 28,
    gapY: 13,
    paddingX: 97,
    paddingTop: 16,
    paddingBottom: 11,
    heightJitter: 0.24,
    baseRowHeight: 155,
    stagger: [0, 34, 16, 46],
  },
  active: {
    gapX: 16,
    gapY: 8,
    paddingX: 70,
    paddingTop: 11,
    paddingBottom: 11,
    heightJitter: 0.18,
    baseRowHeight: 190,
    stagger: [0, 14, 6, 20],
  },
}

const EMPTY_LAYOUT: SpatialRailLayoutResult = {
  cards: [],
  lanes: [],
  itemXByIndex: new Float64Array(0),
  itemWidthByIndex: new Float64Array(0),
  totalWidth: 0,
  contentHeight: 0,
  laneCount: 0,
}

function finiteOr(value: number | undefined, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value))
}

function clampIntOr(value: unknown, fallback: number, min: number, max: number): number {
  if (typeof value === 'boolean' || value === null || value === undefined || value === '') {
    return fallback
  }
  const num = Number(value)
  if (!Number.isFinite(num)) return fallback
  return clamp(Math.round(num), min, max)
}

/** 规范化用户图片排列偏好，对越界、NaN、布尔、非法枚举执行安全回落 */
export function normalizeSpatialRailPrefs(
  raw?: Partial<SpatialRailPreferences> | null,
): SpatialRailPreferences {
  const src = raw && typeof raw === 'object' ? raw : {}
  const mode: SpatialRailLayoutMode =
    src.layout_mode === 'separated' || src.layout_mode === 'interlocked'
      ? src.layout_mode
      : DEFAULT_SPATIAL_RAIL_PREFS.layout_mode
  return {
    rows: clampIntOr(src.rows, DEFAULT_SPATIAL_RAIL_PREFS.rows, SPATIAL_RAIL_LIMITS.rows.min, SPATIAL_RAIL_LIMITS.rows.max),
    row_gap: clampIntOr(src.row_gap, DEFAULT_SPATIAL_RAIL_PREFS.row_gap, SPATIAL_RAIL_LIMITS.row_gap.min, SPATIAL_RAIL_LIMITS.row_gap.max),
    col_gap: clampIntOr(src.col_gap, DEFAULT_SPATIAL_RAIL_PREFS.col_gap, SPATIAL_RAIL_LIMITS.col_gap.min, SPATIAL_RAIL_LIMITS.col_gap.max),
    padding_top: clampIntOr(src.padding_top, DEFAULT_SPATIAL_RAIL_PREFS.padding_top, SPATIAL_RAIL_LIMITS.padding_top.min, SPATIAL_RAIL_LIMITS.padding_top.max),
    padding_bottom: clampIntOr(src.padding_bottom, DEFAULT_SPATIAL_RAIL_PREFS.padding_bottom, SPATIAL_RAIL_LIMITS.padding_bottom.min, SPATIAL_RAIL_LIMITS.padding_bottom.max),
    padding_left: clampIntOr(src.padding_left, DEFAULT_SPATIAL_RAIL_PREFS.padding_left, SPATIAL_RAIL_LIMITS.padding_left.min, SPATIAL_RAIL_LIMITS.padding_left.max),
    padding_right: clampIntOr(src.padding_right, DEFAULT_SPATIAL_RAIL_PREFS.padding_right, SPATIAL_RAIL_LIMITS.padding_right.min, SPATIAL_RAIL_LIMITS.padding_right.max),
    mosaic_edge_padding: clampIntOr(src.mosaic_edge_padding, DEFAULT_SPATIAL_RAIL_PREFS.mosaic_edge_padding, SPATIAL_RAIL_LIMITS.mosaic_edge_padding.min, SPATIAL_RAIL_LIMITS.mosaic_edge_padding.max),
    layout_mode: mode,
  }
}

/** 计算视口级左右边缘留白（窄窗口下按比例收缩，避免挤压滚动视口至不可用） */
export function resolveRailEdgeInsets(
  hostWidth: number,
  paddingLeft: number,
  paddingRight: number,
  minViewportWidth = MIN_RAIL_VIEWPORT_WIDTH,
): { left: number; right: number } {
  const safeLeft = Math.max(0, Number.isFinite(paddingLeft) ? paddingLeft : 0)
  const safeRight = Math.max(0, Number.isFinite(paddingRight) ? paddingRight : 0)
  const total = safeLeft + safeRight
  if (total === 0) return { left: 0, right: 0 }
  if (!Number.isFinite(hostWidth) || hostWidth <= 0) {
    return { left: Math.round(safeLeft), right: Math.round(safeRight) }
  }
  const safeMinW = Math.max(0, Number.isFinite(minViewportWidth) ? minViewportWidth : 0)
  const maxTotal = Math.max(0, hostWidth - safeMinW)
  if (total <= maxTotal) {
    return { left: Math.round(safeLeft), right: Math.round(safeRight) }
  }
  if (maxTotal <= 0) return { left: 0, right: 0 }
  const scale = maxTotal / total
  const left = Math.round(safeLeft * scale)
  const right = Math.max(0, Math.min(Math.round(safeRight * scale), maxTotal - left))
  return { left, right }
}

/** 32-bit FNV-1a 确定性哈希，保证同一条目的高度微扰与纵向错落稳定可复现 */
function fnv1a32(input: string): number {
  let hash = 0x811c9dc5
  for (let i = 0; i < input.length; i++) {
    hash ^= input.charCodeAt(i)
    hash = Math.imul(hash, 0x01000193)
  }
  return hash >>> 0
}

function hashToUnit(hash: number): number {
  return (hash & 0x00ffffff) / 0x00ffffff
}

/** 生成 (source, id, media_index) 复合稳定键 */
export function spatialItemKey(item: Pick<WorkItem, 'source' | 'id' | 'media_index'>): string {
  return `${item.source}:${item.id}:${item.media_index ?? 0}`
}

/** 安全钳制宽高比到 [0.45, 2.4]，屏蔽 0 / 负数 / NaN / Infinity 与极端比例 */
export function clampAspectRatio(width?: number, height?: number, liveRatio?: number): number {
  let ratio = 1.0
  if (typeof liveRatio === 'number' && Number.isFinite(liveRatio) && liveRatio > 0) {
    ratio = liveRatio
  } else if (
    typeof width === 'number' &&
    typeof height === 'number' &&
    Number.isFinite(width) &&
    Number.isFinite(height) &&
    width > 0 &&
    height > 0
  ) {
    ratio = width / height
  }
  return clamp(ratio, MIN_ASPECT_RATIO, MAX_ASPECT_RATIO)
}

function resolveBaseTargetHeight(config: SpatialRailLayoutConfig, preset: DensityPreset): number {
  const custom = config.targetRowHeight
  if (typeof custom !== 'number' || !Number.isFinite(custom) || custom <= 0) {
    return preset.baseRowHeight
  }
  if (config.density === 'ambient') {
    return clamp(custom * AMBIENT_HEIGHT_RATIO, 56, 300)
  }
  return clamp(custom, 64, 360)
}

function resolveLaneGeometry(
  viewportHeight: number,
  baseTargetH: number,
  heightJitter: number,
  gapY: number,
): { laneCount: number; effectiveBaseH: number; laneMaxHeight: number } {
  const safeViewportH = Math.max(120, finiteOr(viewportHeight, 600))
  const desiredLaneMaxH = Math.max(MIN_CARD_HEIGHT, Math.ceil(baseTargetH * (1 + heightJitter)))

  let laneCount = 1
  for (let candidate = MAX_LANES; candidate >= 1; candidate--) {
    const required = candidate * desiredLaneMaxH + (candidate - 1) * gapY
    if (required <= safeViewportH * 0.96) {
      laneCount = candidate
      break
    }
  }

  // 极矮视口下轻微等比收缩单行高度，避免卡片被裁切不可见
  const maxAllowedLaneH = Math.max(MIN_CARD_HEIGHT, Math.floor(safeViewportH - 8))
  if (laneCount === 1 && desiredLaneMaxH > maxAllowedLaneH) {
    const scale = maxAllowedLaneH / desiredLaneMaxH
    return {
      laneCount: 1,
      effectiveBaseH: Math.max(MIN_CARD_HEIGHT, baseTargetH * scale),
      laneMaxHeight: maxAllowedLaneH,
    }
  }

  return {
    laneCount,
    effectiveBaseH: baseTargetH,
    laneMaxHeight: desiredLaneMaxH,
  }
}

function resolveRequestedLanes(
  availableHeight: number,
  gapY: number,
  rawRows: number | undefined,
): number | null {
  if (typeof rawRows !== 'number' || !Number.isFinite(rawRows) || rawRows <= 0) {
    return null
  }
  const requested = clamp(
    Math.round(rawRows),
    SPATIAL_RAIL_LIMITS.rows.min,
    SPATIAL_RAIL_LIMITS.rows.max,
  )
  const maxFit = Math.max(1, Math.floor((availableHeight + gapY) / (MIN_CARD_HEIGHT + gapY)))
  return Math.min(requested, maxFit)
}

/** 计算横向多行不等高不等宽网格布局（支持嵌合/分离双模式、严格零重叠、确定性哈希抖动） */
export function computeSpatialRailLayout(
  items: ReadonlyArray<WorkItem>,
  ratios: Readonly<Record<string, number>>,
  config: SpatialRailLayoutConfig,
): SpatialRailLayoutResult {
  const count = items.length
  if (count === 0) {
    return {
      ...EMPTY_LAYOUT,
      cards: [],
      lanes: [],
      itemXByIndex: new Float64Array(0),
      itemWidthByIndex: new Float64Array(0),
    }
  }

  const preset = DENSITY_PRESETS[config.density] ?? DENSITY_PRESETS.active
  const layoutMode: SpatialRailLayoutMode =
    config.layoutMode === 'separated' ? 'separated' : 'interlocked'
  const gapX = Math.max(0, finiteOr(config.gapX, preset.gapX))
  const gapY = Math.max(0, finiteOr(config.gapY, preset.gapY))
  const fallbackPadX = Math.max(0, finiteOr(config.paddingX, preset.paddingX))
  const paddingLeft = Math.max(0, finiteOr(config.paddingLeft, fallbackPadX))
  const paddingRight = Math.max(0, finiteOr(config.paddingRight, fallbackPadX))
  const paddingTop = Math.max(0, finiteOr(config.paddingTop, preset.paddingTop))
  const paddingBottom = Math.max(0, finiteOr(config.paddingBottom, preset.paddingBottom))
  const heightJitter = clamp(finiteOr(config.heightJitter, preset.heightJitter), 0, 0.45)
  const rawBaseH = resolveBaseTargetHeight(config, preset)

  const safeViewportH = Math.max(120, finiteOr(config.viewportHeight, 600))
  const availableHeight = Math.max(MIN_CARD_HEIGHT, safeViewportH - paddingTop - paddingBottom)
  const requestedLanes = resolveRequestedLanes(availableHeight, gapY, config.rows)
  const explicitRows = requestedLanes !== null

  let laneCount: number
  let effectiveBaseH: number
  let laneMaxHeight: number

  if (requestedLanes !== null) {
    laneCount = requestedLanes
    laneMaxHeight = Math.max(
      MIN_CARD_HEIGHT,
      Math.floor((availableHeight - (laneCount - 1) * gapY) / laneCount),
    )
    effectiveBaseH = Math.max(
      MIN_CARD_HEIGHT,
      Math.round(laneMaxHeight / (1 + heightJitter * 0.55)),
    )
  } else {
    const autoGeo = resolveLaneGeometry(availableHeight, rawBaseH, heightJitter, gapY)
    laneCount = autoGeo.laneCount
    effectiveBaseH = autoGeo.effectiveBaseH
    laneMaxHeight = autoGeo.laneMaxHeight
  }

  if (layoutMode === 'interlocked') {
    const usableH = Math.max(MIN_CARD_HEIGHT, availableHeight - (laneCount - 1) * gapY)
    const idealH = explicitRows ? Math.max(MIN_CARD_HEIGHT, usableH / laneCount) : effectiveBaseH
    return computeInterlockedRailLayout({
      items,
      ratios,
      laneCount,
      explicitRows,
      availableHeight,
      idealH,
      heightJitter,
      gapX,
      gapY,
      paddingTop,
      paddingBottom,
      paddingLeft,
      paddingRight,
      minCardHeight: MIN_CARD_HEIGHT,
      minCardWidth: MIN_CARD_WIDTH,
      clampAspectRatio,
      spatialItemKey,
      hashUnit: (key) => hashToUnit(fnv1a32(key)),
    })
  }

  const lanes: SpatialRailCard[][] = Array.from({ length: laneCount }, () => [])
  const laneCursor = new Float64Array(laneCount)
  const laneTops = new Float64Array(laneCount)
  const useStagger = config.paddingLeft === undefined
  for (let r = 0; r < laneCount; r++) {
    laneCursor[r] = paddingLeft + (useStagger ? preset.stagger[r % preset.stagger.length] : 0)
    laneTops[r] = paddingTop + r * (laneMaxHeight + gapY)
  }

  const cards: SpatialRailCard[] = new Array(count)
  const itemXByIndex = new Float64Array(count)
  const itemWidthByIndex = new Float64Array(count)

  for (let i = 0; i < count; i++) {
    const item = items[i]
    const key = spatialItemKey(item)
    const ar = clampAspectRatio(item.cover_width, item.cover_height, ratios[key])

    const hashH = fnv1a32(key)
    const hashY = fnv1a32(`${key}#y`)
    const heightScale = 1 - heightJitter + hashToUnit(hashH) * (2 * heightJitter)
    const cardHeight = Math.min(
      laneMaxHeight,
      Math.max(MIN_CARD_HEIGHT, Math.round(effectiveBaseH * heightScale)),
    )
    const cardWidth = Math.max(MIN_CARD_WIDTH, Math.round(cardHeight * ar))

    // 贪心选取当前最靠左的行道
    let bestLane = 0
    let minCursor = laneCursor[0]
    for (let r = 1; r < laneCount; r++) {
      if (laneCursor[r] < minCursor) {
        minCursor = laneCursor[r]
        bestLane = r
      }
    }

    const x = minCursor
    const slackY = Math.max(0, laneMaxHeight - cardHeight)
    const offsetY = Math.round(hashToUnit(hashY) * slackY)
    const y = laneTops[bestLane] + offsetY

    const card: SpatialRailCard = {
      item,
      key,
      index: i,
      lane: bestLane,
      x,
      y,
      width: cardWidth,
      height: cardHeight,
    }

    cards[i] = card
    lanes[bestLane].push(card)
    itemXByIndex[i] = x
    itemWidthByIndex[i] = cardWidth
    laneCursor[bestLane] = x + cardWidth + gapX
  }

  let maxUsedCursor = 0
  for (let r = 0; r < laneCount; r++) {
    if (lanes[r].length > 0 && laneCursor[r] > maxUsedCursor) {
      maxUsedCursor = laneCursor[r]
    }
  }
  const totalWidth = Math.max(0, maxUsedCursor - gapX + paddingRight)
  const contentHeight =
    paddingTop + laneCount * laneMaxHeight + Math.max(0, laneCount - 1) * gapY + paddingBottom

  return {
    cards,
    lanes,
    itemXByIndex,
    itemWidthByIndex,
    totalWidth,
    contentHeight,
    laneCount,
  }
}

/** 按行二分查找视口与超扫区间内的可见卡片（O(L log(N/L) + V)） */
export function sliceVisibleRailCards(
  layout: SpatialRailLayoutResult,
  scrollLeft: number,
  viewportWidth: number,
  overscanPx = DEFAULT_OVERSCAN_PX,
): SpatialRailCard[] {
  if (layout.lanes.length === 0) return []

  const safeScrollLeft = finiteOr(scrollLeft, 0)
  const safeViewportW = Math.max(0, finiteOr(viewportWidth, 0))
  const safeOverscan = Math.max(0, finiteOr(overscanPx, DEFAULT_OVERSCAN_PX))
  const minX = safeScrollLeft - safeOverscan
  const maxX = safeScrollLeft + safeViewportW + safeOverscan

  const visible: SpatialRailCard[] = []
  for (let r = 0; r < layout.lanes.length; r++) {
    const lane = layout.lanes[r]
    const len = lane.length
    if (len === 0) continue

    let lo = 0
    let hi = len
    while (lo < hi) {
      const mid = (lo + hi) >>> 1
      if (lane[mid].x + lane[mid].width < minX) {
        lo = mid + 1
      } else {
        hi = mid
      }
    }

    for (let i = lo; i < len; i++) {
      const card = lane[i]
      if (card.x > maxX) break
      visible.push(card)
    }
  }

  return visible
}

/** 计算左右翻页目标 scrollLeft，并钳制在合法滚动范围内 */
export function computePageScrollTarget(params: {
  scrollLeft: number
  viewportWidth: number
  totalWidth: number
  direction: 'left' | 'right'
  stepRatio?: number
}): number {
  const safeScrollLeft = finiteOr(params.scrollLeft, 0)
  const safeViewportW = Math.max(0, finiteOr(params.viewportWidth, 0))
  const safeTotalW = Math.max(0, finiteOr(params.totalWidth, 0))
  const rawStep = params.stepRatio
  const stepRatio =
    typeof rawStep === 'number' && Number.isFinite(rawStep) && rawStep > 0
      ? rawStep
      : DEFAULT_STEP_RATIO

  const maxScroll = Math.max(0, safeTotalW - safeViewportW)
  const delta = safeViewportW * stepRatio
  const target = params.direction === 'left' ? safeScrollLeft - delta : safeScrollLeft + delta
  return clamp(target, 0, maxScroll)
}

/** 计算将指定索引卡片滚动到视口起点或中央时的 scrollLeft */
export function computeIndexScrollLeft(
  layout: SpatialRailLayoutResult,
  index: number,
  viewportWidth: number,
  align: 'start' | 'center' = 'start',
): number {
  const n = layout.itemXByIndex.length
  if (n === 0) return 0

  const safeIdx = Number.isFinite(index) ? clamp(Math.round(index), 0, n - 1) : 0
  const safeViewportW = Math.max(0, finiteOr(viewportWidth, 0))
  const maxScroll = Math.max(0, layout.totalWidth - safeViewportW)
  const x = layout.itemXByIndex[safeIdx]
  const w = layout.itemWidthByIndex[safeIdx]
  const raw = align === 'center' ? x + w / 2 - safeViewportW / 2 : x
  return clamp(raw, 0, maxScroll)
}

/** 按行道二分估算当前 scrollLeft 对应的首个卡片索引（O(L log(N/L))） */
export function estimateCurrentFirstIndex(
  layout: SpatialRailLayoutResult,
  scrollLeft: number,
): number {
  const n = layout.itemXByIndex.length
  if (n === 0) return 0

  const target = finiteOr(scrollLeft, 0)
  if (target <= 0) return 0

  let bestCard: SpatialRailCard | null = null
  for (let r = 0; r < layout.lanes.length; r++) {
    const lane = layout.lanes[r]
    const len = lane.length
    if (len === 0) continue

    let lo = 0
    let hi = len
    while (lo < hi) {
      const mid = (lo + hi) >>> 1
      if (lane[mid].x < target) {
        lo = mid + 1
      } else {
        hi = mid
      }
    }

    if (lo < len) {
      const candidate = lane[lo]
      if (
        !bestCard ||
        candidate.x < bestCard.x ||
        (candidate.x === bestCard.x && candidate.index < bestCard.index)
      ) {
        bestCard = candidate
      }
    }
  }

  return bestCard ? bestCard.index : n - 1
}
