// @role: 主页默认收藏夹居中有机紧密聚簇与贴边内凹自由矩形装箱公开 API 与作品槽位匹配
import type { WorkItem } from '../../types/media.ts'
import type { HomeFavoritesEdge } from '../../types/system.ts'
import { buildTinyFallbackCluster, measureClusterBounds, packClusterOnce, type ClusterBounds, type ClusterCardSpec,
  type ClusterPlacedRect, type ClusterSafeBox } from './freeRectPackCluster.ts'
import { computeEdgeAnchoredRects, type EdgeCardCandidate } from './freeRectPackEdges.ts'
import { clampHomeFavoritesEdgeSpan, normalizeHomeFavoritesEdges } from './wallpaperPrefs.ts'

export type FreeRectClusterBounds = ClusterBounds

export interface PackedRectSlot {
  slotId: string
  index: number
  x: number
  y: number
  width: number
  height: number
  aspect: number
  area: number
  preferredItemKey?: string
}

export interface FreeRectPackConfig {
  containerWidth: number
  containerHeight: number
  itemCount: number
  /** 传入真实作品集合时直接按作品自然宽高比构筑有机聚簇（按 (source, work_id) 去重） */
  items?: ReadonlyArray<WorkItem>
  /** 真实图片加载后回报的精确宽高比映射（键为 workIdentityKey） */
  ratios?: Readonly<Record<string, number>>
  gapX?: number
  gapY?: number
  /** 拼图聚簇离舞台四周边缘的可调留白（px，叠加在基础 paddingTop/Bottom/Left/Right 之上） */
  edgePadding?: number
  paddingTop?: number
  paddingBottom?: number
  paddingLeft?: number
  paddingRight?: number
  minSlotWidth?: number
  minSlotHeight?: number
  maxSlots?: number
  seed?: number
  /** 贴边布局集合（空数组保持居中四边不规则聚簇） */
  edges?: ReadonlyArray<HomeFavoritesEdge>
  /** 贴边布局最大占屏比例（0.25..0.65，默认 0.42） */
  edgeSpan?: number
}

export interface FreeRectPackResult {
  slots: PackedRectSlot[]
  containerWidth: number
  containerHeight: number
  contentWidth: number
  contentHeight: number
  clusterBounds: FreeRectClusterBounds
  safeBounds: FreeRectClusterBounds
}

export const DEFAULT_MOSAIC_EDGE_PADDING = 36
const DEFAULT_GAP_X = 10
const DEFAULT_GAP_Y = 10
const DEFAULT_MAX_SLOTS = 18
const MIN_ITEM_ASPECT = 0.46
const MAX_ITEM_ASPECT = 2.25
const DEFAULT_TARGET_AREA_PX = 80_000
const MIN_TARGET_SLOTS = 6
const MAX_AUTO_SLOTS = 16
const MAX_FIT_PASSES = 7

/** 缺省未传入 items 时的自然宽高比分布（兼顾长竖图、竖图、方图、横图与宽横图） */
const SYNTHETIC_ASPECT_PALETTE: ReadonlyArray<number> = [0.56, 1.48, 1.62, 0.62, 0.72, 1.56, 0.68, 1.24, 0.76, 1.68,
  0.58, 1.42, 0.84, 1.32, 0.65, 1.52]

function finiteOr(value: number | undefined, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback
}

function hasFinite(value: number | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value)
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value))
}

