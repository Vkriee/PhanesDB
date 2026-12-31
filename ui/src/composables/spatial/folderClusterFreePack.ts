// @role: 沉浸空间文件夹聚簇自由不规整二维凹凸嵌合装箱内核
import type { ClusterShapeVariant, IntraClusterLayoutResult } from './folderClusterIntraPack.ts'

export interface FreePackRect { x: number; y: number; width: number; height: number }

export interface FreePackClusterCandidate {
  clusterW: number; clusterH: number; mediaOffsetY: number; titleOffsetX: number; titleWidth: number
  intra: IntraClusterLayoutResult
}
export interface FreePackItemSpec {
  index: number; key: string; seed: number
  buildVariant: (variant: ClusterShapeVariant) => FreePackClusterCandidate
}
export interface FreePackPlacement { index: number; x: number; y: number; candidate: FreePackClusterCandidate }
export interface FreePackOptions {
  usableWidth: number; interGapX: number; interGapY: number; titleTopClearance: number; minClusterTitleWidth: number; zoom: number
}
interface SubRect extends FreePackRect { isTitle: boolean }
interface PreparedCandidate {
  variant: ClusterShapeVariant; raw: FreePackClusterCandidate; subs: SubRect[]; subMaxRight: number; subMaxBottom: number
}
interface ActiveCluster { minX: number; minY: number; maxX: number; maxY: number; height: number; subs: SubRect[] }
interface PoolEntry { spec: FreePackItemSpec; age: number; cache: Partial<Record<ClusterShapeVariant, PreparedCandidate>> }
interface EvalBest { cand: PreparedCandidate; x: number; y: number; score: number; hasDeadSliver: boolean }

const BIN_WIDTH = 16
const LOOKAHEAD_SIZE = 8
const MAX_WAIT_AGE = 10
const MAX_CANDIDATE_XS = 18

/** 非对称标题顶部净空（确保任一邻近聚簇位于本聚簇标题上方时满足完形接近律 >= 6:1） */
export function computeClusterTitleTopClearance(interGapY: number, zoom: number): number {
  const safeZoom = typeof zoom === 'number' && Number.isFinite(zoom)
    ? Math.min(1.8, Math.max(0.6, zoom))
    : 1.0
  return interGapY + Math.max(10, Math.round(12 * (0.65 + 0.35 * safeZoom)))
}

function getOrBuildVariant(entry: PoolEntry, variant: ClusterShapeVariant): PreparedCandidate {
  const hit = entry.cache[variant]
  if (hit) return hit
  const raw = entry.spec.buildVariant(variant)
  const bridgeH = raw.mediaOffsetY + Math.min(8, raw.intra.mediaHeight)
  const subs: SubRect[] = [{ x: raw.titleOffsetX, y: 0, width: raw.titleWidth, height: bridgeH, isTitle: true }]
  if (raw.intra.tiles.length === 0) {
    subs.push({ x: 0, y: raw.mediaOffsetY, width: raw.intra.mediaWidth, height: raw.intra.mediaHeight, isTitle: false })
  } else {
    for (let i = 0; i < raw.intra.tiles.length; i++) {
      const t = raw.intra.tiles[i]
      subs.push({ x: t.x, y: raw.mediaOffsetY + t.y, width: t.width, height: t.height, isTitle: false })
    }
  }
  const builtSubsLen = subs.length
  let subMaxRight = raw.clusterW
  let subMaxBottom = raw.clusterH
  for (let i = 0; i < builtSubsLen; i++) {
    const s = subs[i]
    if (s.x + s.width > subMaxRight) subMaxRight = s.x + s.width
    if (s.y + s.height > subMaxBottom) subMaxBottom = s.y + s.height
  }
  const built: PreparedCandidate = { variant, raw, subs, subMaxRight, subMaxBottom }
  entry.cache[variant] = built
  return built
}

