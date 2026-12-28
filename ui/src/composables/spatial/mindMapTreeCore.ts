// @role: 横向贝塞尔思维导图文件树节点构建与连线坐标纯计算
import type { CreatorItem } from '../../types/media.ts'
import type { PluginBadgeTone, PluginItem } from '../../types/plugin.ts'
import type { SourceDisplayMeta } from '../../types/system.ts'

export interface MindMapSiteNode {
  source: string
  label: string
  badge: string
  badgeTone: PluginBadgeTone
  workAsFolder: boolean
  isLocalFolder?: boolean
  creators: CreatorItem[]
  creatorCount: number
  workCount: number
  mediaCount: number
}

export interface MindMapTotals {
  siteCount: number
  creatorCount: number
  workCount: number
  mediaCount: number
}

const VALID_BADGE_TONES: ReadonlySet<PluginBadgeTone> = new Set([
  'accent',
  'info',
  'warning',
  'danger',
  'purple',
])

export function normalizeBadgeTone(tone?: string | null): PluginBadgeTone {
  if (tone && VALID_BADGE_TONES.has(tone as PluginBadgeTone)) {
    return tone as PluginBadgeTone
  }
  return 'accent'
}

function toSafeCount(value: unknown): number {
  const n = Number(value)
  return Number.isFinite(n) && n > 0 ? n : 0
}

function resolveMetaSortOrder(meta?: SourceDisplayMeta): number {
  return typeof meta?.sort_order === 'number' && Number.isFinite(meta.sort_order)
    ? meta.sort_order
    : 1000
}

function buildSiteNode(
  source: string,
  rawCreators: readonly CreatorItem[] | undefined,
  plugin?: PluginItem,
  meta?: SourceDisplayMeta,
): MindMapSiteNode {
  const manifest = plugin?.manifest
  const creators = Array.isArray(rawCreators) ? [...rawCreators] : []
  let workCount = 0
  let mediaCount = 0
  for (let i = 0; i < creators.length; i++) {
    const c = creators[i]
    workCount += toSafeCount(c?.work_count)
    mediaCount += toSafeCount(c?.media_count)
  }

  const label =
    manifest?.library_tree_label ||
    manifest?.short_name ||
    manifest?.name ||
    meta?.label ||
    meta?.short_name ||
    source
  const fallbackBadge = source.slice(0, 2).toUpperCase() || '?'
  const badge = manifest?.badge || meta?.badge || fallbackBadge

  return {
    source,
    label,
    badge,
    badgeTone: normalizeBadgeTone(manifest?.badge_tone || meta?.badge_tone),
    workAsFolder: Boolean(manifest?.work_as_folder),
    isLocalFolder: Boolean(meta?.is_local_folder),
    creators,
    creatorCount: creators.length,
    workCount,
    mediaCount,
  }
}

export function buildMindMapSites(
  creatorsTree: Record<string, CreatorItem[]> | null | undefined,
  plugins: readonly PluginItem[] | null | undefined,
  sourceMeta: Record<string, SourceDisplayMeta> | null | undefined = {},
): { sites: MindMapSiteNode[]; totals: MindMapTotals } {
  const emptyTotals: MindMapTotals = {
    siteCount: 0,
    creatorCount: 0,
    workCount: 0,
    mediaCount: 0,
  }
  const safeTree = creatorsTree && typeof creatorsTree === 'object' ? creatorsTree : {}
  const metaMap = new Map<string, { rawKey: string; meta: SourceDisplayMeta }>()
  if (sourceMeta && typeof sourceMeta === 'object') {
    for (const [k, meta] of Object.entries(sourceMeta)) {
      const clean = String(k || '').trim()
      if (!clean || !meta) continue
      metaMap.set(clean.toLowerCase(), { rawKey: clean, meta })
    }
  }

  const pluginList = Array.isArray(plugins) ? plugins : []
  const seen = new Set<string>()
  const pluginNodes: MindMapSiteNode[] = []

  for (let i = 0; i < pluginList.length; i++) {
    const plugin = pluginList[i]
    const source = plugin?.source || plugin?.manifest?.source || plugin?.id || ''
    const norm = source.trim().toLowerCase()
    if (!norm || seen.has(norm)) continue
    if (!Object.prototype.hasOwnProperty.call(safeTree, source)) continue
    seen.add(norm)
    pluginNodes.push(buildSiteNode(source, safeTree[source], plugin, metaMap.get(norm)?.meta))
  }

  const extraEntries: Array<{ node: MindMapSiteNode; sortOrder: number; orderIdx: number }> = []
  const extraKeys = Object.keys(safeTree)
  for (let i = 0; i < extraKeys.length; i++) {
    const source = extraKeys[i]
    const norm = source.trim().toLowerCase()
    if (!norm || seen.has(norm)) continue
    seen.add(norm)
    const meta = metaMap.get(norm)?.meta
    extraEntries.push({
      node: buildSiteNode(source, safeTree[source], undefined, meta),
      sortOrder: resolveMetaSortOrder(meta),
      orderIdx: extraEntries.length,
    })
  }

  for (const [norm, entry] of metaMap.entries()) {
    if (seen.has(norm) || entry.meta.is_local_folder !== true) continue
    seen.add(norm)
    extraEntries.push({
      node: buildSiteNode(entry.rawKey, [], undefined, entry.meta),
      sortOrder: resolveMetaSortOrder(entry.meta),
      orderIdx: extraEntries.length,
    })
  }

  extraEntries.sort((a, b) => a.sortOrder - b.sortOrder || a.orderIdx - b.orderIdx)
  const allNodes = [...pluginNodes, ...extraEntries.map((e) => e.node)]
  if (allNodes.length === 0) {
    return { sites: [], totals: emptyTotals }
  }

  const visibleNodes = allNodes.filter((node) => node.creatorCount > 0 || Boolean(node.isLocalFolder))
  const sites = visibleNodes.length > 0 ? visibleNodes : allNodes

  let creatorCount = 0
  let workCount = 0
  let mediaCount = 0
  for (let i = 0; i < sites.length; i++) {
    creatorCount += sites[i].creatorCount
    workCount += sites[i].workCount
    mediaCount += sites[i].mediaCount
  }

  return {
    sites,
    totals: {
      siteCount: sites.length,
      creatorCount,
      workCount,
      mediaCount,
    },
  }
}

