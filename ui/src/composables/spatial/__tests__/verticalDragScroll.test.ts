// @role: 纵向拖拽滚动与惯性驱动 Composable 单元测试（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import { ref } from 'vue'
import {
  computeReleaseScrollVelocity,
  RAIL_DRAG_SCROLL_DEFAULTS,
  stepRailInertia,
  type DragSample,
} from '../railDragScrollCore.ts'
import {
  isPointerOnVerticalScrollbar,
  useVerticalDragScroll,
} from '../useVerticalDragScroll.ts'

class FakeElement {
  matchesFn: (selector: string) => boolean
  constructor(matchesFn: (selector: string) => boolean = () => false) {
    this.matchesFn = matchesFn
  }
  closest(selector: string): FakeElement | null {
    return this.matchesFn(selector) ? this : null
  }
}

class FakeEventTarget {
  private listeners = new Map<string, Array<{ fn: (ev: any) => void; capture: boolean }>>()
  capturedPointers = new Set<number>()
  throwOnCapture = false
  releaseCalls = 0
  contained = new Set<unknown>()

  addEventListener(type: string, fn: (ev: any) => void, opts?: boolean | AddEventListenerOptions): void {
    const capture = typeof opts === 'boolean' ? opts : Boolean(opts?.capture)
    const list = this.listeners.get(type) ?? []
    list.push({ fn, capture })
    this.listeners.set(type, list)
  }

  removeEventListener(type: string, fn: (ev: any) => void, opts?: boolean | EventListenerOptions): void {
    const capture = typeof opts === 'boolean' ? opts : Boolean(opts?.capture)
    const list = this.listeners.get(type)
    if (!list) return
    this.listeners.set(
      type,
      list.filter((entry) => entry.fn !== fn || entry.capture !== capture),
    )
  }

  dispatch(type: string, ev: Record<string, any> = {}, capture?: boolean): void {
    const list = [...(this.listeners.get(type) ?? [])]
    for (const entry of list) {
      if (capture !== undefined && entry.capture !== capture) continue
      entry.fn(ev)
    }
  }

  contains(target: unknown): boolean {
    return target === this || this.contained.has(target)
  }

  setPointerCapture(pointerId: number): void {
    if (this.throwOnCapture) throw new Error('capture failed')
    this.capturedPointers.add(pointerId)
  }

  hasPointerCapture(pointerId: number): boolean {
    return this.capturedPointers.has(pointerId)
  }

  releasePointerCapture(pointerId: number): void {
    this.releaseCalls += 1
    this.capturedPointers.delete(pointerId)
  }

  listenerCount(type: string): number {
    return (this.listeners.get(type) ?? []).length
  }
}

function makeClickEvent() {
  const flags = { prevented: false, stopped: false, immediate: false }
  return {
    flags,
    ev: {
      preventDefault: () => { flags.prevented = true },
      stopPropagation: () => { flags.stopped = true },
      stopImmediatePropagation: () => { flags.immediate = true },
    },
  }
}

interface HarnessEnv {
  fakeWindow: FakeEventTarget
  fakeBodyStyle: { cursor: string; userSelect: string }
  setNow: (ms: number) => void
  flushNextRaf: (frameTime: number) => boolean
  rafCount: () => number
  restore: () => void
}

function installTestEnv(initialNow = 1000): HarnessEnv {
  const g = globalThis as Record<string, unknown>
  const prevWindow = g.window
  const prevDocument = g.document
  const prevElement = g.Element
  const prevRaf = g.requestAnimationFrame
  const prevCancelRaf = g.cancelAnimationFrame
  const prevPerf = g.performance

  const fakeWindow = new FakeEventTarget()
  const fakeBodyStyle = { cursor: 'default', userSelect: 'auto' }
  const rafQueue = new Map<number, FrameRequestCallback>()
  let nextRafId = 1
  let now = initialNow

  g.window = fakeWindow
  g.document = { body: { style: fakeBodyStyle } }
  g.Element = FakeElement
  g.performance = { now: () => now }
  g.requestAnimationFrame = (cb: FrameRequestCallback) => {
    const id = nextRafId++
    rafQueue.set(id, cb)
    return id
  }
  g.cancelAnimationFrame = (id: number) => {
    rafQueue.delete(id)
  }

  return {
    fakeWindow,
    fakeBodyStyle,
    setNow: (ms: number) => { now = ms },
    rafCount: () => rafQueue.size,
    flushNextRaf: (frameTime: number) => {
      const iter = rafQueue.entries().next()
      if (iter.done) return false
      const [id, cb] = iter.value
      rafQueue.delete(id)
      cb(frameTime)
      return true
    },
    restore: () => {
      g.window = prevWindow
      g.document = prevDocument
      g.Element = prevElement
      g.requestAnimationFrame = prevRaf
      g.cancelAnimationFrame = prevCancelRaf
      g.performance = prevPerf
    },
  }
}