function resolveMinCollisionFreeY(candX: number, startY: number, cand: PreparedCandidate,
  active: ReadonlyArray<ActiveCluster>, gapX: number, gapY: number, titleTopClearance: number,
  maxVertGap: number, maxUsefulY: number): number {
  let y = startY
  if (y > maxUsefulY) return -1
  const candRight = candX + cand.subMaxRight
  const candBottomSpan = cand.subMaxBottom
  const candSubs = cand.subs
  let changed = true

  while (changed) {
    changed = false
    for (let i = 0; i < active.length; i++) {
      const a = active[i]
      if (candRight + gapX <= a.minX || a.maxX + gapX <= candX) continue
      if (y + candBottomSpan + maxVertGap <= a.minY || a.maxY + maxVertGap <= y) continue
      const aSubs = a.subs
      for (let j = 0; j < aSubs.length; j++) {
        const sa = aSubs[j]
        const saRight = sa.x + sa.width
        const saBottom = sa.y + sa.height
        const reqAboveA = sa.isTitle ? titleTopClearance : gapY
        for (let k = 0; k < candSubs.length; k++) {
          const sb = candSubs[k]
          const sbx = candX + sb.x
          if (sbx + sb.width + gapX <= sa.x || saRight + gapX <= sbx) continue
          const reqAboveB = sb.isTitle ? titleTopClearance : gapY
          const sby = y + sb.y
          if (sby < saBottom + reqAboveB && sa.y < sby + sb.height + reqAboveA) {
            const pushY = saBottom + reqAboveB - sb.y
            if (pushY > y) {
              if (pushY > maxUsefulY) return -1
              y = pushY
              changed = true
            }
          }
        }
      }
    }
  }
  return y
}

function pushUniqueX(out: number[], value: number, maxStartX: number): void {
  if (out.length >= MAX_CANDIDATE_XS) return
  let ix = Math.round(value)
  if (ix < 0) ix = 0
  else if (ix > maxStartX) ix = maxStartX
  for (let i = 0; i < out.length; i++) {
    if (out[i] === ix) return
  }
  out.push(ix)
}

function findFrontierStats(heightmap: Int32Array, windowFloor: Int32Array, deque: Int32Array, sortedBuf: Int32Array,
  valleyAnchors: number[], windowBins: number, zoom: number) {
  const n = heightmap.length
  const wBins = Math.min(n, Math.max(1, windowBins))
  const winCount = Math.max(1, n - wBins + 1)

  // 用单调队列按最小可容纳簇宽滑动窗口取最大值，彻底屏蔽不可填充的簇间缝隙
  let head = 0
  let tail = 0
  let minBinY = Number.POSITIVE_INFINITY
  for (let i = 0; i < n; i++) {
    const v = heightmap[i]
    while (tail > head && heightmap[deque[tail - 1]] <= v) tail--
    deque[tail++] = i
    if (deque[head] <= i - wBins) head++
    if (i >= wBins - 1) {
      const wIdx = i - wBins + 1
      const wMax = heightmap[deque[head]]
      windowFloor[wIdx] = wMax
      sortedBuf[wIdx] = wMax
      if (wMax < minBinY) minBinY = wMax
    }
  }
  sortedBuf.subarray(0, winCount).sort()
  const medianBinY = sortedBuf[winCount >> 1]
  const lowThresh = minBinY + Math.round(48 * zoom)
  const wideThresh = minBinY + Math.round(140 * zoom)
  valleyAnchors.length = 0
  let maxWideValleySpan = 0

  for (let i = 0; i < winCount;) {
    if (windowFloor[i] <= lowThresh) {
      const start = i
      while (i < winCount && windowFloor[i] <= lowThresh) i++
      if (valleyAnchors.length < 6) valleyAnchors.push(start * BIN_WIDTH, (i - 1 + wBins) * BIN_WIDTH)
    } else i++
  }
  for (let i = 0; i < winCount;) {
    if (windowFloor[i] <= wideThresh) {
      const start = i
      while (i < winCount && windowFloor[i] <= wideThresh) i++
      const spanPx = (i - start + wBins - 1) * BIN_WIDTH
      if (spanPx > maxWideValleySpan) maxWideValleySpan = spanPx
    } else i++
  }

  // 显式采样左/中/右三分区域最低可填谷，防止右侧窄区被长期忽略
  for (let t = 0; t < 3; t++) {
    const s = Math.floor((winCount * t) / 3)
    const e = Math.max(s + 1, Math.floor((winCount * (t + 1)) / 3))
    let bestW = s
    let bestVal = windowFloor[s]
    for (let w = s + 1; w < e; w++) {
      if (windowFloor[w] < bestVal) { bestVal = windowFloor[w]; bestW = w }
    }
    valleyAnchors.push(bestW * BIN_WIDTH, (bestW + wBins) * BIN_WIDTH)
  }

  return { minBinY, medianBinY, maxWideValleySpan }
}