export function resolveInitialSelectedSource(
  sites: readonly MindMapSiteNode[],
  activeSource?: string,
): string {
  if (!Array.isArray(sites) || sites.length === 0) {
    return ''
  }
  if (activeSource && sites.some((site) => site.source === activeSource)) {
    return activeSource
  }
  const firstWithCreators = sites.find((site) => site.creatorCount > 0)
  return firstWithCreators ? firstWithCreators.source : sites[0].source
}

function sanitizeCoord(value: number): number {
  return Number.isFinite(value) ? value : 0
}

function formatCoord(value: number): string {
  const rounded = Math.round(sanitizeCoord(value) * 10) / 10
  return String(rounded === 0 ? 0 : rounded)
}

export const MIND_MAP_PANEL_HEIGHT_BASE = 560
export const DEFAULT_MIND_MAP_PANEL_HEIGHT = Math.round(MIND_MAP_PANEL_HEIGHT_BASE * 1.5)
export const MIND_MAP_PANEL_HEIGHT_LIMITS = {
  min: 320,
  max: 1200,
  step: 10,
} as const

export const DEFAULT_MIND_MAP_SCRIM_OPACITY = 0.72
export const MIND_MAP_SCRIM_OPACITY_LIMITS = {
  min: 0,
  max: 0.95,
  step: 0.01,
} as const

export function normalizeMindMapScrimOpacity(raw: unknown): number {
  if (typeof raw === 'boolean' || raw === null || raw === undefined || raw === '') {
    return DEFAULT_MIND_MAP_SCRIM_OPACITY
  }
  const num = Number(raw)
  if (!Number.isFinite(num)) {
    return DEFAULT_MIND_MAP_SCRIM_OPACITY
  }
  const clamped = Math.min(
    MIND_MAP_SCRIM_OPACITY_LIMITS.max,
    Math.max(MIND_MAP_SCRIM_OPACITY_LIMITS.min, num),
  )
  return Math.round(clamped * 100) / 100
}

export interface LibraryScrimState {
  visible: boolean
  variant: 'expanded' | 'docked' | 'hidden'
  opacity: number
  blankDismissVisible: boolean
}

export function resolveLibraryScrimState(input: {
  ready: boolean
  isMindMapStage: boolean
  isFolderStage: boolean
  isDetailOpen: boolean
  trashOpen: boolean
  scrimOpacity: unknown
}): LibraryScrimState {
  const opacity = normalizeMindMapScrimOpacity(input.scrimOpacity)
  if (!input.ready || input.isDetailOpen || input.trashOpen) {
    return { visible: false, variant: 'hidden', opacity, blankDismissVisible: false }
  }
  if (input.isMindMapStage) {
    return { visible: true, variant: 'expanded', opacity, blankDismissVisible: true }
  }
  if (input.isFolderStage) {
    return { visible: true, variant: 'docked', opacity, blankDismissVisible: false }
  }
  return { visible: false, variant: 'hidden', opacity, blankDismissVisible: false }
}

