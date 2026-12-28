// @role: 沉浸空间图库文件夹聚簇缩放倍率规范化、平滑步进与锚点滚动纯函数
import { clampNumber } from './folderClusterIntraPack.ts'

export const DEFAULT_FOLDER_CLUSTER_ZOOM = 1.0
export const MIN_FOLDER_CLUSTER_ZOOM = 0.6
export const MAX_FOLDER_CLUSTER_ZOOM = 1.8

export const FOLDER_CLUSTER_ZOOM_LIMITS = {
  min: MIN_FOLDER_CLUSTER_ZOOM,
  max: MAX_FOLDER_CLUSTER_ZOOM,
  default: DEFAULT_FOLDER_CLUSTER_ZOOM,
} as const

export interface ClusterAnchorBox {
  key: string
  x: number
  y: number
  width: number
  height: number
}

export interface ClusterZoomAnchorParams {
  prevScrollTop: number
  anchorX: number
  anchorY: number
  prevZoom: number
  nextZoom: number
  prevClusters?: ReadonlyArray<ClusterAnchorBox>
  nextClusters?: ReadonlyArray<ClusterAnchorBox>
  prevCanvasHeight?: number
  nextCanvasHeight?: number
  viewportHeight?: number
}

const WHEEL_ZOOM_SENSITIVITY = 0.0015
const MAX_ABS_WHEEL_DELTA_PX = 240

/** 规范化并夹断图库文件夹聚簇缩放倍率（2 位小数，与后端 _clamp_float 对齐） */
export function normalizeFolderClusterZoom(raw: unknown): number {
  if (typeof raw === 'boolean' || raw === null || raw === undefined) {
    return DEFAULT_FOLDER_CLUSTER_ZOOM
  }
  if (typeof raw === 'string' && raw.trim() === '') {
    return DEFAULT_FOLDER_CLUSTER_ZOOM
  }
  const num = Number(raw)
  if (!Number.isFinite(num)) {
    return DEFAULT_FOLDER_CLUSTER_ZOOM
  }
  const clamped = clampNumber(num, MIN_FOLDER_CLUSTER_ZOOM, MAX_FOLDER_CLUSTER_ZOOM)
  return Math.round(clamped * 100) / 100
}

/** 连续手势阶段保留更高精度（不提前舍入丢掉触控板细微捏合量） */
export function clampContinuousClusterZoom(value: number): number {
  if (!Number.isFinite(value)) return DEFAULT_FOLDER_CLUSTER_ZOOM
  return clampNumber(value, MIN_FOLDER_CLUSTER_ZOOM, MAX_FOLDER_CLUSTER_ZOOM)
}

/** 根据 wheel 事件计算平滑指数缩放后的连续倍率 */
export function computeNextClusterZoom(
  currentZoom: number,
  deltaY: number,
  deltaMode = 0,
): number {
  const safeCurrent = clampContinuousClusterZoom(currentZoom)
  if (!Number.isFinite(deltaY) || deltaY === 0) return safeCurrent
  const modeScale = deltaMode === 1 ? 16 : deltaMode === 2 ? 400 : 1
  const normalizedDelta = clampNumber(deltaY * modeScale, -MAX_ABS_WHEEL_DELTA_PX, MAX_ABS_WHEEL_DELTA_PX)
  const next = safeCurrent * Math.exp(-normalizedDelta * WHEEL_ZOOM_SENSITIVITY)
  return clampContinuousClusterZoom(next)
}

function horizontalDistanceToBox(x: number, box: ClusterAnchorBox): number {
  if (x < box.x) return box.x - x
  if (x > box.x + box.width) return x - (box.x + box.width)
  return 0
}

function findAnchorCluster(
  clusters: ReadonlyArray<ClusterAnchorBox>,
  anchorX: number,
  contentY: number,
): ClusterAnchorBox | null {
  if (clusters.length === 0) return null

  let bestRow: ClusterAnchorBox | null = null
  let bestRowDistX = Number.POSITIVE_INFINITY
  let nearest: ClusterAnchorBox | null = null
  let nearestScore = Number.POSITIVE_INFINITY

  for (let i = 0; i < clusters.length; i++) {
    const c = clusters[i]
    const insideY = contentY >= c.y && contentY <= c.y + c.height
    const distX = horizontalDistanceToBox(anchorX, c)
    if (insideY && distX === 0) {
      return c
    }
    if (insideY && distX < bestRowDistX) {
      bestRow = c
      bestRowDistX = distX
    }
    const cy = c.y + c.height * 0.5
    const score = Math.abs(contentY - cy) * 2 + distX * 0.5
    if (score < nearestScore) {
      nearestScore = score
      nearest = c
    }
  }

  return bestRow ?? nearest
}

/** 计算缩放后的锚点 scrollTop（优先追踪光标下聚簇 key，无匹配时按画布/倍率比例回退） */
export function computeZoomAnchorScrollTop(params: ClusterZoomAnchorParams): number {
  const safePrevTop = Math.max(0, Number.isFinite(params.prevScrollTop) ? params.prevScrollTop : 0)
  const safeAnchorY = Math.max(0, Number.isFinite(params.anchorY) ? params.anchorY : 0)
  const safeAnchorX = Number.isFinite(params.anchorX) ? params.anchorX : 0
  const safePrevZoom = clampContinuousClusterZoom(params.prevZoom)
  const safeNextZoom = clampContinuousClusterZoom(params.nextZoom)
  const ratioFallback = safeNextZoom / Math.max(0.01, safePrevZoom)

  const contentY = safePrevTop + safeAnchorY
  let nextContentY: number | null = null

  const prevClusters = params.prevClusters
  const nextClusters = params.nextClusters
  if (prevClusters && prevClusters.length > 0 && nextClusters && nextClusters.length > 0) {
    const anchor = findAnchorCluster(prevClusters, safeAnchorX, contentY)
    if (anchor) {
      const nextMatch = nextClusters.find((c) => c.key === anchor.key)
      if (nextMatch) {
        if (contentY < anchor.y) {
          nextContentY = nextMatch.y - (anchor.y - contentY) * ratioFallback
        } else if (contentY > anchor.y + anchor.height) {
          nextContentY =
            nextMatch.y + nextMatch.height + (contentY - (anchor.y + anchor.height)) * ratioFallback
        } else {
          const relY = (contentY - anchor.y) / Math.max(1, anchor.height)
          nextContentY = nextMatch.y + relY * nextMatch.height
        }
      }
    }
  }

  if (nextContentY === null || !Number.isFinite(nextContentY)) {
    const prevH = params.prevCanvasHeight ?? 0
    const nextH = params.nextCanvasHeight ?? 0
    const scale = prevH > 0 && nextH > 0 && Number.isFinite(prevH) && Number.isFinite(nextH)
      ? nextH / prevH
      : ratioFallback
    nextContentY = contentY * scale
  }

  let nextScrollTop = Math.max(0, nextContentY - safeAnchorY)
  if (
    typeof params.nextCanvasHeight === 'number' &&
    Number.isFinite(params.nextCanvasHeight) &&
    typeof params.viewportHeight === 'number' &&
    Number.isFinite(params.viewportHeight) &&
    params.viewportHeight > 0
  ) {
    const maxScroll = Math.max(0, params.nextCanvasHeight - params.viewportHeight)
    nextScrollTop = Math.min(nextScrollTop, maxScroll)
  }

  return Number.isFinite(nextScrollTop) ? Math.round(nextScrollTop) : safePrevTop
}
