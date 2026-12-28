// @role: 垂直时间轴标尺刻度排布与图库/分组标记构建纯函数内核

export interface VerticalRulerMarker {
  key: string
  ratio: number
  label: string
  isMajor?: boolean
  detail?: string
}

export interface VerticalRulerMajor {
  key: string
  label: string
  ratio: number
  yPx: number
}

export interface VerticalRulerDot {
  key: string
  ratio: number
  yPx: number
}

export interface VerticalRulerLayoutOptions {
  majorMinGapPx?: number
  dotMinGapPx?: number
  dotMajorClearPx?: number
  showLabels?: boolean
}

export interface VerticalRulerLayoutResult {
  majors: VerticalRulerMajor[]
  dots: VerticalRulerDot[]
}

export interface FolderClusterRulerInput {
  key: string
  label?: string
  rawName?: string
  workCount?: number
  y: number
  publishedAt?: number
  crawledAt?: number
  updatedAt?: number
}

export interface MindMapCreatorRulerInput {
  id: number | string
  source?: string
  display_name?: string
  handle?: string
  work_count?: number
}

export type FolderClusterRulerSortBy =
  | 'published_desc'
  | 'crawled_desc'
  | 'works_desc'
  | 'updated_desc'
  | 'name_asc'
  | (string & {})

const DEFAULT_MAJOR_MIN_GAP_PX = 40
const DEFAULT_DOT_MIN_GAP_PX = 12
const DEFAULT_DOT_MAJOR_CLEAR_PX = 14
const FALLBACK_MIN_DOT_COUNT = 3
const FALLBACK_MAX_DOT_COUNT = 28

function clamp01(value: number): number {
  if (!Number.isFinite(value)) return 0
  return Math.min(1, Math.max(0, value))
}

function normalizePositiveInt(raw: number | undefined, fallback: number): number {
  if (typeof raw !== 'number' || !Number.isFinite(raw) || raw <= 0) return fallback
  return raw
}

/** 统一归一化 Unix 秒 / 毫秒时间戳为毫秒（无效值返回 0） */
export function normalizeRulerTimestampMs(raw?: number | null): number {
  if (typeof raw !== 'number' || !Number.isFinite(raw) || raw <= 0) return 0
  return raw < 1e11 ? Math.round(raw * 1000) : Math.round(raw)
}

function formatWorkCountBand(count: number): string {
  const n = Number.isFinite(count) && count > 0 ? count : 0
  if (n >= 1000) return '1000+'
  if (n >= 500) return '500+'
  if (n >= 200) return '200+'
  if (n >= 100) return '100+'
  if (n >= 50) return '50+'
  if (n >= 20) return '20+'
  if (n >= 10) return '10+'
  if (n >= 1) return '1+'
  return '0'
}

function resolveInitialBucket(name: string): string {
  const trimmed = name.trim()
  if (!trimmed) return '#'
  const first = Array.from(trimmed)[0] ?? ''
  if (/^[A-Za-z]$/.test(first)) return first.toUpperCase()
  if (/^[0-9]$/.test(first)) return '#'
  if (/[\p{L}\p{N}]/u.test(first)) return first
  return '#'
}

function buildShortCreatorLabel(name: string): string {
  const trimmed = name.trim()
  if (!trimmed) return '#'
  const chars = Array.from(trimmed)
  if (chars.length <= 4) return trimmed
  const first = chars[0]
  if (/^[A-Za-z]$/.test(first)) {
    const wordMatch = trimmed.match(/^[A-Za-z0-9]+/)
    const word = wordMatch ? wordMatch[0] : first
    return Array.from(word).slice(0, 4).join('')
  }
  return chars.slice(0, 2).join('')
}

function isClearOfMajors(yPx: number, majors: readonly VerticalRulerMajor[], clearPx: number): boolean {
  for (let i = 0; i < majors.length; i++) {
    if (Math.abs(majors[i].yPx - yPx) < clearPx) return false
  }
  return true
}

