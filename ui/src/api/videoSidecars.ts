// @role: 长视频伴随资产（弹幕、字幕、热评分页）只读 API 客户端

export type DanmakuTuple = [number, number, number, number, string, number]

export interface DanmakuArchive {
  v?: number
  items: DanmakuTuple[]
}

export type SubtitleCueTuple = [number, number, string]

export interface SubtitleArchive {
  lan: string
  lan_doc: string
  is_ai: boolean
  cues: SubtitleCueTuple[]
}

export interface CommentMember {
  mid: string
  uname: string
  avatar: string
  level: number
}

export interface CommentNode {
  rpid: string
  member: CommentMember
  message: string
  emotes: Record<string, string>
  like: number
  ctime: number
  rcount: number
  up_liked: boolean
  up_replied: boolean
  is_up_top: boolean
  sub_replies: CommentNode[]
}

export interface CommentsPageResponse {
  total_count: number
  archived_count: number
  offset: number
  limit: number
  has_more: boolean
  pinned: CommentNode | null
  items: CommentNode[]
}

async function fetchSidecarJson<T>(url: string, signal?: AbortSignal): Promise<T | null> {
  const res = await fetch(url, signal ? { signal } : undefined)
  if (res.status === 404) return null
  if (!res.ok) {
    const err = await res.json().catch(() => ({ error: res.statusText }))
    throw Object.assign(new Error(err.error || `HTTP ${res.status}`), { status: res.status })
  }
  return res.json()
}

export function fetchWorkDanmaku(
  workId: number,
  mediaIndex: number,
  source: string,
  signal?: AbortSignal,
): Promise<DanmakuArchive | null> {
  const params = new URLSearchParams({
    media_index: String(Math.max(0, Math.trunc(mediaIndex))),
    source: String(source || ''),
  })
  return fetchSidecarJson<DanmakuArchive>(`/api/works/${workId}/danmaku?${params.toString()}`, signal)
}

export function fetchWorkSubtitle(
  workId: number,
  lan: string,
  mediaIndex: number,
  source: string,
  signal?: AbortSignal,
): Promise<SubtitleArchive | null> {
  const params = new URLSearchParams({
    media_index: String(Math.max(0, Math.trunc(mediaIndex))),
    source: String(source || ''),
  })
  return fetchSidecarJson<SubtitleArchive>(
    `/api/works/${workId}/subtitles/${encodeURIComponent(lan)}?${params.toString()}`,
    signal,
  )
}

export function fetchWorkComments(
  workId: number,
  source: string,
  offset = 0,
  limit = 20,
  signal?: AbortSignal,
): Promise<CommentsPageResponse | null> {
  const params = new URLSearchParams({
    source: String(source || ''),
    offset: String(Math.max(0, Math.trunc(offset))),
    limit: String(Math.max(1, Math.min(50, Math.trunc(limit)))),
  })
  return fetchSidecarJson<CommentsPageResponse>(`/api/works/${workId}/comments?${params.toString()}`, signal)
}