function collectCandidateXs(out: number[], seed: number, clusterW: number, usableWidth: number, interGapX: number,
  zoomGapScale: number, valleyAnchors: ReadonlyArray<number>, active: ReadonlyArray<ActiveCluster>,
  minFrontierY: number): void {
  out.length = 0
  const maxStartX = Math.max(0, usableWidth - clusterW)
  if (maxStartX === 0) { out.push(0); return }

  const leftInset = Math.round(((seed >>> 5) % 23) * zoomGapScale)
  const rightInset = Math.round(((seed >>> 11) % 23) * zoomGapScale)
  pushUniqueX(out, leftInset, maxStartX)
  pushUniqueX(out, maxStartX - rightInset, maxStartX)
  pushUniqueX(out, 0, maxStartX)
  pushUniqueX(out, maxStartX, maxStartX)

  for (let i = 0; i < valleyAnchors.length && out.length < MAX_CANDIDATE_XS; i += 2) {
    pushUniqueX(out, valleyAnchors[i], maxStartX)
    pushUniqueX(out, valleyAnchors[i + 1] - clusterW, maxStartX)
  }

  // 取前沿附近活跃聚簇外缘与子瓦片凹槽台阶以实现凹凸嵌合
  const notchCutoff = minFrontierY + Math.round(420 * zoomGapScale)
  for (let i = active.length - 1; i >= 0 && out.length < MAX_CANDIDATE_XS; i--) {
    const a = active[i]
    if (a.maxY < minFrontierY - 80 || a.minY > notchCutoff) continue
    pushUniqueX(out, a.maxX + interGapX, maxStartX)
    pushUniqueX(out, a.minX - interGapX - clusterW, maxStartX)
    for (let j = 1; j < a.subs.length && out.length < MAX_CANDIDATE_XS; j++) {
      const s = a.subs[j]
      pushUniqueX(out, s.x + s.width + interGapX, maxStartX)
      pushUniqueX(out, s.x - interGapX - clusterW, maxStartX)
    }
  }
}

function evaluateCandidate(cand: PreparedCandidate, entry: PoolEntry, candXs: number[],
  active: ReadonlyArray<ActiveCluster>, opts: FreePackOptions, maxVertGap: number, minAllowedY: number,
  valleyAnchors: ReadonlyArray<number>, minBinY: number, zoomGapScale: number,
  scoreCutoff: number): EvalBest | null {
  const { usableWidth, interGapX, interGapY, titleTopClearance, minClusterTitleWidth, zoom } = opts
  const cw = cand.raw.clusterW
  const maxStartX = Math.max(0, usableWidth - cw)
  const organicWallMax = Math.round(28 * zoomGapScale)
  const minUsefulW = minClusterTitleWidth + interGapX
  const jitter = entry.spec.seed % 10
  const variantBias = cand.variant === 'natural' ? 0 : 3 * zoom
  const ageBonus = entry.age * 4.5 * zoom
  const maxContactBonus = 42 * zoom
  const contactRangeY = interGapY + 12

  collectCandidateXs(candXs, entry.spec.seed, cw, usableWidth, interGapX, zoomGapScale, valleyAnchors, active, minBinY)

  let bestX = 0
  let bestY = minAllowedY
  let bestScore = scoreCutoff
  let bestSliver = false
  let found = false

  for (let ci = 0; ci < candXs.length; ci++) {
    const cx = candXs[ci]
    const maxUsefulY = Number.isFinite(bestScore)
      ? bestScore + maxContactBonus + ageBonus - variantBias
      : Number.POSITIVE_INFINITY
    const cy = resolveMinCollisionFreeY(cx, minAllowedY + jitter, cand, active, interGapX, interGapY,
      titleTopClearance, maxVertGap, maxUsefulY)
    if (cy < 0) continue
    const cxRight = cx + cand.subMaxRight
    const cyBottom = cy + cand.subMaxBottom

    let sliverCount = 0
    if (cx > organicWallMax && cx < minUsefulW) sliverCount++
    const rightGap = maxStartX - cx
    if (rightGap > organicWallMax && rightGap < minUsefulW) sliverCount++

    let nearestLeft = Number.POSITIVE_INFINITY
    let nearestRight = Number.POSITIVE_INFINITY
    let sideContacts = 0
    let vertContacts = 0
    let alignPenalty = 0

    for (let ai = 0; ai < active.length; ai++) {
      const a = active[ai]
      const horizOverlap = cx < a.maxX + interGapX && a.minX < cxRight + interGapX
      const vertOverlap = cy < a.maxY && a.minY < cyBottom
      if (vertOverlap || (cy < a.maxY + contactRangeY && a.minY < cyBottom + contactRangeY)) {
        if (cx >= a.maxX + interGapX) {
          const g = cx - (a.maxX + interGapX)
          if (vertOverlap && g < nearestLeft) nearestLeft = g
          if (g <= 24) sideContacts++
        } else if (a.minX >= cxRight + interGapX) {
          const g = a.minX - (cxRight + interGapX)
          if (vertOverlap && g < nearestRight) nearestRight = g
          if (g <= 24) sideContacts++
        }
      }
      if (horizOverlap && cy >= a.maxY && cy - a.maxY <= titleTopClearance + 20) vertContacts++
      if (horizOverlap && cy >= a.maxY && cy - a.maxY <= titleTopClearance + 140 && Math.abs(cx - a.minX) < 16) {
        alignPenalty += 14 * zoom
      }
      if (vertOverlap && Math.abs(cy - a.minY) < 14) alignPenalty += 10 * zoom
    }

    if (nearestLeft > organicWallMax && nearestLeft < minUsefulW) sliverCount++
    if (nearestRight > organicWallMax && nearestRight < minUsefulW) sliverCount++

    const score = cy + Math.min(sliverCount, 2) * 18 * zoom + alignPenalty + variantBias
      - Math.min(sideContacts, 3) * 8 * zoom - Math.min(vertContacts, 3) * 6 * zoom - ageBonus
    if (score < bestScore) {
      bestX = cx; bestY = cy; bestScore = score; bestSliver = sliverCount > 0; found = true
    }
  }
  return found ? { cand, x: bestX, y: bestY, score: bestScore, hasDeadSliver: bestSliver } : null
}

