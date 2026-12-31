// @role: 沉浸空间文件夹聚簇簇间留白错落排布与视口可见切片纯函数内核
import { buildIntraClusterLayout, clampNumber, DEFAULT_CLUSTER_INTRA_GAP, DEFAULT_CLUSTER_MAX_PREVIEWS,
  formatClusterFolderName, hashClusterKey, resolvePreviewAspect, type ClusterPreviewInput, type ClusterShapeVariant,
  type ClusterTileBox, type IntraClusterLayoutResult } from './folderClusterIntraPack.ts'
import { computeClusterTitleTopClearance, packFreeformIrregularClusters,
  type FreePackClusterCandidate, type FreePackItemSpec } from './folderClusterFreePack.ts'
import { clampContinuousClusterZoom, computeNextClusterZoom, computeZoomAnchorScrollTop, DEFAULT_FOLDER_CLUSTER_ZOOM,
  FOLDER_CLUSTER_ZOOM_LIMITS, MAX_FOLDER_CLUSTER_ZOOM, MIN_FOLDER_CLUSTER_ZOOM,
  normalizeFolderClusterZoom } from './folderClusterZoom.ts'

export { buildIntraClusterLayout, clampContinuousClusterZoom, computeClusterTitleTopClearance, computeNextClusterZoom,
  computeZoomAnchorScrollTop, DEFAULT_CLUSTER_INTRA_GAP, DEFAULT_CLUSTER_MAX_PREVIEWS, DEFAULT_FOLDER_CLUSTER_ZOOM,
  FOLDER_CLUSTER_ZOOM_LIMITS, formatClusterFolderName, hashClusterKey, MAX_FOLDER_CLUSTER_ZOOM,
  MIN_FOLDER_CLUSTER_ZOOM, normalizeFolderClusterZoom, resolvePreviewAspect, type ClusterPreviewInput,
  type ClusterShapeVariant, type ClusterTileBox, type IntraClusterLayoutResult }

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
  titleOffsetX: number
  titleWidth: number
  tiles: ClusterTileBox[]
}

