// @role: 沉浸空间聚簇图库排序选项、偏好桥接契约与创作者映射纯函数
import type { InjectionKey, Ref } from 'vue'
import type { CreatorItem, GallerySortBy } from '../../types'
import type { ClusterPreviewInput, FolderClusterInput } from './folderClusterLayoutCore'

export type ClusterGallerySortBy = GallerySortBy

export interface ClusterGallerySortOption {
  id: ClusterGallerySortBy
  label: string
}

export const CLUSTER_GALLERY_SORT_OPTIONS: ReadonlyArray<ClusterGallerySortOption> = [
  { id: 'published_desc', label: '最近更新' }, { id: 'crawled_desc', label: '最近入库' }, { id: 'works_desc', label: '作品数' },
  { id: 'name_asc', label: '名称' }]

export function normalizeClusterGallerySortBy(raw?: string | null): ClusterGallerySortBy {
  const val = String(raw || '').trim()
  if (val === 'updated_desc' || val === 'crawled_desc') return 'crawled_desc'
  if (val === 'published_desc' || val === 'works_desc' || val === 'name_asc') return val
  return 'works_desc'
}

export function resolveFolderSortFromGallerySort(
  gallerySort?: string | null,
): 'published_desc' | 'crawled_desc' | null {
  const normalized = normalizeClusterGallerySortBy(gallerySort)
  if (normalized === 'published_desc' || normalized === 'crawled_desc') return normalized
  return null
}

export interface SpatialGalleryPrefsPatch {
  source?: string
  sortBy?: ClusterGallerySortBy
}

export interface SpatialGalleryPrefsBridge {
  source: Readonly<Ref<string>>
  sortBy: Readonly<Ref<ClusterGallerySortBy>>
  updatePrefs: (patch: SpatialGalleryPrefsPatch) => void
}

export const GALLERY_PREFS_BRIDGE_KEY: InjectionKey<SpatialGalleryPrefsBridge> = Symbol('galleryPrefsBridge')

export function makeCreatorKey(creator: Pick<CreatorItem, 'source' | 'id'>): string {
  return `${String(creator.source || '').trim().toLowerCase()}:${creator.id}`
}

export function areCreatorsEquivalent(a: CreatorItem, b: CreatorItem): boolean {
  if (
    a.id !== b.id ||
    a.source !== b.source ||
    a.handle !== b.handle ||
    a.display_name !== b.display_name ||
    a.work_count !== b.work_count ||
    a.media_count !== b.media_count ||
    a.photo_count !== b.photo_count ||
    a.video_count !== b.video_count ||
    a.total_bytes !== b.total_bytes ||
    a.updated_at !== b.updated_at ||
    (a.latest_published_at || 0) !== (b.latest_published_at || 0) ||
    (a.latest_crawled_at || 0) !== (b.latest_crawled_at || 0) ||
    (a.latest_updated_at || 0) !== (b.latest_updated_at || 0) ||
    a.avatar_url !== b.avatar_url ||
    a.avatar_rel_path !== b.avatar_rel_path ||
    (a.folder_role || '') !== (b.folder_role || '') ||
    (a.folder_role_label || '') !== (b.folder_role_label || '') ||
    Boolean(a.in_target_list) !== Boolean(b.in_target_list) ||
    Boolean(a.can_link_to_config) !== Boolean(b.can_link_to_config)
  ) {
    return false
  }
  const pa = Array.isArray(a.preview_works) ? a.preview_works : []
  const pb = Array.isArray(b.preview_works) ? b.preview_works : []
  if (pa.length !== pb.length) return false
  for (let j = 0; j < pa.length; j++) {
    const wa = pa[j]
    const wb = pb[j]
    if (
      wa.id !== wb.id ||
      wa.source !== wb.source ||
      wa.work_id !== wb.work_id ||
      wa.title !== wb.title ||
      wa.cover_rel_path !== wb.cover_rel_path ||
      wa.cover_type !== wb.cover_type ||
      wa.cover_width !== wb.cover_width ||
      wa.cover_height !== wb.cover_height ||
      wa.cover_duration_ms !== wb.cover_duration_ms ||
      wa.media_count !== wb.media_count ||
      Boolean(wa.has_video) !== Boolean(wb.has_video) ||
      Boolean(wa.is_favorite) !== Boolean(wb.is_favorite) ||
      (wa.rating_level || '') !== (wb.rating_level || '') ||
      (wa.series_id ?? 0) !== (wb.series_id ?? 0) ||
      (wa.series_title || '') !== (wb.series_title || '')
    ) {
      return false
    }
  }
  return true
}

export function areCreatorListsEquivalent(prev: CreatorItem[], next: CreatorItem[]): boolean {
  if (prev.length !== next.length) return false
  for (let i = 0; i < prev.length; i++) {
    if (!areCreatorsEquivalent(prev[i], next[i])) return false
  }
  return true
}

