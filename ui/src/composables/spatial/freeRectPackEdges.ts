// @role: 主页收藏夹贴边对齐与内凹协调边缘的保比例行/列装箱纯函数内核
import type { HomeFavoritesEdge } from '../../types/system.ts'
import type { WorkItem } from '../../types/media.ts'
import type { ClusterPlacedRect, ClusterSafeBox } from './freeRectPackCluster.ts'

export type EdgeStripProfile = 'concave' | 'taper-start' | 'taper-end'

export interface EdgeCardCandidate {
  aspect: number
  key?: string
}

export interface EdgePackOptions {
  safeBox: ClusterSafeBox
  edges: ReadonlyArray<HomeFavoritesEdge>
  edgeSpan: number
  candidates: ReadonlyArray<EdgeCardCandidate>
  gapX: number
  gapY: number
  rng: () => number
}

interface BandCard {
  aspect: number
  key?: string
  primary: number
  cross: number
}

interface PackedBand {
  bandIndex: number
  targetDepth: number
  thick: number
  minThick: number
  depth: number
  cards: BandCard[]
}

const CONCAVE_MIN_RATIO = 0.56
const CONCAVE_EXPONENT = 1.7
const TAPER_END_RATIO = 0.36
const TAPER_EXPONENT = 1.25
const OPPOSITE_SPAN_SCALE = 0.72
const OPPOSITE_SPAN_CAP = 0.45
const MIN_SIDE_STAGE_RATIO = 0.15
const MIN_SIDE_FLOOR_PX = 96
const MIN_SIDE_CAP_PX = 138

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value))
}

function profileRatio(t: number, profile: EdgeStripProfile): number {
  const safeT = clamp(t, 0, 1)
  if (profile === 'concave') {
    const u = Math.abs(2 * safeT - 1)
    return CONCAVE_MIN_RATIO + (1 - CONCAVE_MIN_RATIO) * Math.pow(u, CONCAVE_EXPONENT)
  }
  const dist = profile === 'taper-start' ? 1 - safeT : safeT
  return TAPER_END_RATIO + (1 - TAPER_END_RATIO) * Math.pow(1 - dist, TAPER_EXPONENT)
}

function effectiveRatio(card: EdgeCardCandidate, isRow: boolean): number {
  const safeAspect = clamp(card.aspect, 0.46, 2.25)
  return isRow ? safeAspect : 1 / safeAspect
}

function bandMinThickForCards(cards: ReadonlyArray<{ aspect: number }>, isRow: boolean, minSide: number): number {
  let required = minSide
  for (let i = 0; i < cards.length; i++) {
    const r = effectiveRatio(cards[i], isRow)
    const cardReq = minSide / Math.max(0.05, Math.min(1, r))
    if (cardReq > required) required = cardReq
  }
  return required
}

/** 保持总厚度严格不小于各带最小短边下限的前提下，按可用弹性空间温和回收超出跨度 */
function shrinkBandsPreservingMinThick(bands: PackedBand[], usableSpan: number): void {
  let total = 0
  let totalMin = 0
  for (let i = 0; i < bands.length; i++) {
    total += bands[i].thick
    totalMin += bands[i].minThick
  }
  const excess = total - usableSpan
  if (excess <= 0) return
  const totalSlack = total - totalMin
  if (totalSlack > 0 && excess <= totalSlack) {
    const keepSlackRatio = (totalSlack - excess) / totalSlack
    for (let i = 0; i < bands.length; i++) {
      const b = bands[i]
      b.thick = b.minThick + (b.thick - b.minThick) * keepSlackRatio
    }
    return
  }
  const scale = usableSpan / Math.max(1, total)
  for (let i = 0; i < bands.length; i++) {
    bands[i].thick = Math.max(12, bands[i].thick * scale)
  }
}

