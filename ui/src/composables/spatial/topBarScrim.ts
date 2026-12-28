// @role: 沉浸空间顶栏跟随壁纸遮罩暗度联动纯函数（Alpha 合成与边界钳制）

/** 与 SpatialWallpaperLayer 一致的壁纸遮罩渲染上限 */
export const WALLPAPER_DIM_MAX = 0.9

/** 默认壁纸遮罩暗度（与 SpatialShell 默认值保持一致） */
export const DEFAULT_WALLPAPER_DIM = 0.45

/** 沉浸模式顶栏已取消遮罩，基础叠加透明度固定为 0 */
export const TOPBAR_SCRIM_BASE_OVERLAY = 0

/** 顶栏遮罩随壁纸遮罩递增的线性增益系数（已取消遮罩，固定为 0） */
export const TOPBAR_SCRIM_SLOPE = 0

/** 顶栏最终合成遮罩透明度上限（避免高档位完全死黑） */
export const TOPBAR_SCRIM_MAX_COMPOSITE = 0.96

export interface TopBarScrimOptions {
  /** 壁纸遮罩有效上限，默认 1（支持全区间 0~100% 校验）；渲染层传入 WALLPAPER_DIM_MAX */
  maxWallpaperDim?: number
  /** 顶栏合成遮罩透明度上限，默认 TOPBAR_SCRIM_MAX_COMPOSITE */
  maxCompositeOpacity?: number
  /** 壁纸层处于 suppressScrim 状态（如大图详情打开，此时下方壁纸遮罩为 0） */
  suppressScrim?: boolean
  /** 主题模式：dark / light 顶栏均不叠加遮罩，仅区分下方壁纸暗化遮罩是否生效 */
  mode?: 'dark' | 'light'
}

export interface TopBarScrimResult {
  /** 实际参与下方叠加的壁纸遮罩有效透明度 */
  wallpaperDim: number
  /** 施加在顶栏自身的额外遮罩透明度（绑定 CSS 变量 --topbar-scrim-opacity） */
  overlayOpacity: number
  /** 顶栏与下方壁纸遮罩 Alpha 合成后的总透明度：1 - (1 - d) * (1 - overlay) */
  compositeOpacity: number
}

function round4(value: number): number {
  return Math.round(value * 10000) / 10000
}

function clampFinite(value: number, min: number, max: number, fallback: number): number {
  if (!Number.isFinite(value)) return fallback
  if (value <= min) return min
  if (value >= max) return max
  return value
}

/**
 * 将原始壁纸遮罩暗度安全钳制到 [0, maxDim]，非法输入（NaN/Infinity/负数）回落为 0。
 */
export function clampWallpaperDim(rawDim: number, maxDim: number = WALLPAPER_DIM_MAX): number {
  const safeMax = clampFinite(maxDim, 0, 1, WALLPAPER_DIM_MAX)
  return clampFinite(rawDim, 0, safeMax, 0)
}

/**
 * 同色双层 source-over Alpha 合成：total = 1 - (1 - base) * (1 - overlay)。
 */
export function computeCompositeScrimOpacity(baseOpacity: number, overlayOpacity: number): number {
  const base = clampFinite(baseOpacity, 0, 1, 0)
  const overlay = clampFinite(overlayOpacity, 0, 1, 0)
  return round4(1 - (1 - base) * (1 - overlay))
}

/**
 * 计算顶栏遮罩透明度与最终合成暗度（顶栏自身遮罩已全局取消，始终保持完全透明）。
 */
export function computeTopBarScrim(
  rawWallpaperDim: number,
  options: TopBarScrimOptions = {},
): TopBarScrimResult {
  const maxWallpaperDim = clampFinite(options.maxWallpaperDim ?? 1, 0, 1, 1)
  const normalizedDim = clampWallpaperDim(rawWallpaperDim, maxWallpaperDim)
  const wallpaperDim = options.mode === 'light' || options.suppressScrim ? 0 : round4(normalizedDim)

  return {
    wallpaperDim,
    overlayOpacity: 0,
    compositeOpacity: computeCompositeScrimOpacity(wallpaperDim, 0),
  }
}

/** 默认顶栏叠加遮罩透明度（已取消遮罩，固定为 0） */
export const DEFAULT_TOPBAR_SCRIM_OPACITY = 0
