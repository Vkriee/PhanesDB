// @role: 沉浸空间大图页底部搜索坞自动下沉状态机纯函数单测
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  DOCK_BOTTOM_MARGIN_PX,
  DOCK_DETAIL_SAFE_BOTTOM_PX,
  DOCK_MAX_HIDDEN_OFFSET_PX,
  DOCK_MIN_PEEK_VISIBLE_PX,
  DOCK_PEEK_VISIBLE_PX,
  DOCK_REVEAL_HOTZONE_PX,
  computeDockHiddenOffsetPx,
  createDockAutoHideController,
  evaluateDockAutoHideState,
  isDockInteractionLocked,
  isPointerInDockRevealHotzone,
  resolveDockAutoHideCollapseTimeout,
  resolveDockAutoHideEnterDetail,
  shouldDockStayRevealed,
  type DockAutoHideInputs,
} from '../searchDockAutoHide.ts'

function baseInputs(overrides: Partial<DockAutoHideInputs> = {}): DockAutoHideInputs {
  return {
    detailOpen: true,
    pointerInHotzone: false,
    hovered: false,
    focused: false,
    dropdownOpen: false,
    aiBusy: false,
    overlayOpen: false,
    ...overrides,
  }
}

test('computeDockHiddenOffsetPx keeps exact peek height across heights and DPI', () => {
  // Compact single-line shell (84px) + 16px bottom margin - 16px peek = 84px
  assert.equal(computeDockHiddenOffsetPx(84), 84)
  // Multi-line expanded shell (132px) keeps 16px peek visible
  assert.equal(computeDockHiddenOffsetPx(132), 132)
  // Fractional DPI height rounds cleanly
  assert.equal(computeDockHiddenOffsetPx(91.6), 92)
  // Custom bottomOffset and peek inside 14~18px window
  assert.equal(
    computeDockHiddenOffsetPx(100, { bottomOffsetPx: 16, peekPx: 18 }),
    98,
  )
  assert.equal(
    computeDockHiddenOffsetPx(100, { bottomOffsetPx: DOCK_BOTTOM_MARGIN_PX, peekPx: DOCK_PEEK_VISIBLE_PX }),
    100,
  )
})

test('computeDockHiddenOffsetPx clamps invalid, zero, tiny, and oversized values', () => {
  assert.equal(computeDockHiddenOffsetPx(0), 0)
  assert.equal(computeDockHiddenOffsetPx(-40), 0)
  assert.equal(computeDockHiddenOffsetPx(Number.NaN), 0)
  assert.equal(computeDockHiddenOffsetPx(Number.POSITIVE_INFINITY), 0)
  // Peek never drops below DOCK_MIN_PEEK_VISIBLE_PX (never hides to 0px)
  assert.equal(computeDockHiddenOffsetPx(100, { bottomOffsetPx: 16, peekPx: 0 }), 100 + 16 - DOCK_MIN_PEEK_VISIBLE_PX)
  assert.equal(computeDockHiddenOffsetPx(100, { bottomOffsetPx: 16, peekPx: -10 }), 100 + 16 - DOCK_MIN_PEEK_VISIBLE_PX)
  // Tiny dock where height + bottom <= peek stays fully visible
  assert.equal(computeDockHiddenOffsetPx(4, { bottomOffsetPx: 0, peekPx: 16 }), 0)
  // Negative bottomOffset clamps to 0
  assert.equal(computeDockHiddenOffsetPx(50, { bottomOffsetPx: -20, peekPx: 16 }), 34)
  // Oversized height clamps to maxOffsetPx
  assert.equal(computeDockHiddenOffsetPx(900), DOCK_MAX_HIDDEN_OFFSET_PX)
  assert.equal(computeDockHiddenOffsetPx(900, { maxOffsetPx: 250 }), 250)
})