function isClearOfDots(yPx: number, dots: readonly VerticalRulerDot[], minGapPx: number): boolean {
  for (let i = 0; i < dots.length; i++) {
    if (Math.abs(dots[i].yPx - yPx) < minGapPx) return false
  }
  return true
}

/** 计算垂直标尺的主刻度标签与 3x3 圆点排布（含避让与稀疏兜底圆点） */
export function computeVerticalRulerLayout(
  markers: readonly VerticalRulerMarker[],
  trackHeightPx: number,
  opts?: VerticalRulerLayoutOptions,
): VerticalRulerLayoutResult {
  const safeHeight = Number.isFinite(trackHeightPx) && trackHeightPx > 0 ? trackHeightPx : 0
  if (safeHeight <= 0) return { majors: [], dots: [] }

  const majorMinGapPx = normalizePositiveInt(opts?.majorMinGapPx, DEFAULT_MAJOR_MIN_GAP_PX)
  const dotMinGapPx = normalizePositiveInt(opts?.dotMinGapPx, DEFAULT_DOT_MIN_GAP_PX)
  const dotMajorClearPx = normalizePositiveInt(opts?.dotMajorClearPx, DEFAULT_DOT_MAJOR_CLEAR_PX)
  const showLabels = opts?.showLabels !== false

  const normalized = (Array.isArray(markers) ? markers : [])
    .map((m, idx) => ({
      key: String(m.key || `mk-${idx}`),
      ratio: clamp01(m.ratio),
      label: String(m.label ?? '').trim(),
      isMajor: Boolean(m.isMajor),
      order: idx,
    }))
    .sort((a, b) => (a.ratio !== b.ratio ? a.ratio - b.ratio : a.order - b.order))

  const majors: VerticalRulerMajor[] = []
  if (showLabels && normalized.length > 0) {
    const seenLabels = new Set<string>()
    const candidates: Array<{ key: string; label: string; ratio: number; yPx: number }> = []
    for (let i = 0; i < normalized.length; i++) {
      const m = normalized[i]
      if (!m.isMajor || !m.label || seenLabels.has(m.label)) continue
      seenLabels.add(m.label)
      candidates.push({
        key: `m-${m.key}`,
        label: m.label,
        ratio: m.ratio,
        yPx: m.ratio * safeHeight,
      })
    }

    for (let i = 0; i < candidates.length; i++) {
      const cur = candidates[i]
      const prev = majors[majors.length - 1]
      if (!prev || Math.abs(cur.yPx - prev.yPx) >= majorMinGapPx) {
        majors.push(cur)
      } else if (i === candidates.length - 1 && majors.length > 1) {
        const beforePrev = majors[majors.length - 2]
        if (Math.abs(cur.yPx - beforePrev.yPx) >= majorMinGapPx) {
          majors[majors.length - 1] = cur
        }
      }
    }
  }

  const dots: VerticalRulerDot[] = []
  for (let i = 0; i < normalized.length; i++) {
    const m = normalized[i]
    const yPx = m.ratio * safeHeight
    if (!isClearOfMajors(yPx, majors, dotMajorClearPx)) continue
    if (!isClearOfDots(yPx, dots, dotMinGapPx)) continue
    dots.push({ key: `d-${m.key}`, ratio: m.ratio, yPx })
  }

  // 当标记为空或过于稀疏时，均匀补足圆点以保持虚点时间轴美学
  const sparseTarget = Math.min(
    FALLBACK_MAX_DOT_COUNT,
    Math.max(FALLBACK_MIN_DOT_COUNT, Math.floor(safeHeight / Math.max(dotMinGapPx * 2.5, 32))),
  )
  if (dots.length < sparseTarget && safeHeight >= dotMinGapPx) {
    const slotCount = Math.min(
      FALLBACK_MAX_DOT_COUNT,
      Math.max(sparseTarget, Math.floor(safeHeight / Math.max(dotMinGapPx * 2, 24))),
    )
    for (let i = 1; i <= slotCount; i++) {
      const ratio = i / (slotCount + 1)
      const yPx = ratio * safeHeight
      if (!isClearOfMajors(yPx, majors, dotMajorClearPx)) continue
      if (!isClearOfDots(yPx, dots, dotMinGapPx)) continue
      dots.push({ key: `d-fb-${i}`, ratio, yPx })
    }
    dots.sort((a, b) => a.yPx - b.yPx)
  }

  return { majors, dots }
}

