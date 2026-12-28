// @role: 沉浸空间回收站横向网格适配器纯函数单元测试
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  adaptTrashItemForRail,
  adaptTrashItemsForRail,
  collectSelectedTrashRefs,
  computeTrashStats,
  extractTrashCardMeta,
  formatTrashActionLabel,
  formatTrashRemaining,
  getTrashEmptyText,
  isAllTrashSelected,
  pruneSelectedTrashKeys,
  resolveTrashCardTitle,
  sortTrashItems,
  toggleTrashSelection,
  trashItemKey,
} from '../trashRailAdapter.ts'
import type { TrashItem } from '../../../types/media.ts'

function makeTrashItem(overrides: Partial<TrashItem> = {}): TrashItem {
  return {
    id: 1,
    trash_id: 101,
    source: 'site_a',
    work_id: 'w_1',
    creator_id: 10,
    title: 'Sample Work',
    content_text: 'Sample content',
    is_favorite: false,
    published_at: 1700000000,
    crawled_at: 1700000100,
    media_count: 3,
    has_video: false,
    cover_rel_path: 'a/b.jpg',
    cover_type: 'image',
    cover_width: 800,
    cover_height: 1200,
    cover_duration_ms: 0,
    tags: [],
    author_handle: 'alice',
    author_name: 'Alice',
    like_count: 10,
    retweet_count: 0,
    view_count: 100,
    action_type: 'delete',
    group_key: 'site_a:w_1',
    trashed_at: 1700100000,
    expires_at: 1702692000,
    remaining_days: 30,
    linked_work_row_ids: [1],
    linked_count: 1,
    linked_folders: ['Alice'],
    photo_count: 3,
    video_count: 0,
    total_bytes: 2048,
    ...overrides,
  }
}

test('trashItemKey and selection helpers preserve (source, id) across libraries', () => {
  const itemA = makeTrashItem({ id: 42, source: 'site_a' })
  const itemB = makeTrashItem({ id: 42, source: 'SITE_B' })

  assert.equal(trashItemKey(itemA), 'site_a:42')
  assert.equal(trashItemKey(itemB), 'site_b:42')

  let selected = new Set<string>()
  selected = toggleTrashSelection(selected, itemA)
  assert.equal(selected.has('site_a:42'), true)
  assert.equal(selected.has('site_b:42'), false)
  assert.equal(isAllTrashSelected([itemA, itemB], selected), false)

  selected = toggleTrashSelection(selected, itemB)
  assert.equal(isAllTrashSelected([itemA, itemB], selected), true)
  assert.deepEqual(collectSelectedTrashRefs([itemA, itemB], selected), [
    { id: 42, source: 'site_a' },
    { id: 42, source: 'site_b' },
  ])

  selected = pruneSelectedTrashKeys([itemB], selected)
  assert.deepEqual([...selected], ['site_b:42'])
  selected = toggleTrashSelection(selected, itemB)
  assert.equal(selected.size, 0)
})

test('sortTrashItems orders by all supported sort keys without mutating source array', () => {
  const items = [
    makeTrashItem({ id: 1, trash_id: 1, trashed_at: 200, expires_at: 500, published_at: 100, like_count: 5 }),
    makeTrashItem({ id: 2, trash_id: 2, trashed_at: 100, expires_at: 300, published_at: 300, like_count: 50 }),
    makeTrashItem({ id: 3, trash_id: 3, trashed_at: 300, expires_at: 400, published_at: 200, like_count: 20 }),
  ]

  assert.deepEqual(sortTrashItems(items, 'trashed_desc').map((i) => i.id), [1, 2, 3])
  assert.deepEqual(sortTrashItems(items, 'trashed_asc').map((i) => i.id), [2, 1, 3])
  assert.deepEqual(sortTrashItems(items, 'expires_asc').map((i) => i.id), [2, 3, 1])
  assert.deepEqual(sortTrashItems(items, 'published_desc').map((i) => i.id), [2, 3, 1])
  assert.deepEqual(sortTrashItems(items, 'published_asc').map((i) => i.id), [1, 3, 2])
  assert.deepEqual(sortTrashItems(items, 'likes_desc').map((i) => i.id), [2, 3, 1])
  // Original array order unchanged
  assert.deepEqual(items.map((i) => i.id), [1, 2, 3])
})

test('adaptTrashItemForRail guards zero/negative dimensions and normalizes source', () => {
  const broken = makeTrashItem({
    source: '  Alpha  ',
    cover_width: 0,
    cover_height: -5,
    tags: undefined as unknown as [],
  })
  const adapted = adaptTrashItemForRail(broken)
  assert.equal(adapted.source, 'alpha')
  assert.equal(adapted.cover_width, 1000)
  assert.equal(adapted.cover_height, 1000)
  assert.deepEqual(adapted.tags, [])

  const list = adaptTrashItemsForRail([broken], 'trashed_desc')
  assert.equal(list.length, 1)
  assert.equal(list[0].source, 'alpha')
})

test('computeTrashStats and extractTrashCardMeta compute badges, countdown, and fallbacks', () => {
  const items = [
    makeTrashItem({ id: 1, photo_count: 2, video_count: 1, total_bytes: 100, remaining_days: 0, last_error: 'timeout' }),
    makeTrashItem({
      id: 2,
      source: 'site_b',
      title: '',
      content_text: '   Fallback   description text   ',
      action_type: 'unfavorite',
      photo_count: 4,
      video_count: 0,
      total_bytes: 500,
      remaining_days: 12,
      linked_count: 3,
      linked_folders: ['Fav A', 'Fav B'],
    }),
  ]

  assert.deepEqual(computeTrashStats(items), {
    count: 2,
    photos: 6,
    videos: 1,
    bytes: 600,
    retryCount: 1,
    expiringSoonCount: 1,
  })

  const meta1 = extractTrashCardMeta(items[0])
  assert.equal(meta1.remainingText, '即将清除')
  assert.equal(meta1.remainingUrgent, true)
  assert.equal(meta1.lastError, 'timeout')
  assert.equal(meta1.actionLabel, '删除')

  const meta2 = extractTrashCardMeta(items[1])
  assert.equal(meta2.title, 'Fallback description text')
  assert.equal(meta2.fallbackInitial, 'F')
  assert.equal(meta2.actionLabel, '取消收藏')
  assert.equal(meta2.remainingText, '12 天后清除')
  assert.equal(meta2.remainingUrgent, false)
  assert.equal(meta2.linkedCount, 3)

  assert.equal(resolveTrashCardTitle({ title: '', content_text: '', author_name: 'Bob' }), 'Bob')
  assert.equal(resolveTrashCardTitle({ title: '', content_text: '', work_id: '999' }), '999')
  assert.equal(resolveTrashCardTitle({}), '未命名作品')
  assert.equal(formatTrashActionLabel('blacklist'), '黑名单')
  assert.deepEqual(formatTrashRemaining(2), { text: '2 天后清除', urgent: true })
  assert.equal(getTrashEmptyText('all'), '回收站为空')
  assert.equal(getTrashEmptyText('blacklist'), '暂无「黑名单」记录')
})
