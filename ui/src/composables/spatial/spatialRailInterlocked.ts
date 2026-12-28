// @role: 横向嵌合（紧贴上一行底部错落咬合）排版纯函数引擎
import type { WorkItem } from '../../types/media.ts'

export interface InterlockedCardOutput {
  item: WorkItem
  key: string
  index: number
  lane: number
  x: number
  y: number
  width: number
  height: number
}

export interface InterlockedLayoutInput {
  items: ReadonlyArray<WorkItem>
  ratios: Readonly<Record<string, number>>
  laneCount: number
  explicitRows: boolean
  availableHeight: number
  idealH: number
  heightJitter: number
  gapX: number
  gapY: number
  paddingTop: number
  paddingBottom: number
  paddingLeft: number
  paddingRight: number
  minCardHeight: number
  minCardWidth: number
  clampAspectRatio: (width?: number, height?: number, liveRatio?: number) => number
  spatialItemKey: (item: Pick<WorkItem, 'source' | 'id' | 'media_index'>) => string
  hashUnit: (input: string) => number
}

export interface InterlockedLayoutOutput {
  cards: InterlockedCardOutput[]
  lanes: InterlockedCardOutput[][]
  itemXByIndex: Float64Array
  itemWidthByIndex: Float64Array
  totalWidth: number
  contentHeight: number
  laneCount: number
}

const INTERLOCKED_MAX_JITTER = 0.2
const MAX_PLACEMENT_PASSES = 3
/** 非末行略微补偿上方区间 MAX 造成的系统性下偏（仅在显式行模式下生效） */
const UPPER_MAX_BIAS_FACTOR = 0.18

function maxUpperLaneBottomPtr(
  laneIdx: number,
  x0: number,
  x1: number,
  upperPtrs: Int32Array,
  laneCount: number,
  lanes: InterlockedCardOutput[][],
  paddingTop: number,
  gapY: number,
): number {
  let ceiling = paddingTop - gapY
  const ptrBase = laneIdx * laneCount
  for (let u = 0; u < laneIdx; u++) {
    const upper = lanes[u]
    const len = upper.length
    let p = upperPtrs[ptrBase + u]
    while (p < len && upper[p].x + upper[p].width <= x0) p++
    upperPtrs[ptrBase + u] = p
    for (let j = p; j < len; j++) {
      const card = upper[j]
      if (card.x >= x1) break
      const bottom = card.y + card.height
      if (bottom > ceiling) ceiling = bottom
    }
  }
  return ceiling
}

/** 局部倒序扫描上方行在 [x0, x1) 内的最大底边（仅用于尾段常数级平衡） */
function scanUpperBottom(
  laneIdx: number,
  x0: number,
  x1: number,
  lanes: InterlockedCardOutput[][],
  paddingTop: number,
  gapY: number,
): number {
  let ceiling = paddingTop - gapY
  for (let u = 0; u < laneIdx; u++) {
    const upper = lanes[u]
    for (let j = upper.length - 1; j >= 0; j--) {
      const card = upper[j]
      if (card.x + card.width <= x0) break
      if (card.x < x1) {
        const bottom = card.y + card.height
        if (bottom > ceiling) ceiling = bottom
      }
    }
  }
  return ceiling
}

/** 局部倒序扫描下方行在 [x0, x1) 内的最小顶边（仅用于尾段常数级平衡） */
function scanLowerTop(
  laneIdx: number,
  x0: number,
  x1: number,
  lanes: InterlockedCardOutput[][],
  contentBottom: number,
  gapY: number,
): number {
  let floor = contentBottom + gapY
  for (let d = laneIdx + 1; d < lanes.length; d++) {
    const lower = lanes[d]
    for (let j = lower.length - 1; j >= 0; j--) {
      const card = lower[j]
      if (card.x + card.width <= x0) break
      if (card.x < x1 && card.y < floor) floor = card.y
    }
  }
  return floor
}

