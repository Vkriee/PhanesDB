// @role: 悬浮球分布、进度计算与状态文案纯函数单测
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  DEFAULT_ORB_FLOAT_METRICS,
  applyOrbRepulsion,
  clampDraggedAnchorOnResize,
  clampOrbPoint,
  computeDefaultOrbAnchors,
  computeOrbLocalDriftRect,
  computeOrbSideSafeRect,
  computeOrbViewportSafeRect,
  computePluginProgressRatio,
  exceedsOrbDragThreshold,
  filterVisibleOrbPlugins,
  formatPluginOrbStatusText,
  getPluginOrbQueueCount,
  isPluginOrbRunning,
  pickNextOrbTarget,
  resolveOrbDisplaySide,
  resolvePluginBadgeTone,
  selectRunningCrawlerPills,
  splitPluginsBalanced,
  stepOrbPosition,
} from '../pluginOrbsCore.ts'
import type { PluginBadgeTone, PluginCrawlTask, PluginItem, PluginStatus } from '../../../types/plugin.ts'

function makeTask(overrides: Partial<PluginCrawlTask> = {}): PluginCrawlTask {
  return {
    task_id: 'task_1',
    plugin_id: 'alpha',
    is_single: false,
    mode: 'default',
    cli_token: null,
    dedup_key: 'alpha:task_1',
    display_label: 'Alice',
    target_kind: 'creator',
    trigger: 'manual',
    enqueued_at: 1700000000,
    started_at: 1700000001,
    ...overrides,
  }
}

function makePlugin(
  id: string,
  manifestOverrides: Partial<PluginItem['manifest']> = {},
  statusOverrides: Partial<PluginStatus> = {},
): PluginItem {
  return {
    id,
    source: id,
    manifest: {
      id,
      source: id,
      name: `${id} Name`,
      short_name: `${id} Short`,
      badge: id.slice(0, 1).toUpperCase(),
      version: '1.0.0',
      description: '',
      modes: [],
      ...manifestOverrides,
    },
    schema: { plugin_id: id, title: id, pages: [] },
    config: {},
    status: {
      state: 'stopped',
      mode: 'default',
      round: 0,
      users: 0,
      completed_users: 0,
      active_target: '',
      active_page: 0,
      tweets: 0,
      tags: 0,
      db_works_saved: 0,
      db_tags_saved: 0,
      downloaded: 0,
      copied: 0,
      skipped: 0,
      failed: 0,
      bytes: 0,
      speed_mb_s: 0,
      stubbed_images: 0,
      elapsed: 0,
      single_creator: null,
      ...statusOverrides,
    },
    env: { ready: true, addr: '', mode: '' },
    logs: [],
  }
}

test('filterVisibleOrbPlugins handles empty lists, hides subset, and preserves order', () => {
  assert.deepEqual(filterVisibleOrbPlugins([], ['a']), [])

  const list = [makePlugin('p1'), makePlugin('p2'), makePlugin('p3'), makePlugin('p4')]
  assert.deepEqual(
    filterVisibleOrbPlugins(list).map((p) => p.id),
    ['p1', 'p2', 'p3', 'p4'],
  )
  assert.deepEqual(
    filterVisibleOrbPlugins(list, []).map((p) => p.id),
    ['p1', 'p2', 'p3', 'p4'],
  )
  assert.deepEqual(
    filterVisibleOrbPlugins(list, ['p2', 'p4', 'missing']).map((p) => p.id),
    ['p1', 'p3'],
  )
  const copy = filterVisibleOrbPlugins(list)
  assert.notEqual(copy, list)
})

test('splitPluginsBalanced distributes 0, 1, 2, 5, and 6 plugins deterministically', () => {
  const mk = (n: number) => Array.from({ length: n }, (_, i) => makePlugin(`p${i + 1}`))

  const s0 = splitPluginsBalanced(mk(0))
  assert.deepEqual(s0.left, [])
  assert.deepEqual(s0.right, [])

  const s1 = splitPluginsBalanced(mk(1))
  assert.deepEqual(s1.left.map((p) => p.id), ['p1'])
  assert.deepEqual(s1.right, [])

  const s2 = splitPluginsBalanced(mk(2))
  assert.deepEqual(s2.left.map((p) => p.id), ['p1'])
  assert.deepEqual(s2.right.map((p) => p.id), ['p2'])

  const s5 = splitPluginsBalanced(mk(5))
  assert.deepEqual(s5.left.map((p) => p.id), ['p1', 'p2', 'p3'])
  assert.deepEqual(s5.right.map((p) => p.id), ['p4', 'p5'])

  const s6 = splitPluginsBalanced(mk(6))
  assert.deepEqual(s6.left.map((p) => p.id), ['p1', 'p2', 'p3'])
  assert.deepEqual(s6.right.map((p) => p.id), ['p4', 'p5', 'p6'])
})