test('isPointerOnVerticalScrollbar detects only classic scrollbar track on overflowing container', () => {
  // No overflow -> never treated as scrollbar
  assert.equal(
    isPointerOnVerticalScrollbar(
      { clientWidth: 300, scrollHeight: 400, clientHeight: 400, getBoundingClientRect: () => ({ left: 100, width: 316 }) },
      410,
    ),
    false,
  )

  // Overlay scrollbar (width === clientWidth) -> false
  assert.equal(
    isPointerOnVerticalScrollbar(
      { clientWidth: 300, scrollHeight: 900, clientHeight: 400, getBoundingClientRect: () => ({ left: 100, width: 300 }) },
      399,
    ),
    false,
  )

  // Classic scrollbar with 2px left border and 10px scrollbar track
  const el = {
    clientWidth: 300,
    clientLeft: 2,
    scrollHeight: 900,
    clientHeight: 400,
    getBoundingClientRect: () => ({ left: 100, width: 312 }),
  }
  assert.equal(isPointerOnVerticalScrollbar(el, 401), false)
  assert.equal(isPointerOnVerticalScrollbar(el, 402), true)
  assert.equal(isPointerOnVerticalScrollbar(el, 411), true)

  // Invalid values
  assert.equal(isPointerOnVerticalScrollbar(el, Number.NaN), false)
  assert.equal(isPointerOnVerticalScrollbar(null, 405), false)
})

