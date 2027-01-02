export interface PluginModeDef {
  id: string
  title: string
  description: string
}

export interface PluginLogEntry {
  time: string
  level: string
  message: string
}

export interface PluginReadiness {
  ready: boolean
  auth_kind: 'cookies' | 'browser' | 'credentials' | 'public' | 'none' | string
  reason: string
}

export interface PluginCrawlTask {
  task_id: string
  plugin_id: string
  is_single: boolean
  mode: string
  cli_token: string | null
  dedup_key: string
  display_label: string
  target_kind: string
  trigger: string
  enqueued_at: number
  started_at: number | null
  max_pages?: number | null
  creator_id?: number | null
}

export interface PluginTargetRef {
  kind: 'creator' | 'config_target' | 'collection' | 'work'
  creator_id?: number
  field?: string
  value?: string | number
  label?: string
}

export interface CrawlTargetResultItem {
  status: 'started' | 'queued' | 'already_running' | 'deduped' | 'not_ready' | 'invalid'
  task_id?: string
  dedup_key?: string
  display_label?: string
  target_kind?: string
  mode?: string
  position?: number
  upgraded?: boolean
  reason?: string
  readiness?: PluginReadiness
}

export interface PluginVerificationState {
  required: boolean
  url: string
  message: string
  reason: string
  supports_cookie_sync: boolean
}

export interface PluginStatus {
  state: 'stopped' | 'running'
  mode: string
  round: number
  users: number
  completed_users: number
  active_target: string
  active_page: number
  tweets: number
  tags: number
  db_works_saved: number
  db_tags_saved: number
  downloaded: number
  copied: number
  skipped: number
  failed: number
  bytes: number
  speed_mb_s: number
  stubbed_images: number
  elapsed: number
  single_creator: string | null
  active_task?: PluginCrawlTask | null
  queue?: PluginCrawlTask[]
  queue_size?: number
  readiness?: PluginReadiness | null
  verification?: PluginVerificationState | null
}

export interface PluginSchemaField {
  key: string
  global_key?: string
  hide_reset_global?: boolean
  label: string
  type:
    | 'text'
    | 'textarea'
    | 'nullable_text'
    | 'folder_path'
    | 'secret_text'
    | 'secret_textarea'
    | 'string_list'
    | 'tag_list'
    | 'number'
    | 'select'
    | 'model_select'
    | 'segmented'
    | 'boolean'
    | 'action_job'
  hint?: string
  unit?: string
  placeholder?: string
  rows?: number
  min?: number
  max?: number
  step?: number
  control_style?: 'slider' | 'stepper'
  tone?: 'default' | 'negative'
  mask_in_response?: boolean
  options?: Array<{ label: string; value: string }>
  /** action_job 声明式后台任务配置 */
  job_type?: string
  action_label?: string
  action_params?: Record<string, any>
}

export type PluginJobStatus = 'idle' | 'running' | 'completed' | 'cancelled' | 'failed'

export interface PluginJobState {
  job_id: string
  plugin_id: string
  source: string
  job_type: string
  status: PluginJobStatus
  total_works: number
  translated_works: number
  pending_works: number
  processed_works: number
  updated_works: number
  updated_rows: number
  skipped_works: number
  failed_works: number
  percent: number
  model: string
  error: string
  started_at: number
  finished_at: number
}

export interface PluginJobResponse extends PluginJobState {
  ok: boolean
  message?: string
}

export interface StartPluginJobPayload {
  payload?: Record<string, any>
  config_override?: Record<string, any>
  action_params?: Record<string, any>
}

export interface PluginTargetItemFilterOption {
  label: string
  value: string
}

export interface PluginTargetItemFilter {
  key: string
  default: string
  options: PluginTargetItemFilterOption[]
}

export interface PluginTargetItemPrompt {
  key: string
  label?: string
  placeholder?: string
  max_length?: number
}

