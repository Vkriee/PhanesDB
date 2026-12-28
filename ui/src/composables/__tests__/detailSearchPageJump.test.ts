// @role: 搜索命中多图分页直达跳转与左右切作品定位纯函数单测（node --test）

import assert from 'node:assert/strict'
import test from 'node:test'
import {
  resolveTargetMediaPageIndex,
  resolveWorkStepTarget,
} from '../useDetailNavigation.ts'

test('resolveTargetMediaPageIndex matches exact contiguous and sparse media_index values', () => {
  const contiguous = [{ media_index: 0 }, { media_index: 1 }, { media_index: 2 }, { media_index: 3 }]
  assert.equal(resolveTargetMediaPageIndex(contiguous, 2, 0), 2)
  assert.equal(resolveTargetMediaPageIndex(contiguous, 3, 1), 3)

  // 非连续 media_index（如中间缺页）必须按 m.media_index 精确映射数组下标
  const sparse = [{ media_index: 0 }, { media_index: 2 }, { media_index: 5 }]
  assert.equal(resolveTargetMediaPageIndex(sparse, 5, 0), 2)
  assert.equal(resolveTargetMediaPageIndex(sparse, 2, 0), 1)
})

test('resolveTargetMediaPageIndex prioritizes preferredMediaIndex (including 0) over fallback', () => {
  const list = [{ media_index: 0 }, { media_index: 1 }, { media_index: 2 }, { media_index: 3 }]
  assert.equal(resolveTargetMediaPageIndex(list, 0, 3), 0)
  assert.equal(resolveTargetMediaPageIndex(list, undefined, 3), 3)
  assert.equal(resolveTargetMediaPageIndex(list, undefined, undefined), 0)
})

test('resolveTargetMediaPageIndex safely clamps missing, out-of-range, negative, and non-finite indices', () => {
  const sparse = [{ media_index: 0 }, { media_index: 2 }, { media_index: 5 }]
  assert.equal(resolveTargetMediaPageIndex(sparse, 99), 2)
  assert.equal(resolveTargetMediaPageIndex(sparse, -4), 0)
  assert.equal(resolveTargetMediaPageIndex(sparse, 1), 1)
  assert.equal(resolveTargetMediaPageIndex(sparse, Number.NaN, 2), 0)
  assert.equal(resolveTargetMediaPageIndex([], 3, 2), 0)
  assert.equal(resolveTargetMediaPageIndex(undefined, 3, 2), 0)
})

test('resolveWorkStepTarget keeps each search hit media_index when switching next/prev', () => {
  assert.deepEqual(resolveWorkStepTarget({ media_index: 3 }, 'next'), {
    mediaIndex: 3,
    landOnLastMedia: false,
  })
  assert.deepEqual(resolveWorkStepTarget({ media_index: 0 }, 'next'), {
    mediaIndex: 0,
    landOnLastMedia: false,
  })
  assert.deepEqual(resolveWorkStepTarget({ media_index: 4 }, 'prev'), {
    mediaIndex: 4,
    landOnLastMedia: false,
  })
  assert.deepEqual(resolveWorkStepTarget({ media_index: 0 }, 'prev'), {
    mediaIndex: 0,
    landOnLastMedia: false,
  })
})

test('resolveWorkStepTarget preserves normal gallery navigation when media_index is absent', () => {
  assert.deepEqual(resolveWorkStepTarget({}, 'next'), {
    mediaIndex: 0,
    landOnLastMedia: false,
  })
  assert.deepEqual(resolveWorkStepTarget(undefined, 'next'), {
    mediaIndex: 0,
    landOnLastMedia: false,
  })
  assert.deepEqual(resolveWorkStepTarget({}, 'prev'), {
    mediaIndex: undefined,
    landOnLastMedia: true,
  })
  assert.deepEqual(resolveWorkStepTarget(undefined, 'prev'), {
    mediaIndex: undefined,
    landOnLastMedia: true,
  })
})
