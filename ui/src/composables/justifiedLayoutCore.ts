import type { WorkItem } from '../types'

export interface LayoutCell {
  item: WorkItem
  index: number
  width: number
}

export interface LayoutRow {
  rowIndex: number
  top: number
  height: number
  cells: LayoutCell[]
}

export const LAYOUT_GAP = 8

export interface IncrementalLayoutCache {
  w: number
  targetH: number
  ratiosRef: Record<string, number>
  listRef: WorkItem[]
  firstKey: string
  lastKey: string
  itemCount: number
  completeRows: LayoutRow[]
  completeCurTop: number
  completeItemCount: number
  rows: LayoutRow[]
  itemIndexToRow: number[]
  totalHeight: number
}

export function layoutItemKey(it: WorkItem): string {
  return `${it.source}:${it.id}:${it.media_index ?? 0}`
}

export function getEffectiveAspectRatio(it: WorkItem, ratios: Record<string, number>): number {
  const live = ratios[layoutItemKey(it)]
  if (live && live > 0) return live
  const cw = Number(it.cover_width) || 1000
  const ch = Math.max(1, Number(it.cover_height) || 1000)
  return cw / ch
}

export function computeJustifiedLayout(params: {
  W: number
  targetH: number
  list: WorkItem[]
  ratios: Record<string, number>
  reflowStart: number | null
  prev: IncrementalLayoutCache | null
}): {
  rows: LayoutRow[]
  totalHeight: number
  itemIndexToRow: number[]
  cache: IncrementalLayoutCache | null
} {
  const { W, targetH, list, ratios, reflowStart, prev } = params
  if (list.length === 0) {
    return { rows: [], totalHeight: 0, itemIndexToRow: [], cache: null }
  }

  const firstKey = layoutItemKey(list[0])
  const lastKey = layoutItemKey(list[list.length - 1])

  // O(1) 命中：原引用未变（如 favoriteSync 仅 triggerRef）
  if (
    prev &&
    prev.w === W &&
    prev.targetH === targetH &&
    prev.ratiosRef === ratios &&
    prev.listRef === list &&
    prev.itemCount === list.length &&
    prev.firstKey === firstKey &&
    prev.lastKey === lastKey
  ) {
    return { rows: prev.rows, totalHeight: prev.totalHeight, itemIndexToRow: prev.itemIndexToRow, cache: prev }
  }

  let rows: LayoutRow[] = []
  const itemIndexToRow: number[] = new Array(list.length)
  let curTop = 0
  let startIdx = 0

  if (prev && prev.w === W && prev.targetH === targetH && prev.firstKey === firstKey) {
    const canAppend =
      prev.ratiosRef === ratios &&
      list.length > prev.itemCount &&
      prev.itemCount > 0 &&
      layoutItemKey(list[prev.itemCount - 1]) === prev.lastKey
    const canPartialReflow =
      prev.ratiosRef !== ratios &&
      reflowStart !== null &&
      list.length === prev.itemCount &&
      lastKey === prev.lastKey

    if (canAppend) {
      rows = prev.completeRows.slice()
      curTop = prev.completeCurTop
      startIdx = prev.completeItemCount
      for (let k = 0; k < startIdx; k++) itemIndexToRow[k] = prev.itemIndexToRow[k]
    } else if (canPartialReflow) {
      const hitRow = prev.itemIndexToRow[reflowStart]
      const keepRows =
        typeof hitRow === 'number' && hitRow >= 0
          ? Math.min(hitRow, prev.completeRows.length)
          : 0
      if (keepRows > 0) {
        rows = prev.completeRows.slice(0, keepRows)
        const lastKept = rows[keepRows - 1]
        curTop = lastKept.top + lastKept.height + LAYOUT_GAP
        startIdx = lastKept.cells[lastKept.cells.length - 1].index + 1
        for (let k = 0; k < startIdx; k++) itemIndexToRow[k] = prev.itemIndexToRow[k]
      }
    }
  }

  let buf: Array<{ item: WorkItem; index: number; ar: number }> = []
  let arSum = 0

  for (let i = startIdx; i < list.length; i++) {
    const it = list[i]
    const rawAr = getEffectiveAspectRatio(it, ratios)
    const ar = Math.min(5.0, Math.max(0.18, Number.isFinite(rawAr) && rawAr > 0 ? rawAr : 1))
    buf.push({ item: it, index: i, ar })
    arSum += ar

    const naturalRowW = arSum * targetH + (buf.length - 1) * LAYOUT_GAP
    if (naturalRowW >= W * 0.92) {
      const availW = Math.max(120, W - (buf.length - 1) * LAYOUT_GAP)
      const rowH = Math.max(80, Math.round(availW / arSum))
      const rowIdx = rows.length
      let usedW = 0
      const cells: LayoutCell[] = buf.map((b, cIdx) => {
        itemIndexToRow[b.index] = rowIdx
        const w =
          cIdx === buf.length - 1
            ? Math.max(32, availW - usedW)
            : Math.max(32, Math.round(b.ar * rowH))
        usedW += w
        return { item: b.item, index: b.index, width: w }
      })
      rows.push({ rowIndex: rowIdx, top: curTop, height: rowH, cells })
      curTop += rowH + LAYOUT_GAP
      buf = []
      arSum = 0
    }
  }

  const completeRows = rows.slice()
  const completeCurTop = curTop
  const completeItemCount = list.length - buf.length

  if (buf.length > 0) {
    const availW = Math.max(120, W - (buf.length - 1) * LAYOUT_GAP)
    const idealH = availW / arSum
    const rowH = Math.max(80, Math.round(Math.min(targetH * 1.12, idealH)))
    const rowIdx = rows.length
    const cells: LayoutCell[] = buf.map((b) => {
      itemIndexToRow[b.index] = rowIdx
      return { item: b.item, index: b.index, width: Math.max(32, Math.round(b.ar * rowH)) }
    })
    rows.push({ rowIndex: rowIdx, top: curTop, height: rowH, cells })
    curTop += rowH + LAYOUT_GAP
  }

  const totalHeight = Math.max(0, curTop - LAYOUT_GAP)
  const cache: IncrementalLayoutCache = {
    w: W,
    targetH,
    ratiosRef: ratios,
    listRef: list,
    firstKey,
    lastKey,
    itemCount: list.length,
    completeRows,
    completeCurTop,
    completeItemCount,
    rows,
    itemIndexToRow,
    totalHeight,
  }

  return { rows, totalHeight, itemIndexToRow, cache }
}
