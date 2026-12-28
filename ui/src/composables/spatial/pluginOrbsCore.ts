// @role: 悬浮球插件分布、安全区飘浮数学、拖拽判定与状态纯函数
import type { PluginBadgeTone, PluginItem } from '../../types/plugin.ts'

export type OrbSide = 'left' | 'right'

export interface OrbPoint {
  x: number
  y: number
}

export interface OrbRect {
  minX: number
  maxX: number
  minY: number
  maxY: number
}

export interface OrbFloatMetrics {
  orbSize: number
  sideSafeWidth: number
  edgeMargin: number
  innerMargin: number
  verticalMargin: number
  anchorGap: number
  anchorStaggerX: number
  minSeparation: number
  driftRadiusX: number
  driftRadiusY: number
  dragThresholdPx: number
}

export const DEFAULT_ORB_FLOAT_METRICS: Readonly<OrbFloatMetrics> = {
  orbSize: 48,
  sideSafeWidth: 97, // Aligned with spatial default padding_left / padding_right = 97px
  edgeMargin: 10,
  innerMargin: 4,
  verticalMargin: 20,
  anchorGap: 24,
  anchorStaggerX: 5,
  minSeparation: 60,
  driftRadiusX: 16,
  driftRadiusY: 24,
  dragThresholdPx: 5,
}

const VALID_BADGE_TONES: ReadonlySet<PluginBadgeTone> = new Set([
  'accent',
  'info',
  'warning',
  'danger',
  'purple',
])

export function filterVisibleOrbPlugins(
  plugins: readonly PluginItem[],
  hiddenPlugins?: readonly string[],
): PluginItem[] {
  if (!Array.isArray(plugins) || plugins.length === 0) {
    return []
  }
  if (!Array.isArray(hiddenPlugins) || hiddenPlugins.length === 0) {
    return plugins.slice()
  }
  const hiddenSet = new Set(hiddenPlugins)
  return plugins.filter((plugin) => !hiddenSet.has(plugin.id))
}

export function splitPluginsBalanced(
  plugins: readonly PluginItem[],
): { left: PluginItem[]; right: PluginItem[] } {
  if (!Array.isArray(plugins) || plugins.length === 0) {
    return { left: [], right: [] }
  }
  const leftCount = Math.ceil(plugins.length / 2)
  return {
    left: plugins.slice(0, leftCount),
    right: plugins.slice(leftCount),
  }
}

export function resolvePluginBadgeTone(
  plugin: Pick<PluginItem, 'manifest'>,
): PluginBadgeTone {
  const tone = plugin?.manifest?.badge_tone
  if (tone && VALID_BADGE_TONES.has(tone)) {
    return tone
  }
  return 'accent'
}

export function isPluginOrbRunning(
  plugin: PluginItem,
  anyHunterRunning = false,
): boolean {
  if (plugin.id === 'hunter' && plugin.manifest.hide_generic_controls) {
    return Boolean(anyHunterRunning)
  }
  return plugin.status?.state === 'running'
}

export function computePluginProgressRatio(plugin: PluginItem): number | null {
  if (plugin.status?.state !== 'running') {
    return null
  }
  const users = Number(plugin.status.users)
  const completed = Number(plugin.status.completed_users)
  if (!Number.isFinite(users) || !Number.isFinite(completed) || users <= 0) {
    return null
  }
  return Math.min(1, Math.max(0, completed / users))
}

export function getPluginOrbQueueCount(plugin: PluginItem): number {
  const raw = Number(plugin.status?.queue_size ?? plugin.status?.queue?.length ?? 0)
  return Number.isFinite(raw) ? Math.max(0, raw) : 0
}

export function formatPluginOrbStatusText(
  plugin: PluginItem,
  running: boolean,
  queueCount: number,
): string {
  if (running) {
    const activeTask = plugin.status?.active_task
    const displayLabel = activeTask?.display_label?.trim()
    if (activeTask?.is_single && displayLabel) {
      return `同步中 · ${displayLabel}`
    }
    const ratio = computePluginProgressRatio(plugin)
    if (ratio !== null) {
      return `运行中 · ${Math.round(ratio * 100)}%`
    }
    return '运行中'
  }
  if (queueCount > 0) {
    return `排队 ${queueCount}`
  }
  return '空闲'
}

