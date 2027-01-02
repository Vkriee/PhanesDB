// @role: 长视频判定、播放进度 LRU、弹幕/字幕调度与竞态防护单测（node --test）

import assert from 'node:assert/strict'
import test from 'node:test'
import type { MediaFileItem, PluginManifest, WorkDetail } from '../../../types.ts'
import {
  formatMultiPartVideoBadge,
  resolveVideoPartItems,
  shouldCollapseDescription,
} from '../longVideoFormatters.ts'
import { shouldUseLongVideoPlayer } from '../shouldUseLongVideoPlayer.ts'
import { createVideoProgressStore, type VideoProgressStorageLike } from '../useVideoProgressStore.ts'
import {
  binarySearchDanmakuIndex,
  binarySearchSubtitleCue,
  createLatestRequestGuard,
  DanmakuTrackScheduler,
  type DanmakuTuple,
  type SubtitleCueTuple,
} from '../danmakuScheduler.ts'

function makeMedia(overrides: Partial<MediaFileItem> = {}): MediaFileItem {
  return {
    id: 1,
    media_index: 0,
    rel_path: 'creator/work-0.mp4',
    library_root: '/lib',
    full_path: '/lib/creator/work-0.mp4',
    original_url: '',
    media_type: 'video',
    width: 1920,
    height: 1080,
    duration_ms: 60_000,
    bitrate: 0,
    file_size: 1024,
    alt_text: '',
    ...overrides,
  }
}

function makeDetail(overrides: Partial<WorkDetail> = {}): WorkDetail {
  return {
    id: 1,
    source: 'site_a',
    work_id: 'w1',
    creator_id: 1,
    title: 'Sample',
    content_text: '',
    is_favorite: false,
    published_at: 0,
    media_count: 1,
    has_video: true,
    cover_rel_path: '',
    cover_type: 'video',
    cover_width: 1920,
    cover_height: 1080,
    cover_duration_ms: 60_000,
    tags: [],
    author_handle: 'u1',
    author_name: 'User 1',
    like_count: 0,
    retweet_count: 0,
    view_count: 0,
    source_url: '',
    author_external_id: '',
    author_avatar_url: '',
    expanded_urls: [],
    lang: '',
    reply_count: 0,
    bookmark_count: 0,
    is_retweet: false,
    quoted_work_id: '',
    is_sensitive: false,
    crawled_at: 0,
    extra_metadata: {},
    creator_display_name: 'User 1',
    creator_avatar_url: '',
    creator_folder_rel_path: 'User 1',
    media_files: [makeMedia()],
    ...overrides,
  }
}

function makeManifest(overrides: Partial<PluginManifest> = {}): PluginManifest {
  return {
    id: 'site_a',
    source: 'site_a',
    name: 'Site A',
    short_name: 'SA',
    badge: 'SA',
    version: '1.0.0',
    description: '',
    modes: [],
    ...overrides,
  }
}

class MemoryStorage implements VideoProgressStorageLike {
  data = new Map<string, string>()
  getItem(key: string): string | null {
    return this.data.get(key) ?? null
  }
  setItem(key: string, value: string): void {
    this.data.set(key, value)
  }
  removeItem(key: string): void {
    this.data.delete(key)
  }
}

