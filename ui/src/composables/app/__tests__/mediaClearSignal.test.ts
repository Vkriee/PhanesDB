// @role: 媒体缓存即时清空协调信号纯函数单测（顺序、重入守卫、异常隔离与退订）
import test from 'node:test'
import assert from 'node:assert/strict'
import { isMediaClearInProgress, mediaClearSeq, onMediaClear, runWithMediaClearGuard } from '../mediaClearSignal.ts'

test('runWithMediaClearGuard runs listeners before cleanup while guard is active', () => {
  const order: string[] = []
  const seqBefore = mediaClearSeq.value

  const off = onMediaClear(() => {
    assert.equal(isMediaClearInProgress(), true)
    order.push('listener')
  })

  try {
    runWithMediaClearGuard(() => {
      assert.equal(isMediaClearInProgress(), true)
      order.push('cleanup')
    })
  } finally {
    off()
  }

  assert.equal(isMediaClearInProgress(), false)
  assert.equal(mediaClearSeq.value, seqBefore + 1)
  assert.deepEqual(order, ['listener', 'cleanup'])
})

test('runWithMediaClearGuard isolates listener errors and resets guard on cleanup throw', () => {
  const calls: string[] = []
  const offBad = onMediaClear(() => {
    calls.push('bad')
    throw new Error('listener boom')
  })
  const offGood = onMediaClear(() => {
    calls.push('good')
  })

  try {
    assert.throws(() => {
      runWithMediaClearGuard(() => {
        calls.push('cleanup-throw')
        throw new Error('cleanup boom')
      })
    }, /cleanup boom/)
  } finally {
    offBad()
    offGood()
  }

  assert.equal(isMediaClearInProgress(), false)
  assert.deepEqual(calls, ['bad', 'good', 'cleanup-throw'])
})

test('onMediaClear unsubscribe prevents subsequent invocations', () => {
  let count = 0
  const off = onMediaClear(() => {
    count += 1
  })
  runWithMediaClearGuard(() => {})
  assert.equal(count, 1)
  off()
  runWithMediaClearGuard(() => {})
  assert.equal(count, 1)
})