test('vertical drag respects deadzone, updates scrollTop, captures pointer, and matches railDragScrollCore inertia physics', () => {
  const env = installTestEnv(1000)
  try {
    const root = new FakeEventTarget()
    const scroll = Object.assign(root, {
      scrollTop: 200,
      scrollHeight: 2200,
      clientHeight: 600,
      clientWidth: 500,
      getBoundingClientRect: () => ({ left: 0, width: 506 }),
    })
    const card = new FakeElement(() => false)
    root.contained.add(card)

    const rootEl = ref<HTMLElement | null>(root as unknown as HTMLElement)
    const scrollEl = ref<HTMLElement | null>(scroll as unknown as HTMLElement)
    const maxScrollTop = ref(1600)
    const enabled = ref(true)

    let releaseVel = 0
    let willCoast = false
    const drag = useVerticalDragScroll({
      rootEl,
      scrollEl,
      maxScrollTop,
      enabled,
      onDragEnd: (v, c) => {
        releaseVel = v
        willCoast = c
      },
    })

    // Below deadzone (2px < 3px) -> no drag, no pointer capture, click allowed
    root.dispatch('pointerdown', { pointerId: 1, button: 0, pointerType: 'mouse', clientX: 120, clientY: 500, target: card }, true)
    env.setNow(1016)
    env.fakeWindow.dispatch('pointermove', { pointerId: 1, buttons: 1, clientY: 498, preventDefault: () => {} })
    assert.equal(drag.isDragging.value, false)
    assert.equal(root.capturedPointers.size, 0)
    assert.equal(scroll.scrollTop, 200)
    env.fakeWindow.dispatch('pointerup', { pointerId: 1, clientY: 498 })
    assert.equal(drag.shouldSuppressClick(), false)
    const tapClick = makeClickEvent()
    env.fakeWindow.dispatch('click', tapClick.ev, true)
    assert.equal(tapClick.flags.prevented, false)

    // Drag upward by 40px per 16ms -> scrollTop increases; compare directly with railDragScrollCore
    const expectedSamples: DragSample[] = [
      { x: 500, t: 2000 },
      { x: 460, t: 2016 },
      { x: 420, t: 2032 },
      { x: 380, t: 2048 },
    ]
    env.setNow(2000)
    root.dispatch('pointerdown', { pointerId: 2, button: 0, pointerType: 'mouse', clientX: 120, clientY: 500, target: card }, true)
    env.setNow(2016)
    env.fakeWindow.dispatch('pointermove', { pointerId: 2, buttons: 1, clientY: 460, preventDefault: () => {} })
    assert.equal(drag.isDragging.value, true)
    assert.equal(root.capturedPointers.has(2), true)
    assert.equal(env.fakeBodyStyle.cursor, 'grabbing')
    assert.equal(env.fakeBodyStyle.userSelect, 'none')
    assert.equal(scroll.scrollTop, 200) // anchored on first crossing frame

    env.setNow(2032)
    env.fakeWindow.dispatch('pointermove', { pointerId: 2, buttons: 1, clientY: 420, preventDefault: () => {} })
    assert.equal(scroll.scrollTop, 240)

    env.setNow(2048)
    env.fakeWindow.dispatch('pointermove', { pointerId: 2, buttons: 1, clientY: 380, preventDefault: () => {} })
    assert.equal(scroll.scrollTop, 280)

    env.setNow(2052)
    env.fakeWindow.dispatch('pointerup', { pointerId: 2, clientY: 380 })
    assert.equal(drag.isDragging.value, false)
    assert.equal(root.capturedPointers.size, 0)
    assert.equal(root.releaseCalls, 1)
    assert.equal(env.fakeBodyStyle.cursor, 'default')
    assert.equal(env.fakeBodyStyle.userSelect, 'auto')

    const expectedV = computeReleaseScrollVelocity(expectedSamples, 2052, RAIL_DRAG_SCROLL_DEFAULTS)
    assert.equal(willCoast, true)
    assert.ok(Math.abs(releaseVel - expectedV) < 1e-9, `expected ${expectedV}, got ${releaseVel}`)
    assert.equal(drag.isCoasting.value, true)

    // Verify first two rAF steps match stepRailInertia identically
    env.flushNextRaf(2068) // dt = 16
    const step1 = stepRailInertia({ scrollLeft: 280, velocity: expectedV, maxScrollLeft: 1600 }, 16)
    assert.ok(Math.abs(scroll.scrollTop - step1.scrollLeft) < 1e-6)

    env.flushNextRaf(2084) // dt = 16
    const step2 = stepRailInertia({ scrollLeft: step1.scrollLeft, velocity: step1.velocity, maxScrollLeft: 1600 }, 16)
    assert.ok(Math.abs(scroll.scrollTop - step2.scrollLeft) < 1e-6)

    // Release click (even if aimed at blank dismiss area) is suppressed in window capture phase
    const blankDismissClick = makeClickEvent()
    env.fakeWindow.dispatch('click', blankDismissClick.ev, true)
    assert.equal(blankDismissClick.flags.prevented, true)
    assert.equal(blankDismissClick.flags.stopped, true)
    assert.equal(blankDismissClick.flags.immediate, true)

    // Next intentional click after suppression clears passes through
    const nextClick = makeClickEvent()
    env.fakeWindow.dispatch('click', nextClick.ev, true)
    assert.equal(nextClick.flags.prevented, false)

    drag.cancelAll()
  } finally {
    env.restore()
  }
})