test('resolvePluginBadgeTone accepts valid tones and falls back to accent', () => {
  const validTones: PluginBadgeTone[] = ['accent', 'info', 'warning', 'danger', 'purple']
  for (const tone of validTones) {
    assert.equal(resolvePluginBadgeTone(makePlugin('a', { badge_tone: tone })), tone)
  }

  assert.equal(resolvePluginBadgeTone(makePlugin('a', { badge_tone: undefined })), 'accent')
  assert.equal(
    resolvePluginBadgeTone(makePlugin('a', { badge_tone: 'unknown' as PluginBadgeTone })),
    'accent',
  )
})

test('isPluginOrbRunning handles regular plugins and hunter delegation', () => {
  const stopped = makePlugin('alpha', {}, { state: 'stopped' })
  const running = makePlugin('alpha', {}, { state: 'running' })
  assert.equal(isPluginOrbRunning(stopped, true), false)
  assert.equal(isPluginOrbRunning(running, false), true)

  const hunter = makePlugin('hunter', { hide_generic_controls: true }, { state: 'stopped' })
  assert.equal(isPluginOrbRunning(hunter, false), false)
  assert.equal(isPluginOrbRunning(hunter, true), true)

  const hunterRunningStatus = makePlugin(
    'hunter',
    { hide_generic_controls: true },
    { state: 'running' },
  )
  assert.equal(isPluginOrbRunning(hunterRunningStatus, false), false)

  const hunterWithoutFlag = makePlugin(
    'hunter',
    { hide_generic_controls: false },
    { state: 'stopped' },
  )
  assert.equal(isPluginOrbRunning(hunterWithoutFlag, true), false)
})

test('computePluginProgressRatio guards stopped/zero/non-finite and clamps to [0, 1]', () => {
  assert.equal(
    computePluginProgressRatio(makePlugin('a', {}, { state: 'stopped', users: 10, completed_users: 3 })),
    null,
  )
  assert.equal(
    computePluginProgressRatio(makePlugin('a', {}, { state: 'running', users: 0, completed_users: 0 })),
    null,
  )
  assert.equal(
    computePluginProgressRatio(makePlugin('a', {}, { state: 'running', users: -5, completed_users: 2 })),
    null,
  )
  assert.equal(
    computePluginProgressRatio(makePlugin('a', {}, { state: 'running', users: Number.NaN, completed_users: 2 })),
    null,
  )
  assert.equal(
    computePluginProgressRatio(makePlugin('a', {}, { state: 'running', users: 10, completed_users: Number.POSITIVE_INFINITY })),
    null,
  )
  assert.equal(
    computePluginProgressRatio(makePlugin('a', {}, { state: 'running', users: 10, completed_users: 3 })),
    0.3,
  )
  assert.equal(
    computePluginProgressRatio(makePlugin('a', {}, { state: 'running', users: 10, completed_users: 15 })),
    1,
  )
  assert.equal(
    computePluginProgressRatio(makePlugin('a', {}, { state: 'running', users: 10, completed_users: -4 })),
    0,
  )
})

test('getPluginOrbQueueCount reads queue_size, falls back to queue.length, and clamps invalid values', () => {
  assert.equal(getPluginOrbQueueCount(makePlugin('a', {}, { queue_size: 4, queue: [makeTask()] })), 4)
  assert.equal(getPluginOrbQueueCount(makePlugin('a', {}, { queue: [makeTask(), makeTask({ task_id: 't2' })] })), 2)
  assert.equal(getPluginOrbQueueCount(makePlugin('a', {}, { queue_size: -3 })), 0)
  assert.equal(getPluginOrbQueueCount(makePlugin('a', {}, { queue_size: Number.NaN })), 0)
  assert.equal(getPluginOrbQueueCount(makePlugin('a', {}, { queue_size: Number.POSITIVE_INFINITY })), 0)
  assert.equal(getPluginOrbQueueCount(makePlugin('a')), 0)
})

