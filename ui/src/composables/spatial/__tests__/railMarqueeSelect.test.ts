// @role: 沉浸空间横向画廊 Shift+左键无框矩形框选与 Ctrl+Shift 反选纯函数单元测试（node --test）
import assert from 'node:assert/strict'
import test from 'node:test'
import {
  areSetsEqual,
  computeEdgeScrollSpeed,
  computeHorizontalEdgeScroll,
  computeMarqueeSelection,
  isMarqueeIgnoredElement,
  MARQUEE_SCROLL_BASE_SPEED_PX_S,
  MARQUEE_SCROLL_MAX_SPEED_PX_S,
  normalizeMarqueeRect,
  rectsIntersectInclusive,
  resolveMarqueeTriggerMode,
  shouldActivateMarqueeDrag,
  type MarqueeCardBox,
} from '../railMarqueeSelectCore.ts'

interface TestCardItem {
  id: number
  source: string
}

const sampleCards: MarqueeCardBox<TestCardItem>[] = [
  { item: { id: 1, source: 'a' }, x: 0, y: 0, width: 100, height: 100 },
  { item: { id: 2, source: 'a' }, x: 120, y: 0, width: 100, height: 100 },
  { item: { id: 3, source: 'a' }, x: 0, y: 120, width: 100, height: 100 },
  { item: { id: 4, source: 'a' }, x: 120, y: 120, width: 100, height: 100 },
]

test('normalizeMarqueeRect handles reversed drag directions', () => {
  assert.deepEqual(normalizeMarqueeRect(200, 180, 10, 20), {
    minX: 10,
    minY: 20,
    maxX: 200,
    maxY: 180,
  })
})

test('rectsIntersectInclusive matches overlaps, boundary touch, and zero-thickness sweeps', () => {
  const card = { x: 10, y: 20, width: 100, height: 80 }
  assert.equal(rectsIntersectInclusive(card, normalizeMarqueeRect(50, 50, 60, 60)), true)
  assert.equal(rectsIntersectInclusive(card, normalizeMarqueeRect(110, 100, 150, 150)), true)
  assert.equal(rectsIntersectInclusive(card, normalizeMarqueeRect(0, 60, 200, 60)), true)
  assert.equal(rectsIntersectInclusive(card, normalizeMarqueeRect(60, 0, 60, 200)), true)
  assert.equal(rectsIntersectInclusive(card, normalizeMarqueeRect(111, 20, 200, 100)), false)
  assert.equal(rectsIntersectInclusive(card, normalizeMarqueeRect(10, 101, 110, 150)), false)
})

test('normal marquee selection adds intersected cards and preserves baseline outside rect', () => {
  const baseline = new Set<number>([4])
  const rect = normalizeMarqueeRect(10, 10, 130, 50)
  const result = computeMarqueeSelection(sampleCards, rect, baseline, false, (it) => it.id)
  assert.deepEqual([...result].sort((a, b) => a - b), [1, 2, 4])
})

test('ctrl marquee selection inverts intersected cards and preserves outside baseline', () => {
  const baseline = new Set<number>([1, 4])
  const rect = normalizeMarqueeRect(10, 10, 130, 50) // hits cards 1 and 2
  const result = computeMarqueeSelection(sampleCards, rect, baseline, true, (it) => it.id)
  assert.deepEqual([...result].sort((a, b) => a - b), [2, 4])
})

test('shrinking marquee mid-drag restores released cards back to baseline', () => {
  const baseline = new Set<number>([1])
  const expanded = normalizeMarqueeRect(10, 10, 150, 150) // hits 1, 2, 3, 4
  const afterExpand = computeMarqueeSelection(sampleCards, expanded, baseline, true, (it) => it.id)
  assert.deepEqual([...afterExpand].sort((a, b) => a - b), [2, 3, 4])

  const shrunk = normalizeMarqueeRect(10, 10, 50, 50) // hits only 1
  const afterShrink = computeMarqueeSelection(sampleCards, shrunk, baseline, true, (it) => it.id)
  assert.deepEqual([...afterShrink], [])
})

