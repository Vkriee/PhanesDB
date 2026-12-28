// @role: 回收站暂存与恢复 DetailContext 状态机及跨库失效广播总线单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  createTrashDetailReturnController,
  dispatchRealtimeTrashDetailInvalidation,
  emitTrashDetailInvalidation,
  onTrashDetailInvalidation,
  type TrashDetailInvalidationEvent,
} from '../useTrashDetailReturn.ts'
import type { DetailContext, WorkItem } from '../../../types'

function makeWork(id: number, source: string, creatorId = 50, mediaIndex = 0): WorkItem {
  return {
    id,
    source,
    creator_id: creatorId,
    work_id: `w-${source}-${id}`,
    title: `${source}-${id}`,
    text: '',
    posted_at: 1000 + id,
    cover_rel_path: `${source}/${id}.jpg`,
    cover_type: 'image',
    cover_width: 800,
    cover_height: 1200,
    cover_duration_ms: 0,
    media_count: 1,
    has_video: false,
    is_favorite: false,
    media_index: mediaIndex,
  }
}

function makeImageContext(): DetailContext {
  return {
    listTitle: '图库浏览',
    items: [makeWork(1, 'twitter', 50, 0), makeWork(2, 'twitter', 50, 2), makeWork(3, 'pixiv', 77, 0)],
    currentIndex: 1,
    initialMediaIndex: 2,
    originView: 'artist',
  }
}

test('image context suspend and restore preserves currentIndex, initialMediaIndex, and items without setting preferSavedStripProgress', () => {
  const ctrl = createTrashDetailReturnController()
  const ctx = makeImageContext()
  ctrl.suspendForTrash(ctx, false)
  assert.equal(ctrl.hasSuspended(), true)

  // 外部修改原数组不得污染暂存快照
  ctx.items.pop()
  const restored = ctrl.consumeRestorableDetail()
  assert.ok(restored)
  assert.equal(ctrl.hasSuspended(), false)
  assert.equal(restored.listTitle, '图库浏览')
  assert.equal(restored.currentIndex, 1)
  assert.equal(restored.initialMediaIndex, 2)
  assert.equal(restored.originView, 'artist')
  assert.equal(restored.items.length, 3)
  assert.equal(restored.preferSavedStripProgress, undefined)
  assert.equal('preferSavedStripProgress' in restored, false)
})

test('comic strip context restores with preferSavedStripProgress=true and keeps comic metadata', () => {
  const ctrl = createTrashDetailReturnController()
  const comicCtx: DetailContext = {
    listTitle: '测试漫画 第1话',
    items: Array.from({ length: 10 }, (_, idx) => makeWork(100 + idx, 'jm', 99, idx)),
    currentIndex: 5,
    initialMediaIndex: 5,
    originView: 'work_folder',
    workFolderMode: true,
    seriesTitle: '测试漫画',
    seriesChapters: [{ key: 'ch-1', title: '第1话', work_count: 10 }],
  }
  ctrl.suspendForTrash(comicCtx, true)
  const restored = ctrl.consumeRestorableDetail()
  assert.ok(restored)
  assert.equal(restored.preferSavedStripProgress, true)
  assert.equal(restored.workFolderMode, true)
  assert.equal(restored.seriesTitle, '测试漫画')
  assert.equal(restored.currentIndex, 5)
  assert.equal(restored.initialMediaIndex, 5)
  assert.equal(restored.seriesChapters?.length, 1)
  assert.equal(restored.items.length, 10)
})

test('nested deleted-work preview toggles reopenTrashAfterDetail without losing suspendedDetail', () => {
  const ctrl = createTrashDetailReturnController()
  const ctx = makeImageContext()
  ctrl.suspendForTrash(ctx, false)

  assert.equal(ctrl.isReopenTrashAfterDetail(), false)
  ctrl.setReopenTrashAfterDetail(true)
  assert.equal(ctrl.isReopenTrashAfterDetail(), true)
  assert.equal(ctrl.hasSuspended(), true)

  ctrl.setReopenTrashAfterDetail(false)
  assert.equal(ctrl.isReopenTrashAfterDetail(), false)
  assert.equal(ctrl.hasSuspended(), true)

  const restored = ctrl.consumeRestorableDetail()
  assert.ok(restored)
  assert.equal(restored.items[restored.currentIndex]?.source, 'twitter')
  assert.equal(restored.items[restored.currentIndex]?.id, 2)
})

test('clearSuspended returns false when empty and true when discarding a suspended context', () => {
  const ctrl = createTrashDetailReturnController()
  assert.equal(ctrl.clearSuspended(), false)

  ctrl.suspendForTrash(makeImageContext(), false)
  assert.equal(ctrl.hasSuspended(), true)
  assert.equal(ctrl.clearSuspended(), true)
  assert.equal(ctrl.hasSuspended(), false)
  assert.equal(ctrl.consumeRestorableDetail(), null)
  assert.equal(ctrl.clearSuspended(), false)
})

