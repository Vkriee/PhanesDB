// @role: 横向画廊拖拽滚动与惯性阻尼纯函数单元测试（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import { appendDragSample, appendReleaseSample, clampScrollLeft, computeReleaseScrollVelocity,
  DEFAULT_RAIL_DRAG_IGNORE_SELECTOR, isDragScrollIgnoredElement, isGestureClickSuppressed, RAIL_DRAG_SCROLL_DEFAULTS,
  resolveInertiaStepDt, resolvePointerDownBrakeDecision, shouldStartRailDrag, stepRailInertia,
  type DragSample } from '../railDragScrollCore.ts'
import { ref } from 'vue'
import { useRailDragScroll } from '../useRailDragScroll.ts'

test('inertiaThresholdPxPerMs is removed and low-speed continuous drag glides smoothly', () => {
  assert.equal('inertiaThresholdPxPerMs' in RAIL_DRAG_SCROLL_DEFAULTS, false)

  let samples: DragSample[] = []
  // 拖动向左 12px 用时 96ms -> 0.125 px/ms（无阈值截断，应平滑触发惯性）
  for (let i = 0; i <= 6; i++) {
    samples = appendDragSample(samples, { x: 400 - i * 2, t: i * 16 })
  }
  const v = computeReleaseScrollVelocity(samples, 102)
  assert.ok(v > RAIL_DRAG_SCROLL_DEFAULTS.stopVelocityPxPerMs, `expected positive inertia velocity, got ${v}`)
  assert.ok(Math.abs(v - 0.125) < 0.001, `expected ~0.125 px/ms, got ${v}`)
})

test('light brisk flick triggers inertia without threshold cutoff', () => {
  let samples: DragSample[] = []
  // 拖动向左 24px 用时 96ms -> 0.25 px/ms
  for (let i = 0; i <= 6; i++) {
    samples = appendDragSample(samples, { x: 500 - i * 4, t: i * 16 })
  }
  const v = computeReleaseScrollVelocity(samples, 102)
  assert.ok(v > RAIL_DRAG_SCROLL_DEFAULTS.stopVelocityPxPerMs, `expected positive inertia velocity, got ${v}`)
  assert.ok(Math.abs(v - 0.25) < 0.001, `expected ~0.25 px/ms, got ${v}`)
})

test('fast drag followed by genuine pause produces zero inertia while single-frame hitch preserves it', () => {
  let samples: DragSample[] = []
  for (let i = 0; i <= 4; i++) {
    samples = appendDragSample(samples, { x: 600 - i * 32, t: i * 16 })
  }
  // 无额外 pointermove，真正停顿 150ms（超过 dwellTimeoutMs=120）后松手
  assert.equal(computeReleaseScrollVelocity(samples, 64 + 150), 0)

  // 单帧卡顿 85ms（无静止 pointermove）松手仍保留惯性
  const hitchV = computeReleaseScrollVelocity(samples, 64 + 85)
  assert.ok(hitchV > 1, `expected inertia preserved across single-frame hitch, got ${hitchV}`)

  // 有连续静止 pointermove（抖动 <= moveEpsilonPx，持续 81ms > stationaryDwellMs=65），判定为真正停顿无惯性
  let pausedSamples = appendDragSample(samples, { x: 472, t: 100 })
  pausedSamples = appendDragSample(pausedSamples, { x: 472.2, t: 145 })
  assert.equal(computeReleaseScrollVelocity(pausedSamples, 150), 0)
})

test('short flick with single move sample and sub-8ms span triggers inertia', () => {
  // 模拟 pointerdown 被时间窗淘汰后仅剩 1 条 pointermove，pointerup 带位移补齐样本
  const rawAfterMove: DragSample[] = [{ x: 500, t: 110 }]
  const withRelease = appendReleaseSample(rawAfterMove, { x: 460, t: 116 })
  assert.equal(withRelease.length, 2)
  const shortSpanV = computeReleaseScrollVelocity(withRelease, 116)
  assert.ok(shortSpanV > 0, `expected short 6ms flick to trigger inertia, got ${shortSpanV}`)
  assert.equal(shortSpanV, RAIL_DRAG_SCROLL_DEFAULTS.maxVelocityPxPerMs)

  // 4ms 短跨度中速甩动不再被 minSampleSpanMs=8 误杀
  const fastShort = computeReleaseScrollVelocity([{ x: 500, t: 100 }, { x: 492, t: 104 }], 105)
  assert.ok(Math.abs(fastShort - 2.0) < 0.001, `expected ~2.0 px/ms, got ${fastShort}`)
})