function resolveCardHeight(
  laneIdx: number,
  laneCount: number,
  explicitRows: boolean,
  y: number,
  contentBottom: number,
  idealH: number,
  hScale: number,
  effJitter: number,
  gapY: number,
  minCardHeight: number,
): number {
  const remainingRows = laneCount - laneIdx
  const reservedBelow = (remainingRows - 1) * (minCardHeight + gapY)
  const maxFitH = Math.max(minCardHeight, contentBottom - reservedBelow - y)
  const isBottomLane = remainingRows === 1

  if (isBottomLane) {
    return explicitRows
      ? maxFitH
      : Math.min(maxFitH, Math.max(minCardHeight, Math.round(idealH)))
  }

  // 按当前点位下方剩余行均分可用高度，均匀消化上方 MAX 偏差，避免最底行逐层压扁
  const fairRemainingH =
    (contentBottom - y - (remainingRows - 1) * gapY) / remainingRows
  const biasScale = explicitRows ? 1 - effJitter * UPPER_MAX_BIAS_FACTOR : 1
  const targetH = explicitRows
    ? Math.max(minCardHeight, fairRemainingH * biasScale)
    : Math.min(idealH, Math.max(minCardHeight, fairRemainingH))
  return Math.min(maxFitH, Math.max(minCardHeight, Math.round(targetH * hScale)))
}

function laneEndX(lane: InterlockedCardOutput[], paddingLeft: number): number {
  if (lane.length === 0) return paddingLeft
  const last = lane[lane.length - 1]
  return last.x + last.width
}

function computeEndSpread(
  lanes: InterlockedCardOutput[][],
  paddingLeft: number,
): { minEnd: number; maxEnd: number; spread: number; emptyCount: number } {
  let minEnd = Number.POSITIVE_INFINITY
  let maxEnd = paddingLeft
  let emptyCount = 0
  for (let r = 0; r < lanes.length; r++) {
    if (lanes[r].length === 0) {
      emptyCount++
      minEnd = paddingLeft
      continue
    }
    const end = laneEndX(lanes[r], paddingLeft)
    if (end < minEnd) minEnd = end
    if (end > maxEnd) maxEnd = end
  }
  if (!Number.isFinite(minEnd)) minEnd = paddingLeft
  return { minEnd, maxEnd, spread: maxEnd - minEnd, emptyCount }
}

/** 常数级尾段重平衡：在严格零重叠前提下把较长行末张卡片移至较短/空行，消除收尾楼梯 */
function rebalanceTail(params: {
  lanes: InterlockedCardOutput[][]
  laneCount: number
  explicitRows: boolean
  contentBottom: number
  idealH: number
  effJitter: number
  gapX: number
  gapY: number
  paddingTop: number
  paddingLeft: number
  minCardHeight: number
  minCardWidth: number
  ars: Float64Array
  hScales: Float64Array
  itemXByIndex: Float64Array
  itemWidthByIndex: Float64Array
}): void {
  const {
    lanes,
    laneCount,
    explicitRows,
    contentBottom,
    idealH,
    effJitter,
    gapX,
    gapY,
    paddingTop,
    paddingLeft,
    minCardHeight,
    minCardWidth,
    ars,
    hScales,
    itemXByIndex,
    itemWidthByIndex,
  } = params
  if (laneCount <= 1) return

  const maxSteps = laneCount * 4

  for (let step = 0; step < maxSteps; step++) {
    const curEnds = lanes.map((l) => laneEndX(l, paddingLeft))
    const curStats = computeEndSpread(lanes, paddingLeft)
    if (curStats.spread <= gapX && curStats.emptyCount === 0) break

    let bestMove: {
      src: number
      dst: number
      newX: number
      newY: number
      newW: number
      newH: number
      newSpread: number
      newEmpty: number
    } | null = null

    for (let src = 0; src < laneCount; src++) {
      const srcLane = lanes[src]
      if (srcLane.length < 2) continue
      const candidate = srcLane[srcLane.length - 1]
      const idx = candidate.index
      const ar = ars[idx]
      const hScale = hScales[idx]

      // 暂时移出 src 末张，避免计算 dst 碰撞时误判与自身旧位置重叠
      srcLane.pop()
      const srcNewEnd = laneEndX(srcLane, paddingLeft)

      for (let dst = 0; dst < laneCount; dst++) {
        if (dst === src) continue
        if (curEnds[dst] >= curEnds[src] && lanes[dst].length > 0) continue

        const dstLane = lanes[dst]
        const newX = dstLane.length === 0 ? paddingLeft : curEnds[dst] + gapX
        let estW = Math.max(minCardWidth, Math.round(idealH * ar))
        let valid = false
        let fitY = paddingTop
        let fitH = minCardHeight
        let fitW = minCardWidth

        for (let pass = 0; pass < MAX_PLACEMENT_PASSES; pass++) {
          const ceiling = scanUpperBottom(dst, newX, newX + estW, lanes, paddingTop, gapY)
          const floor = scanLowerTop(dst, newX, newX + estW, lanes, contentBottom, gapY)
          const y = ceiling + gapY
          const maxSpaceH = floor - gapY - y
          if (maxSpaceH < minCardHeight) {
            valid = false
            break
          }
          const h = Math.min(
            maxSpaceH,
            resolveCardHeight(
              dst,
              laneCount,
              explicitRows,
              y,
              contentBottom,
              idealH,
              hScale,
              effJitter,
              gapY,
              minCardHeight,
            ),
          )
          const w = Math.max(minCardWidth, Math.round(h * ar))
          fitY = y
          fitH = h
          fitW = w
          if (w <= estW) {
            valid = true
            break
          }
          estW = w
          if (pass === MAX_PLACEMENT_PASSES - 1) {
            const finalCeiling = scanUpperBottom(dst, newX, newX + w, lanes, paddingTop, gapY)
            const finalFloor = scanLowerTop(dst, newX, newX + w, lanes, contentBottom, gapY)
            valid = y >= finalCeiling + gapY && y + h <= finalFloor - gapY && y + h <= contentBottom
          }
        }

        if (!valid) continue

        // 计算移动后的全局 spread 与空行数
        let newMin = Number.POSITIVE_INFINITY
        let newMax = paddingLeft
        let newEmpty = 0
        const dstNewEnd = newX + fitW
        for (let r = 0; r < laneCount; r++) {
          const len = r === src ? srcLane.length : r === dst ? dstLane.length + 1 : lanes[r].length
          if (len === 0) {
            newEmpty++
            newMin = paddingLeft
            continue
          }
          const end = r === src ? srcNewEnd : r === dst ? dstNewEnd : curEnds[r]
          if (end < newMin) newMin = end
          if (end > newMax) newMax = end
        }
        const newSpread = newMax - newMin

        const fillsEmpty = newEmpty < curStats.emptyCount
        const tightensSpread = newEmpty === curStats.emptyCount && newSpread < curStats.spread
        if (!fillsEmpty && !tightensSpread) continue

        const isBetter =
          !bestMove ||
          newEmpty < bestMove.newEmpty ||
          (newEmpty === bestMove.newEmpty && newSpread < bestMove.newSpread)
        if (isBetter) {
          bestMove = {
            src,
            dst,
            newX,
            newY: fitY,
            newW: fitW,
            newH: fitH,
            newSpread,
            newEmpty,
          }
        }
      }

      srcLane.push(candidate)
    }

    if (!bestMove) break

    const moved = lanes[bestMove.src].pop()!
    moved.lane = bestMove.dst
    moved.x = bestMove.newX
    moved.y = bestMove.newY
    moved.width = bestMove.newW
    moved.height = bestMove.newH
    lanes[bestMove.dst].push(moved)
    itemXByIndex[moved.index] = bestMove.newX
    itemWidthByIndex[moved.index] = bestMove.newW
  }
}