/** 从候选池中选取 1..maxCards 张作品，使同厚度排布时的总伸展长度最接近 targetDepth 且守住最小缩略图短边（严格保持原始比例） */
function pickBandCards(available: EdgeCardCandidate[], used: Set<number>, reserve: number, isRow: boolean,
  baseThick: number, targetDepth: number, maxDepth: number, gapInBand: number,
  minCardSide: number): { cards: EdgeCardCandidate[]; indices: number[]; thick: number; minThick: number; depth: number } {
  const poolIndices: number[] = []
  for (let i = 0; i < available.length; i++) {
    if (!used.has(i)) poolIndices.push(i)
  }
  const maxFitByMinSide = Math.max(1, Math.floor((maxDepth + gapInBand) / Math.max(1, minCardSide + gapInBand)))
  const maxPick = Math.min(4, maxFitByMinSide, Math.max(1, poolIndices.length - reserve))
  const minThick = Math.max(16, Math.min(baseThick * 0.8, maxDepth))
  const maxThick = Math.max(minThick, baseThick * 1.24)
  // 预留 2px 避免取整后短边跌破下限
  const pickMinSide = Math.max(12, minCardSide + 2)

  // 按单张伸展能力筛选并贪心组合，尝试目标张数 k = 1..maxPick，优先守住最小短边，宁可减少张数或弱化凹度也不压成邮票图
  let bestScore = Number.POSITIVE_INFINITY
  let bestIndices: number[] = []
  let bestThick = baseThick
  let bestMinThick = minCardSide
  let bestDepth = 0
  let fallbackScore = Number.POSITIVE_INFINITY
  let fallbackIndices: number[] = []
  let fallbackThick = baseThick
  let fallbackMinSide = -1
  let fallbackDepth = 0

  const evaluate = (indices: number[]): void => {
    let ratioSum = 0
    let requiredThick = pickMinSide
    let minRatioFactor = 1
    for (let i = 0; i < indices.length; i++) {
      const r = effectiveRatio(available[indices[i]], isRow)
      ratioSum += r
      const f = Math.min(1, r)
      if (f < minRatioFactor) minRatioFactor = f
      const cardReq = pickMinSide / Math.max(0.05, f)
      if (cardReq > requiredThick) requiredThick = cardReq
    }
    const gapSum = gapInBand * Math.max(0, indices.length - 1)
    const usableTarget = Math.max(12, targetDepth - gapSum)
    const maxAllowedThick = Math.max(12, (maxDepth - gapSum) / Math.max(0.05, ratioSum))
    const rawThick = usableTarget / Math.max(0.05, ratioSum)
    const feasible = requiredThick <= maxAllowedThick && requiredThick <= maxThick * 1.12
    const effMinThick = feasible ? Math.max(minThick, requiredThick) : minThick
    const effMaxThick = Math.max(effMinThick, Math.min(maxAllowedThick, Math.max(maxThick, requiredThick)))
    const thick = clamp(rawThick, effMinThick, effMaxThick)
    const depth = thick * ratioSum + gapSum
    const depthErr = Math.abs(depth - targetDepth) / Math.max(1, maxDepth)
    const thickErr = Math.abs(thick - baseThick) / Math.max(1, baseThick)
    const underEndPenalty = targetDepth > maxDepth * 0.85 && depth < targetDepth * 0.82 ? 0.35 : 0
    const score = depthErr * 3.0 + thickErr * 1.15 + underEndPenalty
    if (feasible) {
      if (score < bestScore) {
        bestScore = score
        bestIndices = indices
        bestThick = thick
        bestMinThick = requiredThick
        bestDepth = depth
      }
      return
    }
    const achievedMinSide = thick * minRatioFactor
    if (achievedMinSide > fallbackMinSide + 1 || (Math.abs(achievedMinSide - fallbackMinSide) <= 1 && score < fallbackScore)) {
      fallbackMinSide = achievedMinSide
      fallbackScore = score
      fallbackIndices = indices
      fallbackThick = thick
      fallbackDepth = depth
    }
  }

  // 先评估全部单张候选（优先找满足最小短边的合适画幅）
  for (let i = 0; i < poolIndices.length; i++) {
    evaluate([poolIndices[i]])
  }

  // 对 k = 2..maxPick 进行轻量贪心选牌（多种子起点，确保端行/中行都能命中理想组合）
  const seedLimit = Math.min(poolIndices.length, 10)
  for (let k = 2; k <= maxPick; k++) {
    const idealSum = (targetDepth - gapInBand * (k - 1)) / Math.max(1, baseThick)
    for (let s = 0; s < seedLimit; s++) {
      const startIdx = poolIndices[s]
      const chosen = [startIdx]
      const chosenSet = new Set<number>([startIdx])
      let sum = effectiveRatio(available[startIdx], isRow)
      while (chosen.length < k) {
        const remainingNeed = idealSum - sum
        let pickIdx = -1
        let pickDiff = Number.POSITIVE_INFINITY
        const perCardGoal = remainingNeed / (k - chosen.length)
        for (let j = 0; j < poolIndices.length; j++) {
          const candIdx = poolIndices[j]
          if (chosenSet.has(candIdx)) continue
          const r = effectiveRatio(available[candIdx], isRow)
          const diff = Math.abs(r - perCardGoal)
          if (diff < pickDiff) {
            pickDiff = diff
            pickIdx = candIdx
          }
        }
        if (pickIdx < 0) break
        chosen.push(pickIdx)
        chosenSet.add(pickIdx)
        sum += effectiveRatio(available[pickIdx], isRow)
      }
      if (chosen.length === k) evaluate(chosen)
    }
  }

  const chosenIndices = bestIndices.length > 0 ? bestIndices : fallbackIndices
  const chosenThick = bestIndices.length > 0 ? bestThick : fallbackThick
  const chosenMinThick = bestIndices.length > 0 ? bestMinThick : Math.min(chosenThick, minCardSide)
  const chosenDepth = bestIndices.length > 0 ? bestDepth : fallbackDepth
  const cards = chosenIndices.map((idx) => available[idx])
  return { cards, indices: chosenIndices, thick: chosenThick, minThick: chosenMinThick, depth: chosenDepth }
}