export interface FolderClusterLayoutOptions {
  containerWidth: number
  zoom?: number
  wideCanvas?: boolean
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

export const DEFAULT_CLUSTER_INTER_GAP_X = 32
export const DEFAULT_CLUSTER_INTER_GAP_Y = 34
export const DEFAULT_CLUSTER_HEADER_HEIGHT = 22
export const DEFAULT_CLUSTER_TITLE_GAP = 6

const MIN_CLUSTER_TITLE_WIDTH = 108

function normalizeRawZoomInput(raw: unknown): number {
  if (typeof raw !== 'number' || !Number.isFinite(raw)) return DEFAULT_FOLDER_CLUSTER_ZOOM
  return raw
}

/** 簇间自由不规整凹凸嵌合排布（非对称标题保护净空 + 可选宽画布开关 + 零重叠严格保障） */
export function layoutFolderClusters(folders: ReadonlyArray<FolderClusterInput>,
  options: FolderClusterLayoutOptions): FolderClusterLayoutResult {
  const safeContainerW = Math.max(320, Math.floor(options.containerWidth || 1280))
  const zoom = options.zoom === undefined
    ? DEFAULT_FOLDER_CLUSTER_ZOOM
    : clampContinuousClusterZoom(normalizeRawZoomInput(options.zoom))
  const zoomGapScale = 0.65 + 0.35 * zoom
  const intraGap = Math.max(0, Math.round(options.intraGap ?? DEFAULT_CLUSTER_INTRA_GAP * zoom))
  const interGapX = Math.max(14, Math.round(options.interGapX ?? DEFAULT_CLUSTER_INTER_GAP_X * zoomGapScale))
  const interGapY = Math.max(16, Math.round(options.interGapY ?? DEFAULT_CLUSTER_INTER_GAP_Y * zoomGapScale))
  const headerHeight = Math.max(16,
    Math.round(options.headerHeight ?? clampNumber(DEFAULT_CLUSTER_HEADER_HEIGHT * (0.85 + 0.15 * zoom), 18, 30)))
  const titleGap = Math.max(3,
    Math.round(options.titleGap ?? clampNumber(DEFAULT_CLUSTER_TITLE_GAP * (0.8 + 0.2 * zoom), 4, 9)))
  const titleTopClearance = computeClusterTitleTopClearance(interGapY, zoom)
  const titleFontSize = Math.round(clampNumber(12 * (0.82 + 0.18 * zoom), 10.5, 14.5) * 10) / 10
  const outerPaddingTop = Math.max(8, Math.round(options.outerPaddingTop ?? 24))
  const outerPaddingBottom = Math.max(24, Math.round(options.outerPaddingBottom ?? 64))
  const isWide = Boolean(options.wideCanvas)
  const maxContentWidth = Math.max(360, Math.round(options.maxContentWidth ?? (isWide ? safeContainerW : 1440)))
  const maxPreviews = Math.max(1, Math.min(12, Math.round(options.maxPreviewsPerCluster ?? DEFAULT_CLUSTER_MAX_PREVIEWS)))

  const outerPaddingX = Math.max(16, Math.round(options.outerPaddingX ?? Math.round(
    isWide ? clampNumber(safeContainerW * 0.028, 20, 48) : clampNumber(safeContainerW * 0.06, 28, 96))))
  const usableWidth = Math.max(220, Math.min(safeContainerW - outerPaddingX * 2, maxContentWidth))
  const baseContentLeft = Math.floor((safeContainerW - usableWidth) / 2)
  const scaledMaxClusterW = Math.round(370 * zoom)
  const scaledMinClusterW = Math.round(240 * zoom)
  const maxSingleClusterWidth = Math.min(usableWidth,
    Math.max(Math.min(usableWidth, scaledMinClusterW), Math.min(scaledMaxClusterW, Math.floor(usableWidth * Math.max(0.44, 0.38 * zoom)))))
  const minClusterTitleWidth = Math.min(usableWidth, Math.max(72, Math.round(MIN_CLUSTER_TITLE_WIDTH * zoom)))
  const mediaOffsetY = headerHeight + titleGap

  if (folders.length === 0) {
    return { clusters: [], canvasWidth: safeContainerW, canvasHeight: outerPaddingTop + outerPaddingBottom,
      contentLeft: baseContentLeft, contentWidth: usableWidth, interGapX, interGapY, titleFontSize, zoom }
  }

  const specs: FreePackItemSpec[] = new Array(folders.length)
  for (let i = 0; i < folders.length; i++) {
    const folder = folders[i]
    specs[i] = {
      index: i,
      key: folder.key,
      seed: hashClusterKey(folder.key),
      buildVariant: (shapeVariant: ClusterShapeVariant): FreePackClusterCandidate => {
        const intra = buildIntraClusterLayout(folder.previews, {
          seedKey: folder.key, intraGap, maxClusterWidth: maxSingleClusterWidth, maxPreviews, zoom, shapeVariant,
        })
        const clusterW = Math.min(usableWidth, Math.max(minClusterTitleWidth, intra.mediaWidth))
        const titleOffsetX = Math.round(clampNumber(intra.titleOffsetX, 0, Math.max(0, clusterW - minClusterTitleWidth)))
        const titleWidth = Math.round(clampNumber(Math.max(minClusterTitleWidth, intra.titleAnchorSpan),
          minClusterTitleWidth, clusterW - titleOffsetX))
        return { clusterW, clusterH: mediaOffsetY + intra.mediaHeight, mediaOffsetY, titleOffsetX, titleWidth, intra }
      },
    }
  }

  const { placements, maxBottomY } = packFreeformIrregularClusters(specs, {
    usableWidth, interGapX, interGapY, titleTopClearance, minClusterTitleWidth, zoom,
  })

  let minX = placements[0].x
  let maxX = placements[0].x + placements[0].candidate.clusterW
  for (let i = 1; i < placements.length; i++) {
    const p = placements[i]
    if (p.x < minX) minX = p.x
    const pEnd = p.x + p.candidate.clusterW
    if (pEnd > maxX) maxX = pEnd
  }
  const actualSpan = maxX - minX
  const shiftX = baseContentLeft + (actualSpan < usableWidth ? Math.floor((usableWidth - actualSpan) / 2) - minX : 0)

  const clusters: PlacedFolderCluster[] = new Array(folders.length)
  for (let i = 0; i < placements.length; i++) {
    const p = placements[i]
    const folder = folders[p.index]
    const c = p.candidate
    clusters[i] = {
      key: folder.key, creatorId: folder.creatorId, source: folder.source, rawName: folder.displayName,
      label: formatClusterFolderName(folder.displayName, folder.handle),
      workCount: Number(folder.workCount || 0), fullFolderPath: folder.fullFolderPath || undefined,
      publishedAt: Number(folder.publishedAt || 0) || undefined, crawledAt: Number(folder.crawledAt || 0) || undefined,
      updatedAt: Number(folder.updatedAt || 0) || undefined,
      x: p.x + shiftX, y: p.y + outerPaddingTop, width: c.clusterW, height: c.clusterH,
      headerHeight, mediaOffsetY: c.mediaOffsetY, mediaWidth: c.intra.mediaWidth, mediaHeight: c.intra.mediaHeight,
      titleOffsetX: c.titleOffsetX, titleWidth: c.titleWidth, tiles: c.intra.tiles,
    }
  }

  return { clusters, canvasWidth: safeContainerW, canvasHeight: outerPaddingTop + maxBottomY + outerPaddingBottom,
    contentLeft: baseContentLeft, contentWidth: usableWidth, interGapX, interGapY, titleFontSize, zoom }
}

/** 视口可见聚簇切片（O(N) 包围盒过滤，保持稳定渲染顺序以供 Vue 复用 DOM 节点） */
export function queryVisibleClusters(clusters: ReadonlyArray<PlacedFolderCluster>, scrollTop: number,
  viewportHeight: number, overscanPx = 420): PlacedFolderCluster[] {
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