export interface RunningCrawlerPill {
  id: string
  name: string
  meta: string
  tone: PluginBadgeTone
  tooltip: string
  ariaLabel: string
  queueCount: number
  ratio: number | null
}

export function selectRunningCrawlerPills(
  plugins: readonly PluginItem[],
  anyHunterRunning = false,
): RunningCrawlerPill[] {
  if (!Array.isArray(plugins) || plugins.length === 0) {
    return []
  }
  const pills: RunningCrawlerPill[] = []
  for (const plugin of plugins) {
    if (!isPluginOrbRunning(plugin, anyHunterRunning)) continue
    const name = plugin.manifest?.short_name?.trim() || plugin.manifest?.name?.trim() || plugin.id
    const tone = resolvePluginBadgeTone(plugin)
    const isHunterDelegated = plugin.id === 'hunter' && Boolean(plugin.manifest?.hide_generic_controls)
    const ratio = isHunterDelegated ? null : computePluginProgressRatio(plugin)
    const queueCount = isHunterDelegated ? 0 : getPluginOrbQueueCount(plugin)
    const users = Number(plugin.status?.users)
    const completed = Number(plugin.status?.completed_users)
    const meta =
      ratio !== null && Number.isFinite(users) && Number.isFinite(completed) && users > 0
        ? `${Math.min(Math.round(users), Math.max(0, Math.round(completed)))}/${Math.round(users)}`
        : '运行中'
    const statusText = isHunterDelegated
      ? '运行中'
      : formatPluginOrbStatusText(plugin, true, queueCount)

    const tipParts: string[] = [name, statusText]
    if (!isHunterDelegated) {
      const activeTaskLabel = plugin.status?.active_task?.display_label?.trim()
      const activeTarget = plugin.status?.active_target?.trim()
      if (activeTaskLabel && !statusText.includes(activeTaskLabel)) {
        tipParts.push(`当前：${activeTaskLabel}`)
      } else if (!activeTaskLabel && activeTarget && !statusText.includes(activeTarget)) {
        tipParts.push(`当前：${activeTarget}`)
      }
      if (queueCount > 0) {
        tipParts.push(`排队 ${queueCount}`)
      }
    }

    const queueSuffix = queueCount > 0 ? `，排队 ${queueCount}` : ''
    pills.push({
      id: plugin.id,
      name,
      meta,
      tone,
      tooltip: `${tipParts.join(' · ')}（点击打开控台）`,
      ariaLabel: `打开${name}控台（${statusText}${queueSuffix}）`,
      queueCount,
      ratio,
    })
  }
  return pills
}

function resolveMetrics(overrides?: Partial<OrbFloatMetrics>): OrbFloatMetrics {
  return {
    ...DEFAULT_ORB_FLOAT_METRICS,
    ...overrides,
  }
}

function clampAxis(value: number, min: number, max: number): number {
  const lo = Math.min(min, max)
  const hi = Math.max(min, max)
  if (!Number.isFinite(value)) {
    return (lo + hi) * 0.5
  }
  if (value < lo) return lo
  if (value > hi) return hi
  return value
}

export function clampOrbPoint(point: OrbPoint, rect: OrbRect): OrbPoint {
  return {
    x: clampAxis(point.x, rect.minX, rect.maxX),
    y: clampAxis(point.y, rect.minY, rect.maxY),
  }
}

export function computeOrbViewportSafeRect(
  width: number,
  height: number,
  metrics?: Partial<OrbFloatMetrics>,
): OrbRect {
  const m = resolveMetrics(metrics)
  const safeW = Number.isFinite(width) && width > 0 ? width : 0
  const safeH = Number.isFinite(height) && height > 0 ? height : 0

  const maxAvailableX = Math.max(0, safeW - m.orbSize)
  const maxAvailableY = Math.max(0, safeH - m.orbSize)

  const minX = safeW >= m.orbSize + m.edgeMargin * 2 ? m.edgeMargin : maxAvailableX * 0.5
  const maxX = safeW >= m.orbSize + m.edgeMargin * 2 ? safeW - m.orbSize - m.edgeMargin : minX

  const minY = safeH >= m.orbSize + m.verticalMargin * 2 ? m.verticalMargin : maxAvailableY * 0.5
  const maxY = safeH >= m.orbSize + m.verticalMargin * 2 ? safeH - m.orbSize - m.verticalMargin : minY

  return { minX, maxX, minY, maxY }
}

