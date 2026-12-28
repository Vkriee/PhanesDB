import type { TimelineBucket, TimelineRulerMode, WorkItem } from '../types'

const LIKES_TIERS: ReadonlyArray<readonly [number, string]> = [
  [1_000_000, '1M+'],
  [500_000, '500K'],
  [200_000, '200K'],
  [100_000, '100K'],
  [50_000, '50K'],
  [20_000, '20K'],
  [10_000, '10K'],
  [5_000, '5K'],
  [2_000, '2K'],
  [1_000, '1K'],
  [500, '500'],
  [200, '200'],
  [100, '100'],
  [50, '50'],
  [10, '10'],
  [1, '1+'],
]

export function likesTierLabel(likes: number): string {
  const val = Math.max(0, Math.floor(Number(likes) || 0))
  for (const [threshold, text] of LIKES_TIERS) {
    if (val >= threshold) return text
  }
  return '0'
}

export function resolveTimelineMode(sortBy: string): TimelineRulerMode {
  if (sortBy === 'likes_desc') return 'likes'
  if (sortBy === 'crawled_desc') return 'crawled'
  if (sortBy === 'favorited_desc') return 'favorited'
  if (sortBy === 'page_asc') return 'page'
  return 'published'
}

export function buildBucketForWork(
  it: WorkItem,
  index: number,
  mode: TimelineRulerMode,
  pageStep: number,
): TimelineBucket | null {
  if (mode === 'likes') {
    const tier = likesTierLabel(it.like_count)
    return {
      key: `likes:${tier}`,
      label: `点赞 ${tier}`,
      major_label: tier,
      mode: 'likes',
      year: 0,
      month: 0,
      first_index: index,
      count: 1,
    }
  }
  if (mode === 'crawled') {
    const ts = Number(it.crawled_at || 0)
    if (ts <= 0) return null
    const dt = new Date(ts * 1000)
    const y = dt.getFullYear()
    const m = dt.getMonth() + 1
    const d = dt.getDate()
    return {
      key: `crawled:${y}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`,
      label: `入库 ${y}年${m}月${d}日`,
      major_label: String(y),
      mode: 'crawled',
      year: y,
      month: m,
      day: d,
      first_index: index,
      count: 1,
    }
  }
  if (mode === 'favorited') {
    const ts = Number(it.favorited_at || it.published_at || 0)
    if (ts <= 0) return null
    const dt = new Date(ts * 1000)
    const y = dt.getFullYear()
    const m = dt.getMonth() + 1
    return {
      key: `fav:${y}-${String(m).padStart(2, '0')}`,
      label: `收藏 ${y}年${m}月`,
      major_label: String(y),
      mode: 'favorited',
      year: y,
      month: m,
      first_index: index,
      count: 1,
    }
  }
  if (mode === 'page') {
    const pStart = Math.floor(index / pageStep) * pageStep + 1
    return {
      key: `page:${pStart}`,
      label: `第 ${pStart} 页`,
      major_label: `P${pStart}`,
      mode: 'page',
      year: 0,
      month: 0,
      first_index: index,
      count: 1,
    }
  }
  const pub = Number(it.published_at || 0)
  if (pub <= 0) return null
  const dt = new Date(pub * 1000)
  const y = dt.getFullYear()
  const m = dt.getMonth() + 1
  return {
    key: `${y}-${String(m).padStart(2, '0')}`,
    label: `发布 ${y}年${m}月`,
    major_label: String(y),
    mode: 'published',
    year: y,
    month: m,
    first_index: index,
    count: 1,
  }
}
