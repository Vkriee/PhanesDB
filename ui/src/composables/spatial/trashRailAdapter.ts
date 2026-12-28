// @role: 沉浸空间回收站条目到横向网格卡片的纯函数适配器与批选工具
import type { TrashActionType, TrashItem, WorkItem } from '../../types/media.ts'

export type TrashActionFilter = 'all' | TrashActionType
export type TrashSortKey =
  | 'trashed_desc'
  | 'trashed_asc'
  | 'expires_asc'
  | 'published_desc'
  | 'published_asc'
  | 'likes_desc'

export interface TrashItemRef {
  id: number
  source: string
}

export interface TrashRailCardMeta {
  key: string
  id: number
  source: string
  title: string
  fallbackInitial: string
  actionType: TrashActionType
  actionLabel: string
  remainingDays: number
  remainingText: string
  remainingUrgent: boolean
  linkedCount: number
  linkedFolders: string[]
  lastError: string
  hasCoverHint: boolean
}

export interface TrashStageStats {
  count: number
  photos: number
  videos: number
  bytes: number
  retryCount: number
  expiringSoonCount: number
}

export const TRASH_ACTION_FILTER_OPTIONS: ReadonlyArray<{ label: string; value: TrashActionFilter }> = [
  { label: '全部', value: 'all' },
  { label: '删除', value: 'delete' },
  { label: '取消收藏', value: 'unfavorite' },
  { label: '黑名单', value: 'blacklist' },
]

export const TRASH_SORT_OPTIONS: ReadonlyArray<{ label: string; value: TrashSortKey }> = [
  { label: '移入最新', value: 'trashed_desc' },
  { label: '移入最早', value: 'trashed_asc' },
  { label: '即将清除', value: 'expires_asc' },
  { label: '发布最新', value: 'published_desc' },
  { label: '发布最早', value: 'published_asc' },
  { label: '最高点赞', value: 'likes_desc' },
]

const DEFAULT_FALLBACK_DIM = 1000
const EXPIRING_SOON_DAYS = 3

export function normalizeTrashSource(source: string | undefined | null): string {
  return String(source ?? '').trim().toLowerCase()
}

export function trashItemKey(item: Pick<WorkItem, 'id' | 'source'>): string {
  return `${normalizeTrashSource(item.source)}:${item.id}`
}

export function toTrashRef(item: Pick<WorkItem, 'id' | 'source'>): TrashItemRef {
  return {
    id: item.id,
    source: normalizeTrashSource(item.source),
  }
}

export function toggleTrashSelection(
  selectedKeys: ReadonlySet<string>,
  item: Pick<WorkItem, 'id' | 'source'>,
): Set<string> {
  const key = trashItemKey(item)
  const next = new Set(selectedKeys)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  return next
}

export function pruneSelectedTrashKeys(
  items: readonly Pick<WorkItem, 'id' | 'source'>[],
  selectedKeys: ReadonlySet<string>,
): Set<string> {
  if (selectedKeys.size === 0) return new Set()
  const valid = new Set(items.map(trashItemKey))
  const next = new Set<string>()
  for (const key of selectedKeys) {
    if (valid.has(key)) next.add(key)
  }
  return next
}

export function collectSelectedTrashRefs(
  items: readonly Pick<WorkItem, 'id' | 'source'>[],
  selectedKeys: ReadonlySet<string>,
): TrashItemRef[] {
  if (selectedKeys.size === 0) return []
  const out: TrashItemRef[] = []
  const seen = new Set<string>()
  for (const item of items) {
    const key = trashItemKey(item)
    if (!selectedKeys.has(key) || seen.has(key)) continue
    seen.add(key)
    out.push(toTrashRef(item))
  }
  return out
}

export function isAllTrashSelected(
  items: readonly Pick<WorkItem, 'id' | 'source'>[],
  selectedKeys: ReadonlySet<string>,
): boolean {
  if (items.length === 0 || selectedKeys.size < items.length) return false
  for (const item of items) {
    if (!selectedKeys.has(trashItemKey(item))) return false
  }
  return true
}

export function sortTrashItems(
  items: readonly TrashItem[],
  sortBy: TrashSortKey,
): TrashItem[] {
  const list = items.slice()
  if (sortBy === 'trashed_desc') {
    return list
  }
  list.sort((a, b) => {
    if (sortBy === 'trashed_asc') {
      return (a.trashed_at || 0) - (b.trashed_at || 0) || a.trash_id - b.trash_id
    }
    if (sortBy === 'expires_asc') {
      return (a.expires_at || 0) - (b.expires_at || 0) || (a.trashed_at || 0) - (b.trashed_at || 0)
    }
    if (sortBy === 'published_desc') {
      return (b.published_at || 0) - (a.published_at || 0) || (b.trashed_at || 0) - (a.trashed_at || 0)
    }
    if (sortBy === 'published_asc') {
      return (a.published_at || 0) - (b.published_at || 0) || (a.trashed_at || 0) - (b.trashed_at || 0)
    }
    return (b.like_count || 0) - (a.like_count || 0) || (b.trashed_at || 0) - (a.trashed_at || 0)
  })
  return list
}