test('formatPluginOrbStatusText formats idle, queued, indeterminate, determinate, and single-target sync', () => {
  const idle = makePlugin('a', {}, { state: 'stopped' })
  assert.equal(formatPluginOrbStatusText(idle, false, 0), '空闲')
  assert.equal(formatPluginOrbStatusText(idle, false, 3), '排队 3')

  const indeterminate = makePlugin('a', {}, { state: 'running', users: 0, completed_users: 0 })
  assert.equal(formatPluginOrbStatusText(indeterminate, true, 0), '运行中')

  const determinate = makePlugin('a', {}, { state: 'running', users: 7, completed_users: 3 })
  assert.equal(formatPluginOrbStatusText(determinate, true, 2), '运行中 · 43%')

  const singleSync = makePlugin(
    'a',
    {},
    {
      state: 'running',
      users: 10,
      completed_users: 5,
      active_task: makeTask({ is_single: true, display_label: 'Alice' }),
    },
  )
  assert.equal(formatPluginOrbStatusText(singleSync, true, 0), '同步中 · Alice')

  const singleBlankLabel = makePlugin(
    'a',
    {},
    {
      state: 'running',
      users: 10,
      completed_users: 5,
      active_task: makeTask({ is_single: true, display_label: '   ' }),
    },
  )
  assert.equal(formatPluginOrbStatusText(singleBlankLabel, true, 0), '运行中 · 50%')
})

test('computeOrbSideSafeRect aligns with 97px side padding and clamps on narrow viewports', () => {
  const m = DEFAULT_ORB_FLOAT_METRICS
  assert.equal(m.sideSafeWidth, 97)

  const left = computeOrbSideSafeRect('left', 1280, 720)
  assert.equal(left.minX, m.edgeMargin)
  assert.equal(left.maxX, m.sideSafeWidth - m.orbSize - m.innerMargin)
  assert.ok(left.maxX + m.orbSize <= m.sideSafeWidth)
  assert.equal(left.minY, m.verticalMargin)
  assert.equal(left.maxY, 720 - m.orbSize - m.verticalMargin)

  const right = computeOrbSideSafeRect('right', 1280, 720)
  assert.equal(right.minX, 1280 - m.sideSafeWidth + m.innerMargin)
  assert.equal(right.maxX, 1280 - m.edgeMargin - m.orbSize)
  assert.ok(right.minX >= 1280 - m.sideSafeWidth)

  const tinyLeft = computeOrbSideSafeRect('left', 40, 40)
  assert.equal(tinyLeft.minX, 0)
  assert.equal(tinyLeft.maxX, 0)
  assert.equal(tinyLeft.minY, 0)
  assert.equal(tinyLeft.maxY, 0)
})

test('computeDefaultOrbAnchors centers vertically, staggers subtly, and stays inside side rect', () => {
  assert.deepEqual(computeDefaultOrbAnchors('left', 0, 1280, 720), [])

  const leftRect = computeOrbSideSafeRect('left', 1280, 720)
  const anchors = computeDefaultOrbAnchors('left', 3, 1280, 720)
  assert.equal(anchors.length, 3)
  for (const pt of anchors) {
    assert.ok(pt.x >= leftRect.minX && pt.x <= leftRect.maxX)
    assert.ok(pt.y >= leftRect.minY && pt.y <= leftRect.maxY)
  }
  assert.ok(anchors[0].y < anchors[1].y && anchors[1].y < anchors[2].y)
  assert.notEqual(anchors[0].x, anchors[1].x)

  const compactAnchors = computeDefaultOrbAnchors('right', 5, 1024, 180)
  const compactRect = computeOrbSideSafeRect('right', 1024, 180)
  for (const pt of compactAnchors) {
    assert.ok(pt.x >= compactRect.minX && pt.x <= compactRect.maxX)
    assert.ok(pt.y >= compactRect.minY && pt.y <= compactRect.maxY)
  }
})