export function computeOrbSideSafeRect(
  side: OrbSide,
  width: number,
  height: number,
  metrics?: Partial<OrbFloatMetrics>,
): OrbRect {
  const m = resolveMetrics(metrics)
  const viewport = computeOrbViewportSafeRect(width, height, m)

  if (side === 'left') {
    const rawMaxX = m.sideSafeWidth - m.orbSize - m.innerMargin
    const maxX = clampAxis(rawMaxX, viewport.minX, viewport.maxX)
    return {
      minX: viewport.minX,
      maxX,
      minY: viewport.minY,
      maxY: viewport.maxY,
    }
  }

  const rawMinX = width - m.sideSafeWidth + m.innerMargin
  const minX = clampAxis(rawMinX, viewport.minX, viewport.maxX)
  return {
    minX,
    maxX: viewport.maxX,
    minY: viewport.minY,
    maxY: viewport.maxY,
  }
}

export function computeDefaultOrbAnchors(
  side: OrbSide,
  count: number,
  width: number,
  height: number,
  metrics?: Partial<OrbFloatMetrics>,
): OrbPoint[] {
  if (!Number.isFinite(count) || count <= 0) {
    return []
  }
  const n = Math.floor(count)
  const m = resolveMetrics(metrics)
  const rect = computeOrbSideSafeRect(side, width, height, m)

  const idealStep = m.orbSize + m.anchorGap
  const spanY = Math.max(0, rect.maxY - rect.minY)
  const stepY = n > 1 ? Math.min(idealStep, spanY / (n - 1)) : 0
  const totalSpan = stepY * (n - 1)
  const startY = rect.minY + (spanY - totalSpan) * 0.5

  const centerX = (rect.minX + rect.maxX) * 0.5
  const maxStagger = Math.min(m.anchorStaggerX, (rect.maxX - rect.minX) * 0.5)
  const anchors: OrbPoint[] = []

  for (let i = 0; i < n; i += 1) {
    const dir = i % 2 === 0 ? -1 : 1
    const stagger = n > 1 ? dir * maxStagger * (side === 'left' ? 1 : -1) : 0
    anchors.push(
      clampOrbPoint(
        {
          x: centerX + stagger,
          y: startY + i * stepY,
        },
        rect,
      ),
    )
  }

  return anchors
}

export function computeOrbLocalDriftRect(
  anchor: OrbPoint,
  bounds: OrbRect,
  metrics?: Partial<OrbFloatMetrics>,
): OrbRect {
  const m = resolveMetrics(metrics)
  const safeAnchor = clampOrbPoint(anchor, bounds)
  const minX = Math.max(bounds.minX, safeAnchor.x - Math.max(0, m.driftRadiusX))
  const maxX = Math.min(bounds.maxX, safeAnchor.x + Math.max(0, m.driftRadiusX))
  const minY = Math.max(bounds.minY, safeAnchor.y - Math.max(0, m.driftRadiusY))
  const maxY = Math.min(bounds.maxY, safeAnchor.y + Math.max(0, m.driftRadiusY))

  return {
    minX: Math.min(minX, maxX),
    maxX: Math.max(minX, maxX),
    minY: Math.min(minY, maxY),
    maxY: Math.max(minY, maxY),
  }
}

export function pickNextOrbTarget(
  driftRect: OrbRect,
  current: OrbPoint,
  rand: () => number = Math.random,
): OrbPoint {
  const spanX = Math.max(0, driftRect.maxX - driftRect.minX)
  const spanY = Math.max(0, driftRect.maxY - driftRect.minY)
  if (spanX === 0 && spanY === 0) {
    return { x: driftRect.minX, y: driftRect.minY }
  }

  const minHop = Math.min(18, Math.hypot(spanX, spanY) * 0.35)
  let best = clampOrbPoint(
    {
      x: driftRect.minX + rand() * spanX,
      y: driftRect.minY + rand() * spanY,
    },
    driftRect,
  )
  let bestDist = Math.hypot(best.x - current.x, best.y - current.y)

  for (let i = 0; i < 4 && bestDist < minHop; i += 1) {
    const candidate = clampOrbPoint(
      {
        x: driftRect.minX + rand() * spanX,
        y: driftRect.minY + rand() * spanY,
      },
      driftRect,
    )
    const dist = Math.hypot(candidate.x - current.x, candidate.y - current.y)
    if (dist > bestDist) {
      best = candidate
      bestDist = dist
    }
  }

  return best
}