test('shouldUseLongVideoPlayer enforces exact Builder Check #3 boundary', () => {
  const video90 = makeMedia({ duration_ms: 90_000 })
  const video89 = makeMedia({ duration_ms: 89_999 })
  const video120 = makeMedia({ media_index: 1, duration_ms: 120_000 })
  const img = makeMedia({ media_index: 0, media_type: 'image', duration_ms: 0 })

  // Companion audio always disables long-video UI
  assert.equal(
    shouldUseLongVideoPlayer(
      makeDetail({ media_files: [video90] }),
      video90,
      makeManifest({ supports_long_video_ui: true }),
      true,
    ),
    false,
  )

  // Image media never activates long-video UI
  assert.equal(
    shouldUseLongVideoPlayer(
      makeDetail({ media_files: [img] }),
      img,
      makeManifest({ supports_long_video_ui: true }),
      false,
    ),
    false,
  )

  // Mixed image + 120s video on generic site -> false
  assert.equal(
    shouldUseLongVideoPlayer(
      makeDetail({ media_files: [img, video120] }),
      video120,
      makeManifest({ supports_long_video_ui: false }),
      false,
    ),
    false,
  )

  // Pure video 89s on non-long-video manifest without sidecars -> false
  assert.equal(
    shouldUseLongVideoPlayer(
      makeDetail({ media_files: [video89] }),
      video89,
      makeManifest({ supports_long_video_ui: false }),
      false,
    ),
    false,
  )

  // Pure video 90s -> true
  assert.equal(
    shouldUseLongVideoPlayer(
      makeDetail({ media_files: [video90] }),
      video90,
      makeManifest({ supports_long_video_ui: false }),
      false,
    ),
    true,
  )

  // manifest.supports_long_video_ui = true -> true even under 90s
  assert.equal(
    shouldUseLongVideoPlayer(
      makeDetail({ media_files: [video89] }),
      video89,
      makeManifest({ supports_long_video_ui: true }),
      false,
    ),
    true,
  )

  // extra_metadata.parts -> true
  assert.equal(
    shouldUseLongVideoPlayer(
      makeDetail({ media_files: [video89], extra_metadata: { parts: [{ index: 0, title: 'P1' }] } }),
      video89,
      makeManifest({ supports_long_video_ui: false }),
      false,
    ),
    true,
  )

  // extra_metadata.comments.rel_path -> true
  assert.equal(
    shouldUseLongVideoPlayer(
      makeDetail({
        media_files: [video89],
        extra_metadata: { comments: { rel_path: 'User 1/.sidecars/w1/comments.json' } },
      }),
      video89,
      makeManifest({ supports_long_video_ui: false }),
      false,
    ),
    true,
  )
})

test('createVideoProgressStore supports round-trip, auto-clear, LRU eviction, and fault injection', () => {
  const mem = new MemoryStorage()
  const store = createVideoProgressStore(mem)

  // Save and restore round-trip (isolated by source:workId:mediaIndex)
  assert.equal(store.set('site_a', 101, 0, 42.5, 300, 1000), true)
  assert.equal(store.set('site_b', 101, 0, 88.0, 300, 1001), true)
  assert.equal(store.set('site_a', 101, 1, 15.0, 300, 1002), true)

  assert.equal(store.get('site_a', 101, 0)?.sec, 42.5)
  assert.equal(store.get('site_b', 101, 0)?.sec, 88.0)
  assert.equal(store.get('site_a', 101, 1)?.sec, 15.0)

  // Auto-clear < 5s
  assert.equal(store.set('site_a', 101, 0, 4.9, 300, 1003), false)
  assert.equal(store.get('site_a', 101, 0), null)

  // Auto-clear > 95%
  assert.equal(store.set('site_b', 101, 0, 286, 300, 1004), false)
  assert.equal(store.get('site_b', 101, 0), null)

  // LRU eviction at > 300 entries
  for (let i = 1; i <= 305; i++) {
    store.set('site_a', 1000 + i, 0, 20, 200, 2000 + i)
  }
  assert.equal(store.size(), 300)
  // Oldest entries (1001..1006, plus earlier 101:1 at ts=1002) should be evicted
  assert.equal(store.get('site_a', 1001, 0), null)
  assert.equal(store.get('site_a', 1005, 0), null)
  assert.equal(store.get('site_a', 1305, 0)?.sec, 20)

  // Fault injection: corrupt JSON
  mem.setItem('phanes_video_progress_v1', '{not valid json')
  assert.equal(store.get('site_a', 1305, 0), null)
  assert.equal(store.set('site_a', 2001, 0, 30, 120, 5000), true)
  assert.equal(store.get('site_a', 2001, 0)?.sec, 30)

  // Fault injection: QuotaExceededError on large payloads, succeeds after shrinking
  const quotaStorage: VideoProgressStorageLike = {
    raw: '' as string,
    getItem(k: string) {
      return k === 'phanes_video_progress_v1' ? (this as any).raw || null : null
    },
    setItem(_k: string, v: string) {
      if (v.length > 2000) {
        const err = new Error('QuotaExceededError')
        err.name = 'QuotaExceededError'
        throw err
      }
      ;(this as any).raw = v
    },
  } as VideoProgressStorageLike & { raw: string }

  const quotaStore = createVideoProgressStore(quotaStorage)
  for (let i = 1; i <= 40; i++) {
    quotaStore.set('site_a', i, 0, 25, 200, 10_000 + i)
  }
  assert.ok(quotaStore.size() > 0)
  assert.equal(quotaStore.get('site_a', 40, 0)?.sec, 25)
})

