// @role: 条漫调度纯函数与撤销/解码竞态故障注入单测（node --test）

import assert from 'node:assert/strict'
import test from 'node:test'
import { buildOffsets, pagesInRange, planLoads, resolveRatios, type StripPageMeta } from '../stripLayout.ts'

function makeOffsets(count: number, pageH = 1000, width = 500): Float64Array {
  const pages: StripPageMeta[] = Array.from({ length: count }, () => ({
    width,
    height: pageH,
    type: 'image',
  }))
  return buildOffsets(resolveRatios(pages), width)
}

test('planLoads prioritizes visible pages, respects maxInflight, and revokes only unfinished off-window pages', () => {
  const offsets = makeOffsets(20, 1000, 500)
  const granted = new Set<number>([0, 1, 15, 16])
  const done = new Set<number>([0, 16]) // 0 和 16 已完成；1 与 15 在途，但 15 已离窗

  const plan = planLoads({
    windowPages: [0, 1, 2, 3, 4, 5],
    visiblePages: new Set([3, 4]),
    granted,
    done,
    offsets,
    viewportCenter: 3500,
    maxInflight: 3,
  })

  // 15 未完成且离窗 -> 撤销；16 已完成且离窗 -> 保留；1 在途占 1 个槽位 -> 剩 2 个槽位优先给可见页 3、4
  assert.deepEqual(plan.revoke, [15])
  assert.deepEqual(plan.grant, [3, 4])
})

test('fault injection: heals torn state where page is in done but missing from granted', () => {
  const offsets = makeOffsets(10, 1000, 500)
  // 模拟竞态或外部脏状态：第 4 页在 done 中，但已不在 granted 中
  const granted = new Set<number>([3, 5])
  const done = new Set<number>([3, 4, 5])

  const plan = planLoads({
    windowPages: [2, 3, 4, 5, 6],
    visiblePages: new Set([4]),
    granted,
    done,
    offsets,
    viewportCenter: 4500,
    maxInflight: 6,
  })

  assert.equal(plan.revoke.length, 0)
  assert.equal(plan.grant[0], 4, 'visible torn page must be re-granted instead of staying permanently blank')
})

test('fault injection: revoke during async decode followed by stale markDone never strands page on scroll back', () => {
  const offsets = makeOffsets(25, 1000, 500)
  const granted = new Set<number>()
  const done = new Set<number>()

  const runPump = (top: number, h: number) => {
    const win = pagesInRange(offsets, top - h * 2.5, top + h * 3.5)
    const vis = pagesInRange(offsets, top, top + h)
    const windowPages: number[] = []
    const visiblePages = new Set<number>()
    if (win) for (let i = win[0]; i <= win[1]; i++) windowPages.push(i)
    if (vis) for (let i = vis[0]; i <= vis[1]; i++) visiblePages.add(i)
    const plan = planLoads({
      windowPages,
      visiblePages,
      granted,
      done,
      offsets,
      viewportCenter: top + h / 2,
      maxInflight: 6,
    })
    for (const i of plan.revoke) {
      granted.delete(i)
      done.delete(i)
    }
    for (const i of plan.grant) {
      granted.add(i)
      done.delete(i)
    }
    return plan
  }

  const guardedMarkDone = (i: number) => {
    if (!granted.has(i) || done.has(i)) return
    done.add(i)
  }

  // 1. 停在顶部，授权包含第 2 页
  runPump(0, 800)
  assert.ok(granted.has(2))

  // 2. 在第 2 页尚在异步 decode 时快速滚至第 18 页 -> 撤销第 2 页
  const revokePlan = runPump(18000, 800)
  assert.ok(revokePlan.revoke.includes(2))
  assert.ok(!granted.has(2))

  // 3. 滞后的 decode 回调到达 -> 必须被守卫忽略，不得污染 doneSet
  guardedMarkDone(2)
  assert.ok(!done.has(2))

  // 4. 滚回第 2 页 -> 必须重新授权，且 doneSet 始终保持 granted 的子集
  const backPlan = runPump(2000, 800)
  assert.ok(backPlan.grant.includes(2))
  assert.ok(granted.has(2))
  for (const i of done) assert.ok(granted.has(i))
})

test('fault injection: releasing a failed/missing slot immediately unblocks queued visible page', () => {
  const offsets = makeOffsets(12, 1000, 500)
  const granted = new Set<number>([0, 1, 2, 3, 4, 5])
  const done = new Set<number>()

  // 6 个并发全满时，视口内的第 6 页暂时无法授权
  const blocked = planLoads({
    windowPages: [0, 1, 2, 3, 4, 5, 6],
    visiblePages: new Set([6]),
    granted,
    done,
    offsets,
    viewportCenter: 6500,
    maxInflight: 6,
  })
  assert.deepEqual(blocked.grant, [])

  // 第 2 页缺失/失败释放槽位（保持在 granted 显示占位，但计入 done）
  done.add(2)
  const unblocked = planLoads({
    windowPages: [0, 1, 2, 3, 4, 5, 6],
    visiblePages: new Set([6]),
    granted,
    done,
    offsets,
    viewportCenter: 6500,
    maxInflight: 6,
  })
  assert.deepEqual(unblocked.grant, [6])
})