function finalizeBandCards(band: PackedBand, isRow: boolean, maxDepth: number, gapInBand: number): void {
  const gapSum = gapInBand * Math.max(0, band.cards.length - 1)
  let ratioSum = 0
  for (let i = 0; i < band.cards.length; i++) ratioSum += effectiveRatio({ aspect: band.cards[i].aspect }, isRow)
  let thick = Math.max(1, band.thick)
  if (thick * ratioSum + gapSum > maxDepth && maxDepth > gapSum) {
    thick = Math.max(1, (maxDepth - gapSum) / Math.max(0.05, ratioSum))
  }
  let totalPrimary = 0
  const cross = Math.max(1, Math.round(thick))
  for (let i = 0; i < band.cards.length; i++) {
    const c = band.cards[i]
    const primary = Math.max(1, Math.round(cross * effectiveRatio({ aspect: c.aspect }, isRow)))
    c.primary = primary
    c.cross = cross
    totalPrimary += primary
  }
  // 极罕见浮点取整越界时，等比例微缩厚度以守住严格边界且不破坏宽高比
  if (totalPrimary + gapSum > maxDepth && maxDepth > gapSum) {
    const shrink = (maxDepth - gapSum) / Math.max(1, totalPrimary)
    const nextCross = Math.max(1, Math.floor(cross * shrink))
    totalPrimary = 0
    for (let i = 0; i < band.cards.length; i++) {
      const c = band.cards[i]
      c.primary = Math.max(1, Math.floor(nextCross * effectiveRatio({ aspect: c.aspect }, isRow)))
      c.cross = nextCross
      totalPrimary += c.primary
    }
    band.thick = nextCross
  } else {
    band.thick = cross
  }
  band.depth = totalPrimary + gapSum
}

