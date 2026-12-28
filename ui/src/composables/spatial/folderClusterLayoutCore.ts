// @role: 沉浸空间文件夹聚簇簇间留白错落排布与视口可见切片纯函数内核
import {
  buildIntraClusterLayout,
  clampNumber,
  DEFAULT_CLUSTER_INTRA_GAP,
  DEFAULT_CLUSTER_MAX_PREVIEWS,
  formatClusterFolderName,
  hashClusterKey,
  resolvePreviewAspect,
  type ClusterPreviewInput,
  type ClusterTileBox,
  type IntraClusterLayoutResult,
} from './folderClusterIntraPack.ts'
import {
  clampContinuousClusterZoom,
  computeNextClusterZoom,
  computeZoomAnchorScrollTop,
  DEFAULT_FOLDER_CLUSTER_ZOOM,
  FOLDER_CLUSTER_ZOOM_LIMITS,
  MAX_FOLDER_CLUSTER_ZOOM,
  MIN_FOLDER_CLUSTER_ZOOM,
  normalizeFolderClusterZoom,
} from './folderClusterZoom.ts'

export {
  buildIntraClusterLayout,
  clampContinuousClusterZoom,
  computeNextClusterZoom,
  computeZoomAnchorScrollTop,
  DEFAULT_CLUSTER_INTRA_GAP,
  DEFAULT_CLUSTER_MAX_PREVIEWS,
  DEFAULT_FOLDER_CLUSTER_ZOOM,
  FOLDER_CLUSTER_ZOOM_LIMITS,
  formatClusterFolderName,
  hashClusterKey,
  MAX_FOLDER_CLUSTER_ZOOM,
  MIN_FOLDER_CLUSTER_ZOOM,
  normalizeFolderClusterZoom,
  resolvePreviewAspect,
  type ClusterPreviewInput,
  type ClusterTileBox,
  type IntraClusterLayoutResult,
}

export interface FolderClusterInput {
  key: string
  creatorId: number
  source: string
  displayName: string
  handle?: string
  workCount?: number
  fullFolderPath?: string
  publishedAt?: number
  crawledAt?: number
  updatedAt?: number
  previews: ReadonlyArray<ClusterPreviewInput>
}

export interface PlacedFolderCluster {
  key: string
  creatorId: number
  source: string
  rawName: string
  label: string
  workCount: number
  fullFolderPath?: string
  publishedAt?: number
  crawledAt?: number
  updatedAt?: number
  x: number
  y: number
  width: number
  height: number
  headerHeight: number
  mediaOffsetY: number
  mediaWidth: number
  mediaHeight: number
  tiles: ClusterTileBox[]
}

export interface FolderClusterLayoutOptions {
  containerWidth: number
  zoom?: number
  intraGap?: number
  interGapX?: number
  interGapY?: number
  headerHeight?: number
  titleGap?: number
  outerPaddingX?: number
  outerPaddingTop?: number
  outerPaddingBottom?: number
  maxContentWidth?: number
  maxPreviewsPerCluster?: number
}

export interface FolderClusterLayoutResult {
  clusters: PlacedFolderCluster[]
  canvasWidth: number
  canvasHeight: number
  contentLeft: number
  contentWidth: number
  interGapX: number
  interGapY: number
  titleFontSize: number
  zoom: number
}

export const DEFAULT_CLUSTER_INTER_GAP_X = 50
export const DEFAULT_CLUSTER_INTER_GAP_Y = 56
export const DEFAULT_CLUSTER_HEADER_HEIGHT = 22
export const DEFAULT_CLUSTER_TITLE_GAP = 7

const MIN_CLUSTER_TITLE_WIDTH = 108

interface SkylineSeg {
  x: number
  width: number
  y: number
}

function querySkylineMaxY(segments: ReadonlyArray<SkylineSeg>, x: number, spanW: number): number {
  const xEnd = x + spanW
  let maxY = 0
  for (let i = 0; i < segments.length; i++) {
    const seg = segments[i]
    if (seg.x + seg.width <= x) continue
    if (seg.x >= xEnd) break
    if (seg.y > maxY) maxY = seg.y
  }
  return maxY
}