test('isPointerInDockRevealHotzone detects bottom hotzone accurately and rejects invalid inputs', () => {
  assert.equal(DOCK_DETAIL_SAFE_BOTTOM_PX, 56)
  assert.equal(DOCK_REVEAL_HOTZONE_PX, 42)
  assert.ok(DOCK_DETAIL_SAFE_BOTTOM_PX > DOCK_REVEAL_HOTZONE_PX)
  assert.equal(isPointerInDockRevealHotzone(1000 - DOCK_REVEAL_HOTZONE_PX, 1000), true)
  assert.equal(isPointerInDockRevealHotzone(999, 1000), true)
  assert.equal(isPointerInDockRevealHotzone(1000, 1000), true)
  assert.equal(isPointerInDockRevealHotzone(1000 - DOCK_REVEAL_HOTZONE_PX - 1, 1000), false)
  assert.equal(isPointerInDockRevealHotzone(1000 - DOCK_DETAIL_SAFE_BOTTOM_PX, 1000), false)
  assert.equal(isPointerInDockRevealHotzone(400, 1000), false)
  // Out-of-viewport / invalid coordinates
  assert.equal(isPointerInDockRevealHotzone(-1, 1000), false)
  assert.equal(isPointerInDockRevealHotzone(1001, 1000), false)
  assert.equal(isPointerInDockRevealHotzone(950, 0), false)
  assert.equal(isPointerInDockRevealHotzone(Number.NaN, 1000), false)
  assert.equal(isPointerInDockRevealHotzone(950, 1000, 0), false)
})

test('entering detail view sinks dock to peek mode unless locked or pointer in hotzone', () => {
  assert.deepEqual(resolveDockAutoHideEnterDetail(baseInputs()), {
    revealed: false,
    autoHidden: true,
    shouldScheduleCollapse: false,
    shouldCancelCollapse: true,
  })
  assert.equal(resolveDockAutoHideEnterDetail(baseInputs({ pointerInHotzone: true })).revealed, true)
  assert.equal(resolveDockAutoHideEnterDetail(baseInputs({ hovered: true })).revealed, true)
  assert.equal(resolveDockAutoHideEnterDetail(baseInputs({ focused: true })).revealed, true)
  assert.equal(resolveDockAutoHideEnterDetail(baseInputs({ dropdownOpen: true })).revealed, true)
  assert.equal(resolveDockAutoHideEnterDetail(baseInputs({ aiBusy: true })).revealed, true)
})

test('hovering bottom hotzone reveals dock; overlay suppresses passive hotzone reveal', () => {
  const revealed = evaluateDockAutoHideState(baseInputs({ pointerInHotzone: true }), false)
  assert.deepEqual(revealed, {
    revealed: true,
    autoHidden: false,
    shouldScheduleCollapse: false,
    shouldCancelCollapse: true,
  })

  // Modal overlay open suppresses passive bottom hotzone trigger
  const suppressed = evaluateDockAutoHideState(
    baseInputs({ pointerInHotzone: true, overlayOpen: true }),
    false,
  )
  assert.deepEqual(suppressed, {
    revealed: false,
    autoHidden: true,
    shouldScheduleCollapse: false,
    shouldCancelCollapse: true,
  })
})

test('hover, focus, open dropdown, and aiBusy each keep dock locked open', () => {
  const lockCases: Array<Partial<DockAutoHideInputs>> = [
    { hovered: true },
    { focused: true },
    { dropdownOpen: true },
    { aiBusy: true },
    { hovered: true, overlayOpen: true },
    { focused: true, overlayOpen: true },
    { dropdownOpen: true, overlayOpen: true },
    { aiBusy: true, overlayOpen: true },
  ]
  for (const patch of lockCases) {
    const inputs = baseInputs(patch)
    assert.equal(isDockInteractionLocked(inputs), true)
    assert.equal(shouldDockStayRevealed(inputs), true)
    assert.deepEqual(evaluateDockAutoHideState(inputs, true), {
      revealed: true,
      autoHidden: false,
      shouldScheduleCollapse: false,
      shouldCancelCollapse: true,
    })
    // Stale collapse timer must not hide a locked dock
    assert.equal(resolveDockAutoHideCollapseTimeout(inputs).revealed, true)
  }
})