export const DOCKED_TREE_BREAKPOINT_PX = 1100

export const DOCKED_TREE_METRICS = {
  regular: {
    padLeft: 16,
    padRight: 8,
    padTop: 12,
    padBottom: 12,
    siteWidth: 196,
    siteHeight: 50,
    siteGapY: 6,
  },
  compact: {
    padLeft: 12,
    padRight: 6,
    padTop: 10,
    padBottom: 10,
    siteWidth: 158,
    siteHeight: 44,
    siteGapY: 5,
  },
} as const

export const DOCKED_RAIL_STAGE_PAD_LEFT = {
  regular: DOCKED_TREE_METRICS.regular.padLeft + DOCKED_TREE_METRICS.regular.siteWidth + DOCKED_TREE_METRICS.regular.padRight,
  compact: DOCKED_TREE_METRICS.compact.padLeft + DOCKED_TREE_METRICS.compact.siteWidth + DOCKED_TREE_METRICS.compact.padRight,
} as const

export interface DockedMindMapNodePos {
  source: string
  x: number
  y: number
  width: number
  height: number
  active: boolean
  isCreatorSite: boolean
}

export interface DockedMindMapLayout {
  width: number
  height: number
  compact: boolean
  sites: DockedMindMapNodePos[]
}

export interface DockedMindMapLayoutOptions {
  activeSource?: string
  activeCreatorSource?: string
  compact?: boolean
}

export function normalizeMindMapPanelHeight(raw: unknown): number {
  if (typeof raw === 'boolean' || raw === null || raw === undefined || raw === '') {
    return DEFAULT_MIND_MAP_PANEL_HEIGHT
  }
  const num = Number(raw)
  if (!Number.isFinite(num)) {
    return DEFAULT_MIND_MAP_PANEL_HEIGHT
  }
  const rounded = Math.round(num)
  return Math.min(
    MIND_MAP_PANEL_HEIGHT_LIMITS.max,
    Math.max(MIND_MAP_PANEL_HEIGHT_LIMITS.min, rounded),
  )
}

export function clampMindMapPanelHeightToViewport(
  height: unknown,
  availableHeight?: number,
): number {
  const normalized = normalizeMindMapPanelHeight(height)
  if (typeof availableHeight !== 'number' || !Number.isFinite(availableHeight) || availableHeight <= 0) {
    return normalized
  }
  const safeMax = Math.max(120, Math.floor(availableHeight))
  return Math.min(normalized, safeMax)
}

export function computeDockedMindMapLayout(
  sites: readonly Pick<MindMapSiteNode, 'source'>[],
  options: DockedMindMapLayoutOptions = {},
): DockedMindMapLayout {
  const safeSites = Array.isArray(sites) ? sites : []
  const compact = Boolean(options.compact)
  const m = compact ? DOCKED_TREE_METRICS.compact : DOCKED_TREE_METRICS.regular

  const siteX = m.padLeft
  const width = m.padLeft + m.siteWidth + m.padRight

  const activeSource = options.activeSource || options.activeCreatorSource || ''
  const creatorSource = options.activeCreatorSource || ''

  const sitesTotalH =
    safeSites.length > 0
      ? safeSites.length * m.siteHeight + (safeSites.length - 1) * m.siteGapY
      : 0
  const height = m.padTop + sitesTotalH + m.padBottom

  const sitePositions: DockedMindMapNodePos[] = []
  for (let i = 0; i < safeSites.length; i++) {
    const site = safeSites[i]
    const y = m.padTop + i * (m.siteHeight + m.siteGapY)
    const isActive = Boolean(activeSource && site.source === activeSource)
    const isCreatorSite = Boolean(creatorSource && site.source === creatorSource)
    sitePositions.push({
      source: site.source,
      x: siteX,
      y,
      width: m.siteWidth,
      height: m.siteHeight,
      active: isActive,
      isCreatorSite,
    })
  }

  return {
    width,
    height,
    compact,
    sites: sitePositions,
  }
}

export function buildMindMapBezierPath(
  x1: number,
  y1: number,
  x2: number,
  y2: number,
): string {
  const sx1 = sanitizeCoord(x1)
  const sy1 = sanitizeCoord(y1)
  const sx2 = sanitizeCoord(x2)
  const sy2 = sanitizeCoord(y2)
  const cx = sx1 + (sx2 - sx1) * 0.5
  return `M ${formatCoord(sx1)} ${formatCoord(sy1)} C ${formatCoord(cx)} ${formatCoord(sy1)}, ${formatCoord(cx)} ${formatCoord(sy2)}, ${formatCoord(sx2)} ${formatCoord(sy2)}`
}