test('inertia stops at top/bottom boundaries and is interrupted by wheel event', () => {
  const env = installTestEnv(1000)
  try {
    const root = new FakeEventTarget()
    const scroll = Object.assign(root, {
      scrollTop: 50,
      scrollHeight: 1000,
      clientHeight: 500, // maxScrollTop = 500
      clientWidth: 400,
      getBoundingClientRect: () => ({ left: 0, width: 406 }),
    })
    const item = new FakeElement(() => false)
    root.contained.add(item)

    const reasons: string[] = []
    const drag = useVerticalDragScroll({
      rootEl: ref<HTMLElement | null>(root as unknown as HTMLElement),
      scrollEl: ref<HTMLElement | null>(scroll as unknown as HTMLElement),
      enabled: ref(true),
      onInertiaEnd: (_pos, reason) => reasons.push(reason),
    })

    // Flick downward (clientY increases) to hit top boundary 0
    env.setNow(1000)
    root.dispatch('pointerdown', { pointerId: 1, button: 0, pointerType: 'mouse', clientX: 50, clientY: 100, target: item }, true)
    env.setNow(1016)
    env.fakeWindow.dispatch('pointermove', { pointerId: 1, buttons: 1, clientY: 180, preventDefault: () => {} })
    env.setNow(1032)
    env.fakeWindow.dispatch('pointermove', { pointerId: 1, buttons: 1, clientY: 280, preventDefault: () => {} })
    env.setNow(1036)
    env.fakeWindow.dispatch('pointerup', { pointerId: 1, clientY: 280 })
    assert.equal(drag.isCoasting.value, true)
    let guard = 0
    while (drag.isCoasting.value && guard++ < 100) {
      env.flushNextRaf(1052 + guard * 16)
    }
    assert.equal(scroll.scrollTop, 0)
    assert.equal(reasons.at(-1), 'boundary')
    assert.equal(env.rafCount(), 0)

    // Flick upward to hit bottom boundary 500
    scroll.scrollTop = 460
    env.setNow(2000)
    root.dispatch('pointerdown', { pointerId: 2, button: 0, pointerType: 'mouse', clientX: 50, clientY: 300, target: item }, true)
    env.setNow(2016)
    env.fakeWindow.dispatch('pointermove', { pointerId: 2, buttons: 1, clientY: 220, preventDefault: () => {} })
    env.setNow(2032)
    env.fakeWindow.dispatch('pointermove', { pointerId: 2, buttons: 1, clientY: 120, preventDefault: () => {} })
    env.setNow(2036)
    env.fakeWindow.dispatch('pointerup', { pointerId: 2, clientY: 120 })
    assert.equal(drag.isCoasting.value, true)
    guard = 0
    while (drag.isCoasting.value && guard++ < 100) {
      env.flushNextRaf(2052 + guard * 16)
    }
    assert.equal(scroll.scrollTop, 500)
    assert.equal(reasons.at(-1), 'boundary')

    // Start inertia then interrupt immediately via wheel event
    scroll.scrollTop = 200
    env.setNow(3000)
    root.dispatch('pointerdown', { pointerId: 3, button: 0, pointerType: 'mouse', clientX: 50, clientY: 300, target: item }, true)
    env.setNow(3016)
    env.fakeWindow.dispatch('pointermove', { pointerId: 3, buttons: 1, clientY: 220, preventDefault: () => {} })
    env.setNow(3032)
    env.fakeWindow.dispatch('pointerup', { pointerId: 3, clientY: 220 })
    assert.equal(drag.isCoasting.value, true)
    assert.equal(env.rafCount(), 1)

    root.dispatch('wheel', { deltaY: 60 }, true)
    assert.equal(drag.isCoasting.value, false)
    assert.equal(env.rafCount(), 0)
    assert.equal(reasons.at(-1), 'cancelled')
  } finally {
    env.restore()
  }
})

test('pointer filters ignore non-primary buttons, touch, modifiers, scrollbar track, and excluded controls', () => {
  const env = installTestEnv(1000)
  try {
    const root = new FakeEventTarget()
    const scroll = Object.assign(root, {
      scrollTop: 100,
      scrollHeight: 1500,
      clientHeight: 500,
      clientWidth: 300,
      getBoundingClientRect: () => ({ left: 0, width: 310 }),
    })
    const clusterCard = new FakeElement((sel) => sel.includes('[role="button"]') && !sel.includes(':not(.cluster-card)'))
    const toolbarButton = new FakeElement((sel) => sel.includes('button'))
    const plain = new FakeElement(() => false)
    root.contained.add(clusterCard)
    root.contained.add(toolbarButton)
    root.contained.add(plain)

    const drag = useVerticalDragScroll({
      rootEl: ref<HTMLElement | null>(root as unknown as HTMLElement),
      scrollEl: ref<HTMLElement | null>(scroll as unknown as HTMLElement),
      enabled: ref(true),
      ignoreSelector: 'button, a, input, [role="button"]:not(.cluster-card)',
    })

    // Right click ignored
    root.dispatch('pointerdown', { pointerId: 1, button: 2, pointerType: 'mouse', clientX: 50, clientY: 200, target: plain }, true)
    assert.equal(env.fakeWindow.listenerCount('pointermove'), 0)

    // Touch ignored
    root.dispatch('pointerdown', { pointerId: 2, button: 0, pointerType: 'touch', clientX: 50, clientY: 200, target: plain }, true)
    assert.equal(env.fakeWindow.listenerCount('pointermove'), 0)

    // Ctrl modifier ignored
    root.dispatch('pointerdown', { pointerId: 3, button: 0, pointerType: 'mouse', ctrlKey: true, clientX: 50, clientY: 200, target: plain }, true)
    assert.equal(env.fakeWindow.listenerCount('pointermove'), 0)

    // Native scrollbar track ignored
    root.dispatch('pointerdown', { pointerId: 4, button: 0, pointerType: 'mouse', clientX: 305, clientY: 200, target: plain }, true)
    assert.equal(env.fakeWindow.listenerCount('pointermove'), 0)

    // Button inside ignoreSelector ignored
    root.dispatch('pointerdown', { pointerId: 5, button: 0, pointerType: 'mouse', clientX: 50, clientY: 200, target: toolbarButton }, true)
    assert.equal(env.fakeWindow.listenerCount('pointermove'), 0)

    // Cluster card allowed when exempted from [role="button"]
    root.dispatch('pointerdown', { pointerId: 6, button: 0, pointerType: 'mouse', clientX: 50, clientY: 200, target: clusterCard }, true)
    assert.equal(env.fakeWindow.listenerCount('pointermove'), 1)
    drag.cancelAll()
    assert.equal(env.fakeWindow.listenerCount('pointermove'), 0)
  } finally {
    env.restore()
  }
})

