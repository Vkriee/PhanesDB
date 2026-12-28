// @role: 搜索结果「作品 / 图集 / 作者」页签枚举、work_kind 映射、能力驱动默认页解析与标题/空态纯函数
export type SearchResultTab = 'works' | 'galleries' | 'creators'
export type WorkKindFilter = 'all' | 'works' | 'galleries'

export interface SearchResultTabOption {
  id: SearchResultTab
  label: string
}

export interface SourceCapabilityLike {
  work_as_folder?: boolean
}

export interface PluginCapabilityLike {
  id?: string
  source?: string
  manifest?: SourceCapabilityLike | null
}

export const SEARCH_RESULT_TABS: ReadonlyArray<SearchResultTabOption> = Object.freeze([
  { id: 'works', label: '作品' },
  { id: 'galleries', label: '图集' },
  { id: 'creators', label: '作者' },
])

const VALID_TABS = new Set<string>(['works', 'galleries', 'creators'])
const VALID_WORK_KINDS = new Set<string>(['all', 'works', 'galleries'])
const SOURCE_TOKEN_RE = /(?:^|[\s(])(-)?source:\s*(?:"([^"]+)"|'([^']+)'|([^\s()]+))/gi
const VALID_SOURCE_ID_RE = /^[a-z0-9_-]+$/i
const NUMBER_FORMATTER = new Intl.NumberFormat('en-US')

function formatCount(value: number): string {
  const safe = Number.isFinite(value) ? Math.max(0, Math.floor(value)) : 0
  return NUMBER_FORMATTER.format(safe)
}

export function normalizeSearchResultTab(tab: unknown): SearchResultTab {
  const raw = typeof tab === 'string' ? tab.trim().toLowerCase() : ''
  return VALID_TABS.has(raw) ? (raw as SearchResultTab) : 'works'
}

export function normalizeWorkKind(value: unknown): WorkKindFilter {
  const raw = typeof value === 'string' ? value.trim().toLowerCase() : ''
  return VALID_WORK_KINDS.has(raw) ? (raw as WorkKindFilter) : 'all'
}

/** 收藏夹模式固定返回 'all'，搜索「图集」返回 'galleries'，其余返回 'works'。 */
export function workKindForSearchTab(tab: SearchResultTab, isFavorites?: boolean): WorkKindFilter {
  if (isFavorites) return 'all'
  return normalizeSearchResultTab(tab) === 'galleries' ? 'galleries' : 'works'
}

/** 从插件清单构建 source/id -> { work_as_folder } 能力映射（零站点名硬编码）。 */
export function buildCapabilitiesBySource(
  plugins?: ReadonlyArray<PluginCapabilityLike> | null,
): Record<string, SourceCapabilityLike> {
  const map: Record<string, SourceCapabilityLike> = {}
  if (!Array.isArray(plugins)) return map
  for (const p of plugins) {
    if (!p || !p.manifest || typeof p.manifest.work_as_folder !== 'boolean') continue
    const cap: SourceCapabilityLike = { work_as_folder: p.manifest.work_as_folder }
    const src = String(p.source || '').trim().toLowerCase()
    const id = String(p.id || '').trim().toLowerCase()
    if (src) map[src] = cap
    if (id && !map[id]) map[id] = cap
  }
  return map
}

/** 解析查询串中的单个正向 `source:xxx` 过滤；存在否定或多源歧义时返回空串。 */
export function extractQuerySourceFilter(query: string): string {
  const text = String(query || '')
  if (!text.trim()) return ''
  const found = new Set<string>()
  SOURCE_TOKEN_RE.lastIndex = 0
  let match: RegExpExecArray | null
  while ((match = SOURCE_TOKEN_RE.exec(text)) !== null) {
    const isMinus = Boolean(match[1])
    const tokenStart = match.index + match[0].toLowerCase().indexOf('source:')
    const prefix = text.slice(0, tokenStart)
    const isNotPrefix = /\bNOT\s+$/i.test(prefix)
    const rawVal = String(match[2] ?? match[3] ?? match[4] ?? '').trim().toLowerCase()
    if (isMinus || isNotPrefix) return ''
    if (!rawVal || !VALID_SOURCE_ID_RE.test(rawVal)) return ''
    found.add(rawVal)
    if (found.size > 1) return ''
  }
  return found.size === 1 ? Array.from(found)[0] : ''
}

