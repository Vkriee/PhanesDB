export type HuntMascotState =
  | 'waiting'
  | 'starting'
  | 'hunting'
  | 'paused'
  | 'aborted'
  | 'caught'
  | 'finished'
  | 'chewing_gum'

export interface HuntRunConstraints {
  target_keep_count: number
  min_score: number | null
}

export interface HuntPolicy {
  positive_tags: string[]
  negative_tags: string[]
  pinned_tags: string[]
  tag_lexicon?: Record<string, any>
  run_constraints: HuntRunConstraints
}

export interface HuntSessionStats {
  kept_count: number
  starred_count: number
  rejected_count: number
  runs_count: number
  mascot_state: HuntMascotState | string
}

export interface HuntSessionItem {
  id: string
  title: string
  created_at: number
  updated_at: number
  is_pinned: boolean
  is_archived: boolean
  policy: HuntPolicy
  stats: HuntSessionStats
  running?: boolean
  runtime_state?: string
  tag_previews?: Record<string, string>
}

export interface HuntMessageItem {
  id: number
  session_id: string
  role: 'user' | 'assistant' | 'system'
  content: string
  attached_work_ids?: number[]
  policy_diff: Record<string, any> | null
  created_at: number
}

export interface HuntCandidateItem {
  id: number
  session_id: string
  work_row_id: number | null
  source_site: string
  source_work_id: string
  source_url: string
  title: string
  staging_path: string
  preview_url: string
  original_url?: string
  phash: string
  width: number
  height: number
  taste_score: number
  vlm_score: number
  vlm_reason: string
  suggested_tags: string[]
  decision: string
  created_at: number
}

export interface HuntChatDeltaEvent {
  session_id: string
  message_id: string
  delta: string
}
