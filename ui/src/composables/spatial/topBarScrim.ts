// @role: 沉浸空间顶栏跟随壁纸遮罩暗度联动纯函数（Alpha 合成与边界钳制）

/** 与 SpatialWallpaperLayer 一致的壁纸遮罩渲染上限 */
export const WALLPAPER_DIM_MAX = 0.9

/** 默认壁纸遮罩暗度（与 SpatialShell 默认值保持一致） */
export const DEFAULT_WALLPAPER_DIM = 0.45

/** 壁纸遮罩为 0% 时顶栏保留的温和可读遮罩透明度 */
export const TOPBAR_SCRIM_BASE_OVERLAY = 0.3

/** 顶栏遮罩透明度随壁纸遮罩递增的线性增益系数 */
export const TOPBAR_SCRIM_SLOPE = 0.3

/** 浅色模式下 --wallpaper-dim-color 的纯白柔光遮罩基础透明度系数（与 tokens.css 保持一致） */
export const WALLPAPER_DIM_LIGHT_ALPHA = 0.82

/** 顶栏最终合成遮罩透明度上限（避免高档位完全死黑） */
export const TOPBAR_SCRIM_MAX_COMPOSITE = 0.96

export interface TopBarScrimOptions {
  /** 壁纸遮罩有效上限，默认 1（支持全区间 0~100% 校验）；渲染层传入 WALLPAPER_DIM_MAX */
  maxWallpaperDim?: number
  /** 顶栏合成遮罩透明度上限，默认 TOPBAR_SCRIM_MAX_COMPOSITE */
  maxCompositeOpacity?: number
  /** 壁纸层处于 suppressScrim 状态（如大图详情打开，此时下方壁纸遮罩为 0） */
  suppressScrim?: boolean
  /** 主题模式：dark 深色双层合成，light 纯白柔光遮罩与浅色顶栏同色合成 */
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
 * 计算顶栏遮罩透明度与最终合成暗度。
 * 保证在常规全区间内顶栏叠加后明显深于下方壁纸遮罩，随壁纸暗度平滑递增，并优雅钳制上限。
 */
export function computeTopBarScrim(
  rawWallpaperDim: number,
  options: TopBarScrimOptions = {},
): TopBarScrimResult {
  const maxWallpaperDim = clampFinite(options.maxWallpaperDim ?? 1, 0, 1, 1)
  const maxComposite = clampFinite(
    options.maxCompositeOpacity ?? TOPBAR_SCRIM_MAX_COMPOSITE,
    0,
    1,
    TOPBAR_SCRIM_MAX_COMPOSITE,
  )
  const normalizedDim = clampWallpaperDim(rawWallpaperDim, maxWallpaperDim)
  const rawOverlay = clampFinite(
    TOPBAR_SCRIM_BASE_OVERLAY + TOPBAR_SCRIM_SLOPE * normalizedDim,
    0,
    1,
    TOPBAR_SCRIM_BASE_OVERLAY,
  )

  if (options.mode === 'light') {
    const effectiveWallpaperDim = options.suppressScrim
      ? 0
      : round4(normalizedDim * WALLPAPER_DIM_LIGHT_ALPHA)
    const overlayOpacity = round4(Math.min(rawOverlay, maxComposite))
    return {
      wallpaperDim: effectiveWallpaperDim,
      overlayOpacity,
      // 浅色壁纸柔光遮罩与顶栏遮罩均为纯白极性，按同色双层 Alpha 合成
      compositeOpacity: computeCompositeScrimOpacity(effectiveWallpaperDim, overlayOpacity),
    }
  }

  if (options.suppressScrim) {
    const overlayOpacity = round4(Math.min(rawOverlay, maxComposite))
    return {
      wallpaperDim: 0,
      overlayOpacity,
      compositeOpacity: computeCompositeScrimOpacity(0, overlayOpacity),
    }
  }

  const wallpaperDim = round4(normalizedDim)
  if (wallpaperDim >= maxComposite) {
    return {
      wallpaperDim,
      overlayOpacity: 0,
      compositeOpacity: wallpaperDim,
    }
  }

  const rawComposite = 1 - (1 - wallpaperDim) * (1 - rawOverlay)
  const effectiveOverlay =
    rawComposite > maxComposite
      ? (maxComposite - wallpaperDim) / (1 - wallpaperDim)
      : rawOverlay
  const overlayOpacity = round4(clampFinite(effectiveOverlay, 0, 1, 0))
  const compositeOpacity = computeCompositeScrimOpacity(wallpaperDim, overlayOpacity)

  return {
    wallpaperDim,
    overlayOpacity,
    compositeOpacity,
  }
}

/** 默认顶栏叠加遮罩透明度（与 SpatialTopBar CSS 回退值一致） */
export const DEFAULT_TOPBAR_SCRIM_OPACITY = computeTopBarScrim(DEFAULT_WALLPAPER_DIM, {
  maxWallpaperDim: WALLPAPER_DIM_MAX,
}).overlayOpacity