/** 在线单调前沿嵌合排布 + 剩余高度均分 + 常数级尾段平衡，保证严格零重叠且全行均衡收尾 */
export function computeInterlockedRailLayout(input: InterlockedLayoutInput): InterlockedLayoutOutput {
  const {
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
    minCardHeight,
    minCardWidth,
    clampAspectRatio,
    spatialItemKey,
    hashUnit,
  } = input
  const count = items.length
  const effJitter = Math.min(heightJitter, INTERLOCKED_MAX_JITTER)
  const contentBottom = paddingTop + availableHeight

  const lanes: InterlockedCardOutput[][] = Array.from({ length: laneCount }, () => [])
  const cards: InterlockedCardOutput[] = new Array(count)
  const itemXByIndex = new Float64Array(count)
  const itemWidthByIndex = new Float64Array(count)
  const cursorX = new Float64Array(laneCount)
  const ars = new Float64Array(count)
  const hScales = new Float64Array(count)
  for (let r = 0; r < laneCount; r++) cursorX[r] = paddingLeft

  const upperPtrs = new Int32Array(laneCount * laneCount)
  const pending = new Int32Array(laneCount)
  pending.fill(-1)
  let nextIdx = 0
  let placedCount = 0

  while (placedCount < count) {
    // 先选当前最靠左（或收尾时仍有待放卡片）的目标行
    let r = -1
    for (let k = 0; k < laneCount; k++) {
      if (pending[k] === -1 && nextIdx >= count) continue
      if (r === -1 || cursorX[k] < cursorX[r]) r = k
    }
    if (r === -1) break

    // Per-Lane Reservation：宽图暂时超过上方游标时保留在原行 pending 槽，绝不偏置塞给上行
    let chosenLane = r
    let chosenIdx = -1
    let chosenY = paddingTop
    let chosenH = minCardHeight
    let chosenW = minCardWidth

    while (true) {
      if (pending[r] === -1) {
        if (nextIdx >= count) break
        pending[r] = nextIdx++
      }
      const idx = pending[r]
      const x = cursorX[r]
      const item = items[idx]
      const key = spatialItemKey(item)
      const ar = clampAspectRatio(item.cover_width, item.cover_height, ratios[key])
      const hScale = 1 - effJitter + hashUnit(key) * (2 * effJitter)
      ars[idx] = ar
      hScales[idx] = hScale

      let fitY = paddingTop
      let fitH = minCardHeight
      let fitW = minCardWidth

      if (r === 0) {
        fitH = resolveCardHeight(
          0,
          laneCount,
          explicitRows,
          fitY,
          contentBottom,
          idealH,
          hScale,
          effJitter,
          gapY,
          minCardHeight,
        )
        fitW = Math.max(minCardWidth, Math.round(fitH * ar))
        chosenLane = 0
        chosenIdx = idx
        chosenY = fitY
        chosenH = fitH
        chosenW = fitW
        break
      }

      let estW = Math.max(minCardWidth, Math.round(idealH * ar))
      for (let pass = 0; pass < MAX_PLACEMENT_PASSES; pass++) {
        const ceiling = maxUpperLaneBottomPtr(
          r,
          x,
          x + estW,
          upperPtrs,
          laneCount,
          lanes,
          paddingTop,
          gapY,
        )
        fitY = ceiling + gapY
        fitH = resolveCardHeight(
          r,
          laneCount,
          explicitRows,
          fitY,
          contentBottom,
          idealH,
          hScale,
          effJitter,
          gapY,
          minCardHeight,
        )
        fitW = Math.max(minCardWidth, Math.round(fitH * ar))
        if (fitW <= estW) break
        estW = fitW
      }

      // 若某个上方行尚未封口且未覆盖 [x, x + fitW]，先推进最靠左的阻碍行
      let blocker = -1
      for (let u = 0; u < r; u++) {
        const upperClosed = nextIdx >= count && pending[u] === -1
        if (upperClosed) continue
        if (cursorX[u] < x + fitW) {
          if (blocker === -1 || cursorX[u] < cursorX[blocker]) blocker = u
        }
      }

      if (blocker === -1) {
        chosenLane = r
        chosenIdx = idx
        chosenY = fitY
        chosenH = fitH
        chosenW = fitW
        break
      }
      r = blocker
    }

    if (chosenIdx === -1) break
    pending[chosenLane] = -1
    const item = items[chosenIdx]
    const key = spatialItemKey(item)
    const x = cursorX[chosenLane]
    const card: InterlockedCardOutput = {
      item,
      key,
      index: chosenIdx,
      lane: chosenLane,
      x,
      y: chosenY,
      width: chosenW,
      height: chosenH,
    }
    cards[chosenIdx] = card
    lanes[chosenLane].push(card)
    itemXByIndex[chosenIdx] = x
    itemWidthByIndex[chosenIdx] = chosenW
    cursorX[chosenLane] = x + chosenW + gapX
    placedCount++
  }

  // 常数级尾段平衡：拉平最后几张卡片造成的楼梯与极小样本空行
  rebalanceTail({
    lanes,
    laneCount,
    explicitRows,
    contentBottom,
    idealH,
    effJitter,
    gapX,
    gapY,
    paddingTop,
    paddingLeft,
    minCardHeight,
    minCardWidth,
    ars,
    hScales,
    itemXByIndex,
    itemWidthByIndex,
  })

  let maxUsedCursor = paddingLeft
  let maxBottom = paddingTop
  for (let r = 0; r < laneCount; r++) {
    const lane = lanes[r]
    if (lane.length === 0) continue
    const last = lane[lane.length - 1]
    const endCursor = last.x + last.width + gapX
    if (endCursor > maxUsedCursor) maxUsedCursor = endCursor
    for (let k = 0; k < lane.length; k++) {
      const bottom = lane[k].y + lane[k].height
      if (bottom > maxBottom) maxBottom = bottom
    }
  }

  const totalWidth = Math.max(0, maxUsedCursor - gapX + paddingRight)
  const contentHeight = explicitRows
    ? Math.max(paddingTop + availableHeight + paddingBottom, maxBottom + paddingBottom)
    : maxBottom + paddingBottom

  return { cards, lanes, itemXByIndex, itemWidthByIndex, totalWidth, contentHeight, laneCount }
}