test('DanmakuTrackScheduler handles collision avoidance, safe-zone, 120 cap, seek rebuild, and filters', () => {
  const items: DanmakuTuple[] = [
    [1000, 1, 25, 0xffffff, 'scroll A', 5],
    [1010, 1, 25, 0xffffff, 'scroll B', 5],
    [1020, 5, 25, 0xff0000, 'top red', 5],
    [1030, 5, 25, 0xffffff, 'top white', 5],
    [1040, 4, 25, 0x00ff00, 'bottom green', 5],
    [1050, 4, 25, 0xffffff, 'bottom white', 5],
  ]

  assert.equal(binarySearchDanmakuIndex(items, 0), 0)
  assert.equal(binarySearchDanmakuIndex(items, 1020), 2)
  assert.equal(binarySearchDanmakuIndex(items, 9999), items.length)

  const scheduler = new DanmakuTrackScheduler()
  scheduler.rebuildAtTime(items, 1100, 1280, 720, {
    area: 1.0,
    fontSize: 22,
    speed: 1.0,
    subtitleSafeBottomPx: 60,
  })
  const active = scheduler.getActive()
  assert.equal(active.length, 6)

  // Same-mode items at the same time must occupy distinct tracks (zero overlap)
  const scrollTracks = active.filter((d) => d.mode === 'scroll').map((d) => d.trackIndex)
  const topTracks = active.filter((d) => d.mode === 'top').map((d) => d.trackIndex)
  const bottomTracks = active.filter((d) => d.mode === 'bottom').map((d) => d.trackIndex)
  assert.equal(new Set(scrollTracks).size, 2)
  assert.equal(new Set(topTracks).size, 2)
  assert.equal(new Set(bottomTracks).size, 2)

  // Bottom danmaku must stay strictly above the 60px subtitle safe-zone
  for (const d of active) {
    if (d.mode === 'bottom') {
      assert.ok(d.y + d.fontSize <= 720 - 60 + 2, `bottom danmaku y=${d.y} breached subtitle safe zone`)
    }
  }

  // Filter flags: blockTop + blockColor
  scheduler.rebuildAtTime(items, 1100, 1280, 720, {
    blockTop: true,
    blockColor: true,
    subtitleSafeBottomPx: 60,
  })
  const filtered = scheduler.getActive()
  assert.equal(filtered.some((d) => d.mode === 'top'), false)
  assert.equal(filtered.some((d) => d.isColored), false)
  assert.equal(filtered.length, 3) // scroll A, scroll B, bottom white

  // 120 active cap under 500-item burst
  const burst: DanmakuTuple[] = []
  for (let i = 0; i < 500; i++) {
    burst.push([5000 + i, 1, 22, 0xffffff, `burst-${i}`, 5])
  }
  scheduler.rebuildAtTime(burst, 5600, 1920, 1080, {
    area: 1.0,
    fontSize: 14,
    maxActive: 120,
  })
  assert.ok(scheduler.getActive().length <= 120)
  assert.ok(scheduler.getActive().length > 0)

  // Seek backward clears future items and rebuilds exact window
  scheduler.rebuildAtTime(items, 1005, 1280, 720, { subtitleSafeBottomPx: 60 })
  assert.equal(scheduler.getActive().length, 1)
  assert.equal(scheduler.getActive()[0].text, 'scroll A')
})