test('zero-displacement pointerup does not pollute velocity or kill inertia after frame hitch', () => {
  const samples: DragSample[] = [{ x: 600, t: 0 }, { x: 560, t: 16 }, { x: 520, t: 32 }]
  // 释放坐标未移动（甚至晚 80ms 卡顿后才松手），不应追加零位移尾样本
  const releaseSamples = appendReleaseSample(samples, { x: 520, t: 112 })
  assert.deepEqual(releaseSamples, samples)
  const v = computeReleaseScrollVelocity(releaseSamples, 112)
  assert.ok(Math.abs(v - 2.5) < 0.001, `expected exact 2.5 px/ms, got ${v}`)

  // 即使已有轻微零位移尾样本，也不稀释末端有效速度
  const withTail: DragSample[] = [...samples, { x: 520, t: 44 }]
  const vWithTail = computeReleaseScrollVelocity(withTail, 44)
  assert.ok(Math.abs(vWithTail - 2.5) < 0.001, `expected tail-free 2.5 px/ms, got ${vWithTail}`)
})

test('high-polling smooth drag with sub-epsilon adjacent deltas still triggers inertia', () => {
  // 500Hz 高频鼠标每 2ms 移动 0.3px（等效 0.15 px/ms），相邻差 <= moveEpsilonPx=0.5
  let samples: DragSample[] = []
  for (let i = 0; i <= 10; i++) {
    samples = appendDragSample(samples, { x: 500 - i * 0.3, t: i * 2 })
  }
  const v = computeReleaseScrollVelocity(samples, 22)
  assert.ok(v > RAIL_DRAG_SCROLL_DEFAULTS.stopVelocityPxPerMs, `expected sub-epsilon drag velocity > 0.02, got ${v}`)
  assert.ok(Math.abs(v - 0.15) < 0.01, `expected ~0.15 px/ms, got ${v}`)
})

test('direction reversal inside window preserves final flick velocity', () => {
  const samples: DragSample[] = [{ x: 500, t: 0 }, { x: 540, t: 40 }, { x: 510, t: 60 }, { x: 480, t: 80 }]
  const v = computeReleaseScrollVelocity(samples, 82)
  assert.ok(Math.abs(v - 1.5) < 0.001, `expected final segment velocity 1.5 px/ms, got ${v}`)
})

test('resolveInertiaStepDt guards Chromium rAF vsync clock skew and non-monotonic frames', () => {
  // 首帧 rAF frameTime 早于 performance.now()（startWallTime），应回退 16ms 而非返回 <= 0 杀死惯性
  assert.equal(resolveInertiaStepDt(1000, 0, 1005.2), 16)
  // 首帧 rAF 正常晚于 startWallTime
  assert.equal(resolveInertiaStepDt(1012, 0, 1005), 7)
  // 后续帧使用纯 rAF 时钟差
  assert.equal(resolveInertiaStepDt(1016.5, 1000, 1005.2), 16.5)
  // 异常重复或倒退时间戳返回 null（跳过帧而不终止惯性）
  assert.equal(resolveInertiaStepDt(1016.5, 1016.5, 1005.2), null)
  assert.equal(resolveInertiaStepDt(1015, 1016.5, 1005.2), null)
  assert.equal(resolveInertiaStepDt(Number.NaN, 1016.5, 1005.2), null)
})