/** 为图库聚簇视图生成垂直标尺标记（支持最近更新/最近入库/作品数/名称排序） */
export function buildFolderClusterRulerMarkers(
  placedClusters: readonly FolderClusterRulerInput[],
  maxScrollY: number,
  sortBy: FolderClusterRulerSortBy,
): VerticalRulerMarker[] {
  if (!Array.isArray(placedClusters) || placedClusters.length === 0) return []
  const denom = Math.max(1, Number.isFinite(maxScrollY) ? maxScrollY : 0)
  const markers: VerticalRulerMarker[] = []
  let lastMajorLabel = ''

  for (let i = 0; i < placedClusters.length; i++) {
    const cluster = placedClusters[i]
    const ratio = clamp01(cluster.y / denom)
    const name = String(cluster.label || cluster.rawName || '').trim() || '未命名'
    const workCount = Math.max(0, Math.round(Number(cluster.workCount || 0)))
    let label = ''
    let isMajor = false
    let detail = `${name} · ${workCount} 作品`

    if (sortBy === 'published_desc' || sortBy === 'crawled_desc' || sortBy === 'updated_desc') {
      const rawTs = sortBy === 'published_desc'
        ? cluster.publishedAt
        : (cluster.crawledAt ?? cluster.updatedAt)
      const tsMs = normalizeRulerTimestampMs(rawTs)
      if (tsMs > 0) {
        const d = new Date(tsMs)
        const year = String(d.getFullYear())
        const month = String(d.getMonth() + 1).padStart(2, '0')
        label = year
        detail = `${year}-${month} · ${name}`
        if (year !== lastMajorLabel) {
          isMajor = true
          lastMajorLabel = year
        }
      }
    } else if (sortBy === 'name_asc') {
      const bucket = resolveInitialBucket(name)
      label = bucket
      if (i === 0 || bucket !== lastMajorLabel) {
        isMajor = true
        lastMajorLabel = bucket
      }
    } else {
      const band = formatWorkCountBand(workCount)
      label = band
      if (i === 0 || band !== lastMajorLabel) {
        isMajor = true
        lastMajorLabel = band
      }
    }

    markers.push({
      key: String(cluster.key || `cluster-${i}`),
      ratio,
      label,
      isMajor,
      detail,
    })
  }

  return markers
}

/** 按当前显示顺序为分组思维导图创作者列表生成垂直标尺标记 */
export function buildMindMapCreatorRulerMarkers(
  creators: readonly MindMapCreatorRulerInput[],
): VerticalRulerMarker[] {
  if (!Array.isArray(creators) || creators.length === 0) return []
  const count = creators.length
  return creators.map((creator, idx) => {
    const displayName = String(creator.display_name || creator.handle || '').trim() || '未命名'
    const workCount = Math.max(0, Math.round(Number(creator.work_count || 0)))
    const ratio = count <= 1 ? 0 : idx / (count - 1)
    const label = buildShortCreatorLabel(displayName)
    return {
      key: `${String(creator.source || '').trim()}:${String(creator.id ?? idx)}`,
      ratio,
      label,
      isMajor: Boolean(label),
      detail: `${displayName} · ${workCount} 作品`,
    }
  })
}

/** 根据进度查找最近的标尺气泡文本（优先 detail，其次 label） */
export function resolveNearestRulerDetail(
  markers: readonly VerticalRulerMarker[] | undefined,
  progress: number,
): string {
  if (!Array.isArray(markers) || markers.length === 0) return ''
  const target = clamp01(progress)
  let best = markers[0]
  let bestDist = Math.abs(clamp01(best.ratio) - target)
  for (let i = 1; i < markers.length; i++) {
    const dist = Math.abs(clamp01(markers[i].ratio) - target)
    if (dist < bestDist) {
      best = markers[i]
      bestDist = dist
    }
  }
  return String(best.detail || best.label || '').trim()
}
