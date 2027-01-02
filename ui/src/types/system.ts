import type { LongVideoPreferences } from './longVideo'
export type { LongVideoPreferences }

export type ActiveViewType =
  | 'gallery'
  | 'favorites'
  | 'favorites_folder'
  | 'trash'
  | 'cats_global'
  | 'cat'
  | 'artist'
  | 'work_folder'
  | 'ai_failed'
  | 'settings'
  | 'search'
  | 'hunter_session'

export type ArtistMediaFilter = 'all' | 'image' | 'video' | 'live_images' | 'text'

export type UiLayoutMode = 'spatial' | 'classic'
export type WallpaperMode = 'aurora' | 'media' | 'none'
export type WallpaperMediaKind = 'image' | 'video'
export type HomeFavoritesEdge = 'top' | 'bottom' | 'left' | 'right'
export type SpatialRailLayoutMode = 'interlocked' | 'separated'
export type ContentFilterRating = 'all_ages' | 'r15' | 'r18' | 'r18g' | 'unrated'
export type GallerySortBy = 'published_desc' | 'crawled_desc' | 'works_desc' | 'name_asc'

export interface SpatialRailPreferences {
  rows: number
  row_gap: number
  col_gap: number
  padding_top: number
  padding_bottom: number
  padding_left: number
  padding_right: number
  mosaic_edge_padding: number
  layout_mode: SpatialRailLayoutMode
}

export interface WallpaperPreferences {
  enabled: boolean
  mode: WallpaperMode
  media_path: string
  media_kind: WallpaperMediaKind
  dim_opacity: number
  blur_px: number
  playback_rate: number
  muted: boolean
  pause_when_hidden: boolean
  home_favorites_opacity?: number
  home_favorites_edges?: HomeFavoritesEdge[]
  home_favorites_edge_span?: number
}

export interface DatabaseFileStat {
  source: string
  db_path: string
  db_size_bytes: number
  db_size_mb: number
  work_count: number
  media_count: number
  tag_count: number
}

export interface SummaryCounts {
  creator_count: number
  work_count: number
  media_count: number
  photo_count: number
  video_count: number
  total_bytes: number
  favorite_count: number
  trash_count?: number
  tag_count: number
  db_path: string
  db_size_bytes: number
  db_size_mb: number
  databases?: DatabaseFileStat[]
}

export interface CacheStats {
  thumbs_dir: string
  avatars_dir: string
  cache_db_path?: string
  file_count: number
  size_bytes: number
  size_mb: number
}

export interface MigrationBackupItem {
  backup_id: string
  version: string
  label: string
  migrations: string[]
  dir_names: string[]
  file_count: number
  size_bytes: number
  created_at: number
  remaining_days: number
}

export interface MigrationBackupsResponse {
  ok: boolean
  backups: MigrationBackupItem[]
  total_count: number
  total_bytes: number
  deleted_dirs?: number
  freed_bytes?: number
  error?: string
}

export interface UpdateCommitItem {
  hash: string
  subject: string
}

export interface UpdateStatus {
  update_mode?: 'release' | 'git' | 'none'
  can_update?: boolean
  is_git_repo: boolean
  git_available: boolean
  branch: string
  local_commit: string
  local_subject: string
  local_version?: string
  local_tag?: string
  remote_version?: string
  remote_tag?: string
  release_url?: string
  release_notes?: string[]
  requires_full_package?: boolean
  patch_size_bytes?: number
  dirty: boolean
  has_update: boolean
  behind_count: number
  remote_commit: string
  latest_subject: string
  commits: UpdateCommitItem[]
  checked_at: number
  checking?: boolean
  error: string
}

export interface ChromeProfileItem {
  profile_dir: string
  name: string
  gaia_name: string
  user_name: string
  is_last_used: boolean
  display_label: string
}

export interface PluginsGlobalConfig {
  hidden_plugins: string[]
  paths: {
    library_root: string
  }
  chrome: {
    chrome_debug_addr: string
    chrome_profile: string
    stub_browser_images: boolean
    block_browser_videos: boolean
  }
  network: {
    concurrency_per_host: number
    connect_timeout: number
    read_timeout: number
    retry_times: number
    use_system_proxy: boolean
    proxy: string | null
  }
  llm: {
    api_base: string
    api_key: string
    model: string
    timeout_sec: number
    reasoning_effort: LlmReasoningEffort
    use_system_proxy: boolean
    proxy: string | null
  }
  nl_search?: {
    api_base: string
    api_key: string
    model: string
    timeout_sec: number | null
    reasoning_effort: '' | LlmReasoningEffort
    use_system_proxy: boolean | null
    proxy: string | null
    extra_body: string
  }
}