function commitPlacement(best: EvalBest, active: ActiveCluster[], heightmap: Int32Array, binCount: number,
  interGapX: number, interGapY: number): number {
  const placedSubs: SubRect[] = new Array(best.cand.subs.length)
  const padX = Math.floor(interGapX / 2)
  let minX = best.x
  let minY = best.y
  let maxX = best.x + best.cand.subMaxRight
  let maxY = best.y + best.cand.subMaxBottom
  for (let i = 0; i < best.cand.subs.length; i++) {
    const s = best.cand.subs[i]
    const ax = best.x + s.x
    const ay = best.y + s.y
    const sxEnd = ax + s.width
    const syEnd = ay + s.height
    placedSubs[i] = { x: ax, y: ay, width: s.width, height: s.height, isTitle: s.isTitle }
    if (ax < minX) minX = ax
    if (ay < minY) minY = ay
    if (sxEnd > maxX) maxX = sxEnd
    if (syEnd > maxY) maxY = syEnd
    const b0 = Math.max(0, Math.floor((ax - padX) / BIN_WIDTH))
    const b1 = Math.min(binCount - 1, Math.floor(Math.max(ax, sxEnd - 1 + padX) / BIN_WIDTH))
    const nextH = Math.ceil(syEnd + interGapY)
    for (let b = b0; b <= b1; b++) if (nextH > heightmap[b]) heightmap[b] = nextH
  }
  active.push({ minX, minY, maxX, maxY, height: maxY - minY, subs: placedSubs })
  return maxY
}