export interface PluginSchemaSection {
  id: string
  type?:
    | 'fields'
    | 'target_lists'
    | 'favcat_selector'
    | 'douyin_collects'
    | 'collects_selector'
    | 'action_preview'
  title?: string
  description?: string
  description_template?: string
  env_widgets?: Array<'cookie_sync' | 'collects_sync' | 'browser_probe'>
  key?: string
  /** action_preview 声明式配置 */
  action?: string
  save_action?: string
  save_button_label?: string
  target_list_key?: string
  input_placeholder?: string
  run_button_label?: string
  /** collects_selector 可选定制项（缺省兼容历史 douyin_collects 行为） */
  thumb_height?: number
  handle_prefix?: string
  show_uncategorized_toggle?: boolean
  uncategorized_handle?: string
  uncategorized_label?: string
  uncategorized_key?: string
  exclude_handles?: string[]
  master_switch_key?: string
  master_switch_label?: string
  sync_tip?: string
  empty_hint?: string
  lists?: Array<{
    key: string
    title?: string
    placeholder?: string
    id_prefix?: string
    case_insensitive?: boolean
    compact_long_id?: boolean
    empty_text?: string
    item_label?: string
    show_previews?: boolean
    item_filter?: PluginTargetItemFilter
    item_prompt?: PluginTargetItemPrompt
  }>
  fields?: PluginSchemaField[]
}

export interface PluginSchemaPage {
  id: string
  title: string
  description?: string
  sections: PluginSchemaSection[]
}

export interface PluginAuthorTagSearchConfig {
  namespaces: string[]
  default_host: string
  alt_hosts?: string[]
}

export interface PluginUrlTemplates {
  creator_url?: string
  favorites_url?: string
  work_url?: string
  work_url_by_kind?: Record<string, string>
  author_url?: string
  author_prefix?: string
  author_id_field?: 'handle' | 'external_id'
  author_numeric_only?: boolean
  author_reject_numeric?: boolean
  prefer_creator_external_url?: boolean
  author_tag_search?: PluginAuthorTagSearchConfig
}

export interface PluginOnlineUnfavOption {
  id: string
  label: string
  default_checked?: boolean
}

export interface PluginOnlineUnfavUi {
  title?: string
  button_tip?: string
  batch_item_label?: string
  queued_hint?: string
  default_actions?: string[]
  options?: PluginOnlineUnfavOption[]
}

export interface PluginTargetUi {
  id_prefix?: string
  case_insensitive?: boolean
  compact_long_id?: boolean
  preview_limit?: number
  thumb_height?: number
}

export type PluginBadgeTone = 'accent' | 'info' | 'warning' | 'danger' | 'purple'

export interface PluginMetricExtraDef {
  key: string
  label: string
}

export interface PluginMetricsUiConfig {
  view_label?: string
  retweet_label?: string
  reply_label?: string
  bookmark_label?: string
  extra_metrics?: PluginMetricExtraDef[]
}

export interface PluginManifest {
  id: string
  source: string
  name: string
  short_name: string
  library_tree_label?: string
  badge: string
  badge_tone?: PluginBadgeTone
  version: string
  description: string
  sort_order?: number
  work_noun?: string
  favorites_subdir_name?: string
  match_favorites_by_folder?: boolean
  supports_single_creator_crawl?: boolean
  supports_browser_probe?: boolean
  supports_cookie_sync?: boolean
  supports_collects_sync?: boolean
  supports_online_unfavorite?: boolean
  supports_move_favorite?: boolean
  supports_work_metrics_refresh?: boolean
  supports_video_sidecars?: boolean
  supports_long_video_ui?: boolean
  work_as_folder?: boolean
  supports_subnav?: boolean
  hide_generic_controls?: boolean
  metrics_ui?: PluginMetricsUiConfig
  urls?: PluginUrlTemplates
  online_unfav_ui?: PluginOnlineUnfavUi
  target_ui?: PluginTargetUi
  modes: PluginModeDef[]
}

export interface PluginItem {
  id: string
  source: string
  db_path?: string
  effective_library_path?: string
  manifest: PluginManifest
  schema: {
    plugin_id: string
    title: string
    subtitle?: string
    pages: PluginSchemaPage[]
  }
  config: Record<string, any>
  status: PluginStatus
  readiness?: PluginReadiness | null
  env: {
    ready: boolean
    addr: string
    mode: string
    browser?: string
  }
  logs: PluginLogEntry[]
}

export interface CdpHubClientInfo {
  client: string
  started_at: number
  tabs_count: number
  sessions_count?: number
}

export interface CdpHubConnectionInfo {
  addr: string
  connected_at: number
  last_used_at: number
  active_clients: CdpHubClientInfo[]
}

export interface CdpHubStatus {
  connected: boolean
  connection_count: number
  active_clients_count: number
  connections: CdpHubConnectionInfo[]
}
