// @role: 标签、外链、伴随音频、作品条目、创作者与详情类型
import type { ActiveViewType } from './system'

export interface TagItem {
  id?: number
  name: string
  translated_name?: string
  namespace?: string
  score?: number
  tag_source?: string
  ai_category?: string
  ai_zh_category?: string
  ai_subcategory?: string
  ai_zh_subcategory?: string
  ai_category_order?: number
  note?: string
}

export interface ExpandedUrlItem {
  url: string
  expanded_url: string
  display_url: string
}

export interface CompanionAudioInfo {
  rel_path: string
  original_url?: string
  title?: string
  author?: string
  duration_ms?: number
  file_size?: number
}

export interface WorkItem {
  id: number
  source: string
  work_id: string
  creator_id: number
  title: string
  content_text: string
  is_favorite: boolean
  favorited_at?: number
  published_at: number
  crawled_at?: number
  media_count: number
  has_video: number | boolean
  has_audio?: boolean
  cover_rel_path: string
  cover_type: 'image' | 'video' | 'gif'
  cover_width: number
  cover_height: number
  cover_duration_ms: number
  tags: TagItem[]
  author_handle: string
  author_name: string
  like_count: number
  retweet_count: number
  view_count: number
  creator_handle?: string
  creator_name?: string
  /** 仅前端图集/多图文件夹虚拟页投影使用（默认 0） */
  media_index?: number
  /** 多话系列折叠投影（仅图集类站点且已关联系列时存在） */
  series_id?: number
  series_title?: string
  series_work_count?: number
  series_chapter_count?: number
  series_origin?: 'llm' | 'manual' | string
  series_is_locked?: number | boolean
  /** 本地 AI 分级元数据 */
  rating_level?: WorkRatingLevel | ''
  /** 本地 AI 标注失败元信息（仅失败作品虚拟文件夹注入） */
  ai_error_message?: string
  ai_failed_media_count?: number
  ai_failed_at?: number
}

export interface MediaFileItem {
  id: number
  media_index: number
  rel_path: string
  library_root: string
  full_path: string
  original_url: string
  media_type: 'image' | 'video' | 'gif'
  width: number
  height: number
  duration_ms: number
  bitrate: number
  file_size: number
  alt_text: string
  ai_tags?: TagItem[]
}

export interface WorkChapterGroup {
  key: string
  index: number
  title: string
  dirName: string
  photoId?: string
  pageCount: number
  totalBytes: number
  completed?: boolean
  coverMedia: MediaFileItem
  mediaFiles: MediaFileItem[]
  /** 系列展平模式：章节所属底层图集的 works.id（缩略图/原图/详情零改动直通） */
  workRowId?: number
  workExternalId?: string
  memberIndex?: number
  workTitle?: string
  sourceUrl?: string
  fullFolderPath?: string
}

export interface TrashFolderInfo {
  folder_id: number
  display_name: string
  trashed_at: number
  expires_at: number
  remaining_days: number
}

export interface WorkDetail extends WorkItem {
  source_url: string
  author_external_id: string
  author_avatar_url: string
  expanded_urls: ExpandedUrlItem[]
  lang: string
  reply_count: number
  bookmark_count: number
  is_retweet: boolean
  quoted_work_id: string
  is_sensitive: boolean
  crawled_at: number
  extra_metadata: Record<string, unknown>
  creator_display_name: string
  creator_avatar_url: string
  creator_folder_rel_path: string
  full_folder_path?: string
  media_files: MediaFileItem[]
  is_likes_folder?: boolean
  can_move_favorite?: boolean
  supports_online_unfavorite?: boolean
  supports_move_favorite?: boolean
  author_creator_id?: number | null
  trashed_at?: number
  trash_info?: WorkTrashInfo | null
  trash_folder_info?: TrashFolderInfo | null
  rating_locked?: boolean
  ai_tags?: TagItem[]
}

export type FolderRole = 'likes' | 'favorite_folder' | 'target_list' | 'local' | 'unlinked' | 'hunter'

export interface CreatorItem {
  id: number
  source: string
  external_id?: string
  handle: string
  display_name: string
  bio?: string
  external_urls?: ExpandedUrlItem[]
  avatar_url: string
  avatar_rel_path: string
  banner_url?: string
  followers_count?: number
  following_count?: number
  work_count: number
  media_count: number
  photo_count: number
  video_count: number
  total_bytes: number
  library_root: string
  folder_rel_path: string
  full_folder_path?: string
  group_name?: string
  group_type?: string
  favcat?: number
  favcat_name?: string
  updated_at: number
  latest_published_at?: number
  latest_crawled_at?: number
  latest_updated_at?: number
  preview_works?: WorkItem[]
  is_likes_folder?: boolean
  can_move_favorite?: boolean
  supports_online_unfavorite?: boolean
  supports_move_favorite?: boolean
  folder_role?: FolderRole
  folder_role_label?: string
  in_target_list?: boolean
  can_link_to_config?: boolean
  has_folder?: boolean
  is_virtual?: boolean
}

export interface FavoriteFolderOption {
  folder_id: string
  name: string
  handle: string
  folder_rel_path: string
  external_id: string
  creator_id: number | null
  can_be_target: boolean
  work_count: number
}

export type TimelineRulerMode = 'published' | 'crawled' | 'likes' | 'favorited' | 'page'

export interface TimelineBucket {
  key: string
  label: string
  major_label?: string
  mode?: TimelineRulerMode
  year: number
  month: number
  day?: number
  first_index: number
  count: number
}