test('cross-source invalidation isolates (source, id), shifts currentIndex when sibling removed, and drops creator match', () => {
  const ctrl = createTrashDetailReturnController()
  const ctx: DetailContext = {
    listTitle: '画师作品',
    items: [makeWork(1, 'twitter', 50, 0), makeWork(2, 'twitter', 50, 3), makeWork(3, 'twitter', 50, 0)],
    currentIndex: 1,
    initialMediaIndex: 3,
    originView: 'artist',
  }
  ctrl.suspendForTrash(ctx, false)

  // 同 ID 不同站点 pixiv:2 不得影响 twitter:2
  ctrl.recordInvalidatedWorks([{ id: 2, source: 'pixiv' }])
  assert.equal(ctrl.hasSuspended(), true)

  // 缺失 source 不得跨库误删
  ctrl.recordInvalidatedWorks([{ id: 2, source: '' }])

  // 删除前序兄弟 twitter:1 后 currentIndex 应从 1 前移到 0，且保留 twitter:2 的 initialMediaIndex
  ctrl.recordInvalidatedWorks([{ id: 1, source: 'twitter' }])
  ctrl.recordInvalidatedCreator(50, 'pixiv')
  assert.equal(ctrl.hasSuspended(), true)

  const mid = ctrl.consumeRestorableDetail()
  assert.ok(mid)
  assert.equal(mid.items.length, 2)
  assert.equal(mid.currentIndex, 0)
  assert.equal(mid.items[0].id, 2)
  assert.equal(mid.items[0].source, 'twitter')
  assert.equal(mid.initialMediaIndex, 3)

  // 重新暂存后整文件夹移入回收站/清理（twitter, 50）应清空恢复目标
  ctrl.suspendForTrash(mid, false)
  ctrl.recordInvalidatedCreator(50, 'twitter')
  assert.equal(ctrl.hasSuspended(), false)
  assert.equal(ctrl.consumeRestorableDetail(), null)
})

test('removing current work with surviving siblings clears suspended detail instead of jumping to an adjacent work', () => {
  const ctrl = createTrashDetailReturnController()
  const ctx: DetailContext = {
    listTitle: '画师作品',
    items: [makeWork(1, 'twitter', 50, 0), makeWork(2, 'twitter', 50, 3), makeWork(3, 'twitter', 50, 0)],
    currentIndex: 1,
    initialMediaIndex: 3,
    originView: 'artist',
  }
  ctrl.suspendForTrash(ctx, false)
  assert.equal(ctrl.wasSuspendedInvalidated(), false)

  // 同 ID 不同站点不得误杀当前作品
  ctrl.recordInvalidatedWorks([{ id: 2, source: 'pixiv' }])
  assert.equal(ctrl.hasSuspended(), true)
  assert.equal(ctrl.wasSuspendedInvalidated(), false)

  // 删除当前作品 twitter:2（即使 twitter:1 与 twitter:3 仍存活）必须清空暂存并标记为失效
  ctrl.recordInvalidatedWorks([{ id: 2, source: 'twitter' }])
  assert.equal(ctrl.hasSuspended(), false)
  assert.equal(ctrl.wasSuspendedInvalidated(), true)
  assert.equal(ctrl.consumeRestorableDetail(), null)
  assert.equal(ctrl.wasSuspendedInvalidated(), false)
})

test('removing the last remaining item clears suspended detail and marks it invalidated', () => {
  const ctrl = createTrashDetailReturnController()
  const ctx: DetailContext = {
    listTitle: '单作详情',
    items: [makeWork(42, 'pixiv', 88, 0)],
    currentIndex: 0,
    initialMediaIndex: 0,
    originView: 'artist',
  }
  ctrl.suspendForTrash(ctx, false)
  ctrl.recordInvalidatedWorks([{ id: 42, source: 'pixiv' }])
  assert.equal(ctrl.hasSuspended(), false)
  assert.equal(ctrl.wasSuspendedInvalidated(), true)
  assert.equal(ctrl.clearSuspended(), true)
  assert.equal(ctrl.wasSuspendedInvalidated(), false)
  assert.equal(ctrl.consumeRestorableDetail(), null)
})

test('realtime invalidation bus dispatches work_deleted, purged_items, folder_trashed, folder_purged, and purged_folders', () => {
  const received: TrashDetailInvalidationEvent[] = []
  const unsub = onTrashDetailInvalidation((ev) => received.push(ev))
  try {
    dispatchRealtimeTrashDetailInvalidation('work_deleted', { id: 9, source: 'twitter' })
    dispatchRealtimeTrashDetailInvalidation('trash_updated', {
      action: 'purged',
      purged_work_ids: [1, 2],
      purged_items: [{ id: 1, source: 'pixiv' }, { id: 2, source: '' }],
    })
    dispatchRealtimeTrashDetailInvalidation('trash_updated', {
      action: 'folder_trashed',
      folder: { creator_id: 50, source: 'TWITTER' },
    })
    dispatchRealtimeTrashDetailInvalidation('trash_updated', {
      action: 'folder_purged',
      creator_id: 60,
      source: 'pixiv',
    })
    dispatchRealtimeTrashDetailInvalidation('trash_updated', {
      action: 'purged_folders',
      purged_folders: [{ id: 7, source: 'pixiv', creator_id: 70 }],
    })
    emitTrashDetailInvalidation({ kind: 'creator', creatorId: 80, source: 'twitter' })
  } finally {
    unsub()
  }

  assert.deepEqual(received, [
    { kind: 'works', items: [{ id: 9, source: 'twitter' }] },
    { kind: 'works', items: [{ id: 1, source: 'pixiv' }] },
    { kind: 'creator', creatorId: 50, source: 'twitter' },
    { kind: 'creator', creatorId: 60, source: 'pixiv' },
    { kind: 'creator', creatorId: 70, source: 'pixiv' },
    { kind: 'creator', creatorId: 80, source: 'twitter' },
  ])
})