test('computeMarqueeSelection skips null keys and handles empty card lists', () => {
  const cardsWithEmpty: MarqueeCardBox<TestCardItem>[] = [
    { item: { id: 1, source: '' }, x: 0, y: 0, width: 100, height: 100 },
    { item: { id: 2, source: 'b' }, x: 0, y: 0, width: 100, height: 100 },
  ]
  const res = computeMarqueeSelection(
    cardsWithEmpty,
    normalizeMarqueeRect(0, 0, 100, 100),
    new Set<string>(),
    false,
    (it) => (it.source ? `${it.source}:${it.id}` : null),
  )
  assert.deepEqual([...res], ['b:2'])
})

test('areSetsEqual compares size and membership accurately', () => {
  assert.equal(areSetsEqual(new Set([1, 2]), new Set([2, 1])), true)
  assert.equal(areSetsEqual(new Set([1, 2]), new Set([1, 3])), false)
  assert.equal(areSetsEqual(new Set([1]), new Set([1, 2])), false)
})

test('shouldActivateMarqueeDrag enforces deadzone threshold', () => {
  assert.equal(shouldActivateMarqueeDrag(3, 4, 6), false) // hypot = 5
  assert.equal(shouldActivateMarqueeDrag(6, 0, 6), true)
  assert.equal(shouldActivateMarqueeDrag(-5, -5, 6), true)
})

test('horizontal edge scroll activates only near left or right viewport edges', () => {
  assert.deepEqual(computeHorizontalEdgeScroll(500, 0, 1000, 84), { dir: 0, edgeFactor: 0 })
  const left = computeHorizontalEdgeScroll(20, 0, 1000, 84)
  assert.equal(left.dir, -1)
  assert.ok(left.edgeFactor > 0.7 && left.edgeFactor <= 1.35)
  const right = computeHorizontalEdgeScroll(990, 0, 1000, 84)
  assert.equal(right.dir, 1)
  assert.ok(right.edgeFactor > 0.8 && right.edgeFactor <= 1.35)
})

test('computeEdgeScrollSpeed ramps smoothly from base to max speed', () => {
  assert.equal(computeEdgeScrollSpeed(100), MARQUEE_SCROLL_BASE_SPEED_PX_S)
  const mid = computeEdgeScrollSpeed(1400)
  assert.ok(mid > MARQUEE_SCROLL_BASE_SPEED_PX_S && mid < MARQUEE_SCROLL_MAX_SPEED_PX_S)
  assert.equal(computeEdgeScrollSpeed(5000), MARQUEE_SCROLL_MAX_SPEED_PX_S)
})

test('isMarqueeIgnoredElement checks closest selector safely', () => {
  const ignored = { closest: (sel: string) => (sel.includes('.heart-btn') ? {} : null) }
  const card = { closest: () => null }
  assert.equal(isMarqueeIgnoredElement(ignored), true)
  assert.equal(isMarqueeIgnoredElement(card), false)
  assert.equal(isMarqueeIgnoredElement(null), false)
})

test('resolveMarqueeTriggerMode requires Shift+left drag and maps Ctrl/Meta+Shift to invert', () => {
  assert.equal(resolveMarqueeTriggerMode({ button: 0, pointerType: 'mouse' }), null)
  assert.equal(resolveMarqueeTriggerMode({ button: 0, pointerType: 'mouse', ctrlKey: true }), null)
  assert.equal(resolveMarqueeTriggerMode({ button: 0, pointerType: 'mouse', shiftKey: true }), 'add')
  assert.equal(resolveMarqueeTriggerMode({ button: 0, pointerType: 'mouse', shiftKey: true, ctrlKey: true }), 'invert')
  assert.equal(resolveMarqueeTriggerMode({ button: 0, pointerType: 'mouse', shiftKey: true, metaKey: true }), 'invert')
  assert.equal(resolveMarqueeTriggerMode({ button: 0, pointerType: 'mouse', shiftKey: true, altKey: true }), null)
  assert.equal(resolveMarqueeTriggerMode({ button: 2, pointerType: 'mouse', shiftKey: true }), null)
  assert.equal(resolveMarqueeTriggerMode({ button: 0, pointerType: 'touch', shiftKey: true }), null)
})