function updateSkyline(segments: SkylineSeg[], x: number, spanW: number, newY: number): SkylineSeg[] {
  const xEnd = x + spanW
  const next: SkylineSeg[] = []
  for (let i = 0; i < segments.length; i++) {
    const seg = segments[i]
    const segEnd = seg.x + seg.width
    if (segEnd <= x || seg.x >= xEnd) {
      next.push(seg)
      continue
    }
    if (seg.x < x) next.push({ x: seg.x, width: x - seg.x, y: seg.y })
    const ovStart = Math.max(seg.x, x)
    const ovEnd = Math.min(segEnd, xEnd)
    if (ovEnd > ovStart) next.push({ x: ovStart, width: ovEnd - ovStart, y: Math.max(seg.y, newY) })
    if (segEnd > xEnd) next.push({ x: xEnd, width: segEnd - xEnd, y: seg.y })
  }

  const merged: SkylineSeg[] = []
  for (const seg of next) {
    if (seg.width <= 0) continue
    const prev = merged[merged.length - 1]
    if (prev && prev.y === seg.y && prev.x + prev.width === seg.x) prev.width += seg.width
    else merged.push({ ...seg })
  }
  return merged
}

function normalizeRawZoomInput(raw: unknown): number {
  if (typeof raw !== 'number' || !Number.isFinite(raw)) return DEFAULT_FOLDER_CLUSTER_ZOOM
  return raw
}

