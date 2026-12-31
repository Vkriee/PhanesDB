// @role: 沉浸空间单个文件夹聚簇内多图有机紧贴拼接与名称截断纯函数

export interface ClusterPreviewInput {
  id: number | string
  source: string
  width?: number | null
  height?: number | null
  isVideo?: boolean
  mediaCount?: number
  workId?: string
}

export interface ClusterTileBox {
  previewIndex: number
  id: number | string
  source: string
  x: number
  y: number
  width: number
  height: number
  aspect: number
  isVideo: boolean
}

export type ClusterShapeVariant = 'natural' | 'tall' | 'wide'

export interface IntraClusterLayoutResult {
  tiles: ClusterTileBox[]
  mediaWidth: number
  mediaHeight: number
  titleOffsetX: number
  titleAnchorSpan: number
}

export const DEFAULT_CLUSTER_INTRA_GAP = 4
export const DEFAULT_CLUSTER_MAX_PREVIEWS = 6

const MIN_PREVIEW_ASPECT = 0.56
const MAX_PREVIEW_ASPECT = 1.88
const EMPTY_CLUSTER_WIDTH = 168
const EMPTY_CLUSTER_HEIGHT = 114

export function clampNumber(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value))
}

/** 稳定 FNV-1a 32-bit 字符串哈希，确保排版 100% 确定性 */
export function hashClusterKey(key: string): number {
  let h = 2166136261 >>> 0
  for (let i = 0; i < key.length; i++) {
    h ^= key.charCodeAt(i)
    h = Math.imul(h, 16777619) >>> 0
  }
  return h >>> 0
}

/**
 * 截断文件夹名称中的括号后缀：
 * - 遇到首个半角 `(` 或全角 `（` 即截断其及之后全部内容并修剪空白；
 * - 若名称以括号开头（如 `"(only)"`），去括号后回退安全文本，避免空串；
 * - 仍为空时回退至处理后的 `fallback` 或 `'未命名'`。
 */