test('fast flick forward and backward produces smooth enhanced inertia that settles', () => {
  const simulate = (startPos: number, initialVel: number, dt = 16, maxScroll = 8000) => {
    let pos = startPos
    let vel = initialVel
    let frames = 0
    let prevSpeed = Math.abs(vel)
    while (frames < 600) {
      const res = stepRailInertia({ scrollLeft: pos, velocity: vel, maxScrollLeft: maxScroll }, dt)
      if (initialVel > 0) assert.ok(res.scrollLeft >= pos, 'scrollLeft must increase monotonically')
      else assert.ok(res.scrollLeft <= pos, 'scrollLeft must decrease monotonically')
      assert.ok(Math.abs(res.velocity) < prevSpeed, 'velocity magnitude must strictly decay')
      pos = res.scrollLeft
      vel = res.velocity
      prevSpeed = Math.abs(vel)
      frames += 1
      if (!res.active) break
    }
    return { pos, vel, frames }
  }

  // 正向甩动（手向左拖，scrollLeft 增大）
  let forwardSamples: DragSample[] = []
  for (let i = 0; i <= 4; i++) {
    forwardSamples = appendDragSample(forwardSamples, { x: 600 - i * 32, t: i * 16 })
  }
  const vPos = computeReleaseScrollVelocity(forwardSamples, 70)
  assert.ok(vPos > RAIL_DRAG_SCROLL_DEFAULTS.stopVelocityPxPerMs, `expected positive velocity, got ${vPos}`)

  const fwd = simulate(500, vPos)
  assert.equal(fwd.vel, 0)
  assert.ok(fwd.pos > 500)
  assert.ok(fwd.frames > 15 && fwd.frames < 400, `expected smooth multi-frame settle, got ${fwd.frames}`)

  // 反向甩动（手向右拖，scrollLeft 减小）
  let backwardSamples: DragSample[] = []
  for (let i = 0; i <= 4; i++) {
    backwardSamples = appendDragSample(backwardSamples, { x: 200 + i * 32, t: i * 16 })
  }
  const vNeg = computeReleaseScrollVelocity(backwardSamples, 70)
  assert.ok(vNeg < -RAIL_DRAG_SCROLL_DEFAULTS.stopVelocityPxPerMs, `expected negative velocity, got ${vNeg}`)

  const bwd = simulate(4000, vNeg)
  assert.equal(bwd.vel, 0)
  assert.ok(bwd.pos < 4000)

  // 增强阻尼验证：相同初速度 1.0 px/ms，新参数滑行距离 > 旧参数 (0.0042 / 0.03) 的 2 倍
  let oldDist = 0
  let oldVel = 1.0
  for (let i = 0; i < 600; i++) {
    const s = stepRailInertia({ scrollLeft: oldDist, velocity: oldVel, maxScrollLeft: 5000 }, 16,
      { decelerationRate: 0.0042, stopVelocityPxPerMs: 0.03 })
    oldDist = s.scrollLeft
    oldVel = s.velocity
    if (!s.active) break
  }
  const enhanced = simulate(0, 1.0)
  assert.ok(enhanced.pos > oldDist * 2,
    `expected enhanced distance (${enhanced.pos.toFixed(1)}) > 2x old (${oldDist.toFixed(1)})`)
})

test('inertia distance is frame-rate independent between 60Hz and 120Hz', () => {
  const simulate = (dt: number) => {
    let pos = 100
    let vel = 1.6
    for (let i = 0; i < 1000; i++) {
      const step = stepRailInertia({ scrollLeft: pos, velocity: vel, maxScrollLeft: 5000 }, dt)
      pos = step.scrollLeft
      vel = step.velocity
      if (!step.active) break
    }
    return pos
  }
  const pos60 = simulate(16)
  const pos120 = simulate(8)
  assert.ok(Math.abs(pos60 - pos120) < 12, `60Hz (${pos60}) and 120Hz (${pos120}) should closely match`)
})

test('fault injection: zero/reversed timestamps, NaN, and extreme overspeed clamping', () => {
  // 空队列与单样本
  assert.equal(computeReleaseScrollVelocity([], 100), 0)
  assert.equal(computeReleaseScrollVelocity([{ x: 100, t: 50 }], 60), 0)

  // 零时间差
  assert.equal(computeReleaseScrollVelocity([{ x: 500, t: 100 }, { x: 200, t: 100 }], 104), 0)

  // 逆序时间戳
  assert.equal(computeReleaseScrollVelocity([{ x: 500, t: 100 }, { x: 200, t: 80 }], 104), 0)

  // appendDragSample 过滤 NaN / Infinity / 逆序时间戳
  let samples: DragSample[] = []
  samples = appendDragSample(samples, { x: 300, t: 100 })
  samples = appendDragSample(samples, { x: Number.NaN, t: 110 })
  samples = appendDragSample(samples, { x: 250, t: Number.POSITIVE_INFINITY })
  samples = appendDragSample(samples, { x: 100, t: 90 })
  assert.deepEqual(samples, [{ x: 300, t: 100 }])

  // 同时间戳覆盖为最新坐标
  samples = appendDragSample(samples, { x: 280, t: 100 })
  assert.deepEqual(samples, [{ x: 280, t: 100 }])

  // 异常超速钳制（新上限 6.5 px/ms）
  const spikeVelocity = computeReleaseScrollVelocity([{ x: 1000, t: 0 }, { x: -9000, t: 16 }], 20)
  assert.equal(spikeVelocity, RAIL_DRAG_SCROLL_DEFAULTS.maxVelocityPxPerMs)

  const negSpikeVelocity = computeReleaseScrollVelocity([{ x: 0, t: 0 }, { x: 9000, t: 16 }], 20)
  assert.equal(negSpikeVelocity, -RAIL_DRAG_SCROLL_DEFAULTS.maxVelocityPxPerMs)

  // NaN releaseTime / dt / scrollLeft / maxScrollLeft
  assert.equal(computeReleaseScrollVelocity([{ x: 0, t: 0 }, { x: -100, t: 20 }], Number.NaN), 0)
  const nanStep = stepRailInertia({ scrollLeft: Number.NaN, velocity: Number.NaN, maxScrollLeft: 1000 }, Number.NaN)
  assert.equal(nanStep.active, false)
  assert.equal(nanStep.velocity, 0)
  assert.equal(nanStep.scrollLeft, 0)
})