test('brake hold suppresses click across long press and fault injection keeps state consistent', async () => {
  const env = installTestEnv(1000)
  try {
    const root = new FakeEventTarget()
    root.throwOnCapture = true // fault injection: setPointerCapture failure must not crash drag
    const scroll = Object.assign(root, {
      scrollTop: 200,
      scrollHeight: 2000,
      clientHeight: 500,
      clientWidth: 400,
      getBoundingClientRect: () => ({ left: 0, width: 406 }),
    })
    const row = new FakeElement(() => false)
    root.contained.add(row)

    const enabled = ref(true)
    const paused = ref(false)
    const maxScrollTop = ref(1500)
    const inertiaEnds: string[] = []
    const dragEnds: boolean[] = []

    const drag = useVerticalDragScroll({
      rootEl: ref<HTMLElement | null>(root as unknown as HTMLElement),
      scrollEl: ref<HTMLElement | null>(scroll as unknown as HTMLElement),
      maxScrollTop,
      enabled,
      paused,
      onDragEnd: (_v, willCoast) => dragEnds.push(willCoast),
      onInertiaEnd: (_pos, reason) => inertiaEnds.push(reason),
    })

    // 1. Capture failure still allows dragging & coasting
    env.setNow(1000)
    root.dispatch('pointerdown', { pointerId: 1, button: 0, pointerType: 'mouse', clientX: 50, clientY: 400, target: row }, true)
    env.setNow(1016)
    env.fakeWindow.dispatch('pointermove', { pointerId: 1, buttons: 1, clientY: 320, preventDefault: () => {} })
    env.setNow(1032)
    env.fakeWindow.dispatch('pointermove', { pointerId: 1, buttons: 1, clientY: 240, preventDefault: () => {} })
    env.setNow(1036)
    env.fakeWindow.dispatch('pointerup', { pointerId: 1, clientY: 240 })
    assert.equal(drag.isCoasting.value, true)

    // 2. Non-monotonic rAF timestamp skips safely without killing inertia
    env.flushNextRaf(1052)
    assert.equal(drag.isCoasting.value, true)
    env.flushNextRaf(1040) // goes backwards
    assert.equal(drag.isCoasting.value, true)
    assert.equal(env.rafCount(), 1)

    // 3. Brake pointerdown holds click suppression past clickSuppressMs (120ms) until pointerup
    env.setNow(1080)
    root.dispatch('pointerdown', { pointerId: 2, button: 0, pointerType: 'mouse', clientX: 50, clientY: 240, target: row }, true)
    assert.equal(drag.isCoasting.value, false)
    assert.equal(inertiaEnds.at(-1), 'cancelled')
    env.setNow(1580)
    assert.equal(drag.shouldSuppressClick(), true)
    env.fakeWindow.dispatch('pointerup', { pointerId: 2, clientY: 240 }, true)
    env.fakeWindow.dispatch('pointerup', { pointerId: 2, clientY: 240 }, false)
    const brakeClick = makeClickEvent()
    env.fakeWindow.dispatch('click', brakeClick.ev, true)
    assert.equal(brakeClick.flags.prevented, true)

    // 4. pointermove with ev.buttons === 0 finalizes drag session cleanly
    env.setNow(2000)
    root.dispatch('pointerdown', { pointerId: 3, button: 0, pointerType: 'mouse', clientX: 50, clientY: 400, target: row }, true)
    env.setNow(2016)
    env.fakeWindow.dispatch('pointermove', { pointerId: 3, buttons: 1, clientY: 340, preventDefault: () => {} })
    assert.equal(drag.isDragging.value, true)
    env.setNow(2032)
    env.fakeWindow.dispatch('pointermove', { pointerId: 3, buttons: 0, clientY: 300, preventDefault: () => {} })
    assert.equal(drag.isDragging.value, false)
    assert.equal(env.fakeBodyStyle.cursor, 'default')

    // 5. paused=true immediately cancels active inertia
    assert.equal(drag.isCoasting.value, true)
    paused.value = true
    await Promise.resolve()
    assert.equal(drag.isCoasting.value, false)
    assert.equal(env.rafCount(), 0)
    paused.value = false
    await Promise.resolve()

    // 6. maxScrollTop dropping to 0 cancels active drag/inertia
    env.setNow(3000)
    root.dispatch('pointerdown', { pointerId: 4, button: 0, pointerType: 'mouse', clientX: 50, clientY: 400, target: row }, true)
    env.setNow(3016)
    env.fakeWindow.dispatch('pointermove', { pointerId: 4, buttons: 1, clientY: 340, preventDefault: () => {} })
    assert.equal(drag.isDragging.value, true)
    scroll.scrollHeight = 500
    maxScrollTop.value = 0
    await Promise.resolve()
    assert.equal(drag.isDragging.value, false)
    assert.equal(dragEnds.at(-1), false)
    drag.cancelAll()
  } finally {
    env.restore()
  }
})