function packStrip(box: ClusterSafeBox, edge: HomeFavoritesEdge, profile: EdgeStripProfile, maxDepthRaw: number,
  candidates: ReadonlyArray<EdgeCardCandidate>, used: Set<number>, gapX: number, gapY: number,
  minCardSideRaw: number, rng: () => number): ClusterPlacedRect[] {
  let remaining = 0
  for (let i = 0; i < candidates.length; i++) {
    if (!used.has(i)) remaining++
  }
  if (remaining === 0 || box.width < 12 || box.height < 12) return []

  const isRow = edge === 'left' || edge === 'right'
  const maxDepth = Math.max(12, Math.min(isRow ? box.width : box.height, Math.round(maxDepthRaw)))
  const spanLen = isRow ? box.height : box.width
  const gapAlong = isRow ? gapY : gapX
  const gapInBand = isRow ? gapX : gapY
  const stripMinSide = Math.max(12, Math.min(minCardSideRaw, Math.floor(maxDepth * 0.85), Math.floor(spanLen * 0.85)))

  const idealThick = isRow
    ? clamp(Math.max(maxDepth * 0.32, stripMinSide * 1.38), Math.max(116, stripMinSide * 1.15), 220)
    : clamp(Math.max(maxDepth * 0.66, stripMinSide * 1.5), Math.max(136, stripMinSide * 1.15), 255)
  const maxBandsByMinSide = Math.max(1, Math.floor((spanLen + gapAlong) / Math.max(1, stripMinSide + gapAlong)))
  const maxBands = Math.min(isRow ? 6 : 7, maxBandsByMinSide)
  const rawBandCount = Math.max(1, Math.round((spanLen + gapAlong) / (idealThick + gapAlong)))
  const minPreferred = remaining >= 3 && spanLen >= (isRow ? 340 : 480) ? Math.min(3, maxBands) : 1
  const bandCount = Math.min(remaining, Math.max(minPreferred, Math.min(maxBands, rawBandCount)))
  const baseThick = Math.max(16, (spanLen - gapAlong * Math.max(0, bandCount - 1)) / bandCount)

  // 端行/端列优先挑牌，确保凹弧两端宽/高、中间收窄/变矮，但凹弧下限不低于最小缩略图短边
  const minTargetDepth = Math.min(maxDepth, Math.max(36, stripMinSide))
  const order: number[] = []
  for (let i = 0; i < bandCount; i++) order.push(i)
  const bandTargets = order.map((i) => {
    const t = bandCount === 1 ? 0.5 : i / (bandCount - 1)
    const ratio = profileRatio(t, profile)
    const jitter = profile === 'concave' ? 1 + (rng() * 2 - 1) * 0.045 : 1 + (rng() * 2 - 1) * 0.03
    const clampedRatio = clamp(ratio * jitter, 0.3, 1.0)
    return { index: i, ratio: clampedRatio, targetDepth: clamp(maxDepth * clampedRatio, minTargetDepth, maxDepth) }
  })
  const pickOrder = bandTargets.slice().sort((a, b) => b.targetDepth - a.targetDepth)

  const bands: PackedBand[] = new Array(bandCount)
  let assignedCount = 0
  for (let step = 0; step < pickOrder.length; step++) {
    const bt = pickOrder[step]
    const bandsLeftAfter = pickOrder.length - step - 1
    const picked = pickBandCards(candidates as EdgeCardCandidate[], used, bandsLeftAfter, isRow, baseThick,
      bt.targetDepth, maxDepth, gapInBand, stripMinSide)
    for (let j = 0; j < picked.indices.length; j++) used.add(picked.indices[j])
    assignedCount += picked.cards.length
    bands[bt.index] = {
      bandIndex: bt.index,
      targetDepth: bt.targetDepth,
      thick: picked.thick,
      minThick: picked.minThick,
      depth: picked.depth,
      cards: picked.cards.map((c) => ({ aspect: clamp(c.aspect, 0.46, 2.25), key: c.key, primary: 1, cross: 1 })),
    }
  }
  if (assignedCount === 0) return []

  // 若总跨度超出可用范围，优先压缩富裕带并守住各带最小短边；若略短则适度放大以均衡贴满边缘（受 maxDepth 与 1.45x 上限保护）
  const validBands = bands.filter(Boolean)
  const gapTotal = gapAlong * Math.max(0, validBands.length - 1)
  const usableSpan = Math.max(1, spanLen - gapTotal)
  let sumThick = 0
  for (let i = 0; i < validBands.length; i++) {
    validBands[i].minThick = Math.min(validBands[i].minThick, bandMinThickForCards(validBands[i].cards, isRow, stripMinSide))
    sumThick += validBands[i].thick
  }
  if (sumThick > usableSpan + 0.5) {
    shrinkBandsPreservingMinThick(validBands, usableSpan)
  } else if (sumThick > 0) {
    let scale = usableSpan / sumThick
    let maxSafeScale = 1.45
    for (let i = 0; i < validBands.length; i++) {
      const b = validBands[i]
      const gapIn = gapInBand * Math.max(0, b.cards.length - 1)
      const contentDepth = Math.max(1, b.depth - gapIn)
      const room = (maxDepth - gapIn) / contentDepth
      if (room < maxSafeScale) maxSafeScale = room
    }
    scale = Math.max(1, Math.min(scale, maxSafeScale))
    if (scale > 1.01) {
      for (let i = 0; i < validBands.length; i++) {
        validBands[i].thick = Math.max(12, validBands[i].thick * scale)
      }
    }
  }

  for (let i = 0; i < validBands.length; i++) finalizeBandCards(validBands[i], isRow, maxDepth, gapInBand)

  // 计算沿直边方向的总占用，确保严格落在 box 内（必要时做最后一次等比收敛）
  let finalCrossSum = 0
  for (let i = 0; i < validBands.length; i++) {
    finalCrossSum += validBands[i].cards[0]?.cross ?? 0
  }
  if (finalCrossSum + gapTotal > spanLen && finalCrossSum > 0) {
    const shrink = Math.max(0.1, (spanLen - gapTotal) / finalCrossSum)
    finalCrossSum = 0
    for (let i = 0; i < validBands.length; i++) {
      const b = validBands[i]
      const nextCross = Math.max(1, Math.floor((b.cards[0]?.cross ?? 1) * shrink))
      let sumP = 0
      for (let j = 0; j < b.cards.length; j++) {
        b.cards[j].cross = nextCross
        b.cards[j].primary = Math.max(1, Math.floor(nextCross * effectiveRatio({ aspect: b.cards[j].aspect }, isRow)))
        sumP += b.cards[j].primary
      }
      b.thick = nextCross
      b.depth = sumP + gapInBand * Math.max(0, b.cards.length - 1)
      finalCrossSum += nextCross
    }
  }

  const totalUsedSpan = finalCrossSum + gapTotal
  // 单边/对边在直边方向居中分布；拐角臂紧靠对应外角对齐
  let cursorAlong = isRow ? box.top : box.left
  if (profile === 'concave') {
    cursorAlong += Math.max(0, Math.round((spanLen - totalUsedSpan) / 2))
  } else if (profile === 'taper-start') {
    cursorAlong += Math.max(0, spanLen - totalUsedSpan)
  }

  const out: ClusterPlacedRect[] = []
  for (let i = 0; i < validBands.length; i++) {
    const b = validBands[i]
    const cross = b.cards[0]?.cross ?? 1
    let cursorDepth = 0
    if (edge === 'left') cursorDepth = box.left
    else if (edge === 'right') cursorDepth = box.right - b.depth
    else if (edge === 'top') cursorDepth = box.top
    else cursorDepth = box.bottom - b.depth

    for (let j = 0; j < b.cards.length; j++) {
      const c = b.cards[j]
      if (isRow) {
        out.push({ x: Math.round(cursorDepth), y: Math.round(cursorAlong), width: c.primary, height: c.cross,
          aspect: c.primary / Math.max(1, c.cross), ...(c.key ? { preferredItemKey: c.key } : {}) })
      } else {
        out.push({ x: Math.round(cursorAlong), y: Math.round(cursorDepth), width: c.cross, height: c.primary,
          aspect: c.cross / Math.max(1, c.primary), ...(c.key ? { preferredItemKey: c.key } : {}) })
      }
      cursorDepth += c.primary + gapInBand
    }
    cursorAlong += cross + gapAlong
  }
  return out
}