test('leaving dock, blurring, and closing dropdowns schedule debounced collapse then hide', () => {
  const idle = baseInputs()
  // Was revealed -> schedule debounce collapse
  assert.deepEqual(evaluateDockAutoHideState(idle, true), {
    revealed: true,
    autoHidden: false,
    shouldScheduleCollapse: true,
    shouldCancelCollapse: false,
  })
  // Timer fires while still idle -> collapses to peek state
  assert.deepEqual(resolveDockAutoHideCollapseTimeout(idle), {
    revealed: false,
    autoHidden: true,
    shouldScheduleCollapse: false,
    shouldCancelCollapse: false,
  })
  // Already hidden -> stays hidden without rescheduling timer
  assert.deepEqual(evaluateDockAutoHideState(idle, false), {
    revealed: false,
    autoHidden: true,
    shouldScheduleCollapse: false,
    shouldCancelCollapse: true,
  })
})

test('exiting detail view immediately resets dock to permanently visible and cancels timers', () => {
  assert.deepEqual(evaluateDockAutoHideState(baseInputs({ detailOpen: false }), false), {
    revealed: true,
    autoHidden: false,
    shouldScheduleCollapse: false,
    shouldCancelCollapse: true,
  })
  assert.deepEqual(evaluateDockAutoHideState(baseInputs({ detailOpen: false }), true), {
    revealed: true,
    autoHidden: false,
    shouldScheduleCollapse: false,
    shouldCancelCollapse: true,
  })
  assert.deepEqual(resolveDockAutoHideCollapseTimeout(baseInputs({ detailOpen: false })), {
    revealed: true,
    autoHidden: false,
    shouldScheduleCollapse: false,
    shouldCancelCollapse: true,
  })
})

test('createDockAutoHideController manages debounce timer, re-entry cancel, and exit reset', () => {
  const timers = new Map<number, () => void>()
  let nextId = 1
  const changes: Array<{ revealed: boolean; autoHidden: boolean }> = []
  const ctrl = createDockAutoHideController({
    collapseDelayMs: 280,
    setTimer(fn) {
      const id = nextId++
      timers.set(id, fn)
      return id as unknown as ReturnType<typeof setTimeout>
    },
    clearTimer(id) {
      timers.delete(id as unknown as number)
    },
    onChange(s) {
      changes.push({ revealed: s.revealed, autoHidden: s.autoHidden })
    },
  })

  // Enter detail -> immediately auto-hidden
  ctrl.setDetailOpen(true)
  assert.deepEqual(ctrl.getState(), { revealed: false, autoHidden: true, pointerInHotzone: false })
  assert.equal(timers.size, 0)

  // Hotzone hover -> revealed immediately
  ctrl.setPointerInHotzone(true)
  assert.deepEqual(ctrl.getState(), { revealed: true, autoHidden: false, pointerInHotzone: true })

  // Leave hotzone -> debounce timer scheduled, still revealed
  ctrl.setPointerInHotzone(false)
  assert.equal(ctrl.getState().revealed, true)
  assert.equal(timers.size, 1)

  // Re-enter via focus -> timer cancelled, stays revealed
  ctrl.setInteraction({ hovered: false, focused: true, dropdownOpen: false })
  assert.equal(timers.size, 0)
  assert.equal(ctrl.getState().revealed, true)

  // Blur while dropdown still open -> stays locked
  ctrl.setInteraction({ hovered: false, focused: false, dropdownOpen: true })
  assert.equal(timers.size, 0)

  // Close dropdown -> schedules collapse; redundant aiBusy(false) does not reset timer
  ctrl.setInteraction({ hovered: false, focused: false, dropdownOpen: false })
  assert.equal(timers.size, 1)
  const firstTimerId = Array.from(timers.keys())[0]
  ctrl.setAiBusy(false)
  assert.deepEqual(Array.from(timers.keys()), [firstTimerId])

  // Fire timer -> sinks back to peek
  timers.get(firstTimerId)!()
  timers.delete(firstTimerId)
  assert.deepEqual(ctrl.getState(), { revealed: false, autoHidden: true, pointerInHotzone: false })

  // Re-hover then exit detail -> resets immediately and cancels pending timer
  ctrl.setPointerInHotzone(true)
  ctrl.setPointerInHotzone(false)
  assert.equal(timers.size, 1)
  ctrl.setDetailOpen(false)
  assert.equal(timers.size, 0)
  assert.deepEqual(ctrl.getState(), { revealed: true, autoHidden: false, pointerInHotzone: false })
  assert.ok(changes.length >= 4)
  ctrl.dispose()
})