/** 自由不规整二维轮廓嵌合装箱（有界前瞻池 + 活跃前沿安全裁剪 + 严格零重叠与非对称标题保护） */
export function packFreeformIrregularClusters(items: ReadonlyArray<FreePackItemSpec>,
  options: FreePackOptions): { placements: FreePackPlacement[]; maxBottomY: number } {
  const count = items.length
  if (count === 0) return { placements: [], maxBottomY: 0 }

  const usableWidth = Math.max(1, Math.floor(options.usableWidth))
  const { interGapX, interGapY, titleTopClearance, minClusterTitleWidth, zoom } = options
  const maxVertGap = Math.max(interGapY, titleTopClearance)
  const zoomGapScale = 0.65 + 0.35 * zoom
  const binCount = Math.max(1, Math.ceil(usableWidth / BIN_WIDTH))
  const windowBins = Math.min(binCount, Math.max(1, Math.ceil(minClusterTitleWidth / BIN_WIDTH)))
  const heightmap = new Int32Array(binCount)
  const windowFloor = new Int32Array(binCount)
  const deque = new Int32Array(binCount)
  const sortedBuf = new Int32Array(binCount)
  const valleyAnchors: number[] = []
  const candXs: number[] = []
  const active: ActiveCluster[] = []
  const pool: PoolEntry[] = []
  const placements: FreePackPlacement[] = new Array(count)
  let nextIdx = 0
  let maxBottomY = 0
  let heightSum = 0
  let placedCount = 0
  let highWaterMinAllowedY = 0

  while (nextIdx < count || pool.length > 0) {
    while (nextIdx < count && pool.length < LOOKAHEAD_SIZE) {
      pool.push({ spec: items[nextIdx++], age: 0, cache: {} })
    }

    const { minBinY, medianBinY, maxWideValleySpan } = findFrontierStats(heightmap, windowFloor, deque, sortedBuf,
      valleyAnchors, windowBins, zoom)
    let activeH = 0
    for (let i = 0; i < active.length; i++) activeH += active[i].height
    const avgHeight = active.length > 0 ? activeH / active.length : (placedCount > 0 ? heightSum / placedCount : 240 * zoom)
    const rawMinAllowedY = active.length === 0 ? 0 : Math.max(0, medianBinY - Math.round(avgHeight * 1.35))
    const minAllowedY = Math.max(highWaterMinAllowedY, rawMinAllowedY)
    highWaterMinAllowedY = minAllowedY

    // 单调前沿 + maxVertGap 裁剪，严格杜绝与已裁剪簇发生任何碰撞
    if (active.length > 0 && minAllowedY > 0) {
      const pruneCutoff = minAllowedY - maxVertGap - 2
      let w = 0
      for (let i = 0; i < active.length; i++) {
        if (active[i].maxY >= pruneCutoff) active[w++] = active[i]
      }
      active.length = w
    }

    const variantTriggerY = Math.max(minAllowedY, minBinY) + Math.round(56 * zoom)
    let forcedPoolIdx = -1
    for (let p = 0; p < pool.length; p++) {
      if (pool[p].age >= MAX_WAIT_AGE && (forcedPoolIdx < 0 || pool[p].age > pool[forcedPoolIdx].age)) forcedPoolIdx = p
    }
    let chosenPoolIdx = 0
    let chosenEval: EvalBest | null = null
    const startP = forcedPoolIdx >= 0 ? forcedPoolIdx : 0
    const endP = forcedPoolIdx >= 0 ? forcedPoolIdx + 1 : pool.length

    for (let p = startP; p < endP; p++) {
      const entry = pool[p]
      const natEval = evaluateCandidate(getOrBuildVariant(entry, 'natural'), entry, candXs, active, options,
        maxVertGap, minAllowedY, valleyAnchors, minBinY, zoomGapScale, chosenEval ? chosenEval.score : Number.POSITIVE_INFINITY)
      if (natEval) { chosenEval = natEval; chosenPoolIdx = p }
    }

    if (chosenEval && (chosenEval.y > variantTriggerY || chosenEval.hasDeadSliver)) {
      const onlyBest = forcedPoolIdx >= 0 || chosenEval.y <= variantTriggerY
      const tryCount = onlyBest ? 1 : Math.min(pool.length, 2)
      for (let ti = 0; ti < tryCount; ti++) {
        const p = onlyBest ? chosenPoolIdx : ti
        const entry = pool[p]
        const natCand = getOrBuildVariant(entry, 'natural')
        if (natCand.raw.intra.tiles.length < 2) continue
        const tallEval = evaluateCandidate(getOrBuildVariant(entry, 'tall'), entry, candXs, active, options,
          maxVertGap, minAllowedY, valleyAnchors, minBinY, zoomGapScale, chosenEval.score)
        if (tallEval) { chosenEval = tallEval; chosenPoolIdx = p }

        if ((chosenEval.hasDeadSliver || chosenEval.y > variantTriggerY)
          && maxWideValleySpan >= natCand.raw.clusterW * 1.25) {
          const wideEval = evaluateCandidate(getOrBuildVariant(entry, 'wide'), entry, candXs, active, options,
            maxVertGap, minAllowedY, valleyAnchors, minBinY, zoomGapScale, chosenEval.score)
          if (wideEval) { chosenEval = wideEval; chosenPoolIdx = p }
        }
        if (ti > 0 && chosenEval.y <= variantTriggerY && !chosenEval.hasDeadSliver) break
      }
    }

    const chosenEntry = pool[chosenPoolIdx]
    const best = chosenEval!
    pool.splice(chosenPoolIdx, 1)
    for (let p = 0; p < pool.length; p++) pool[p].age++

    const placedMaxY = commitPlacement(best, active, heightmap, binCount, interGapX, interGapY)
    if (placedMaxY > maxBottomY) maxBottomY = placedMaxY
    heightSum += placedMaxY - best.y
    placedCount++
    placements[chosenEntry.spec.index] = {
      index: chosenEntry.spec.index, x: best.x, y: best.y, candidate: best.cand.raw,
    }
  }

  return { placements, maxBottomY }
}