function maxBottomOf(rects: ReadonlyArray<ClusterPlacedRect>, fallback: number): number {
  let max = fallback
  for (let i = 0; i < rects.length; i++) {
    const end = rects[i].y + rects[i].height
    if (end > max) max = end
  }
  return max
}

function minTopOf(rects: ReadonlyArray<ClusterPlacedRect>, fallback: number): number {
  let min = fallback
  for (let i = 0; i < rects.length; i++) {
    if (rects[i].y < min) min = rects[i].y
  }
  return min
}

function subBox(safeBox: ClusterSafeBox, left: number, top: number, right: number, bottom: number): ClusterSafeBox {
  const l = clamp(Math.round(left), safeBox.left, safeBox.right)
  const r = clamp(Math.round(right), l, safeBox.right)
  const t = clamp(Math.round(top), safeBox.top, safeBox.bottom)
  const b = clamp(Math.round(bottom), t, safeBox.bottom)
  return { left: l, top: t, right: r, bottom: b, width: Math.max(0, r - l), height: Math.max(0, b - t) }
}

/**
 * 依据选中贴边集合计算互不重叠、外边对齐、内侧内凹协调且严守原比例的矩形槽位集合。
 * 支持 1/2/3/4 条任意组合（空数组应走既有居中有机聚簇算法）。
 */