/** 严格依据能力映射中的 work_as_folder 判定来源是否为图集型站点（零硬编码）。 */
export function isFolderSource(
  source: string,
  capabilitiesBySource?: Record<string, SourceCapabilityLike> | null,
): boolean {
  const src = String(source || '').trim().toLowerCase()
  if (!src || !capabilitiesBySource) return false
  if (Object.prototype.hasOwnProperty.call(capabilitiesBySource, src)) {
    return capabilitiesBySource[src]?.work_as_folder === true
  }
  for (const [k, v] of Object.entries(capabilitiesBySource)) {
    if (k.trim().toLowerCase() === src) {
      return v?.work_as_folder === true
    }
  }
  return false
}

/** 按显式 sourceFilter 或查询串 `source:` 解析新搜索默认页签；图集源默认进 'galleries'。 */
export function resolveDefaultSearchTab(
  sourceFilter: string,
  query: string,
  capabilitiesBySource?: Record<string, SourceCapabilityLike> | null,
): SearchResultTab {
  const direct = String(sourceFilter || '').trim().toLowerCase()
  if (direct) {
    return isFolderSource(direct, capabilitiesBySource) ? 'galleries' : 'works'
  }
  const fromQuery = extractQuerySourceFilter(query)
  if (fromQuery && isFolderSource(fromQuery, capabilitiesBySource)) {
    return 'galleries'
  }
  return 'works'
}

export function buildSearchScrollKey(tab: SearchResultTab | undefined, query: string): string {
  return `search:${normalizeSearchResultTab(tab)}:${query}`
}

export function formatSearchTabCount(tab: SearchResultTab, count: number, loading?: boolean): string {
  if (tab === 'creators') {
    return loading ? '检索中...' : `${formatCount(count)} 位`
  }
  return `${formatCount(count)} 项`
}

export function getSearchTabHeading(
  tab: SearchResultTab,
  options?: { isFavorites?: boolean; isAiSearch?: boolean; favoritesLabel?: string },
): string {
  if (options?.isFavorites) return options.favoritesLabel || '收藏图鉴'
  const norm = normalizeSearchResultTab(tab)
  if (norm === 'creators') return '匹配作者'
  if (norm === 'galleries') return options?.isAiSearch ? 'AI 自然语言图集' : '图集结果'
  return options?.isAiSearch ? 'AI 自然语言搜图' : '搜索结果'
}

export function formatSearchTabTitle(tab: SearchResultTab, count: number, isFavorites?: boolean): string {
  if (isFavorites) return `收藏图鉴 · ${formatCount(count)}`
  const norm = normalizeSearchResultTab(tab)
  return `${getSearchTabHeading(norm)} · ${formatSearchTabCount(norm, count)}`
}

export function getSearchTabEmptyText(tab: SearchResultTab, isFavorites?: boolean): string {
  if (isFavorites) return '收藏图鉴为空'
  const norm = normalizeSearchResultTab(tab)
  if (norm === 'creators') return '未匹配到作者 · 可调整关键词或按鼠标侧键返回'
  if (norm === 'galleries') return '未匹配到图集 · 可调整描述或按鼠标侧键返回'
  return '未匹配到作品 · 可调整描述或按鼠标侧键返回'
}

export function getSearchTabLoadingText(
  tab: SearchResultTab,
  options?: { isFavorites?: boolean; aiLoading?: boolean },
): string {
  if (options?.isFavorites) return '加载收藏图鉴中...'
  if (options?.aiLoading) return '正在解析搜索意图...'
  const norm = normalizeSearchResultTab(tab)
  if (norm === 'creators') return '正在检索作者...'
  if (norm === 'galleries') return '正在检索图集...'
  return '正在检索作品...'
}

export function getSearchTabListTitle(
  tab: SearchResultTab,
  options?: { isFavorites?: boolean; aiRawQuery?: string; authorHandle?: string; searchQuery?: string },
): string {
  if (options?.isFavorites) return '收藏图鉴'
  const fallback = normalizeSearchResultTab(tab) === 'galleries' ? '图集结果' : '搜索结果'
  return options?.aiRawQuery || options?.authorHandle || options?.searchQuery || fallback
}