export function formatClusterFolderName(rawName: string | null | undefined, fallback?: string | null): string {
  const cleanCandidate = (input: string | null | undefined): string => {
    const trimmed = String(input ?? '').trim()
    if (!trimmed) return ''
    const parenIdx = trimmed.search(/[(\uFF08]/)
    if (parenIdx > 0) {
      const prefix = trimmed.slice(0, parenIdx).trim()
      if (prefix) return prefix
    }
    if (parenIdx === 0) {
      const stripped = trimmed.replace(/[()\uFF08\uFF09]/g, '').trim()
      return stripped || ''
    }
    return trimmed
  }
  return cleanCandidate(rawName) || cleanCandidate(fallback) || '未命名'
}

export function resolvePreviewAspect(width?: number | null, height?: number | null, isVideo = false): number {
  const w = Number(width || 0)
  const h = Number(height || 0)
  if (Number.isFinite(w) && Number.isFinite(h) && w > 0 && h > 0) {
    return clampNumber(w / h, MIN_PREVIEW_ASPECT, MAX_PREVIEW_ASPECT)
  }
  return isVideo ? 1.33 : 1.0
}

function overlapLen(a0: number, a1: number, b0: number, b1: number): number {
  const start = a0 > b0 ? a0 : b0
  const end = a1 < b1 ? a1 : b1
  return end > start ? end - start : 0
}

function rectsOverlapWithGap(x: number, y: number, w: number, h: number, placed: ReadonlyArray<ClusterTileBox>,
  gap: number, skipIdx = -1): boolean {
  const right = x + w
  const bottom = y + h
  for (let i = 0; i < placed.length; i++) {
    if (i === skipIdx) continue
    const p = placed[i]
    const sepX = right + gap <= p.x || p.x + p.width + gap <= x
    const sepY = bottom + gap <= p.y || p.y + p.height + gap <= y
    if (!sepX && !sepY) return true
  }
  return false
}

function measureRectsBounds(rects: ReadonlyArray<ClusterTileBox>) {
  if (rects.length === 0) return { minX: 0, minY: 0, maxX: 0, maxY: 0, width: 0, height: 0 }
  let minX = rects[0].x
  let minY = rects[0].y
  let maxX = rects[0].x + rects[0].width
  let maxY = rects[0].y + rects[0].height
  for (let i = 1; i < rects.length; i++) {
    const r = rects[i]
    if (r.x < minX) minX = r.x
    if (r.y < minY) minY = r.y
    if (r.x + r.width > maxX) maxX = r.x + r.width
    if (r.y + r.height > maxY) maxY = r.y + r.height
  }
  return { minX, minY, maxX, maxY, width: maxX - minX, height: maxY - minY }
}

function measureRectContact(x: number, y: number, w: number, h: number, placed: ReadonlyArray<ClusterTileBox>,
  gap: number, skipIdx = -1): { contactLength: number; sidesTouched: number } {
  const right = x + w
  const bottom = y + h
  let contactLength = 0
  let sidesMask = 0
  for (let i = 0; i < placed.length; i++) {
    if (i === skipIdx) continue
    const p = placed[i]
    const pRight = p.x + p.width
    const pBottom = p.y + p.height
    if (Math.abs(x - (pRight + gap)) <= 1) {
      const len = overlapLen(y, bottom, p.y, pBottom)
      if (len > 0) { contactLength += len; sidesMask |= 1 }
    } else if (Math.abs(p.x - (right + gap)) <= 1) {
      const len = overlapLen(y, bottom, p.y, pBottom)
      if (len > 0) { contactLength += len; sidesMask |= 2 }
    }
    if (Math.abs(y - (pBottom + gap)) <= 1) {
      const len = overlapLen(x, right, p.x, pRight)
      if (len > 0) { contactLength += len; sidesMask |= 4 }
    } else if (Math.abs(p.y - (bottom + gap)) <= 1) {
      const len = overlapLen(x, right, p.x, pRight)
      if (len > 0) { contactLength += len; sidesMask |= 8 }
    }
  }
  const sidesTouched = ((sidesMask & 1) ? 1 : 0) + ((sidesMask & 2) ? 1 : 0) + ((sidesMask & 4) ? 1 : 0) + ((sidesMask & 8) ? 1 : 0)
  return { contactLength, sidesTouched }
}

function compactIntraCluster(rects: ClusterTileBox[], gap: number): void {
  if (rects.length < 3) return
  const bounds = measureRectsBounds(rects)
  const cx = (bounds.minX + bounds.maxX) / 2
  const cy = (bounds.minY + bounds.maxY) / 2
  const order = rects
    .map((r, idx) => ({ idx, dist: Math.hypot(r.x + r.width / 2 - cx, r.y + r.height / 2 - cy) }))
    .sort((a, b) => b.dist - a.dist)

  for (const { idx } of order) {
    const rect = rects[idx]
    const rcx = rect.x + rect.width / 2
    const rcy = rect.y + rect.height / 2
    let bestX = rect.x
    let bestY = rect.y
    let bestDist = Math.hypot(rcx - cx, rcy - cy)
    let bestContact = measureRectContact(rect.x, rect.y, rect.width, rect.height, rects, gap, idx).contactLength

    const tryShift = (nx: number, ny: number) => {
      if ((nx === rect.x && ny === rect.y) || rectsOverlapWithGap(nx, ny, rect.width, rect.height, rects, gap, idx)) return
      const contact = measureRectContact(nx, ny, rect.width, rect.height, rects, gap, idx).contactLength
      if (contact <= 0) return
      const dist = Math.hypot(nx + rect.width / 2 - cx, ny + rect.height / 2 - cy)
      if (dist + 0.5 < bestDist && contact >= bestContact * 0.92) {
        bestX = nx; bestY = ny; bestDist = dist; bestContact = contact
      }
    }

    if (Math.abs(rcx - cx) > 1) {
      const moveLeft = rcx > cx
      let tx = Math.round(cx - rect.width / 2)
      for (let oi = 0; oi < rects.length; oi++) {
        if (oi === idx) continue
        const o = rects[oi]
        if (overlapLen(rect.y, rect.y + rect.height, o.y - gap + 1, o.y + o.height + gap - 1) <= 0) continue
        const stop = moveLeft ? o.x + o.width + gap : o.x - gap - rect.width
        if (moveLeft ? (stop <= rect.x && stop > tx) : (stop >= rect.x && stop < tx)) tx = stop
      }
      if (moveLeft ? tx < rect.x : tx > rect.x) tryShift(tx, rect.y)
    }

    if (Math.abs(rcy - cy) > 1) {
      const moveUp = rcy > cy
      let ty = Math.round(cy - rect.height / 2)
      for (let oi = 0; oi < rects.length; oi++) {
        if (oi === idx) continue
        const o = rects[oi]
        if (overlapLen(rect.x, rect.x + rect.width, o.x - gap + 1, o.x + o.width + gap - 1) <= 0) continue
        const stop = moveUp ? o.y + o.height + gap : o.y - gap - rect.height
        if (moveUp ? (stop <= rect.y && stop > ty) : (stop >= rect.y && stop < ty)) ty = stop
      }
      if (moveUp ? ty < rect.y : ty > rect.y) tryShift(rect.x, ty)
    }

    rect.x = bestX
    rect.y = bestY
  }
}

function computeTitleAnchor(tiles: ReadonlyArray<ClusterTileBox>, mediaWidth: number,
  safeZoom: number): { titleOffsetX: number; titleAnchorSpan: number } {
  if (tiles.length === 0) {
    return { titleOffsetX: 0, titleAnchorSpan: mediaWidth }
  }
  let minY = tiles[0].y
  for (let i = 1; i < tiles.length; i++) {
    if (tiles[i].y < minY) minY = tiles[i].y
  }
  const topBandY = minY + Math.min(8, Math.max(4, Math.round(6 * safeZoom)))
  const topTiles = tiles.filter((t) => t.y <= topBandY)
  let minTopX = topTiles[0].x
  let maxTopRight = topTiles[0].x + topTiles[0].width
  for (let i = 1; i < topTiles.length; i++) {
    const t = topTiles[i]
    if (t.x < minTopX) minTopX = t.x
    const r = t.x + t.width
    if (r > maxTopRight) maxTopRight = r
  }
  return { titleOffsetX: minTopX, titleAnchorSpan: Math.max(1, maxTopRight - minTopX) }
}

function finalizeIntraResult(tiles: ClusterTileBox[], mediaWidth: number, mediaHeight: number,
  safeZoom: number): IntraClusterLayoutResult {
  return { tiles, mediaWidth, mediaHeight, ...computeTitleAnchor(tiles, mediaWidth, safeZoom) }
}

const _intraSeen = new Set<number>()
const _intraCandXs: number[] = []
const _intraCandYs: number[] = []

/** 簇内有机紧贴排版（1~N 张不同宽高比预览图拼成自然轮廓群落，严格零重叠且确定性稳定） */
export function buildIntraClusterLayout(previews: ReadonlyArray<ClusterPreviewInput>,
  options: { seedKey?: string; intraGap?: number; maxClusterWidth?: number; maxPreviews?: number; zoom?: number;
    shapeVariant?: ClusterShapeVariant } = {}): IntraClusterLayoutResult {
  const safeZoom = typeof options.zoom === 'number' && Number.isFinite(options.zoom)
    ? clampNumber(options.zoom, 0.6, 1.8)
    : 1.0
  const intraGap = Math.max(0, Math.round(options.intraGap ?? DEFAULT_CLUSTER_INTRA_GAP * safeZoom))
  const maxPreviews = Math.max(1, Math.min(12, Math.round(options.maxPreviews ?? DEFAULT_CLUSTER_MAX_PREVIEWS)))
  const maxClusterWidth = Math.max(100, Math.round(options.maxClusterWidth ?? 360 * safeZoom))
  const shapeVariant: ClusterShapeVariant = options.shapeVariant === 'tall' || options.shapeVariant === 'wide'
    ? options.shapeVariant
    : 'natural'
  const list = previews.slice(0, maxPreviews)

  if (list.length === 0) {
    return finalizeIntraResult([], Math.min(Math.round(EMPTY_CLUSTER_WIDTH * safeZoom), maxClusterWidth),
      Math.round(EMPTY_CLUSTER_HEIGHT * safeZoom), safeZoom)
  }

  const aspects = list.map((p) => resolvePreviewAspect(p.width, p.height, Boolean(p.isVideo)))

  if (list.length === 1) {
    const aspect = aspects[0]
    let w = Math.round(Math.sqrt(166 * 134 * aspect) * safeZoom)
    let h = Math.round(w / aspect)
    const minW = Math.max(52, Math.round(88 * safeZoom))
    const maxW = Math.min(Math.round(240 * safeZoom), maxClusterWidth)
    const minH = Math.max(48, Math.round(80 * safeZoom))
    const maxH = Math.round(224 * safeZoom)
    if (w > maxClusterWidth) { w = maxClusterWidth; h = Math.max(24, Math.round(w / aspect)) }
    w = clampNumber(w, Math.min(minW, maxW), maxW)
    h = clampNumber(h, Math.min(minH, Math.max(24, Math.round(w / aspect))), maxH)
    return finalizeIntraResult(
      [{ previewIndex: 0, id: list[0].id, source: list[0].source, x: 0, y: 0, width: w, height: h, aspect: w / Math.max(1, h), isVideo: Boolean(list[0].isVideo) }],
      w, h, safeZoom)
  }

  if (list.length === 2) {
    const [a0, a1] = aspects
    const baseH = Math.round(136 * safeZoom)
    const wMin = Math.max(44, Math.round(76 * safeZoom))
    const wMax = Math.round(196 * safeZoom)
    let w0 = clampNumber(Math.round(baseH * a0), wMin, wMax)
    let w1 = clampNumber(Math.round(baseH * a1), wMin, wMax)
    const bothWide = a0 >= 1.38 && a1 >= 1.38
    if (bothWide || (shapeVariant === 'tall' && w0 + intraGap + w1 > maxClusterWidth * 0.68)) {
      const colCap = bothWide ? maxClusterWidth : Math.min(maxClusterWidth, Math.max(wMin, Math.round(maxClusterWidth * 0.68)))
      const colMin = Math.min(colCap, Math.round(132 * safeZoom))
      const colW = clampNumber(Math.round(Math.min(230 * safeZoom, colCap)), colMin, colCap)
      const hMin = Math.max(42, Math.round(74 * safeZoom))
      const hMax = Math.round((bothWide ? 152 : 224) * safeZoom)
      const h0 = clampNumber(Math.round(colW / a0), hMin, hMax)
      const h1 = clampNumber(Math.round(colW / a1), hMin, hMax)
      return finalizeIntraResult(
        [{ previewIndex: 0, id: list[0].id, source: list[0].source, x: 0, y: 0, width: colW, height: h0, aspect: colW / h0, isVideo: Boolean(list[0].isVideo) }, { previewIndex: 1, id: list[1].id, source: list[1].source, x: 0, y: h0 + intraGap, width: colW, height: h1, aspect: colW / h1, isVideo: Boolean(list[1].isVideo) }],
        colW, h0 + intraGap + h1, safeZoom)
    }
    let h = baseH
    let effGap = intraGap
    if (w0 + effGap + w1 > maxClusterWidth) {
      effGap = Math.min(intraGap, Math.max(0, maxClusterWidth - 2))
      const availW = Math.max(2, maxClusterWidth - effGap)
      const s = availW / Math.max(1, w0 + w1)
      w0 = Math.max(1, Math.floor(w0 * s))
      w1 = Math.max(1, Math.min(availW - w0, Math.floor(w1 * s)))
      if (w0 + w1 > availW) w0 = Math.max(1, availW - w1)
      h = Math.max(24, Math.round(baseH * s))
    }
    return finalizeIntraResult(
      [{ previewIndex: 0, id: list[0].id, source: list[0].source, x: 0, y: 0, width: w0, height: h, aspect: w0 / h, isVideo: Boolean(list[0].isVideo) }, { previewIndex: 1, id: list[1].id, source: list[1].source, x: w0 + effGap, y: 0, width: w1, height: h, aspect: w1 / h, isVideo: Boolean(list[1].isVideo) }],
      w0 + effGap + w1, h, safeZoom)
  }

  const seed = hashClusterKey(options.seedKey || `${list[0].source}:${list[0].id}`)
  const count = list.length
  const avgAspect = aspects.reduce((sum, a) => sum + a, 0) / count
  const targetAspect = shapeVariant === 'tall'
    ? clampNumber(0.62 + avgAspect * 0.14 + ((seed % 5) - 2) * 0.03, 0.56, 0.86)
    : shapeVariant === 'wide'
      ? clampNumber(1.26 + avgAspect * 0.22 + ((seed % 5) - 2) * 0.04, 1.20, 1.68)
      : clampNumber(0.82 + avgAspect * 0.20 + (((seed >>> 3) % 9) - 4) * 0.075, 0.72, 1.48)
  const effectiveMaxW = shapeVariant === 'tall'
    ? Math.min(maxClusterWidth, Math.round(maxClusterWidth * 0.72))
    : maxClusterWidth
  const nominalEffectiveW = (shapeVariant === 'tall' ? 280 : 360) * safeZoom
  const widthFitRatio = Math.min(1, effectiveMaxW / Math.max(1, nominalEffectiveW))
  const effectiveZoom = safeZoom * widthFitRatio
  const penaltyZoom = Math.max(0.25, effectiveZoom)
  const minAspectFloor = shapeVariant === 'tall' ? 0.48 : shapeVariant === 'wide' ? 0.90 : 0.52
  const baseUnitArea = (count <= 3 ? 13600 : count <= 4 ? 11800 : count <= 6 ? 10400 : 9000) * effectiveZoom * effectiveZoom
  const hScale = shapeVariant === 'wide' ? 0.94 : 0.78
  const areaHeightCap = Math.round(Math.sqrt((count * baseUnitArea) / 0.76 / minAspectFloor))
  const effectiveMaxH = Math.min(Math.round(effectiveMaxW / Math.max(minAspectFloor, targetAspect * hScale)), areaHeightCap)
  const minDim = Math.max(16, Math.round(62 * effectiveZoom))

  const placed: ClusterTileBox[] = []
  const sqrtTargetAspect = Math.sqrt(targetAspect)
  let placedArea = 0
  for (let i = 0; i < count; i++) {
    const aspect = aspects[i]
    const subHash = ((seed >>> ((i * 5) % 24)) ^ (i * 2654435761)) >>> 0
    const weight = i === 0 ? 1.24 : i === 1 ? 1.02 : 0.78 + ((subHash % 100) / 100) * 0.26
    const w = Math.max(minDim, Math.round(Math.sqrt(Math.max(minDim * minDim, baseUnitArea * weight) * aspect)))
    const h = Math.max(minDim, Math.round(w / aspect))

    if (i === 0) {
      placed.push({ previewIndex: 0, id: list[0].id, source: list[0].source, x: -Math.round(w / 2), y: -Math.round(h / 2), width: w, height: h, aspect: w / Math.max(1, h), isVideo: Boolean(list[0].isVideo) })
      placedArea = w * h
      continue
    }

    const cur = measureRectsBounds(placed)
    const curArea = Math.max(1, cur.width * cur.height)
    const cx = (cur.minX + cur.maxX) / 2
    const cy = (cur.minY + cur.maxY) / 2
    _intraSeen.clear()
    _intraCandXs.length = 0
    _intraCandYs.length = 0
    const pushCand = (px: number, py: number) => {
      const ix = Math.round(px)
      const iy = Math.round(py)
      const k = (ix + 16384) * 32768 + (iy + 16384)
      if (!_intraSeen.has(k)) { _intraSeen.add(k); _intraCandXs.push(ix); _intraCandYs.push(iy) }
    }
    const staggerFrac = ((subHash >>> 1) & 1) === 0 ? 1 / 3 : 2 / 3

    for (let pi = 0; pi < placed.length; pi++) {
      const p = placed[pi]
      const rx = p.x + p.width + intraGap
      const lx = p.x - intraGap - w
      const by = p.y + p.height + intraGap
      const ay = p.y - intraGap - h
      const staggerY = p.y + (p.height - h) * staggerFrac
      const staggerX = p.x + (p.width - w) * staggerFrac
      pushCand(rx, p.y); pushCand(rx, p.y + p.height - h); pushCand(rx, p.y + (p.height - h) / 2); pushCand(rx, staggerY)
      pushCand(lx, p.y); pushCand(lx, p.y + p.height - h); pushCand(lx, p.y + (p.height - h) / 2); pushCand(lx, staggerY)
      pushCand(p.x, by); pushCand(p.x + p.width - w, by); pushCand(p.x + (p.width - w) / 2, by); pushCand(staggerX, by)
      pushCand(p.x, ay); pushCand(p.x + p.width - w, ay); pushCand(p.x + (p.width - w) / 2, ay); pushCand(staggerX, ay)
    }

    let bestX = Math.round(cx - w / 2)
    let bestY = cur.maxY + intraGap
    let bestScore = Number.POSITIVE_INFINITY
    const selfArea = Math.max(1, w * h)
    const perimeter = Math.max(1, 2 * (w + h))
    const radX = Math.max(1, (cur.width / 2 + w / 2) * sqrtTargetAspect)
    const radY = Math.max(1, cur.height / 2 + h / 2)

    for (let ci = 0; ci < _intraCandXs.length; ci++) {
      const candX = _intraCandXs[ci]
      const candY = _intraCandYs[ci]
      if (rectsOverlapWithGap(candX, candY, w, h, placed, intraGap)) continue
      const { contactLength, sidesTouched } = measureRectContact(candX, candY, w, h, placed, intraGap)
      if (contactLength <= 0) continue
      const nextW = Math.max(1, Math.max(cur.maxX, candX + w) - Math.min(cur.minX, candX))
      const nextH = Math.max(1, Math.max(cur.maxY, candY + h) - Math.min(cur.minY, candY))
      const expandRatio = (nextW * nextH - curArea) / selfArea
      const distNorm = Math.hypot((candX + w / 2 - cx) / radX, ((candY + h / 2 - cy) / radY) * sqrtTargetAspect)
      const aspectErr = Math.abs(Math.log(nextW / nextH / targetAspect))
      const aspectPenalty = aspectErr * 1.9 + aspectErr * aspectErr * 2.4
      const overflowPenalty = nextW > effectiveMaxW ? 4.5 + ((nextW - effectiveMaxW) * 0.14) / penaltyZoom : 0
      const heightOverflowPenalty = nextH > effectiveMaxH ? 4.5 + ((nextH - effectiveMaxH) * 0.14) / penaltyZoom : 0
      const emptyRatio = Math.max(0, 1 - (placedArea + selfArea) / Math.max(1, nextW * nextH))
      const voidPenalty = emptyRatio * 3.2
      const score = expandRatio * 1.55 + distNorm * 0.72 + aspectPenalty + overflowPenalty + heightOverflowPenalty + voidPenalty - (contactLength / perimeter) * 1.85 - Math.min(sidesTouched, 3) * 0.42
      if (score < bestScore) { bestScore = score; bestX = candX; bestY = candY }
    }

    placed.push({ previewIndex: i, id: list[i].id, source: list[i].source, x: bestX, y: bestY, width: w, height: h, aspect: w / Math.max(1, h), isVideo: Boolean(list[i].isVideo) })
    placedArea += selfArea
  }

  compactIntraCluster(placed, intraGap)
  const bounds = measureRectsBounds(placed)
  const scale = bounds.width > maxClusterWidth ? maxClusterWidth / bounds.width : 1
  const tiles: ClusterTileBox[] = placed.map((r) => {
    const nx = scale < 1 ? Math.floor((r.x - bounds.minX) * scale) : r.x - bounds.minX
    const ny = scale < 1 ? Math.floor((r.y - bounds.minY) * scale) : r.y - bounds.minY
    const endX = scale < 1
      ? Math.min(maxClusterWidth, Math.floor((r.x + r.width - bounds.minX) * scale))
      : nx + r.width
    const endY = scale < 1 ? Math.floor((r.y + r.height - bounds.minY) * scale) : ny + r.height
    const nw = Math.max(1, endX - nx)
    const nh = Math.max(1, endY - ny)
    return { previewIndex: r.previewIndex, id: r.id, source: r.source, x: nx, y: ny, width: nw, height: nh,
      aspect: nw / Math.max(1, nh), isVideo: r.isVideo }
  })

  const finalBounds = measureRectsBounds(tiles)
  return finalizeIntraResult(tiles, Math.max(1, finalBounds.maxX), Math.max(1, finalBounds.maxY), safeZoom)
}