export function computeTrashStats(items: readonly TrashItem[]): TrashStageStats {
  let photos = 0
  let videos = 0
  let bytes = 0
  let retryCount = 0
  let expiringSoonCount = 0
  for (const it of items) {
    photos += Number(it.photo_count ?? 0)
    videos += Number(it.video_count ?? 0)
    bytes += Number(it.total_bytes ?? 0)
    if (it.last_error) retryCount += 1
    if (Number(it.remaining_days ?? 0) <= EXPIRING_SOON_DAYS) expiringSoonCount += 1
  }
  return {
    count: items.length,
    photos,
    videos,
    bytes,
    retryCount,
    expiringSoonCount,
  }
}

export function formatTrashActionLabel(actionType: TrashActionType | string | undefined): string {
  if (actionType === 'blacklist') return '黑名单'
  if (actionType === 'unfavorite') return '取消收藏'
  return '删除'
}

export function formatTrashRemaining(days: number): { text: string; urgent: boolean } {
  const safeDays = Number.isFinite(days) ? Math.max(0, Math.floor(days)) : 0
  if (safeDays <= 0) return { text: '即将清除', urgent: true }
  return {
    text: `${safeDays} 天后清除`,
    urgent: safeDays <= EXPIRING_SOON_DAYS,
  }
}

export function getTrashEmptyText(actionFilter: TrashActionFilter): string {
  if (actionFilter === 'all') return '回收站为空'
  return `暂无「${formatTrashActionLabel(actionFilter)}」记录`
}

export function resolveTrashCardTitle(item: Partial<TrashItem>): string {
  const title = String(item.title ?? '').trim()
  if (title) return title
  const content = String(item.content_text ?? '').replace(/\s+/g, ' ').trim()
  if (content) return content.length > 48 ? `${content.slice(0, 48)}…` : content
  const author = String(item.author_name || item.creator_name || item.author_handle || item.creator_handle || '').trim()
  if (author) return author
  const workId = String(item.work_id ?? '').trim()
  if (workId) return workId
  return '未命名作品'
}

export function resolveTrashFallbackInitial(item: Partial<TrashItem>): string {
  const title = resolveTrashCardTitle(item)
  return title.charAt(0).toUpperCase() || '?'
}

function normalizeDim(raw: unknown): number {
  const num = Number(raw)
  return Number.isFinite(num) && num > 0 ? num : DEFAULT_FALLBACK_DIM
}

export function adaptTrashItemForRail(item: TrashItem): TrashItem {
  const source = normalizeTrashSource(item.source)
  return {
    ...item,
    source,
    cover_width: normalizeDim(item.cover_width),
    cover_height: normalizeDim(item.cover_height),
    media_count: Math.max(0, Number(item.media_count ?? 0)),
    title: item.title ?? '',
    content_text: item.content_text ?? '',
    tags: Array.isArray(item.tags) ? item.tags : [],
  }
}

export function adaptTrashItemsForRail(
  items: readonly TrashItem[],
  sortBy: TrashSortKey,
): TrashItem[] {
  return sortTrashItems(items, sortBy).map(adaptTrashItemForRail)
}

export function extractTrashCardMeta(item: WorkItem): TrashRailCardMeta {
  const trash = item as Partial<TrashItem>
  const source = normalizeTrashSource(trash.source)
  const rawAction = trash.action_type
  const actionType: TrashActionType =
    rawAction === 'blacklist' || rawAction === 'unfavorite' ? rawAction : 'delete'
  const remainingDays = Number(trash.remaining_days ?? 0)
  const remaining = formatTrashRemaining(remainingDays)
  const hasCoverHint = Number(trash.media_count ?? 0) > 0 || Boolean(trash.cover_rel_path || trash.cover_type)

  return {
    key: trashItemKey(item),
    id: item.id,
    source,
    title: resolveTrashCardTitle(trash),
    fallbackInitial: resolveTrashFallbackInitial(trash),
    actionType,
    actionLabel: formatTrashActionLabel(actionType),
    remainingDays: Number.isFinite(remainingDays) ? Math.max(0, Math.floor(remainingDays)) : 0,
    remainingText: remaining.text,
    remainingUrgent: remaining.urgent,
    linkedCount: Math.max(1, Number(trash.linked_count ?? 1)),
    linkedFolders: Array.isArray(trash.linked_folders) ? trash.linked_folders : [],
    lastError: String(trash.last_error ?? '').trim(),
    hasCoverHint,
  }
}