test('inertia stops cleanly at left and right scroll boundaries', () => {
  const hitLeft = stepRailInertia({ scrollLeft: 4, velocity: -2.0, maxScrollLeft: 800 }, 16)
  assert.equal(hitLeft.scrollLeft, 0)
  assert.equal(hitLeft.velocity, 0)
  assert.equal(hitLeft.active, false)
  assert.equal(hitLeft.hitBoundary, true)

  const hitRight = stepRailInertia({ scrollLeft: 796, velocity: 2.0, maxScrollLeft: 800 }, 16)
  assert.equal(hitRight.scrollLeft, 800)
  assert.equal(hitRight.velocity, 0)
  assert.equal(hitRight.active, false)
  assert.equal(hitRight.hitBoundary, true)

  const noRange = stepRailInertia({ scrollLeft: 50, velocity: 2.0, maxScrollLeft: 0 }, 16)
  assert.equal(noRange.scrollLeft, 0)
  assert.equal(noRange.active, false)
  assert.equal(clampScrollLeft(-20, 400), 0)
  assert.equal(clampScrollLeft(999, 400), 400)
})

test('micro-displacement below deadzone does not start drag while widened horizontal threshold accepts small deltaX', () => {
  assert.equal(RAIL_DRAG_SCROLL_DEFAULTS.deadzonePx, 3)
  assert.equal(shouldStartRailDrag(0), false)
  assert.equal(shouldStartRailDrag(2.9), false)
  assert.equal(shouldStartRailDrag(-2.9), false)
  assert.equal(shouldStartRailDrag(Number.NaN), false)
  assert.equal(shouldStartRailDrag(3), true)
  assert.equal(shouldStartRailDrag(-3.5), true)
  assert.equal(shouldStartRailDrag(5), true)
  assert.equal(shouldStartRailDrag(-6), true)
})

test('card surface allows drag scroll while interactive controls remain excluded', () => {
  const tokens = DEFAULT_RAIL_DRAG_IGNORE_SELECTOR.split(',').map((s) => s.trim())
  assert.equal(tokens.includes('.rail-card'), false, '.rail-card must not be blocked from drag scroll')
  for (const required of ['.wing-zone', '.select-check', 'button', 'a', 'input', '[role="button"]', '[role="checkbox"]',
    '[data-no-drag-scroll]', '.work-ctx-menu', '.grid-hover-preview']) {
    assert.equal(tokens.includes(required), true, `expected ${required} to remain excluded`)
  }

  // 卡片本体 / 封面图放行；按钮与复选框拦截
  const matchesToken = (chain: string[], selector: string) =>
    selector
      .split(',')
      .map((s) => s.trim())
      .some((tok) => chain.includes(tok))

  const cardImgEl = { closest: (sel: string) => (matchesToken(['.rail-img', '.rail-card-inner', '.rail-card'], sel) ? {} : null) }
  const heartBtnEl = { closest: (sel: string) => (matchesToken(['button', '.heart-btn', '.rail-card'], sel) ? {} : null) }
  const checkboxEl = { closest: (sel: string) => (matchesToken(['.select-check', '.rail-card'], sel) ? {} : null) }
  const wingEl = { closest: (sel: string) => (matchesToken(['.wing-zone', 'button'], sel) ? {} : null) }

  assert.equal(isDragScrollIgnoredElement(cardImgEl), false)
  assert.equal(isDragScrollIgnoredElement(heartBtnEl), true)
  assert.equal(isDragScrollIgnoredElement(checkboxEl), true)
  assert.equal(isDragScrollIgnoredElement(wingEl), true)
  assert.equal(isDragScrollIgnoredElement(null), false)
})