test('pointercancel cleans up drag session and suppresses click; enabled=false cancels inertia', async () => {
  const env = installTestEnv(1000)
  try {
    const root = new FakeEventTarget()
    const scroll = Object.assign(root, {
      scrollTop: 200,
      scrollHeight: 1800,
      clientHeight: 500,
      clientWidth: 400,
      getBoundingClientRect: () => ({ left: 0, width: 406 }),
    })
    const row = new FakeElement(() => false)
    root.contained.add(row)
    const enabled = ref(true)

    const drag = useVerticalDragScroll({
      rootEl: ref<HTMLElement | null>(root as unknown as HTMLElement),
      scrollEl: ref<HTMLElement | null>(scroll as unknown as HTMLElement),
      enabled,
    })

    // pointercancel during drag
    env.setNow(1000)
    root.dispatch('pointerdown', { pointerId: 1, button: 0, pointerType: 'mouse', clientX: 50, clientY: 300, target: row }, true)
    env.setNow(1016)
    env.fakeWindow.dispatch('pointermove', { pointerId: 1, buttons: 1, clientY: 250, preventDefault: () => {} })
    assert.equal(drag.isDragging.value, true)
    env.fakeWindow.dispatch('pointercancel', { pointerId: 1 })
    assert.equal(drag.isDragging.value, false)
    assert.equal(env.fakeBodyStyle.cursor, 'default')
    assert.equal(drag.shouldSuppressClick(), true)

    // Clear suppression then test enabled=false while coasting
    const cancelledClick = makeClickEvent()
    env.fakeWindow.dispatch('click', cancelledClick.ev, true)
    assert.equal(cancelledClick.flags.prevented, true)

    env.setNow(2000)
    root.dispatch('pointerdown', { pointerId: 2, button: 0, pointerType: 'mouse', clientX: 50, clientY: 350, target: row }, true)
    env.setNow(2016)
    env.fakeWindow.dispatch('pointermove', { pointerId: 2, buttons: 1, clientY: 260, preventDefault: () => {} })
    env.setNow(2032)
    env.fakeWindow.dispatch('pointerup', { pointerId: 2, clientY: 260 })
    assert.equal(drag.isCoasting.value, true)
    enabled.value = false
    await Promise.resolve()
    assert.equal(drag.isCoasting.value, false)
    assert.equal(env.rafCount(), 0)
  } finally {
    env.restore()
  }
})