test('computeOrbLocalDriftRect and pickNextOrbTarget stay strictly inside allowed drift bounds', () => {
  const sideRect = computeOrbSideSafeRect('left', 1280, 720)
  const drift = computeOrbLocalDriftRect({ x: sideRect.minX, y: sideRect.minY }, sideRect)
  assert.equal(drift.minX, sideRect.minX)
  assert.equal(drift.minY, sideRect.minY)
  assert.ok(drift.maxX <= sideRect.maxX)
  assert.ok(drift.maxY <= sideRect.maxY)

  const outOfBoundsDrift = computeOrbLocalDriftRect({ x: -200, y: 9999 }, sideRect)
  assert.equal(outOfBoundsDrift.minX, sideRect.minX)
  assert.equal(outOfBoundsDrift.maxY, sideRect.maxY)

  let seed = 0.25
  const rand = () => {
    seed = (seed + 0.37) % 1
    return seed
  }
  const next = pickNextOrbTarget(drift, { x: drift.minX, y: drift.minY }, rand)
  assert.ok(next.x >= drift.minX && next.x <= drift.maxX)
  assert.ok(next.y >= drift.minY && next.y <= drift.maxY)

  const collapsed = { minX: 12, maxX: 12, minY: 40, maxY: 40 }
  assert.deepEqual(pickNextOrbTarget(collapsed, { x: 0, y: 0 }, rand), { x: 12, y: 40 })
})

test('stepOrbPosition eases smoothly and guards invalid or huge frame deltas', () => {
  const start = { x: 10, y: 20 }
  const target = { x: 40, y: 80 }
  assert.deepEqual(stepOrbPosition(start, target, 0), start)
  assert.deepEqual(stepOrbPosition(start, target, -0.5), start)
  assert.deepEqual(stepOrbPosition(start, target, Number.NaN), start)

  const stepped = stepOrbPosition(start, target, 0.016, 0.62)
  assert.ok(stepped.x > start.x && stepped.x < target.x)
  assert.ok(stepped.y > start.y && stepped.y < target.y)

  const clampedSpike = stepOrbPosition(start, target, 10, 0.62)
  const clampedExact = stepOrbPosition(start, target, 0.1, 0.62)
  assert.deepEqual(clampedSpike, clampedExact)
})

test('applyOrbRepulsion separates overlapping orbs, respects pinned orb, and clamps to bounds', () => {
  const bounds = computeOrbSideSafeRect('left', 1280, 720)
  const res = applyOrbRepulsion(
    [{ x: 20, y: 200 }, { x: 20, y: 200 }],
    [bounds, bounds],
    60,
    1,
  )
  assert.ok(Math.hypot(res[1].x - res[0].x, res[1].y - res[0].y) >= 59.9)

  const pinnedRes = applyOrbRepulsion(
    [{ x: 20, y: 200 }, { x: 20, y: 210 }],
    [bounds, bounds],
    60,
    1,
    new Set([0]),
  )
  assert.deepEqual(pinnedRes[0], { x: 20, y: 200 })
  assert.ok(pinnedRes[1].y > 250)

  const clampedRes = applyOrbRepulsion(
    [{ x: 10, y: 20 }, { x: 10, y: 22 }],
    [bounds, bounds],
    60,
    1,
  )
  for (const pt of clampedRes) {
    assert.ok(pt.x >= bounds.minX && pt.x <= bounds.maxX)
    assert.ok(pt.y >= bounds.minY && pt.y <= bounds.maxY)
  }
})

test('exceedsOrbDragThreshold uses strict > 5px threshold', () => {
  assert.equal(exceedsOrbDragThreshold({ x: 10, y: 10 }, { x: 10, y: 10 }), false)
  assert.equal(exceedsOrbDragThreshold({ x: 10, y: 10 }, { x: 13, y: 14 }), false) // exact 5px
  assert.equal(exceedsOrbDragThreshold({ x: 10, y: 10 }, { x: 15, y: 10 }), false) // exact 5px
  assert.equal(exceedsOrbDragThreshold({ x: 10, y: 10 }, { x: 15.1, y: 10 }), true)
  assert.equal(exceedsOrbDragThreshold({ x: 10, y: 10 }, { x: 14, y: 14 }), true) // ~5.66px
})