test('resolvePointerDownBrakeDecision and isGestureClickSuppressed enforce inertia-brake click blocking', () => {
  // 1. 惯性滑行中左键按下：无论是否位移，必须刹停且屏蔽 click
  assert.deepEqual(
    resolvePointerDownBrakeDecision({ isCoasting: true, hasActiveInertiaVelocity: false, button: 0,
      pointerType: 'mouse' }),
    { shouldStopInertia: true, shouldSuppressClick: true },
  )

  // 2. 尚有未衰减惯性速度
  assert.deepEqual(
    resolvePointerDownBrakeDecision({ isCoasting: false, hasActiveInertiaVelocity: true, button: 0,
      pointerType: 'mouse' }),
    { shouldStopInertia: true, shouldSuppressClick: true },
  )

  // 3. 外部快滚惯性激活时按下也屏蔽 click
  assert.deepEqual(
    resolvePointerDownBrakeDecision({ isCoasting: false, hasActiveInertiaVelocity: false, isExternalInertiaActive: true,
      button: 0, pointerType: 'mouse' }),
    { shouldStopInertia: false, shouldSuppressClick: true },
  )

  // 4. 静止状态正常点击不屏蔽；右键不屏蔽
  assert.deepEqual(
    resolvePointerDownBrakeDecision({ isCoasting: false, hasActiveInertiaVelocity: false,
      isExternalInertiaActive: false, button: 0, pointerType: 'mouse' }),
    { shouldStopInertia: false, shouldSuppressClick: false },
  )
  assert.deepEqual(
    resolvePointerDownBrakeDecision({ isCoasting: true, hasActiveInertiaVelocity: true, button: 2,
      pointerType: 'mouse' }),
    { shouldStopInertia: true, shouldSuppressClick: false },
  )

  // 5. 按住刹停期间即使超过窗口时间也持续屏蔽；松手超窗后放行
  assert.equal(
    isGestureClickSuppressed({ isDragging: false, holdingBrakeClick: true, armed: false, untilMs: 0, nowMs: 99999 }),
    true)
  assert.equal(
    isGestureClickSuppressed({ isDragging: true, holdingBrakeClick: false, armed: false, untilMs: 0, nowMs: 100 }),
    true)
  assert.equal(
    isGestureClickSuppressed({ isDragging: false, holdingBrakeClick: false, armed: true, untilMs: 220, nowMs: 200 }),
    true)
  assert.equal(
    isGestureClickSuppressed({ isDragging: false, holdingBrakeClick: false, armed: true, untilMs: 220, nowMs: 221 }),
    false)
})