export type LlmScope = 'llm' | 'nl_search'
export type LlmReasoningEffort = 'off' | 'low' | 'medium' | 'high' | 'max'

export interface LlmModelItem {
  id: string
  owned_by?: string
}

export interface LlmModelsQueryParams {
  scope: LlmScope
  api_base?: string
  api_key?: string
  use_system_proxy?: boolean | null
  proxy?: string | null
}

export interface LlmModelsResponse {
  ok: boolean
  api_base?: string
  models?: LlmModelItem[]
  reasoning_efforts?: LlmReasoningEffort[]
  elapsed_ms?: number
  error_code?: string
  error?: string
}

export interface AppSettings {
  preferences: {
    theme: 'dark' | 'light' | 'system'
    ui_layout?: UiLayoutMode
    mind_map_panel_height?: number
    mind_map_scrim_opacity?: number
    folder_cluster_zoom?: number
    folder_cluster_wide_canvas?: boolean
    spatial_rail?: SpatialRailPreferences
    wallpaper?: WallpaperPreferences
    long_video?: LongVideoPreferences
    bg_opacity?: number
    transparency_mode?: 'clear' | 'blur'
    accent_color?: string
    enable_animations_and_tooltips: boolean
    restore_last_session: boolean
    detail_strip_mode?: boolean
    hide_search_dock_model_switcher?: boolean
    teen_mode?: boolean
    content_filter_ratings?: ContentFilterRating[]
    justified_target_row_height: number
    auto_start?: boolean
    silent_start?: boolean
    thumbs_cache_max_mb?: number
    font_scale?: number
    info_visibility?: 'detailed' | 'compact'
    cats_plugin_order?: string[]
  }
  plugins_global: PluginsGlobalConfig
  ai_tagging?: AiTaggingConfig
  storage: {
    db_path: string
    thumbs_dir: string
    avatars_dir: string
  }
  ui_state: {
    active_view: ActiveViewType
    active_plugin_id: string
    active_creator_id: number | null
    active_creator_source?: string
    active_author_handle?: string
    active_author_label?: string
    active_work_id?: number | null
    active_work_source?: string
    work_folder_sort_by?: 'page_asc' | 'page_desc'
    active_hunter_session_id?: string | null
    sidebar_collapsed: boolean
    sidebar_width: number
    cats_expanded: boolean
    hunter_expanded?: boolean
    artists_expanded: boolean
    expanded_artist_sources: string[]
    expanded_artist_groups?: string[]
    gallery_source?: string
    gallery_sort_by: GallerySortBy
    favorites_sort_by: string
    favorites_media_type: 'all' | 'image' | 'video'
    artist_sort_by: string
    artist_media_type: ArtistMediaFilter
    search_sort_by: string
    search_media_type: 'all' | 'image' | 'video'
    sort_by: string
    filter_media_type: 'all' | 'image' | 'video'
    window: {
      x: number | null
      y: number | null
      width: number
      height: number
      maximized: boolean
    }
  }
}

export type AiPacingMode = 'eco' | 'balanced' | 'fast' | 'max'
export type AiTagLanguage = 'zh' | 'en'
export type AiGallerySampling = 'adaptive' | 'sample_k' | 'all' | 'all_images' | 'cover_only'
export type AiTagJobRunStatus = 'queued' | 'running' | 'completed' | 'cancelled' | 'failed'

export interface AiTaggingConfig {
  ai_venv_path: string
  models_dir: string
  pacing_mode: AiPacingMode
  fp16_enabled?: boolean
  tag_language: AiTagLanguage
  auto_tag_on_ingest: boolean
  active_wd_model: string
  hardware_backend?: AiHardwareBackend
  tag_thresholds: {
    general: number
    character: number
    [key: string]: number
  }
  questionable_as_r18: boolean
}

export interface AiLibraryTagStats {
  total_images: number
  tagged_images: number
  pending_images: number
  percent: number
  active_wd_model: string
  failed_works_count?: number
}