test('dismissOutside immediately unlocks focused/dropdown/hovered state and collapses without debounce', () => {
  const timers = new Map<number, () => void>()
  let nextId = 1
  const changes: Array<{ revealed: boolean; autoHidden: boolean }> = []
  const ctrl = createDockAutoHideController({
    collapseDelayMs: 280,
    setTimer(fn) {
      const id = nextId++
      timers.set(id, fn)
      return id as unknown as ReturnType<typeof setTimeout>
    },
    clearTimer(id) {
      timers.delete(id as unknown as number)
    },
    onChange(s) {
      changes.push({ revealed: s.revealed, autoHidden: s.autoHidden })
    },
  })

  // Locked open in detail view via focus + dropdown + hover
  ctrl.setDetailOpen(true)
  ctrl.setInteraction({ hovered: true, focused: true, dropdownOpen: true })
  assert.deepEqual(ctrl.getState(), { revealed: true, autoHidden: false, pointerInHotzone: false })

  // Click outside -> collapses immediately with no debounce timer
  ctrl.dismissOutside()
  assert.equal(timers.size, 0)
  assert.deepEqual(ctrl.getState(), { revealed: false, autoHidden: true, pointerInHotzone: false })
  assert.deepEqual(changes.at(-1), { revealed: false, autoHidden: true })

  // Subsequent idle interaction snapshot synced by Vue watcher must not bounce dock open
  ctrl.setInteraction({ hovered: false, focused: false, dropdownOpen: false })
  assert.equal(timers.size, 0)
  assert.equal(ctrl.getState().autoHidden, true)

  // Clicking outside while pointer is inside bottom hotzone suppresses immediate pointermove bounce
  ctrl.setPointerInHotzone(true)
  assert.equal(ctrl.getState().revealed, true)
  ctrl.dismissOutside()
  assert.deepEqual(ctrl.getState(), { revealed: false, autoHidden: true, pointerInHotzone: false })
  ctrl.setPointerInHotzone(true)
  assert.equal(ctrl.getState().revealed, false)

  // Leaving hotzone clears suppression so re-entering reveals again
  ctrl.setPointerInHotzone(false)
  ctrl.setPointerInHotzone(true)
  assert.equal(ctrl.getState().revealed, true)

  // Subsequent hover/focus after outside dismiss also reveals normally
  ctrl.dismissOutside()
  assert.equal(ctrl.getState().autoHidden, true)
  ctrl.setInteraction({ hovered: false, focused: true, dropdownOpen: false })
  assert.equal(ctrl.getState().revealed, true)

  // Cancels an already-pending collapse timer immediately
  ctrl.setInteraction({ hovered: false, focused: false, dropdownOpen: false })
  assert.equal(timers.size, 1)
  ctrl.dismissOutside()
  assert.equal(timers.size, 0)
  assert.equal(ctrl.getState().autoHidden, true)

  // Outside dismiss while aiBusy is active still collapses immediately and does not bounce
  ctrl.setAiBusy(true)
  assert.equal(ctrl.getState().revealed, true)
  ctrl.dismissOutside()
  assert.equal(ctrl.getState().autoHidden, true)
  ctrl.setInteraction({ hovered: false, focused: false, dropdownOpen: false })
  assert.equal(ctrl.getState().autoHidden, true)
  ctrl.setInteraction({ hovered: true, focused: false, dropdownOpen: false })
  assert.equal(ctrl.getState().revealed, true)

  // Non-detail stage remains permanently visible even after dismissOutside
  ctrl.setDetailOpen(false)
  ctrl.dismissOutside()
  assert.deepEqual(ctrl.getState(), { revealed: true, autoHidden: false, pointerInHotzone: false })
  ctrl.dispose()
})