/** 簇间留白错落排布（2D 对称间距 Skyline 装箱 + 自然外围留白 + 零重叠严格保障） */
export function layoutFolderClusters(
  folders: ReadonlyArray<FolderClusterInput>,
  options: FolderClusterLayoutOptions,
): FolderClusterLayoutResult {
  const safeContainerW = Math.max(320, Math.floor(options.containerWidth || 1280))
  const zoom = options.zoom === undefined
    ? DEFAULT_FOLDER_CLUSTER_ZOOM
    : clampContinuousClusterZoom(normalizeRawZoomInput(options.zoom))
  const intraGap = Math.max(0, Math.round(options.intraGap ?? DEFAULT_CLUSTER_INTRA_GAP * zoom))
  const interGapX = Math.max(16, Math.round(options.interGapX ?? DEFAULT_CLUSTER_INTER_GAP_X * zoom))
  const interGapY = Math.max(20, Math.round(options.interGapY ?? DEFAULT_CLUSTER_INTER_GAP_Y * zoom))
  const headerHeight = Math.max(
    16,
    Math.round(options.headerHeight ?? clampNumber(DEFAULT_CLUSTER_HEADER_HEIGHT * (0.85 + 0.15 * zoom), 18, 30)),
  )
  const titleGap = Math.max(
    2,
    Math.round(options.titleGap ?? clampNumber(DEFAULT_CLUSTER_TITLE_GAP * (0.8 + 0.2 * zoom), 5, 11)),
  )
  const titleFontSize = Math.round(clampNumber(12 * (0.82 + 0.18 * zoom), 10.5, 14.5) * 10) / 10
  const outerPaddingTop = Math.max(8, Math.round(options.outerPaddingTop ?? 24))
  const outerPaddingBottom = Math.max(24, Math.round(options.outerPaddingBottom ?? 64))
  const maxContentWidth = Math.max(360, Math.round(options.maxContentWidth ?? 1440))
  const maxPreviews = Math.max(1, Math.min(12, Math.round(options.maxPreviewsPerCluster ?? DEFAULT_CLUSTER_MAX_PREVIEWS)))

  const outerPaddingX = Math.max(16, Math.round(options.outerPaddingX ?? Math.round(clampNumber(safeContainerW * 0.06, 28, 96))))
  const usableWidth = Math.max(220, Math.min(safeContainerW - outerPaddingX * 2, maxContentWidth))
  const baseContentLeft = Math.floor((safeContainerW - usableWidth) / 2)
  const scaledMaxClusterW = Math.round(370 * zoom)
  const scaledMinClusterW = Math.round(240 * zoom)
  const maxSingleClusterWidth = Math.min(
    usableWidth,
    Math.max(
      Math.min(usableWidth, scaledMinClusterW),
      Math.min(scaledMaxClusterW, Math.floor(usableWidth * Math.max(0.44, 0.38 * zoom))),
    ),
  )
  const minClusterTitleWidth = Math.min(usableWidth, Math.max(72, Math.round(MIN_CLUSTER_TITLE_WIDTH * zoom)))

  if (folders.length === 0) {
    return {
      clusters: [],
      canvasWidth: safeContainerW,
      canvasHeight: outerPaddingTop + outerPaddingBottom,
      contentLeft: baseContentLeft,
      contentWidth: usableWidth,
      interGapX,
      interGapY,
      titleFontSize,
      zoom,
    }
  }

  // 天际线宽为 usableWidth + interGapX，对称保护 [x, x + w + interGapX) 使左右两侧间距均严格 >= interGapX
  let skyline: SkylineSeg[] = [{ x: 0, width: usableWidth + interGapX, y: 0 }]
  const rawPlaced: PlacedFolderCluster[] = []
  let maxBottomY = 0

  for (let i = 0; i < folders.length; i++) {
    const folder = folders[i]
    const label = formatClusterFolderName(folder.displayName, folder.handle)
    const intra = buildIntraClusterLayout(folder.previews, {
      seedKey: folder.key,
      intraGap,
      maxClusterWidth: maxSingleClusterWidth,
      maxPreviews,
      zoom,
    })

    const clusterW = Math.min(usableWidth, Math.max(minClusterTitleWidth, intra.mediaWidth))
    const mediaOffsetY = headerHeight + titleGap
    const clusterH = mediaOffsetY + intra.mediaHeight
    const slotW = clusterW + interGapX
    const maxStartX = Math.max(0, usableWidth - clusterW)

    const candXs = new Set<number>([0])
    if (maxStartX > 0) candXs.add(maxStartX)
    for (const seg of skyline) {
      if (seg.x <= maxStartX) candXs.add(seg.x)
      const rightAligned = seg.x + seg.width - slotW
      if (rightAligned >= 0 && rightAligned <= maxStartX) candXs.add(rightAligned)
    }

    const seed = hashClusterKey(folder.key)
    let bestX = 0
    let bestBaseY = Number.POSITIVE_INFINITY
    let bestScore = Number.POSITIVE_INFINITY

    for (const cx of candXs) {
      const baseY = querySkylineMaxY(skyline, cx, slotW)
      const edgeLeftover = maxStartX - cx
      const holePenalty = edgeLeftover > 0 && edgeLeftover < minClusterTitleWidth + interGapX ? 14 : 0
      const score = baseY * 10 + holePenalty + cx * 0.002
      if (score < bestScore) { bestScore = score; bestBaseY = baseY; bestX = cx }
    }

    if (!Number.isFinite(bestBaseY)) { bestX = 0; bestBaseY = querySkylineMaxY(skyline, 0, slotW) }
    const placedY = bestBaseY + (bestBaseY > 0 ? seed % 13 : 0)
    skyline = updateSkyline(skyline, bestX, slotW, placedY + clusterH + interGapY)
    if (placedY + clusterH > maxBottomY) maxBottomY = placedY + clusterH

    rawPlaced.push({
      key: folder.key,
      creatorId: folder.creatorId,
      source: folder.source,
      rawName: folder.displayName,
      label,
      workCount: Number(folder.workCount || 0),
      fullFolderPath: folder.fullFolderPath || undefined,
      publishedAt: Number(folder.publishedAt || 0) || undefined,
      crawledAt: Number(folder.crawledAt || 0) || undefined,
      updatedAt: Number(folder.updatedAt || 0) || undefined,
      x: bestX,
      y: placedY,
      width: clusterW,
      height: clusterH,
      headerHeight,
      mediaOffsetY,
      mediaWidth: intra.mediaWidth,
      mediaHeight: intra.mediaHeight,
      tiles: intra.tiles,
    })
  }

  let minX = rawPlaced[0].x
  let maxX = rawPlaced[0].x + rawPlaced[0].width
  for (let i = 1; i < rawPlaced.length; i++) {
    const c = rawPlaced[i]
    if (c.x < minX) minX = c.x
    if (c.x + c.width > maxX) maxX = c.x + c.width
  }
  const actualSpan = maxX - minX
  const shiftX = baseContentLeft + (actualSpan < usableWidth ? Math.floor((usableWidth - actualSpan) / 2) - minX : 0)

  return {
    clusters: rawPlaced.map((c) => ({ ...c, x: c.x + shiftX, y: c.y + outerPaddingTop })),
    canvasWidth: safeContainerW,
    canvasHeight: outerPaddingTop + maxBottomY + outerPaddingBottom,
    contentLeft: baseContentLeft,
    contentWidth: usableWidth,
    interGapX,
    interGapY,
    titleFontSize,
    zoom,
  }
}

/** 视口可见聚簇切片（O(N) 包围盒过滤，保持稳定渲染顺序以供 Vue 复用 DOM 节点） */
export function queryVisibleClusters(
  clusters: ReadonlyArray<PlacedFolderCluster>,
  scrollTop: number,
  viewportHeight: number,
  overscanPx = 420,
): PlacedFolderCluster[] {
  if (clusters.length === 0) return []
  const safeTop = Math.max(0, Number.isFinite(scrollTop) ? scrollTop : 0)
  const safeViewportH = Math.max(240, Number.isFinite(viewportHeight) ? viewportHeight : 800)
  const safeOverscan = Math.max(0, Number.isFinite(overscanPx) ? overscanPx : 420)
  const minY = safeTop - safeOverscan
  const maxY = safeTop + safeViewportH + safeOverscan
  const visible: PlacedFolderCluster[] = []
  for (let i = 0; i < clusters.length; i++) {
    const c = clusters[i]
    if (c.y + c.height >= minY && c.y <= maxY) visible.push(c)
  }
  return visible
}