export interface AiFailedWorkItem {
  source: string
  work_id: number
  work_external_id: string
  creator_id: number
  creator_name: string
  creator_handle?: string
  title: string
  cover_rel_path?: string
  cover_type: string
  cover_width: number
  cover_height: number
  cover_duration_ms?: number
  media_index: number
  media_count?: number
  has_video?: boolean | number
  is_favorite?: boolean
  rating_level?: string
  published_at?: number
  crawled_at?: number
  is_gallery: boolean
  failed_media_count: number
  error_message: string
  failed_at: number
}

export interface AiLibraryFailedWorksResponse {
  ok?: boolean
  items: AiFailedWorkItem[]
  total: number
  limit: number
  offset: number
  has_more: boolean
  available_sources?: string[]
}

export interface AiLibraryTagJobState {
  job_id: string
  status: string
  total_images: number
  tagged_images: number
  pending_images: number
  processed_in_run: number
  failed_in_run: number
  percent: number
  speed_ips: number
  current_source: string
  started_at: number
  updated_at: number
  error: string
}

export interface AiLibraryTagStatusResponse {
  ok?: boolean
  stats: AiLibraryTagStats
  job: AiLibraryTagJobState | null
}

export interface ModelProfileFileSpec {
  filename: string
  url?: string
  sha256?: string
  size_bytes?: number
  required?: boolean
}

export interface ModelProfileInfo {
  model_id: string
  display_name: string
  family: 'tagger_danbooru' | string
  tier: 'quality' | 'balanced' | 'lite' | string
  min_vram_gb: number
  input_size: number | number[]
  color_order?: string
  tensor_layout?: string
  letterbox_mode?: string
  pixel_scale?: number
  norm_mean?: number[]
  norm_std?: number[]
  apply_sigmoid?: boolean
  store_thresholds?: Record<string, number>
  default_thresholds?: Record<string, number>
  files: ModelProfileFileSpec[]
  installed: boolean
}

export interface AiModelCoverageBucket {
  family: 'wd'
  model_id: string
  precision: 'fp32' | 'fp16' | null
  works: number
  media: number
}

export interface AiModelPurgePayload {
  family: 'wd'
  model_id: string
  precision?: 'fp32' | 'fp16' | null
}

export interface AiModelPurgeResponse {
  ok: boolean
  family: 'wd'
  model_id: string
  precision: 'fp32' | 'fp16' | null
  deleted_media: number
  affected_works: number
  error?: string
}

export interface AiModelsCoverageResponse {
  active: {
    active_wd_model: string
  }
  global: {
    total_works: number
    total_media: number
    tagged_works: number
    wd_models: Record<string, { works: number; media: number }>
    buckets?: AiModelCoverageBucket[]
  }
  profiles: ModelProfileInfo[]
  sources: Record<string, Record<string, any>>
}

export interface AiModelDownloadState {
  model_id: string
  status: 'downloading' | 'completed' | 'cancelled' | 'failed'
  filename: string
  downloaded_bytes: number
  total_bytes: number | null
  percent: number | null
  error: string
  started_at: number
  updated_at: number
}

export interface AiGpuInfo {
  name: string
  vram_gb?: number
  vendor?: string
  [key: string]: any
}

export interface AiHardwareInfo {
  selected_gpu: AiGpuInfo | null
  gpus: AiGpuInfo[]
  filtered_adapters: string[]
  provider: string
  provider_order: string[]
  tier: string
  safe_batch_size: number
  recommended_wd_model: string
  vram_gb: number
  cpu_count: number
}

export type AiHardwareBackend = 'auto' | 'cpu' | 'nvidia' | 'amd'

export interface AiDepsInstalledInfo {
  variant: 'none' | 'cpu' | 'directml' | 'nvidia' | string
  package_name: string
  version: string
  numpy_version: string
  ready: boolean
  installed_ort_packages: string[]
  nvidia_cuda_packages: string[]
}

export interface AiCudaRuntimeInfo {
  system_cuda_ready: boolean
  venv_cuda_ready: boolean
  ready: boolean
  matched_dlls: string[]
  system_cuda_major?: number
  venv_cuda_major?: number
}

export interface AiDepsOptionInfo {
  id: 'cpu' | 'nvidia' | 'amd'
  label: string
  short_label: string
  available: boolean
  recommended: boolean
  selected: boolean
  installed: boolean
  compatible: boolean
  device_name: string
  vram_gb: number
  package_spec: string
  provider: string
  needs_cuda_download: boolean
  note: string
}