export function stepOrbPosition(
  current: OrbPoint,
  target: OrbPoint,
  dtSeconds: number,
  smoothingRate = 0.62,
): OrbPoint {
  if (!Number.isFinite(dtSeconds) || dtSeconds <= 0) {
    return { x: current.x, y: current.y }
  }
  const clampedDt = Math.min(dtSeconds, 0.1)
  const rate = Number.isFinite(smoothingRate) && smoothingRate > 0 ? smoothingRate : 0.62
  const alpha = 1 - Math.exp(-rate * clampedDt)
  return {
    x: current.x + (target.x - current.x) * alpha,
    y: current.y + (target.y - current.y) * alpha,
  }
}

export function applyOrbRepulsion(
  positions: readonly OrbPoint[],
  boundsList: readonly OrbRect[],
  minSeparation = DEFAULT_ORB_FLOAT_METRICS.minSeparation,
  strength = 0.35,
  pinnedIndices?: ReadonlySet<number>,
): OrbPoint[] {
  const n = positions.length
  if (n === 0) return []
  const next = positions.map((pos, idx) =>
    boundsList[idx] ? clampOrbPoint(pos, boundsList[idx]) : { x: pos.x, y: pos.y },
  )
  if (n === 1 || !Number.isFinite(minSeparation) || minSeparation <= 0 || strength <= 0) {
    return next
  }

  const clampedStrength = Math.min(1, Math.max(0, strength))
  for (let i = 0; i < n; i += 1) {
    for (let j = i + 1; j < n; j += 1) {
      const aPinned = Boolean(pinnedIndices?.has(i))
      const bPinned = Boolean(pinnedIndices?.has(j))
      if (aPinned && bPinned) continue

      const dx = next[j].x - next[i].x
      const dy = next[j].y - next[i].y
      const dist = Math.hypot(dx, dy)
      if (dist >= minSeparation) continue

      const overlap = (minSeparation - dist) * clampedStrength
      const ux = dist < 0.001 ? 0 : dx / dist
      const uy = dist < 0.001 ? 1 : dy / dist

      if (aPinned) {
        next[j].x += ux * overlap
        next[j].y += uy * overlap
      } else if (bPinned) {
        next[i].x -= ux * overlap
        next[i].y -= uy * overlap
      } else {
        const half = overlap * 0.5
        next[i].x -= ux * half
        next[i].y -= uy * half
        next[j].x += ux * half
        next[j].y += uy * half
      }
    }
  }

  for (let i = 0; i < n; i += 1) {
    if (boundsList[i]) {
      next[i] = clampOrbPoint(next[i], boundsList[i])
    }
  }
  return next
}

export function exceedsOrbDragThreshold(
  start: OrbPoint,
  current: OrbPoint,
  thresholdPx = DEFAULT_ORB_FLOAT_METRICS.dragThresholdPx,
): boolean {
  const threshold = Number.isFinite(thresholdPx) && thresholdPx >= 0
    ? thresholdPx
    : DEFAULT_ORB_FLOAT_METRICS.dragThresholdPx
  return Math.hypot(current.x - start.x, current.y - start.y) > threshold
}

export function clampDraggedAnchorOnResize(
  anchor: OrbPoint,
  width: number,
  height: number,
  metrics?: Partial<OrbFloatMetrics>,
): OrbPoint {
  return clampOrbPoint(anchor, computeOrbViewportSafeRect(width, height, metrics))
}

export function resolveOrbDisplaySide(
  orbX: number,
  containerWidth: number,
  orbSize = DEFAULT_ORB_FLOAT_METRICS.orbSize,
): OrbSide {
  return orbX + orbSize * 0.5 < containerWidth * 0.5 ? 'left' : 'right'
}