export function computeEdgeAnchoredRects(options: EdgePackOptions): ClusterPlacedRect[] {
  const { safeBox, edges, candidates, gapX, gapY, rng } = options
  if (edges.length === 0 || candidates.length === 0 || safeBox.width <= 0 || safeBox.height <= 0) return []

  const span = clamp(options.edgeSpan, 0.25, 0.65)
  const hasT = edges.includes('top')
  const hasB = edges.includes('bottom')
  const hasL = edges.includes('left')
  const hasR = edges.includes('right')
  const horizOpposite = hasL && hasR
  const vertOpposite = hasT && hasB
  const wingSpan = horizOpposite ? Math.min(OPPOSITE_SPAN_CAP, span * OPPOSITE_SPAN_SCALE) : span
  const bandSpan = vertOpposite ? Math.min(OPPOSITE_SPAN_CAP, span * OPPOSITE_SPAN_SCALE) : span
  const wingW = Math.max(12, Math.round(safeBox.width * wingSpan))
  const bandH = Math.max(12, Math.round(safeBox.height * bandSpan))
  const minCardSide = clamp(Math.round(Math.min(safeBox.width, safeBox.height) * MIN_SIDE_STAGE_RATIO),
    MIN_SIDE_FLOOR_PX, MIN_SIDE_CAP_PX)

  const used = new Set<number>()
  const rects: ClusterPlacedRect[] = []

  // 单边或对边：各自独立享有整条边界，内侧呈「两端宽/高、中间收窄/变矮」内凹弧线
  if ((hasT || hasB) && !hasL && !hasR) {
    if (hasT) rects.push(...packStrip(subBox(safeBox, safeBox.left, safeBox.top, safeBox.right, safeBox.top + bandH), 'top', 'concave', bandH, candidates, used, gapX, gapY, minCardSide, rng))
    if (hasB) rects.push(...packStrip(subBox(safeBox, safeBox.left, safeBox.bottom - bandH, safeBox.right, safeBox.bottom), 'bottom', 'concave', bandH, candidates, used, gapX, gapY, minCardSide, rng))
    return rects
  }

  if ((hasL || hasR) && !hasT && !hasB) {
    if (hasL) rects.push(...packStrip(subBox(safeBox, safeBox.left, safeBox.top, safeBox.left + wingW, safeBox.bottom), 'left', 'concave', wingW, candidates, used, gapX, gapY, minCardSide, rng))
    if (hasR) rects.push(...packStrip(subBox(safeBox, safeBox.right - wingW, safeBox.top, safeBox.right, safeBox.bottom), 'right', 'concave', wingW, candidates, used, gapX, gapY, minCardSide, rng))
    return rects
  }

  // 两边拐角（L 形）：横臂贴顶/底向外平滑收窄，竖臂严格位于横臂之外并继续向开放端收窄
  if ((hasT !== hasB) && (hasL !== hasR)) {
    const hEdge: HomeFavoritesEdge = hasT ? 'top' : 'bottom'
    const vEdge: HomeFavoritesEdge = hasL ? 'left' : 'right'
    const hProfile: EdgeStripProfile = hasL ? 'taper-end' : 'taper-start'
    const vProfile: EdgeStripProfile = hasT ? 'taper-end' : 'taper-start'
    const hBox = hasT
      ? subBox(safeBox, safeBox.left, safeBox.top, safeBox.right, safeBox.top + bandH)
      : subBox(safeBox, safeBox.left, safeBox.bottom - bandH, safeBox.right, safeBox.bottom)
    const hRects = packStrip(hBox, hEdge, hProfile, bandH, candidates, used, gapX, gapY, minCardSide, rng)
    rects.push(...hRects)

    const vTop = hasT ? (hRects.length > 0 ? maxBottomOf(hRects, safeBox.top + bandH) + gapY : safeBox.top) : safeBox.top
    const vBottom = hasB ? (hRects.length > 0 ? minTopOf(hRects, safeBox.bottom - bandH) - gapY : safeBox.bottom) : safeBox.bottom
    const vBox = hasL
      ? subBox(safeBox, safeBox.left, vTop, safeBox.left + wingW, vBottom)
      : subBox(safeBox, safeBox.right - wingW, vTop, safeBox.right, vBottom)
    rects.push(...packStrip(vBox, vEdge, vProfile, wingW, candidates, used, gapX, gapY, minCardSide, rng))
    return rects
  }

  // 3 边或 4 边环绕：先铺水平边（两端对齐侧翼、中间凹陷），再在严格不重叠的内侧纵区间铺垂直边
  let innerTop = safeBox.top
  let innerBottom = safeBox.bottom
  if (hasT) {
    const topRects = packStrip(subBox(safeBox, safeBox.left, safeBox.top, safeBox.right, safeBox.top + bandH), 'top', 'concave', bandH, candidates, used, gapX, gapY, minCardSide, rng)
    rects.push(...topRects)
    if (topRects.length > 0) innerTop = maxBottomOf(topRects, safeBox.top + bandH) + gapY
  }
  if (hasB) {
    const botRects = packStrip(subBox(safeBox, safeBox.left, safeBox.bottom - bandH, safeBox.right, safeBox.bottom), 'bottom', 'concave', bandH, candidates, used, gapX, gapY, minCardSide, rng)
    rects.push(...botRects)
    if (botRects.length > 0) innerBottom = minTopOf(botRects, safeBox.bottom - bandH) - gapY
  }
  const vProfile: EdgeStripProfile = hasT && hasB ? 'concave' : hasT ? 'taper-end' : 'taper-start'
  // 上下均已占边时，中间侧翼收敛至贴近角列宽度；若中间纵缝不足最小短边则不再硬塞细条缩略图
  const canPlaceInnerWings = !(hasT && hasB) || (innerBottom - innerTop >= Math.min(minCardSide, Math.round(safeBox.height * 0.42)))
  const innerWingW = hasT && hasB ? Math.min(wingW, Math.round(safeBox.width * Math.min(0.16, span * 0.42))) : wingW
  if (canPlaceInnerWings && hasL) {
    rects.push(...packStrip(subBox(safeBox, safeBox.left, innerTop, safeBox.left + innerWingW, innerBottom), 'left', vProfile, innerWingW, candidates, used, gapX, gapY, minCardSide, rng))
  }
  if (canPlaceInnerWings && hasR) {
    rects.push(...packStrip(subBox(safeBox, safeBox.right - innerWingW, innerTop, safeBox.right, innerBottom), 'right', vProfile, innerWingW, candidates, used, gapX, gapY, minCardSide, rng))
  }
  return rects
}

/** 将 WorkItem 或合成比例数组转换为候选卡片列表（供 freeRectPackCore 调用） */
export function buildSyntheticEdgeCandidates(aspects: ReadonlyArray<number>): EdgeCardCandidate[] {
  return aspects.map((aspect) => ({ aspect }))
}

export type { WorkItem }