/** 轻量确定性伪随机生成器（Mulberry32），保证同 seed 下拼图稳定可复现 */
export function createSeededRng(seed: number): () => number {
  let state = (seed >>> 0) || 0x9e3779b9
  return () => {
    state = (state + 0x6d2b79f5) >>> 0
    let t = Math.imul(state ^ (state >>> 15), 1 | state)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

/** 构造严格按 (source, work_id) 联合寻址的唯一身份键（缺失 work_id 时回退 id） */
export function workIdentityKey(item: Pick<WorkItem, 'source' | 'work_id' | 'id'>): string {
  const source = typeof item.source === 'string' ? item.source.trim() : ''
  const workId =
    typeof item.work_id === 'string' && item.work_id.trim().length > 0
      ? item.work_id.trim()
      : String(item.id)
  return `${source}::${workId}`
}

/** 对作品列表按 (source, work_id) 联合键去重，保持首次出现顺序 */
export function dedupeWorksByIdentity(items: ReadonlyArray<WorkItem>): WorkItem[] {
  const seen = new Set<string>()
  const out: WorkItem[] = []
  for (let i = 0; i < items.length; i++) {
    const item = items[i]
    const key = workIdentityKey(item)
    if (seen.has(key)) continue
    seen.add(key)
    out.push(item)
  }
  return out
}

/** 解析并温和钳制作品宽高比到 [0.46, 2.25]，屏蔽 0/NaN/负数与极端长条变形 */
export function resolveSafeAspectRatio(item: Pick<WorkItem,
  'source' | 'work_id' | 'id' | 'cover_width' | 'cover_height'>, ratios?: Readonly<Record<string, number>>): number {
  const live = ratios?.[workIdentityKey(item)]
  let raw = 1
  if (typeof live === 'number' && Number.isFinite(live) && live > 0) {
    raw = live
  } else if (
    typeof item.cover_width === 'number' &&
    typeof item.cover_height === 'number' &&
    Number.isFinite(item.cover_width) &&
    Number.isFinite(item.cover_height) &&
    item.cover_width > 0 &&
    item.cover_height > 0
  ) {
    raw = item.cover_width / item.cover_height
  }
  return clamp(raw, MIN_ITEM_ASPECT, MAX_ITEM_ASPECT)
}

/** 对称对数宽高比失配度（0 表示完美匹配，值越大裁切越多） */
export function computeAspectMismatch(slotAspect: number, itemAspect: number): number {
  const s = Math.max(0.05, Number.isFinite(slotAspect) ? slotAspect : 1)
  const a = Math.max(0.05, Number.isFinite(itemAspect) ? itemAspect : 1)
  return Math.abs(Math.log(s / a))
}

function resolveSafePadding(config: FreeRectPackConfig, containerW: number, containerH: number): ClusterSafeBox {
  const hasEdge = hasFinite(config.edgePadding)
  const hasAnyPad =
    hasFinite(config.paddingLeft) ||
    hasFinite(config.paddingRight) ||
    hasFinite(config.paddingTop) ||
    hasFinite(config.paddingBottom)
  const edge = hasEdge
    ? Math.max(0, Math.round(config.edgePadding!))
    : hasAnyPad
      ? 0
      : DEFAULT_MOSAIC_EDGE_PADDING

  const rawL = (hasFinite(config.paddingLeft) ? Math.max(0, Math.round(config.paddingLeft!)) : 0) + edge
  const rawR = (hasFinite(config.paddingRight) ? Math.max(0, Math.round(config.paddingRight!)) : 0) + edge
  const rawT = (hasFinite(config.paddingTop) ? Math.max(0, Math.round(config.paddingTop!)) : 0) + edge
  const rawB = (hasFinite(config.paddingBottom) ? Math.max(0, Math.round(config.paddingBottom!)) : 0) + edge

  const maxPadSumX = Math.max(0, containerW - Math.min(containerW, 40))
  const maxPadSumY = Math.max(0, containerH - Math.min(containerH, 40))
  const sumX = rawL + rawR
  const sumY = rawT + rawB
  const padL = sumX > maxPadSumX && sumX > 0 ? Math.floor((rawL / sumX) * maxPadSumX) : rawL
  const padR = sumX > maxPadSumX && sumX > 0 ? Math.max(0, maxPadSumX - padL) : rawR
  const padT = sumY > maxPadSumY && sumY > 0 ? Math.floor((rawT / sumY) * maxPadSumY) : rawT
  const padB = sumY > maxPadSumY && sumY > 0 ? Math.max(0, maxPadSumY - padT) : rawB

  return { left: padL, top: padT, right: containerW - padR, bottom: containerH - padB,
    width: Math.max(1, containerW - padL - padR), height: Math.max(1, containerH - padT - padB) }
}

function resolveTargetSlotCount(stageW: number, stageH: number, availableItems: number, maxSlots: number): number {
  if (availableItems <= 0 || stageW <= 0 || stageH <= 0) return 0
  if (availableItems <= 3) return Math.min(availableItems, maxSlots)
  const byArea = Math.round((stageW * stageH) / DEFAULT_TARGET_AREA_PX)
  const maxPossible = Math.max(1, Math.min(availableItems, maxSlots))
  const autoMin = Math.min(MIN_TARGET_SLOTS, maxPossible)
  const autoMax = Math.min(MAX_AUTO_SLOTS, maxPossible)
  return clamp(byArea, autoMin, Math.max(autoMin, autoMax))
}

function buildCardSpecs(targetCount: number, config: FreeRectPackConfig, rng: () => number): ClusterCardSpec[] {
  const specs: ClusterCardSpec[] = []
  if (config.items && config.items.length > 0) {
    const pool = dedupeWorksByIdentity(config.items)
    for (let i = pool.length - 1; i > 0; i--) {
      const j = Math.floor(rng() * (i + 1))
      const tmp = pool[i]; pool[i] = pool[j]; pool[j] = tmp
    }
    const count = Math.min(targetCount, pool.length)
    for (let i = 0; i < count; i++) {
      specs.push({ aspect: resolveSafeAspectRatio(pool[i], config.ratios), weight: 0.72 + rng() * 0.56,
        preferredItemKey: workIdentityKey(pool[i]) })
    }
  } else {
    const palette = SYNTHETIC_ASPECT_PALETTE.slice()
    for (let i = palette.length - 1; i > 0; i--) {
      const j = Math.floor(rng() * (i + 1))
      const tmp = palette[i]; palette[i] = palette[j]; palette[j] = tmp
    }
    for (let i = 0; i < targetCount; i++) {
      const base = palette[i % palette.length]
      specs.push({ aspect: clamp(base * (0.92 + rng() * 0.16), MIN_ITEM_ASPECT, MAX_ITEM_ASPECT),
        weight: 0.68 + rng() * 0.62 })
    }
  }

  // 优先选 1 张比例修长/主体感强的种子卡片居中，大中卡片环绕，小卡片殿后填缝
  if (specs.length > 2) {
    specs.sort((a, b) => b.weight - a.weight)
    let heroIdx = 0
    let bestScore = -1
    for (let i = 0; i < Math.min(specs.length, 4); i++) {
      const score = specs[i].weight + (specs[i].aspect < 0.9 ? 0.18 : 0)
      if (score > bestScore) { bestScore = score; heroIdx = i }
    }
    if (heroIdx > 0) {
      const [hero] = specs.splice(heroIdx, 1)
      specs.unshift(hero)
    }
  }
  return specs
}

/**
 * 居中有机紧密聚簇自由矩形装箱算法（对齐悬浮拼图视觉风格）。
 * 保证：自然宽高比（温和钳制 [0.46, 2.25]）、严格零重叠且精确留缝、
 * 紧密贴合无孤岛、整体居中落在 safeBounds（含 edgePadding）内。
 */
export function computeFreeRectPackLayout(config: FreeRectPackConfig): FreeRectPackResult {
  const containerWidth = Math.max(0, Math.round(finiteOr(config.containerWidth, 0)))
  const containerHeight = Math.max(0, Math.round(finiteOr(config.containerHeight, 0)))
  const itemsCount = config.items ? dedupeWorksByIdentity(config.items).length : 0
  const itemCount = Math.max(0, Math.floor(finiteOr(config.itemCount, itemsCount)))
  const effectiveAvailable = config.items ? Math.min(itemCount || itemsCount, itemsCount) : itemCount
  const emptyBounds: FreeRectClusterBounds = { minX: 0, minY: 0, maxX: 0, maxY: 0, width: 0, height: 0 }

  if (containerWidth === 0 || containerHeight === 0 || effectiveAvailable === 0) {
    return { slots: [], containerWidth, containerHeight, contentWidth: 0, contentHeight: 0, clusterBounds: emptyBounds,
      safeBounds: emptyBounds }
  }

  const safeBox = resolveSafePadding(config, containerWidth, containerHeight)
  const safeBounds: FreeRectClusterBounds = { minX: safeBox.left, minY: safeBox.top, maxX: safeBox.right,
    maxY: safeBox.bottom, width: safeBox.width, height: safeBox.height }
  const gapX = Math.min(Math.max(0, Math.round(finiteOr(config.gapX, DEFAULT_GAP_X))), Math.max(0, Math.floor(safeBox.width * 0.08)))
  const gapY = Math.min(Math.max(0, Math.round(finiteOr(config.gapY, DEFAULT_GAP_Y))), Math.max(0, Math.floor(safeBox.height * 0.08)))
  const maxSlots = Math.max(1, Math.round(finiteOr(config.maxSlots, DEFAULT_MAX_SLOTS)))
  // 基于舞台尺寸（而非收缩后的安全区）决定槽位数，拖动边缘留白滑块时不增减/闪烁卡片
  const targetCount = resolveTargetSlotCount(containerWidth, containerHeight, effectiveAvailable, maxSlots)
  const seed = finiteOr(config.seed, 20260417)
  const edges = normalizeHomeFavoritesEdges(config.edges)
  if (edges.length > 0) {
    const rng = createSeededRng(seed)
    const edgeCandidates: EdgeCardCandidate[] = []
    if (config.items && config.items.length > 0) {
      const pool = dedupeWorksByIdentity(config.items)
      for (let i = pool.length - 1; i > 0; i--) {
        const j = Math.floor(rng() * (i + 1))
        const tmp = pool[i]; pool[i] = pool[j]; pool[j] = tmp
      }
      const limit = Math.min(pool.length, Math.max(effectiveAvailable, 36))
      for (let i = 0; i < limit; i++) {
        edgeCandidates.push({ aspect: resolveSafeAspectRatio(pool[i], config.ratios), key: workIdentityKey(pool[i]) })
      }
    } else {
      const palette = SYNTHETIC_ASPECT_PALETTE.slice()
      for (let i = palette.length - 1; i > 0; i--) {
        const j = Math.floor(rng() * (i + 1))
        const tmp = palette[i]; palette[i] = palette[j]; palette[j] = tmp
      }
      const limit = Math.min(Math.max(effectiveAvailable, 1), 36)
      for (let i = 0; i < limit; i++) {
        edgeCandidates.push({ aspect: clamp(palette[i % palette.length] * (0.92 + rng() * 0.16), MIN_ITEM_ASPECT, MAX_ITEM_ASPECT) })
      }
    }
    const edgeRects = computeEdgeAnchoredRects({ safeBox, edges, edgeSpan: clampHomeFavoritesEdgeSpan(config.edgeSpan),
      candidates: edgeCandidates, gapX, gapY, rng })
    const edgeBounds = measureClusterBounds(edgeRects)
    const edgeSlots: PackedRectSlot[] = edgeRects.map((r, index) => ({ slotId: `mosaic-slot-${index}`, index, x: r.x,
      y: r.y, width: r.width, height: r.height, aspect: r.width / Math.max(1, r.height), area: r.width * r.height,
      ...(r.preferredItemKey ? { preferredItemKey: r.preferredItemKey } : {}) }))
    return { slots: edgeSlots, containerWidth, containerHeight, contentWidth: edgeBounds.width,
      contentHeight: edgeBounds.height, clusterBounds: edgeBounds, safeBounds }
  }

  const specs = buildCardSpecs(targetCount, config, createSeededRng(seed))

  if (specs.length === 0) {
    return { slots: [], containerWidth, containerHeight, contentWidth: 0, contentHeight: 0, clusterBounds: emptyBounds,
      safeBounds }
  }

  const safeArea = safeBox.width * safeBox.height
  const targetAspect = clamp(safeBox.width / Math.max(1, safeBox.height), 0.85, 1.32)
  const weightSum = specs.reduce((acc, s) => acc + s.weight, 0) || 1
  const fillTarget = specs.length === 1 ? 0.56 : specs.length <= 3 ? 0.58 : specs.length <= 6 ? 0.64 : 0.72
  const minDimX = Math.max(12, Math.min(safeBox.width, Math.round(finiteOr(config.minSlotWidth, Math.min(54, safeBox.width * 0.16)))))
  const minDimY = Math.max(12, Math.min(safeBox.height, Math.round(finiteOr(config.minSlotHeight, Math.min(54, safeBox.height * 0.16)))))

  const clusterBoxH = Math.min(safeBox.height, safeBox.width / targetAspect)
  const clusterBoxW = Math.min(safeBox.width, clusterBoxH * targetAspect)
  let unitArea = Math.max(minDimX * minDimY, Math.min((safeArea * fillTarget) / weightSum, (clusterBoxW * clusterBoxH * fillTarget) / weightSum))
  let bestPlaced: ClusterPlacedRect[] | null = null
  let bestAreaCoverage = -1

  for (let pass = 0; pass < MAX_FIT_PASSES; pass++) {
    const candidate = packClusterOnce(specs, unitArea, gapX, gapY, targetAspect, minDimX, minDimY, createSeededRng(seed ^ 0x51a7c3))
    const bounds = measureClusterBounds(candidate)
    if (bounds.width <= safeBox.width && bounds.height <= safeBox.height) {
      const placedArea = candidate.reduce((acc, r) => acc + r.width * r.height, 0)
      if (placedArea > bestAreaCoverage) { bestAreaCoverage = placedArea; bestPlaced = candidate }
      const spanRatio = Math.max(bounds.width / Math.max(1, safeBox.width), bounds.height / Math.max(1, safeBox.height))
      if (spanRatio >= 0.92) break
      const grow = Math.min(safeBox.width / Math.max(1, bounds.width), safeBox.height / Math.max(1, bounds.height))
      if (grow <= 1.05) break
      unitArea *= Math.min(1.65, grow * grow * 0.9)
    } else {
      const shrink = Math.min(safeBox.width / Math.max(1, bounds.width), safeBox.height / Math.max(1, bounds.height))
      const nextArea = unitArea * shrink * shrink * 0.9
      if (nextArea >= unitArea * 0.98) break
      unitArea = Math.max(minDimX * minDimY * 0.4, nextArea)
    }
  }

  const finalRects = bestPlaced && bestPlaced.length > 0 ? bestPlaced : buildTinyFallbackCluster(specs, safeBox, gapX, gapY)
  const rawBounds = measureClusterBounds(finalRects)
  const offsetX = clamp(Math.round(safeBox.left + (safeBox.width - rawBounds.width) / 2 - rawBounds.minX),
    safeBox.left - rawBounds.minX, safeBox.right - rawBounds.maxX)
  const offsetY = clamp(Math.round(safeBox.top + (safeBox.height - rawBounds.height) / 2 - rawBounds.minY),
    safeBox.top - rawBounds.minY, safeBox.bottom - rawBounds.maxY)
  for (let i = 0; i < finalRects.length; i++) {
    finalRects[i].x += offsetX
    finalRects[i].y += offsetY
  }
  finalRects.sort((a, b) => (Math.abs(a.y - b.y) > 24 ? a.y - b.y : a.x - b.x))

  const clusterBounds = measureClusterBounds(finalRects)
  const slots: PackedRectSlot[] = finalRects.map((r, index) => ({ slotId: `mosaic-slot-${index}`, index, x: r.x, y: r.y,
    width: r.width, height: r.height, aspect: r.width / Math.max(1, r.height), area: r.width * r.height,
    ...(r.preferredItemKey ? { preferredItemKey: r.preferredItemKey } : {}) }))

  return { slots, containerWidth, containerHeight, contentWidth: clusterBounds.width,
    contentHeight: clusterBounds.height, clusterBounds, safeBounds }
}

/**
 * 为一组自由矩形槽位分配互不重复的初始作品（严格按 (source, work_id) 去重）。
 * 若槽位携带 preferredItemKey 且未被占用则优先精确归位；其余槽位按宽高比失配度最小匹配。
 */
export function assignWorksToPackedSlots(slots: ReadonlyArray<PackedRectSlot>, items: ReadonlyArray<WorkItem>,
  ratios?: Readonly<Record<string, number>>, seed = 20260417): Map<string, WorkItem> {
  const result = new Map<string, WorkItem>()
  const unique = dedupeWorksByIdentity(items)
  if (slots.length === 0 || unique.length === 0) return result

  const byKey = new Map<string, WorkItem>()
  for (let i = 0; i < unique.length; i++) byKey.set(workIdentityKey(unique[i]), unique[i])

  const usedKeys = new Set<string>()
  const unmatchedSlots: PackedRectSlot[] = []
  for (let i = 0; i < slots.length; i++) {
    const slot = slots[i]
    const pref = slot.preferredItemKey
    if (pref && byKey.has(pref) && !usedKeys.has(pref)) {
      usedKeys.add(pref)
      result.set(slot.slotId, byKey.get(pref)!)
    } else {
      unmatchedSlots.push(slot)
    }
  }
  if (unmatchedSlots.length === 0) return result

  const rng = createSeededRng(seed)
  const slotOrder = unmatchedSlots.slice().sort((a, b) => {
    const prioA = Math.abs(Math.log(Math.max(0.05, a.aspect))) * 0.65
    const prioB = Math.abs(Math.log(Math.max(0.05, b.aspect))) * 0.65
    return Math.abs(prioA - prioB) > 0.08 ? prioB - prioA : b.area - a.area
  })
  const pool = unique.filter((w) => !usedKeys.has(workIdentityKey(w)))
  for (let i = pool.length - 1; i > 0; i--) {
    const j = Math.floor(rng() * (i + 1))
    const tmp = pool[i]; pool[i] = pool[j]; pool[j] = tmp
  }

  const usedIndices = new Set<number>()
  const sampleWindow = Math.min(pool.length, Math.max(18, unmatchedSlots.length * 3))
  for (let s = 0; s < slotOrder.length; s++) {
    const slot = slotOrder[s]
    let bestPoolIdx = -1
    let bestMismatch = Number.POSITIVE_INFINITY
    let checked = 0
    for (let i = 0; i < pool.length && checked < sampleWindow; i++) {
      if (usedIndices.has(i)) continue
      checked++
      const mismatch = computeAspectMismatch(slot.aspect, resolveSafeAspectRatio(pool[i], ratios))
      if (mismatch < bestMismatch) {
        bestMismatch = mismatch
        bestPoolIdx = i
        if (mismatch < 0.06) break
      }
    }
    if (bestPoolIdx < 0) bestPoolIdx = pool.findIndex((_, i) => !usedIndices.has(i))
    if (bestPoolIdx < 0) break
    usedIndices.add(bestPoolIdx)
    result.set(slot.slotId, pool[bestPoolIdx])
  }
  return result
}

/** 默认允许的最大对数宽高比失配度（避免大池删图或低候选轮播时跨比例硬塞裁切） */
export const DEFAULT_MAX_REPLACEMENT_MISMATCH = 0.22

/** 为指定槽位挑选未在屏幕/在途替换集合中出现且宽高比最相近（<= maxMismatch）的 top-K 随机替代作品 */
export function findBestReplacementWork(slotAspect: number, candidates: ReadonlyArray<WorkItem>,
  excludedKeys: ReadonlySet<string>, ratios?: Readonly<Record<string, number>>, rng: () => number = Math.random,
  topK = 8, maxMismatch = DEFAULT_MAX_REPLACEMENT_MISMATCH): WorkItem | null {
  const scored: Array<{ work: WorkItem; mismatch: number }> = []
  const seen = new Set<string>()
  const maxScan = Math.min(candidates.length, 240)
  const start = candidates.length > 0 ? Math.floor(rng() * candidates.length) % candidates.length : 0

  for (let step = 0; step < candidates.length && scored.length < maxScan; step++) {
    const work = candidates[(start + step) % candidates.length]
    const key = workIdentityKey(work)
    if (excludedKeys.has(key) || seen.has(key)) continue
    seen.add(key)
    const mismatch = computeAspectMismatch(slotAspect, resolveSafeAspectRatio(work, ratios))
    if (mismatch <= maxMismatch) {
      scored.push({ work, mismatch })
    }
  }
  if (scored.length === 0) return null
  scored.sort((a, b) => a.mismatch - b.mismatch)
  const k = Math.max(1, Math.min(topK, scored.length))
  return scored[Math.min(k - 1, Math.floor(rng() * k))].work
}