test('useRailDragScroll brakes inertia, notifies onInertiaEnd, and suppresses click on card & button release', () => {
  type Listener = (ev: Record<string, unknown>) => void
  class FakeTarget {
    listeners = new Map<string, Array<{ fn: Listener; capture: boolean }>>()
    addEventListener(type: string, fn: Listener, opts?: boolean | { capture?: boolean }) {
      const capture = typeof opts === 'boolean' ? opts : Boolean(opts?.capture)
      const list = this.listeners.get(type) ?? []
      list.push({ fn, capture })
      this.listeners.set(type, list)
    }
    removeEventListener(type: string, fn: Listener, opts?: boolean | { capture?: boolean }) {
      const capture = typeof opts === 'boolean' ? opts : Boolean(opts?.capture)
      const list = this.listeners.get(type)
      if (!list) return
      this.listeners.set(type, list.filter((l) => !(l.fn === fn && l.capture === capture)))
    }
    dispatch(type: string, ev: Record<string, unknown>, captureOnly?: boolean) {
      const list = [...(this.listeners.get(type) ?? [])]
      for (const l of list) {
        if (captureOnly !== undefined && l.capture !== captureOnly) continue
        l.fn(ev)
      }
    }
    contains() {
      return true
    }
  }

  const fakeWindow = new FakeTarget()
  const prevWindow = (globalThis as Record<string, unknown>).window
  const prevElement = (globalThis as Record<string, unknown>).Element
  const prevRaf = (globalThis as Record<string, unknown>).requestAnimationFrame
  const prevCancelRaf = (globalThis as Record<string, unknown>).cancelAnimationFrame
  const prevPerf = (globalThis as Record<string, unknown>).performance
  const rafCallbacks = new Map<number, (t: number) => void>()
  let rafSeq = 1
  let mockNow = 1000

  class FakeElement {
    matcher: (sel: string) => boolean
    constructor(matcher: (sel: string) => boolean) {
      this.matcher = matcher
    }
    closest(sel: string) {
      return this.matcher(sel) ? {} : null
    }
  }

  ;(globalThis as Record<string, unknown>).window = fakeWindow
  ;(globalThis as Record<string, unknown>).Element = FakeElement
  ;(globalThis as Record<string, unknown>).requestAnimationFrame = (cb: (t: number) => void) => {
    const id = rafSeq++
    rafCallbacks.set(id, cb)
    return id
  }
  ;(globalThis as Record<string, unknown>).cancelAnimationFrame = (id: number) => {
    rafCallbacks.delete(id)
  }
  ;(globalThis as Record<string, unknown>).performance = { now: () => mockNow }

  const makeClickEvent = () => {
    const flags = { prevented: false, stopped: false, immediate: false }
    return {
      flags,
      ev: { preventDefault: () => { flags.prevented = true }, stopPropagation: () => { flags.stopped = true },
        stopImmediatePropagation: () => { flags.immediate = true } },
    }
  }

  try {
    const root = new FakeTarget()
    const scroll = { scrollLeft: 100 }
    const rootEl = ref<HTMLElement | null>(root as unknown as HTMLElement)
    const scrollEl = ref<HTMLElement | null>(scroll as unknown as HTMLElement)
    const maxScrollLeft = ref(5000)
    const enabled = ref(true)
    const paused = ref(false)

    const inertiaEnds: Array<{ pos: number; reason: string }> = []
    const dragEnds: Array<{ vel: number; willCoast: boolean }> = []
    let releaseCount = 0

    const drag = useRailDragScroll({ rootEl, scrollEl, maxScrollLeft, enabled, paused,
      onDragEnd: (vel, willCoast) => dragEnds.push({ vel, willCoast }),
      onInertiaEnd: (pos, reason) => inertiaEnds.push({ pos, reason }), onPointerRelease: () => { releaseCount += 1 } })

    const cardTarget = new FakeElement(() => false)
    const heartTarget = new FakeElement((sel: string) => sel.includes('button'))

    // A. 静止点击卡片 -> 不屏蔽 click
    root.dispatch('pointerdown', { pointerId: 1, button: 0, pointerType: 'mouse', clientX: 500, target: cardTarget })
    assert.equal(drag.shouldSuppressClick(), false)
    fakeWindow.dispatch('pointerup', { pointerId: 1, clientX: 500 })
    const stationaryClick = makeClickEvent()
    fakeWindow.dispatch('click', stationaryClick.ev, true)
    assert.equal(stationaryClick.flags.prevented, false)
    assert.equal(releaseCount, 1)

    // B. 快速拖动松手进入惯性 -> 在卡片上按住 500ms 刹停（无位移）-> 松开 -> 必须彻底屏蔽 click 且回调 onInertiaEnd
    mockNow = 2000
    root.dispatch('pointerdown', { pointerId: 2, button: 0, pointerType: 'mouse', clientX: 600, target: cardTarget })
    mockNow = 2016
    fakeWindow.dispatch('pointermove', { pointerId: 2, buttons: 1, clientX: 520, preventDefault: () => {} })
    mockNow = 2032
    fakeWindow.dispatch('pointermove', { pointerId: 2, buttons: 1, clientX: 440, preventDefault: () => {} })
    mockNow = 2040
    fakeWindow.dispatch('pointerup', { pointerId: 2, clientX: 440 })
    assert.equal(drag.isCoasting.value, true)
    assert.equal(dragEnds.at(-1)?.willCoast, true)

    // 按住图片刹停并停留 500ms（远超 clickSuppressMs=120）
    mockNow = 2080
    root.dispatch('pointerdown', { pointerId: 3, button: 0, pointerType: 'mouse', clientX: 440, target: cardTarget })
    assert.equal(drag.isCoasting.value, false)
    assert.equal(inertiaEnds.at(-1)?.reason, 'cancelled')
    assert.equal(drag.shouldSuppressClick(), true)
    mockNow = 2580
    assert.equal(drag.shouldSuppressClick(), true)
    fakeWindow.dispatch('pointerup', { pointerId: 3, clientX: 440 }, true)
    fakeWindow.dispatch('pointerup', { pointerId: 3, clientX: 440 }, false)
    const brakeCardClick = makeClickEvent()
    fakeWindow.dispatch('click', brakeCardClick.ev, true)
    assert.equal(brakeCardClick.flags.prevented, true)
    assert.equal(brakeCardClick.flags.stopped, true)
    assert.equal(brakeCardClick.flags.immediate, true)

    // C. 惯性滑行时按在心脏按钮（ignoreSelector 内）刹停 -> 依然必须停止惯性并屏蔽 click
    mockNow = 3000
    root.dispatch('pointerdown', { pointerId: 4, button: 0, pointerType: 'mouse', clientX: 600, target: cardTarget })
    mockNow = 3016
    fakeWindow.dispatch('pointermove', { pointerId: 4, buttons: 1, clientX: 460, preventDefault: () => {} })
    mockNow = 3032
    fakeWindow.dispatch('pointerup', { pointerId: 4, clientX: 460 })
    assert.equal(drag.isCoasting.value, true)

    const inertiaEndsBeforeBtn = inertiaEnds.length
    mockNow = 3060
    root.dispatch('pointerdown', { pointerId: 5, button: 0, pointerType: 'mouse', clientX: 460, target: heartTarget })
    assert.equal(drag.isCoasting.value, false)
    assert.equal(inertiaEnds.length, inertiaEndsBeforeBtn + 1)
    mockNow = 3360
    fakeWindow.dispatch('pointerup', { pointerId: 5, clientX: 460 }, true)
    const brakeBtnClick = makeClickEvent()
    fakeWindow.dispatch('click', brakeBtnClick.ev, true)
    assert.equal(brakeBtnClick.flags.prevented, true)

    // D. cancelAll() 在拖拽/滑行期间也会回调 onInertiaEnd / onDragEnd，避免状态机锁死
    mockNow = 4000
    root.dispatch('pointerdown', { pointerId: 6, button: 0, pointerType: 'mouse', clientX: 600, target: cardTarget })
    mockNow = 4016
    fakeWindow.dispatch('pointermove', { pointerId: 6, buttons: 1, clientX: 540, preventDefault: () => {} })
    assert.equal(drag.isDragging.value, true)
    const dragEndsBeforeCancel = dragEnds.length
    drag.cancelAll()
    assert.equal(drag.isDragging.value, false)
    assert.equal(dragEnds.length, dragEndsBeforeCancel + 1)
    assert.equal(dragEnds.at(-1)?.willCoast, false)

    // E. Shift+左键 / Ctrl+Shift+左键留给框选，不触发拖拽滚动
    const shiftScrollBefore = scroll.scrollLeft
    mockNow = 5000
    root.dispatch('pointerdown', { pointerId: 7, button: 0, pointerType: 'mouse', shiftKey: true, clientX: 600, target: cardTarget })
    mockNow = 5016
    fakeWindow.dispatch('pointermove', { pointerId: 7, buttons: 1, shiftKey: true, clientX: 500, preventDefault: () => {} })
    assert.equal(drag.isDragging.value, false)
    assert.equal(scroll.scrollLeft, shiftScrollBefore)
    fakeWindow.dispatch('pointerup', { pointerId: 7, clientX: 500 })

    mockNow = 5100
    root.dispatch('pointerdown', { pointerId: 8, button: 0, pointerType: 'mouse', shiftKey: true, ctrlKey: true, clientX: 600, target: cardTarget })
    mockNow = 5116
    fakeWindow.dispatch('pointermove', { pointerId: 8, buttons: 1, shiftKey: true, ctrlKey: true, clientX: 500, preventDefault: () => {} })
    assert.equal(drag.isDragging.value, false)
    assert.equal(scroll.scrollLeft, shiftScrollBefore)
    fakeWindow.dispatch('pointerup', { pointerId: 8, clientX: 500 })
  } finally {
    ;(globalThis as Record<string, unknown>).window = prevWindow
    ;(globalThis as Record<string, unknown>).Element = prevElement
    ;(globalThis as Record<string, unknown>).requestAnimationFrame = prevRaf
    ;(globalThis as Record<string, unknown>).cancelAnimationFrame = prevCancelRaf
    ;(globalThis as Record<string, unknown>).performance = prevPerf
  }
})