/** 画师文件夹的本地目录：优先完整路径，其次根目录 + 相对路径，最后退回相对路径 */
export function resolveCreatorLocalFolderPath(creator: CreatorItem): string {
  if (creator.full_folder_path) return creator.full_folder_path
  if (creator.library_root && creator.folder_rel_path) return `${creator.library_root}\\${creator.folder_rel_path}`
  return creator.folder_rel_path || ''
}

export function creatorToClusterInput(creator: CreatorItem, previewLimit: number): FolderClusterInput {
  const source = String(creator.source || '').trim().toLowerCase()
  const rawPreviews = Array.isArray(creator.preview_works) ? creator.preview_works : []
  const previews: ClusterPreviewInput[] = rawPreviews.slice(0, previewLimit).map((w) => ({ id: w.id,
    source: String(w.source || source).trim().toLowerCase(), width: w.cover_width, height: w.cover_height,
    isVideo: w.cover_type === 'video' || Boolean(w.has_video), mediaCount: w.media_count, workId: w.work_id }))
  const crawledTs = creator.latest_crawled_at || creator.latest_updated_at || creator.updated_at || 0
  return { key: makeCreatorKey(creator), creatorId: creator.id, source,
    displayName: creator.display_name || creator.handle || '', handle: creator.handle || '',
    workCount: creator.work_count || 0, fullFolderPath: resolveCreatorLocalFolderPath(creator) || undefined,
    publishedAt: creator.latest_published_at || 0, crawledAt: crawledTs, updatedAt: crawledTs, previews }
}

const DELTA_CREATOR_BATCH_LIMIT = 100

export function splitDeltaCreatorIds(currentItems: ReadonlyArray<CreatorItem>, source: string,
  creatorIds: Iterable<number>): { knownBatches: number[][]; unknownIds: number[] } {
  const src = source.trim().toLowerCase()
  const existing = new Set<string>()
  for (const it of currentItems) existing.add(makeCreatorKey(it))
  const knownIds: number[] = []
  const unknownIds: number[] = []
  const seenIds = new Set<number>()
  for (const rawId of creatorIds) {
    const id = Number(rawId)
    if (!Number.isFinite(id) || id <= 0 || seenIds.has(id)) continue
    seenIds.add(id)
    if (existing.has(`${src}:${id}`)) knownIds.push(id)
    else unknownIds.push(id)
  }
  const knownBatches: number[][] = []
  for (let i = 0; i < knownIds.length; i += DELTA_CREATOR_BATCH_LIMIT) {
    knownBatches.push(knownIds.slice(i, i + DELTA_CREATOR_BATCH_LIMIT))
  }
  return { knownBatches, unknownIds }
}

export function mergeTargetedClusterCreators(currentItems: ReadonlyArray<CreatorItem>, expectedSource: string,
  incoming: ReadonlyArray<CreatorItem>,
  forceBumpThumb = false): { items: CreatorItem[]; updatedKeys: string[]; changed: boolean } {
  const src = expectedSource.trim().toLowerCase()
  const keyToIdx = new Map<string, number>()
  for (let i = 0; i < currentItems.length; i++) keyToIdx.set(makeCreatorKey(currentItems[i]), i)
  let nextItems: CreatorItem[] | null = null
  const updatedKeys: string[] = []
  for (const item of incoming) {
    const itemSrc = String(item.source || '').trim().toLowerCase()
    if (!itemSrc || itemSrc !== src) continue
    const key = `${itemSrc}:${item.id}`
    const idx = keyToIdx.get(key)
    if (idx === undefined) continue
    const prev = nextItems ? nextItems[idx] : currentItems[idx]
    const diff = !areCreatorsEquivalent(prev, item)
    if (diff) {
      if (!nextItems) nextItems = currentItems.slice()
      nextItems[idx] = item
    }
    if (diff || forceBumpThumb) updatedKeys.push(key)
  }
  return { items: nextItems ?? (currentItems as CreatorItem[]), updatedKeys, changed: nextItems !== null }
}

export function mergeHeadClusterCreators(currentItems: ReadonlyArray<CreatorItem>,
  headItems: ReadonlyArray<CreatorItem>): { items: CreatorItem[]; changed: boolean } {
  const seen = new Set<string>()
  const merged: CreatorItem[] = []
  for (const it of headItems) {
    const key = makeCreatorKey(it)
    if (!seen.has(key)) {
      seen.add(key)
      merged.push(it)
    }
  }
  for (const it of currentItems) {
    const key = makeCreatorKey(it)
    if (!seen.has(key)) {
      seen.add(key)
      merged.push(it)
    }
  }
  return { items: merged, changed: !areCreatorListsEquivalent(currentItems as CreatorItem[], merged) }
}
