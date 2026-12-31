// @role: 沉浸空间壁纸扩展视觉偏好常量与数值/边位布局安全归一化纯函数
import type { HomeFavoritesEdge } from '../../types/system.ts'

/** 主页收藏夹展示视图组件默认不透明度（与既有默认视觉一致） */
export const DEFAULT_HOME_FAVORITES_OPACITY = 0.88

/** 主页收藏夹展示视图组件不透明度区间与步进 */
export const HOME_FAVORITES_OPACITY_LIMITS = { min: 0, max: 1, step: 0.01 } as const

/** 主页收藏夹边位规范顺序（空数组表示居中四边不规则） */
export const HOME_FAVORITES_EDGE_ORDER: ReadonlyArray<HomeFavoritesEdge> = ['top', 'bottom', 'left', 'right']

/** 主页收藏夹默认边位布局（空数组 = 仅「中」） */
export const DEFAULT_HOME_FAVORITES_EDGES: ReadonlyArray<HomeFavoritesEdge> = []

/** 主页收藏夹靠边布局默认最大占屏比例 */
export const DEFAULT_HOME_FAVORITES_EDGE_SPAN = 0.42

/** 主页收藏夹靠边布局占屏比例区间与步进 */
export const HOME_FAVORITES_EDGE_SPAN_LIMITS = { min: 0.25, max: 0.65, step: 0.01 } as const

const EDGE_SET = new Set<string>(HOME_FAVORITES_EDGE_ORDER)

function clampNumberWithDefault(raw: unknown, fallback: number, min: number, max: number): number {
  if (typeof raw === 'boolean' || raw === null || raw === undefined || raw === '') {
    return fallback
  }
  const num = typeof raw === 'number' ? raw : Number(raw)
  if (!Number.isFinite(num)) {
    return fallback
  }
  const clamped = Math.min(max, Math.max(min, num))
  return Math.round(clamped * 100) / 100
}

/**
 * 将原始主页收藏夹展示视图不透明度钳制到 [0, 1] 并保留两位小数。
 * 非数值、布尔值、空值或非有限数一律回落默认值。
 */
export function clampHomeFavoritesOpacity(raw: unknown): number {
  return clampNumberWithDefault(raw, DEFAULT_HOME_FAVORITES_OPACITY, HOME_FAVORITES_OPACITY_LIMITS.min,
    HOME_FAVORITES_OPACITY_LIMITS.max)
}

/**
 * 将存储层的不透明度（0 透明 .. 1 不透明）转换为界面展示的透明度（0 不透明 .. 1 透明）。
 */
export function homeFavoritesOpacityToTransparency(raw: unknown): number {
  return Math.round((1 - clampHomeFavoritesOpacity(raw)) * 100) / 100
}

/**
 * 将界面输入的透明度（0 不透明 .. 1 透明）转换为存储层的不透明度（0 透明 .. 1 不透明）。
 */
export function homeFavoritesTransparencyToOpacity(raw: unknown): number {
  const defaultTransparency = Math.round((1 - DEFAULT_HOME_FAVORITES_OPACITY) * 100) / 100
  const transparency = clampNumberWithDefault(raw, defaultTransparency, HOME_FAVORITES_OPACITY_LIMITS.min,
    HOME_FAVORITES_OPACITY_LIMITS.max)
  return Math.round((1 - transparency) * 100) / 100
}

/**
 * 归一化主页收藏夹贴边集合：去重、忽略非法项并按 top/bottom/left/right 规范排序。
 * 非数组一律回落空数组（仅「中」）。
 */
export function normalizeHomeFavoritesEdges(raw: unknown): HomeFavoritesEdge[] {
  if (!Array.isArray(raw)) return []
  const picked = new Set<HomeFavoritesEdge>()
  for (let i = 0; i < raw.length; i++) {
    const entry = raw[i]
    if (typeof entry !== 'string') continue
    const token = entry.trim().toLowerCase()
    if (EDGE_SET.has(token)) picked.add(token as HomeFavoritesEdge)
  }
  return HOME_FAVORITES_EDGE_ORDER.filter((edge) => picked.has(edge))
}

/**
 * 切换单个方位开关：传入 'center' 重置为空数组（居中）；取消最后一条边自动回到居中。
 */
export function toggleHomeFavoritesEdge(current: unknown, target: HomeFavoritesEdge | 'center'): HomeFavoritesEdge[] {
  if (target === 'center') return []
  const normalized = normalizeHomeFavoritesEdges(current)
  const set = new Set<HomeFavoritesEdge>(normalized)
  if (set.has(target)) set.delete(target)
  else set.add(target)
  return HOME_FAVORITES_EDGE_ORDER.filter((edge) => set.has(edge))
}

/**
 * 将靠边布局占屏比例钳制到 [0.25, 0.65] 并保留两位小数，异常输入回落默认 0.42。
 */
export function clampHomeFavoritesEdgeSpan(raw: unknown): number {
  return clampNumberWithDefault(raw, DEFAULT_HOME_FAVORITES_EDGE_SPAN, HOME_FAVORITES_EDGE_SPAN_LIMITS.min,
    HOME_FAVORITES_EDGE_SPAN_LIMITS.max)
}

/** 生成简洁中文布局名称，供气泡与设置面板实时回显。 */
export function describeHomeFavoritesEdges(raw: unknown): string {
  const edges = normalizeHomeFavoritesEdges(raw)
  if (edges.length === 0) return '居中'
  const hasT = edges.includes('top')
  const hasB = edges.includes('bottom')
  const hasL = edges.includes('left')
  const hasR = edges.includes('right')
  if (edges.length === 4) return '四周框景'
  if (edges.length === 3) {
    if (!hasB) return '上左右环绕'
    if (!hasT) return '下左右环绕'
    if (!hasR) return '左上下环绕'
    return '右上下环绕'
  }
  if (edges.length === 1) {
    if (hasL) return '靠左'
    if (hasR) return '靠右'
    if (hasT) return '靠上'
    return '靠下'
  }
  if (hasL && hasR) return '双侧避中'
  if (hasT && hasB) return '上下夹框'
  if (hasT && hasL) return '左上'
  if (hasT && hasR) return '右上'
  if (hasB && hasL) return '左下'
  return '右下'
}

export interface HomeFavoritesStageAlignment {
  horizontal: 'start' | 'center' | 'end'
  vertical: 'top' | 'center' | 'bottom'
  dockRibbonBottom: boolean
}

/** 根据贴边布局推导标题栏与空状态/加载提示的安全对齐方向，避让壁纸主体。 */
export function getHomeFavoritesAlignment(raw: unknown): HomeFavoritesStageAlignment {
  const edges = normalizeHomeFavoritesEdges(raw)
  const hasT = edges.includes('top')
  const hasB = edges.includes('bottom')
  const hasL = edges.includes('left')
  const hasR = edges.includes('right')
  const horizontal: 'start' | 'center' | 'end' =
    hasL && !hasR ? 'start' : hasR && !hasL ? 'end' : 'center'
  const vertical: 'top' | 'center' | 'bottom' =
    hasT && !hasB ? 'top' : hasB && !hasT ? 'bottom' : 'center'
  const dockRibbonBottom = hasB && !hasT && !hasL && !hasR
  return { horizontal, vertical, dockRibbonBottom }
}