test('binarySearchSubtitleCue matches exact start/end and returns empty on gaps', () => {
  const cues: SubtitleCueTuple[] = [
    [1000, 3000, 'First line'],
    [4500, 6000, 'Second line'],
    [6000, 8000, 'Third line'],
  ]

  assert.equal(binarySearchSubtitleCue([], 1500), '')
  assert.equal(binarySearchSubtitleCue(cues, 999), '')
  assert.equal(binarySearchSubtitleCue(cues, 1000), 'First line')
  assert.equal(binarySearchSubtitleCue(cues, 2000), 'First line')
  assert.equal(binarySearchSubtitleCue(cues, 3000), 'First line')
  assert.equal(binarySearchSubtitleCue(cues, 3500), '')
  assert.equal(binarySearchSubtitleCue(cues, 4500), 'Second line')
  assert.equal(binarySearchSubtitleCue(cues, 6000), 'Third line')
  assert.equal(binarySearchSubtitleCue(cues, 8000), 'Third line')
  assert.equal(binarySearchSubtitleCue(cues, 8001), '')
})

test('Review Focus #4: createLatestRequestGuard aborts A and discards late response on rapid A -> B switch', async () => {
  const guard = createLatestRequestGuard()
  let activeState = 'initial'

  let resolveA!: (v: string) => void
  const promiseA = new Promise<string>((r) => {
    resolveA = r
  })

  const reqA = guard.next()
  assert.equal(reqA.signal.aborted, false)
  assert.equal(reqA.isCurrent(), true)

  const taskA = promiseA.then((val) => {
    if (!reqA.isCurrent()) return
    activeState = val
  })

  // Rapid switch to B before A resolves
  const reqB = guard.next()
  assert.equal(reqA.signal.aborted, true)
  assert.equal(reqA.isCurrent(), false)
  assert.equal(reqB.signal.aborted, false)
  assert.equal(reqB.isCurrent(), true)

  // B resolves first
  if (reqB.isCurrent()) activeState = 'payload-B'

  // Late A resolves afterward — must be discarded
  resolveA('payload-A')
  await taskA
  assert.equal(activeState, 'payload-B')

  // Explicit abort invalidates B too
  guard.abort()
  assert.equal(reqB.signal.aborted, true)
  assert.equal(reqB.isCurrent(), false)
})

test('formatMultiPartVideoBadge and shouldCollapseDescription handle boundary cases', () => {
  assert.equal(formatMultiPartVideoBadge(3, 605_000), '3P · 10:05')
  assert.equal(formatMultiPartVideoBadge(2, 0), '2P')
  assert.equal(formatMultiPartVideoBadge(4, 3_723_000), '4P · 1:02:03')
  assert.equal(formatMultiPartVideoBadge(2, -500), '2P')
  assert.equal(formatMultiPartVideoBadge(5, 450), '5P · 0:01')

  assert.equal(shouldCollapseDescription(''), false)
  assert.equal(shouldCollapseDescription('a'.repeat(240)), false)
  assert.equal(shouldCollapseDescription('a'.repeat(241)), true)
  assert.equal(shouldCollapseDescription('1\n2\n3\n4'), false)
  assert.equal(shouldCollapseDescription('1\n2\n3\n4\n5'), true)
  assert.equal(shouldCollapseDescription('1\r\n2\r\n3\r\n4'), false)
  assert.equal(shouldCollapseDescription('1\r\n2\r\n3\r\n4\r\n5'), true)
})

test('resolveVideoPartItems aligns sparse multi-P by media_index instead of array position', () => {
  const mediaFiles = [
    makeMedia({ media_index: 1, duration_ms: 125_000 }),
    makeMedia({ media_index: 2, duration_ms: 0 }),
  ]
  const extra = {
    parts: [
      { index: 0, title: 'Intro (missing)', duration_ms: 60_000 },
      { index: 1, title: 'Deep Dive', duration_ms: 125_000 },
      { media_index: 2, title: 'Wrap Up', duration_ms: 3_723_000 },
    ],
  }
  const items = resolveVideoPartItems(mediaFiles, extra)
  assert.equal(items.length, 2)
  assert.equal(items[0].arrayIndex, 0)
  assert.equal(items[0].mediaIndex, 1)
  assert.equal(items[0].label, 'P2')
  assert.equal(items[0].title, 'Deep Dive')
  assert.equal(items[0].durationText, '2:05')
  assert.equal(items[1].arrayIndex, 1)
  assert.equal(items[1].mediaIndex, 2)
  assert.equal(items[1].label, 'P3')
  assert.equal(items[1].title, 'Wrap Up')
  assert.equal(items[1].durationText, '1:02:03')
})
