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

export interface IntraClusterLayoutResult {
  tiles: ClusterTileBox[]
  mediaWidth: number
  mediaHeight: number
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
export function formatClusterFolderName(
  rawName: string | null | undefined,
  fallback?: string | null,
): string {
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

export function resolvePreviewAspect(
  width?: number | null,
  height?: number | null,
  isVideo = false,
): number {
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

function rectsOverlapWithGap(
  x: number,
  y: number,
  w: number,
  h: number,
  placed: ReadonlyArray<ClusterTileBox>,
  gap: number,
): boolean {
  const right = x + w
  const bottom = y + h
  for (let i = 0; i < placed.length; i++) {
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

function measureRectContact(
  x: number,
  y: number,
  w: number,
  h: number,
  placed: ReadonlyArray<ClusterTileBox>,
  gap: number,
): { contactLength: number; sidesTouched: number } {
  const right = x + w
  const bottom = y + h
  let contactLength = 0
  let sidesMask = 0
  for (let i = 0; i < placed.length; i++) {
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
    const others = rects.filter((_, j) => j !== idx)
    const rcx = rect.x + rect.width / 2
    const rcy = rect.y + rect.height / 2
    let bestX = rect.x
    let bestY = rect.y
    let bestDist = Math.hypot(rcx - cx, rcy - cy)
    let bestContact = measureRectContact(rect.x, rect.y, rect.width, rect.height, others, gap).contactLength

    const tryShift = (nx: number, ny: number) => {
      if ((nx === rect.x && ny === rect.y) || rectsOverlapWithGap(nx, ny, rect.width, rect.height, others, gap)) return
      const contact = measureRectContact(nx, ny, rect.width, rect.height, others, gap).contactLength
      if (contact <= 0) return
      const dist = Math.hypot(nx + rect.width / 2 - cx, ny + rect.height / 2 - cy)
      if (dist + 0.5 < bestDist && contact >= bestContact * 0.92) {
        bestX = nx; bestY = ny; bestDist = dist; bestContact = contact
      }
    }

    if (Math.abs(rcx - cx) > 1) {
      const moveLeft = rcx > cx
      let tx = Math.round(cx - rect.width / 2)
      for (const o of others) {
        if (overlapLen(rect.y, rect.y + rect.height, o.y - gap + 1, o.y + o.height + gap - 1) <= 0) continue
        const stop = moveLeft ? o.x + o.width + gap : o.x - gap - rect.width
        if (moveLeft ? (stop <= rect.x && stop > tx) : (stop >= rect.x && stop < tx)) tx = stop
      }
      if (moveLeft ? tx < rect.x : tx > rect.x) tryShift(tx, rect.y)
    }

    if (Math.abs(rcy - cy) > 1) {
      const moveUp = rcy > cy
      let ty = Math.round(cy - rect.height / 2)
      for (const o of others) {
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

/** 簇内有机紧贴排版（1~N 张不同宽高比预览图拼成自然轮廓群落，严格零重叠且确定性稳定） */
export function buildIntraClusterLayout(
  previews: ReadonlyArray<ClusterPreviewInput>,
  options: { seedKey?: string; intraGap?: number; maxClusterWidth?: number; maxPreviews?: number; zoom?: number } = {},
): IntraClusterLayoutResult {
  const safeZoom = typeof options.zoom === 'number' && Number.isFinite(options.zoom)
    ? clampNumber(options.zoom, 0.6, 1.8)
    : 1.0
  const intraGap = Math.max(0, Math.round(options.intraGap ?? DEFAULT_CLUSTER_INTRA_GAP * safeZoom))
  const maxPreviews = Math.max(1, Math.min(12, Math.round(options.maxPreviews ?? DEFAULT_CLUSTER_MAX_PREVIEWS)))
  const maxClusterWidth = Math.max(100, Math.round(options.maxClusterWidth ?? 360 * safeZoom))
  const list = previews.slice(0, maxPreviews)

  if (list.length === 0) {
    return {
      tiles: [],
      mediaWidth: Math.min(Math.round(EMPTY_CLUSTER_WIDTH * safeZoom), maxClusterWidth),
      mediaHeight: Math.round(EMPTY_CLUSTER_HEIGHT * safeZoom),
    }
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
    if (w > maxClusterWidth) { w = maxClusterWidth; h = Math.max(Math.round(72 * safeZoom), Math.round(w / aspect)) }
    w = clampNumber(w, Math.min(minW, maxW), maxW)
    h = clampNumber(h, minH, maxH)
    return {
      tiles: [{ previewIndex: 0, id: list[0].id, source: list[0].source, x: 0, y: 0, width: w, height: h, aspect: w / Math.max(1, h), isVideo: Boolean(list[0].isVideo) }],
      mediaWidth: w,
      mediaHeight: h,
    }
  }

  if (list.length === 2) {
    const [a0, a1] = aspects
    if (a0 >= 1.38 && a1 >= 1.38) {
      const colMin = Math.min(maxClusterWidth, Math.round(132 * safeZoom))
      const colW = clampNumber(Math.round(Math.min(230 * safeZoom, maxClusterWidth)), colMin, maxClusterWidth)
      const hMin = Math.max(42, Math.round(74 * safeZoom))
      const hMax = Math.round(152 * safeZoom)
      const h0 = clampNumber(Math.round(colW / a0), hMin, hMax)
      const h1 = clampNumber(Math.round(colW / a1), hMin, hMax)
      return {
        tiles: [
          { previewIndex: 0, id: list[0].id, source: list[0].source, x: 0, y: 0, width: colW, height: h0, aspect: colW / h0, isVideo: Boolean(list[0].isVideo) },
          { previewIndex: 1, id: list[1].id, source: list[1].source, x: 0, y: h0 + intraGap, width: colW, height: h1, aspect: colW / h1, isVideo: Boolean(list[1].isVideo) },
        ],
        mediaWidth: colW,
        mediaHeight: h0 + intraGap + h1,
      }
    }
    const baseH = Math.round(136 * safeZoom)
    const wMin = Math.max(44, Math.round(76 * safeZoom))
    const wMax = Math.round(196 * safeZoom)
    let w0 = clampNumber(Math.round(baseH * a0), wMin, wMax)
    let w1 = clampNumber(Math.round(baseH * a1), wMin, wMax)
    let h = baseH
    if (w0 + intraGap + w1 > maxClusterWidth) {
      const s = (maxClusterWidth - intraGap) / Math.max(1, w0 + w1)
      const shrinkMinW = Math.max(24, Math.round(54 * safeZoom))
      w0 = Math.max(shrinkMinW, Math.floor(w0 * s))
      w1 = Math.max(shrinkMinW, Math.floor(w1 * s))
      h = Math.max(Math.max(32, Math.round(68 * safeZoom)), Math.round(baseH * s))
    }
    return {
      tiles: [
        { previewIndex: 0, id: list[0].id, source: list[0].source, x: 0, y: 0, width: w0, height: h, aspect: w0 / h, isVideo: Boolean(list[0].isVideo) },
        { previewIndex: 1, id: list[1].id, source: list[1].source, x: w0 + intraGap, y: 0, width: w1, height: h, aspect: w1 / h, isVideo: Boolean(list[1].isVideo) },
      ],
      mediaWidth: w0 + intraGap + w1,
      mediaHeight: h,
    }
  }

  const seed = hashClusterKey(options.seedKey || `${list[0].source}:${list[0].id}`)
  const count = list.length
  const avgAspect = aspects.reduce((sum, a) => sum + a, 0) / count
  const targetAspect = clampNumber(0.96 + avgAspect * 0.24 + ((seed % 7) - 3) * 0.04, 0.92, 1.56)
  const baseUnitArea = (count <= 3 ? 13600 : count <= 4 ? 11800 : count <= 6 ? 10400 : 9000) * safeZoom * safeZoom
  const minDim = Math.max(28, Math.round(62 * safeZoom))

  const placed: ClusterTileBox[] = []
  for (let i = 0; i < count; i++) {
    const aspect = aspects[i]
    const subHash = ((seed >>> ((i * 5) % 24)) ^ (i * 2654435761)) >>> 0
    const weight = i === 0 ? 1.18 : i === 1 ? 1.02 : 0.84 + ((subHash % 100) / 100) * 0.2
    const w = Math.max(minDim, Math.round(Math.sqrt(Math.max(minDim * minDim, baseUnitArea * weight) * aspect)))
    const h = Math.max(minDim, Math.round(w / aspect))

    if (i === 0) {
      placed.push({ previewIndex: 0, id: list[0].id, source: list[0].source, x: -Math.round(w / 2), y: -Math.round(h / 2), width: w, height: h, aspect: w / Math.max(1, h), isVideo: Boolean(list[0].isVideo) })
      continue
    }

    const cur = measureRectsBounds(placed)
    const curArea = Math.max(1, cur.width * cur.height)
    const cx = (cur.minX + cur.maxX) / 2
    const cy = (cur.minY + cur.maxY) / 2
    const seen = new Set<string>()
    const candidates: Array<{ x: number; y: number }> = []
    const pushCand = (px: number, py: number) => {
      const ix = Math.round(px)
      const iy = Math.round(py)
      const k = `${ix},${iy}`
      if (!seen.has(k)) { seen.add(k); candidates.push({ x: ix, y: iy }) }
    }

    for (const p of placed) {
      const rx = p.x + p.width + intraGap
      const lx = p.x - intraGap - w
      const by = p.y + p.height + intraGap
      const ay = p.y - intraGap - h
      pushCand(rx, p.y); pushCand(rx, p.y + p.height - h); pushCand(rx, p.y + (p.height - h) / 2)
      pushCand(lx, p.y); pushCand(lx, p.y + p.height - h); pushCand(lx, p.y + (p.height - h) / 2)
      pushCand(p.x, by); pushCand(p.x + p.width - w, by); pushCand(p.x + (p.width - w) / 2, by)
      pushCand(p.x, ay); pushCand(p.x + p.width - w, ay); pushCand(p.x + (p.width - w) / 2, ay)
    }

    let bestX = Math.round(cx - w / 2)
    let bestY = cur.maxY + intraGap
    let bestScore = Number.POSITIVE_INFINITY
    const selfArea = Math.max(1, w * h)
    const perimeter = Math.max(1, 2 * (w + h))
    const radX = Math.max(1, cur.width / 2 + w / 2)
    const radY = Math.max(1, cur.height / 2 + h / 2)

    for (const cand of candidates) {
      if (rectsOverlapWithGap(cand.x, cand.y, w, h, placed, intraGap)) continue
      const { contactLength, sidesTouched } = measureRectContact(cand.x, cand.y, w, h, placed, intraGap)
      if (contactLength <= 0) continue
      const nextW = Math.max(1, Math.max(cur.maxX, cand.x + w) - Math.min(cur.minX, cand.x))
      const nextH = Math.max(1, Math.max(cur.maxY, cand.y + h) - Math.min(cur.minY, cand.y))
      const expandRatio = (nextW * nextH - curArea) / selfArea
      const distNorm = Math.hypot((cand.x + w / 2 - cx) / (radX * Math.sqrt(targetAspect)), ((cand.y + h / 2 - cy) / radY) * Math.sqrt(targetAspect))
      const aspectPenalty = Math.abs(Math.log(nextW / nextH / targetAspect))
      const overflowPenalty = nextW > maxClusterWidth ? ((nextW - maxClusterWidth) * 0.04) / safeZoom : 0
      const score = expandRatio * 1.55 + distNorm * 0.72 + aspectPenalty * 1.35 + overflowPenalty - (contactLength / perimeter) * 2.65 - Math.min(sidesTouched, 3) * 0.48
      if (score < bestScore) { bestScore = score; bestX = cand.x; bestY = cand.y }
    }

    placed.push({ previewIndex: i, id: list[i].id, source: list[i].source, x: bestX, y: bestY, width: w, height: h, aspect: w / Math.max(1, h), isVideo: Boolean(list[i].isVideo) })
  }

  compactIntraCluster(placed, intraGap)
  const bounds = measureRectsBounds(placed)
  const scale = bounds.width > maxClusterWidth ? maxClusterWidth / bounds.width : 1
  const minTileDim = Math.max(20, Math.round(28 * safeZoom))
  const tiles: ClusterTileBox[] = placed.map((r) => {
    const nw = Math.max(minTileDim, Math.floor(r.width * scale))
    const nh = Math.max(minTileDim, Math.floor(r.height * scale))
    return {
      previewIndex: r.previewIndex,
      id: r.id,
      source: r.source,
      x: Math.round((r.x - bounds.minX) * scale),
      y: Math.round((r.y - bounds.minY) * scale),
      width: nw,
      height: nh,
      aspect: nw / Math.max(1, nh),
      isVideo: r.isVideo,
    }
  })

  const finalBounds = measureRectsBounds(tiles)
  return { tiles, mediaWidth: Math.max(1, finalBounds.maxX), mediaHeight: Math.max(1, finalBounds.maxY) }
}