export interface SearchSuggestionsResponse {
  creators: Array<{
    id: number
    source: string
    handle: string
    display_name: string
    work_count: number
    photo_count: number
    video_count: number
    has_folder?: boolean
  }>
  tags: Array<{
    name: string
    translated_name: string
    work_count: number
  }>
}

export interface DetailContext {
  listTitle: string
  items: WorkItem[]
  currentIndex: number
  initialMediaIndex?: number
  originView: ActiveViewType
  loadingFull?: boolean
  /** 标志当前大图上下文为“图集/多图文件夹内单页浏览”，翻页与底部缩略图条锁定在该图集内 */
  workFolderMode?: boolean
  /** 系列展平模式：跨图集的统一章节列表，用于大图/条漫内连续切话 */
  seriesChapters?: WorkChapterGroup[]
  seriesTitle?: string
  /** 回收站暂存恢复条漫阅读视图时优先消费已保存滚动进度 */
  preferSavedStripProgress?: boolean
}

export interface GalleryViewCache {
  creators: CreatorItem[]
  total: number
  filterText: string
  sortBy: string
  scrollTop: number
  refreshTick: number
}

export type TrashActionType = 'delete' | 'blacklist' | 'unfavorite'
export type TrashActionFilter = 'all' | TrashActionType | 'folder'

export interface TrashFolderPreviewWork {
  id: number
  source: string
  width?: number
  height?: number
  cover_width?: number
  cover_height?: number
  media_type?: string
  cover_type?: 'image' | 'video' | 'gif' | string
  page_count?: number
  has_video?: boolean | number
  is_video?: boolean | number
}

export interface TrashFolderItem {
  id: number
  item_kind: 'folder'
  source: string
  creator_id: number
  handle: string
  display_name: string
  folder_rel_path: string
  trashed_rel_path: string
  group_type?: string
  favcat?: string | null
  is_likes_folder?: boolean
  online_unfavorite?: boolean
  config_restore?: Record<string, any> | null
  has_config_restore?: boolean
  work_count: number
  media_count: number
  photo_count: number
  video_count: number
  total_bytes: number
  cover_work_row_id?: number | null
  cover_rel_path?: string
  preview_works?: TrashFolderPreviewWork[]
  trashed_at: number
  expires_at: number
  remaining_days: number
}

export interface TrashFolderPreview {
  ok: boolean
  source: string
  creator_id: number
  display_name: string
  handle: string
  folder_rel_path: string
  in_target_list: boolean
  target_summary: string
  is_likes_folder: boolean
  supports_online_unfavorite: boolean
  local_favorite_count: number
  work_count: number
  media_count: number
  photo_count: number
  video_count: number
  total_bytes: number
  crawler_running: boolean
  is_local_source: boolean
}

export interface TrashListResponse {
  total: number
  items: TrashItem[]
  folders?: TrashFolderItem[]
  folder_count?: number
  trash_count: number
}

export interface WorkTrashInfo {
  trash_id: number
  action_type: TrashActionType
  group_key: string
  action_payload?: Record<string, any>
  trashed_at: number
  expires_at: number
  remaining_days: number
}

export interface TrashItem extends WorkItem {
  trash_id: number
  action_type: TrashActionType
  group_key: string
  action_payload?: Record<string, any>
  last_error?: string
  trashed_at: number
  expires_at: number
  remaining_days: number
  linked_work_row_ids: number[]
  linked_count: number
  linked_folders: string[]
  photo_count?: number
  video_count?: number
  total_bytes?: number
}

export interface FavoriteSyncEvent {
  source: string
  work_id: string
  is_favorite: boolean
  seq: number
}

/** 文件夹内系列摘要（GET /api/series） */
export interface SeriesFolderSummary {
  id: number
  source: string
  creator_id: number
  title: string
  origin: string
  is_locked: number
  work_count: number
  work_ids: number[]
}

export interface SeriesMemberItem {
  work_row_id: number
  work_id?: string
  sort_order: number
  chapter_label?: string
  title?: string
  media_count?: number
  chapter_count?: number
  published_at?: number
  is_favorite?: number
  source_url?: string
  full_folder_path?: string
}

export interface SeriesChapterItem {
  key: string
  index: number
  work_row_id: number
  work_id?: string
  member_index: number
  work_title?: string
  title: string
  dir_name?: string
  photo_id?: string | null
  completed?: boolean | null
  page_count: number
  total_bytes: number
  cover_media: MediaFileItem | null
  media_files: MediaFileItem[]
  source_url?: string
  full_folder_path?: string
}

export interface WorkSeriesDetail {
  id: number
  source: string
  creator_id: number
  title: string
  origin?: string
  is_locked?: number
  is_favorite?: number
  work_count: number
  chapter_count: number
  total_pages: number
  members: SeriesMemberItem[]
  chapters: SeriesChapterItem[]
}

export type SeriesAutoLinkStatus = 'running' | 'completed' | 'cancelled' | 'failed'

export interface SeriesAutoLinkJob {
  job_id: string
  source: string
  creator_id: number
  mode: string
  status: SeriesAutoLinkStatus
  total_candidate_works: number
  skipped_isolated_works: number
  total_buckets: number
  completed_buckets: number
  skipped_buckets: number
  created_series_count: number
  updated_series_count: number
  linked_works_count: number
  affected_series_ids: number[]
  bucket_errors: string[]
  error: string
  started_at: number
  finished_at: number
}

export type WorkRatingLevel = 'all_ages' | 'r15' | 'r18' | 'r18g' | 'unrated'
