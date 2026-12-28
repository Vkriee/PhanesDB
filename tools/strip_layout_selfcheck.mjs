// 条漫纯函数最小自检：node tools/strip_layout_selfcheck.mjs（Node >= 22.6 内置类型剥离）
import assert from 'node:assert/strict'
import { buildOffsets, findPageAt, isFlying, pagesInRange, planLoads, resolveRatios, sortByDistance } from '../ui/src/composables/stripLayout.ts'

const ratios = resolveRatios([
  { width: 100, height: 200, type: 'image' },
  { width: 0, height: 0, type: 'image' },
  { width: 100, height: 300, type: 'image' },
])
assert.deepEqual(ratios, [2, 3, 3]) // 缺失页取已知比例中位数（[2,3] 的 floor(1) 位 = 3）

const off = buildOffsets([1, 2, 1], 100)
assert.deepEqual(Array.from(off), [0, 100, 300, 400])
assert.equal(findPageAt(off, 0), 0)
assert.equal(findPageAt(off, 99), 0)
assert.equal(findPageAt(off, 100), 1)
assert.equal(findPageAt(off, 399), 2)
assert.equal(findPageAt(off, 9999), 2)
assert.deepEqual(pagesInRange(off, 90, 310), [0, 2])
assert.equal(pagesInRange(off, 400, 500), null)

assert.equal(isFlying(2000, 100, 800), true)
assert.equal(isFlying(500, 100, 800), false)
assert.equal(isFlying(2000, 2, 800), false)

assert.deepEqual(sortByDistance([0, 1, 2], off, 200), [1, 0, 2])
const plan = planLoads({
  windowPages: [0, 1, 2],
  visiblePages: new Set([2]),
  granted: new Set([5]),
  done: new Set(),
  offsets: off,
  viewportCenter: 50,
  maxInflight: 2,
})
assert.deepEqual(plan.revoke, [5]) // 已离开窗口的在途请求撤销
assert.deepEqual(plan.grant, [2, 0]) // 视口内优先，其次按距离，并发上限 2
console.log('strip layout selfcheck OK')
