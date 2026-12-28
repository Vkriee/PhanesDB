// @role: 沉浸空间搜索坞媒体类型循环切换纯函数与元数据配置

export type SearchDockMediaType = 'all' | 'image' | 'video'

export interface SearchDockMediaOption {
  value: SearchDockMediaType
  label: string
  iconKey: 'tbGrid' | 'gallery' | 'vidPlay'
}

export const SEARCH_DOCK_MEDIA_OPTIONS: readonly SearchDockMediaOption[] = [
  { value: 'all', label: '全部', iconKey: 'tbGrid' },
  { value: 'image', label: '图片', iconKey: 'gallery' },
  { value: 'video', label: '视频', iconKey: 'vidPlay' },
] as const

export function normalizeSearchDockMediaType(value: unknown): SearchDockMediaType {
  return value === 'image' || value === 'video' ? value : 'all'
}

export function getSearchDockMediaOption(value: unknown): SearchDockMediaOption {
  const normalized = normalizeSearchDockMediaType(value)
  return SEARCH_DOCK_MEDIA_OPTIONS.find((item) => item.value === normalized) ?? SEARCH_DOCK_MEDIA_OPTIONS[0]
}

export function getNextSearchDockMediaType(current: unknown): SearchDockMediaType {
  const normalized = normalizeSearchDockMediaType(current)
  const idx = SEARCH_DOCK_MEDIA_OPTIONS.findIndex((item) => item.value === normalized)
  return SEARCH_DOCK_MEDIA_OPTIONS[(idx + 1) % SEARCH_DOCK_MEDIA_OPTIONS.length].value
}

export function getSearchDockMediaCycleTip(current: unknown): string {
  const currentOpt = getSearchDockMediaOption(current)
  const nextOpt = getSearchDockMediaOption(getNextSearchDockMediaType(currentOpt.value))
  return `媒体类型：${currentOpt.label}（点击切换为${nextOpt.label}）`
}