test('clampDraggedAnchorOnResize clamps dragged anchors back into shrunk viewport and handles NaN', () => {
  const viewport = computeOrbViewportSafeRect(800, 500)
  const clamped = clampDraggedAnchorOnResize({ x: 1500, y: 900 }, 800, 500)
  assert.equal(clamped.x, viewport.maxX)
  assert.equal(clamped.y, viewport.maxY)

  const clampedLow = clampDraggedAnchorOnResize({ x: -100, y: -50 }, 800, 500)
  assert.equal(clampedLow.x, viewport.minX)
  assert.equal(clampedLow.y, viewport.minY)

  const safeNan = clampOrbPoint({ x: Number.NaN, y: Number.POSITIVE_INFINITY }, viewport)
  assert.ok(Number.isFinite(safeNan.x) && safeNan.x >= viewport.minX && safeNan.x <= viewport.maxX)
  assert.ok(Number.isFinite(safeNan.y) && safeNan.y >= viewport.minY && safeNan.y <= viewport.maxY)

  assert.equal(resolveOrbDisplaySide(100, 1000), 'left')
  assert.equal(resolveOrbDisplaySide(600, 1000), 'right')
})

test('selectRunningCrawlerPills returns running regular and hunter plugins with compact meta and rich tooltips', () => {
  assert.deepEqual(selectRunningCrawlerPills([], true), [])

  const stopped = makePlugin('alpha', { short_name: 'Alpha' }, { state: 'stopped' })
  const runningWithProgress = makePlugin(
    'beta',
    { short_name: '  ', name: 'Beta Full', badge_tone: 'info' },
    {
      state: 'running',
      users: 5,
      completed_users: 1,
      active_target: 'bob',
      queue_size: 2,
    },
  )
  const runningClamped = makePlugin(
    'gamma',
    { short_name: 'Gamma', badge_tone: 'warning' },
    {
      state: 'running',
      users: 4,
      completed_users: 9,
      active_task: makeTask({ is_single: true, display_label: 'Alice' }),
    },
  )
  const hunter = makePlugin(
    'hunter',
    { short_name: '哈基米', hide_generic_controls: true, badge_tone: 'purple' },
    { state: 'stopped', users: 10, completed_users: 3, active_target: 'stale', queue_size: 7 },
  )

  const idleResult = selectRunningCrawlerPills([stopped, hunter], false)
  assert.deepEqual(idleResult, [])

  const runningResult = selectRunningCrawlerPills(
    [stopped, runningWithProgress, runningClamped, hunter],
    true,
  )
  assert.equal(runningResult.length, 3)

  assert.equal(runningResult[0].id, 'beta')
  assert.equal(runningResult[0].name, 'Beta Full')
  assert.equal(runningResult[0].meta, '1/5')
  assert.equal(runningResult[0].tone, 'info')
  assert.equal(runningResult[0].queueCount, 2)
  assert.equal(runningResult[0].tooltip, 'Beta Full · 运行中 · 20% · 当前：bob · 排队 2（点击打开控台）')
  assert.equal(runningResult[0].ariaLabel, '打开Beta Full控台（运行中 · 20%，排队 2）')

  assert.equal(runningResult[1].id, 'gamma')
  assert.equal(runningResult[1].name, 'Gamma')
  assert.equal(runningResult[1].meta, '4/4')
  assert.equal(runningResult[1].tone, 'warning')
  assert.equal(runningResult[1].tooltip, 'Gamma · 同步中 · Alice（点击打开控台）')

  assert.equal(runningResult[2].id, 'hunter')
  assert.equal(runningResult[2].name, '哈基米')
  assert.equal(runningResult[2].meta, '运行中')
  assert.equal(runningResult[2].tone, 'purple')
  assert.equal(runningResult[2].queueCount, 0)
  assert.equal(runningResult[2].ratio, null)
  assert.equal(runningResult[2].tooltip, '哈基米 · 运行中（点击打开控台）')
})

test('selectRunningCrawlerPills handles empty names and indeterminate running state', () => {
  const unnamed = makePlugin('delta', { short_name: '', name: '' }, { state: 'running', users: 0, completed_users: 0 })
  const res = selectRunningCrawlerPills([unnamed], false)
  assert.equal(res.length, 1)
  assert.equal(res[0].name, 'delta')
  assert.equal(res[0].meta, '运行中')
  assert.equal(res[0].tone, 'accent')
  assert.equal(res[0].tooltip, 'delta · 运行中（点击打开控台）')
})