export interface AiDepsTaskState {
  task_id: string
  action: '' | 'install' | 'uninstall' | string
  target_backend: string
  status: 'idle' | 'stopping' | 'uninstalling' | 'installing' | 'verifying' | 'completed' | 'failed' | 'cancelled' | string
  stage_label: string
  error: string
  started_at: number
  updated_at: number
  logs: string[]
}

export interface AiDepsStatusResponse {
  ok?: boolean
  ready: boolean
  python_exists?: boolean
  selected_backend: AiHardwareBackend
  recommended_backend?: 'cpu' | 'nvidia' | 'amd'
  installed: AiDepsInstalledInfo
  cuda: AiCudaRuntimeInfo
  hardware?: AiHardwareInfo
  options: AiDepsOptionInfo[]
  runtime_state?: Record<string, any>
  task: AiDepsTaskState
}

export interface AiRuntimeStatus {
  ai_venv_path: string
  ai_python: string
  ai_venv_ready: boolean
  models_dir: string
  hardware: AiHardwareInfo
  deps?: AiDepsStatusResponse
  config: AiTaggingConfig
  profiles: ModelProfileInfo[]
  active_jobs_count: number
  downloads: Record<string, AiModelDownloadState>
}

export interface AiTaggingOptions {
  source?: string
  creator_id?: number
  work_ids?: number[]
  enable_wd14: boolean
  enable_rating: boolean
  gallery_sampling: AiGallerySampling
  sample_k?: number
  include_video_keyframes?: boolean
  force_recompute: boolean
  batch_size?: number | null
}

export interface AiTagJobStatus {
  job_id: string
  source: string
  creator_id: number
  status: AiTagJobRunStatus
  options: Partial<AiTaggingOptions>
  total_works: number
  processed_works: number
  total_media: number
  processed_media: number
  skipped_media: number
  failed_media: number
  active_wd_model: string
  updated_works_count: number
  errors: string[]
  error: string
  started_at: number
  updated_at: number
  finished_at: number
}

export interface AiFolderStats {
  source: string
  creator_id: number
  total_works: number
  total_media: number
  untagged_works: number
  upgradeable_works: number
  active_wd_model: string
}

export interface NlTagDisplayItem {
  name: string
  zh: string
  count: number
}

export interface NlTagGroup {
  tags: string[]
  expr: string
  display_tags: NlTagDisplayItem[]
}

export interface NlTagSearchResponse {
  ok: boolean
  raw_query?: string
  groups?: NlTagGroup[]
  boolean_query?: string
  dropped_tags?: string[]
  rounds?: number
  tool_calls_count?: number
  vocab_size?: number
  model?: string
  elapsed_ms?: number
  vocab_ms?: number
  total_ms?: number
  error_code?: string
  error?: string
}

export interface AiThresholdsFtsProgress {
  status: 'running' | 'done'
  done: number
  total: number
  source?: string
  synced_source?: number
  total_source?: number
  synced_total?: number
}

export type AiRatingRecomputeStatus = 'idle' | 'running' | 'done' | 'cancelled' | 'failed'

export interface AiRatingRecomputeState {
  job_id: string
  status: AiRatingRecomputeStatus
  total_works: number
  processed_works: number
  updated_works: number
  updated_media: number
  locked_skipped: number
  current_source: string
  percent: number
  started_at: number
  finished_at: number
  error: string
}

export interface AiRatingRecomputeResponse {
  ok: boolean
  job: AiRatingRecomputeState
  error?: string
  active_job_id?: string
}

export interface SourceDisplayMeta {
  label: string
  short_name: string
  badge: string
  badge_tone?: string
  sort_order?: number
  is_local_folder?: boolean
}

export interface LocalFolderItem {
  path: string
  name: string
  origin: 'manual' | 'auto'
  exists: boolean
  creator_id?: number
  handle?: string
  work_count?: number
}

export interface LocalFoldersResponse {
  ok?: boolean
  folders: LocalFolderItem[]
  media_library_root: string
  excluded_auto_folders: string[]
  path?: string
  removed_path?: string
  folder?: LocalFolderItem
  removed?: Record<string, unknown>
  scan?: Record<string, unknown>
  error?: string
}

export interface SourceMetaPayload {
  source_meta?: Record<string, SourceDisplayMeta>
}
