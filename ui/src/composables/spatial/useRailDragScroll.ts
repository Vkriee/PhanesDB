// @role: 横向画廊空白区域左键拖拽滚动与惯性驱动 Composable
import { computed, onBeforeUnmount, ref, watch, type Ref } from 'vue'
import {
  appendDragSample,
  appendReleaseSample,
  clampScrollLeft,
  computeReleaseScrollVelocity,
  DEFAULT_RAIL_DRAG_IGNORE_SELECTOR,
  isDragScrollIgnoredElement,
  isGestureClickSuppressed,
  RAIL_DRAG_SCROLL_DEFAULTS,
  resolveInertiaStepDt,
  resolvePointerDownBrakeDecision,
  shouldStartRailDrag,
  stepRailInertia,
  type DragSample,
  type RailDragScrollConfig,
} from './railDragScrollCore.ts'

export interface UseRailDragScrollOptions {
  rootEl: Ref<HTMLElement | null>
  scrollEl: Ref<HTMLElement | null>
  maxScrollLeft: Ref<number>
  enabled: Ref<boolean>
  paused?: Ref<boolean | undefined>
  ignoreSelector?: string
  config?: Partial<RailDragScrollConfig>
  isExternalInertiaActive?: () => boolean
  onPointerRelease?: () => void
  onDragStart?: () => void
  onDragMove?: (scrollLeft: number, deltaX: number, timeMs: number) => void
  onDragEnd?: (releaseVelocityPxPerMs: number, willCoast: boolean, scrollLeft: number) => void
  onInertiaStart?: (initialVelocityPxPerMs: number, scrollLeft: number) => void
  onInertiaEnd?: (scrollLeft: number, reason: 'stopped' | 'boundary' | 'cancelled') => void
}

function nowMs(): number {
  return typeof performance !== 'undefined' && typeof performance.now === 'function'
    ? performance.now()
    : Date.now()
}

function resolveEventElement(target: EventTarget | null): Element | null {
  if (typeof Element !== 'undefined' && target instanceof Element) return target
  if (typeof Node !== 'undefined' && target instanceof Node) return target.parentElement
  return null
}

export function useRailDragScroll(options: UseRailDragScrollOptions) {
  const {
    rootEl,
    scrollEl,
    maxScrollLeft,
    enabled,
    paused,
    ignoreSelector = DEFAULT_RAIL_DRAG_IGNORE_SELECTOR,
    config,
    isExternalInertiaActive,
    onPointerRelease,
    onDragStart,
    onDragMove,
    onDragEnd,
    onInertiaStart,
    onInertiaEnd,
  } = options

  const cfg: RailDragScrollConfig = {
    ...RAIL_DRAG_SCROLL_DEFAULTS,
    ...config,
  }

  const isDragging = ref(false)
  const isCoasting = ref(false)
  const canDrag = computed(() => enabled.value && !paused?.value && maxScrollLeft.value > 0)

  let attachedRoot: HTMLElement | null = null
  let activePointerId: number | null = null
  let startX = 0
  let dragAnchorX = 0
  let dragAnchorScrollLeft = 0
  let samples: DragSample[] = []
  let hasDragListeners = false

  let inertiaRafId: number | null = null
  let inertiaStartWallTime = 0
  let inertiaLastTime = 0
  let inertiaPos = 0
  let inertiaVelocity = 0
  let inertiaSkippedFrames = 0

  let clickSuppressTimer: ReturnType<typeof setTimeout> | null = null
  let hasClickSuppressListener = false
  let holdClickSuppressUntilRelease = false
  let clickSuppressUntilMs = 0
  let brakePointerId: number | null = null
  let hasBrakeReleaseListeners = false

  let savedBodyCursor: string | null = null
  let savedBodyUserSelect: string | null = null

  function lockBodyInteraction(): void {
    if (typeof document === 'undefined' || !document.body) return
    if (savedBodyCursor === null) savedBodyCursor = document.body.style.cursor
    if (savedBodyUserSelect === null) savedBodyUserSelect = document.body.style.userSelect
    document.body.style.cursor = 'grabbing'
    document.body.style.userSelect = 'none'
  }

  function restoreBodyInteraction(): void {
    if (typeof document === 'undefined' || !document.body) return
    if (savedBodyCursor !== null) {
      document.body.style.cursor = savedBodyCursor
      savedBodyCursor = null
    }
    if (savedBodyUserSelect !== null) {
      document.body.style.userSelect = savedBodyUserSelect
      savedBodyUserSelect = null
    }
  }

  function removeBrakeReleaseListeners(): void {
    if (!hasBrakeReleaseListeners || typeof window === 'undefined') return
    window.removeEventListener('pointerup', onBrakePointerUp, true)
    window.removeEventListener('pointercancel', onBrakePointerUp, true)
    window.removeEventListener('blur', onWindowBlur)
    hasBrakeReleaseListeners = false
  }

  function clearClickSuppression(): void {
    removeBrakeReleaseListeners()
    brakePointerId = null
    holdClickSuppressUntilRelease = false
    clickSuppressUntilMs = 0
    if (clickSuppressTimer !== null) {
      clearTimeout(clickSuppressTimer)
      clickSuppressTimer = null
    }
    if (hasClickSuppressListener && typeof window !== 'undefined') {
      window.removeEventListener('click', onClickCapture, true)
      hasClickSuppressListener = false
    }
  }

  function onClickCapture(ev: MouseEvent): void {
    ev.preventDefault()
    ev.stopPropagation()
    ev.stopImmediatePropagation()
    if (holdClickSuppressUntilRelease) return
    clearClickSuppression()
  }

  function ensureClickCaptureListener(): void {
    if (hasClickSuppressListener || typeof window === 'undefined') return
    hasClickSuppressListener = true
    window.addEventListener('click', onClickCapture, true)
  }

  function armClickSuppression(): void {
    if (clickSuppressTimer !== null) {
      clearTimeout(clickSuppressTimer)
      clickSuppressTimer = null
    }
    removeBrakeReleaseListeners()
    brakePointerId = null
    holdClickSuppressUntilRelease = false
    clickSuppressUntilMs = nowMs() + cfg.clickSuppressMs
    if (typeof window === 'undefined') return
    ensureClickCaptureListener()
    clickSuppressTimer = setTimeout(() => {
      clearClickSuppression()
    }, cfg.clickSuppressMs)
  }

  function releaseBrakeClickHold(): void {
    if (!holdClickSuppressUntilRelease && brakePointerId === null) return
    armClickSuppression()
  }

  function onBrakePointerUp(ev: PointerEvent): void {
    if (brakePointerId !== null && ev.pointerId !== brakePointerId) return
    releaseBrakeClickHold()
    if (activePointerId !== ev.pointerId) onPointerRelease?.()
  }

  function armBrakeClickHold(pointerId: number): void {
    if (clickSuppressTimer !== null) {
      clearTimeout(clickSuppressTimer)
      clickSuppressTimer = null
    }
    holdClickSuppressUntilRelease = true
    clickSuppressUntilMs = Number.POSITIVE_INFINITY
    brakePointerId = pointerId
    ensureClickCaptureListener()
    if (!hasBrakeReleaseListeners && typeof window !== 'undefined') {
      window.addEventListener('pointerup', onBrakePointerUp, true)
      window.addEventListener('pointercancel', onBrakePointerUp, true)
      window.addEventListener('blur', onWindowBlur)
      hasBrakeReleaseListeners = true
    }
  }

  function shouldSuppressClick(): boolean {
    return isGestureClickSuppressed({
      isDragging: isDragging.value,
      holdingBrakeClick: holdClickSuppressUntilRelease,
      armed: hasClickSuppressListener || clickSuppressUntilMs > 0,
      untilMs: clickSuppressUntilMs,
      nowMs: nowMs(),
    })
  }

  function stopInertia(notify = false, reason: 'stopped' | 'boundary' | 'cancelled' = 'cancelled'): void {
    const wasCoasting = isCoasting.value
    const endPos = scrollEl.value?.scrollLeft ?? inertiaPos
    if (inertiaRafId !== null) {
      if (typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(inertiaRafId)
      }
      inertiaRafId = null
    }
    inertiaVelocity = 0
    inertiaStartWallTime = 0
    inertiaLastTime = 0
    inertiaSkippedFrames = 0
    if (isCoasting.value) isCoasting.value = false
    if (notify && wasCoasting) {
      onInertiaEnd?.(endPos, reason)
    }
  }

  function tickInertia(frameTime: number): void {
    inertiaRafId = null
    const el = scrollEl.value
    const max = maxScrollLeft.value
    if (!el || !enabled.value || paused?.value || max <= 0) {
      stopInertia()
      return
    }

    const dt = resolveInertiaStepDt(frameTime, inertiaLastTime, inertiaStartWallTime, 16)
    if (dt === null) {
      if (!Number.isFinite(frameTime)) {
        stopInertia()
        return
      }
      inertiaSkippedFrames += 1
      if (inertiaSkippedFrames >= 4) {
        inertiaLastTime = frameTime
        inertiaSkippedFrames = 0
      }
      inertiaRafId = requestAnimationFrame(tickInertia)
      return
    }
    inertiaSkippedFrames = 0
    inertiaLastTime = frameTime

    const step = stepRailInertia(
      { scrollLeft: inertiaPos, velocity: inertiaVelocity, maxScrollLeft: max },
      dt,
      cfg,
    )

    inertiaPos = step.scrollLeft
    inertiaVelocity = step.velocity
    el.scrollLeft = step.scrollLeft

    if (!step.active) {
      stopInertia(true, step.hitBoundary ? 'boundary' : 'stopped')
      return
    }

    inertiaRafId = requestAnimationFrame(tickInertia)
  }

  function startInertia(initialVelocity: number): void {
    stopInertia()
    const el = scrollEl.value
    const max = maxScrollLeft.value
    if (!el || max <= 0 || typeof requestAnimationFrame !== 'function') return
    if (Math.abs(initialVelocity) < cfg.stopVelocityPxPerMs) return

    inertiaPos = clampScrollLeft(el.scrollLeft, max)
    inertiaVelocity = initialVelocity
    inertiaStartWallTime = nowMs()
    inertiaLastTime = 0
    inertiaSkippedFrames = 0
    isCoasting.value = true
    onInertiaStart?.(initialVelocity, inertiaPos)
    inertiaRafId = requestAnimationFrame(tickInertia)
  }

  function removeDragListeners(): void {
    if (!hasDragListeners || typeof window === 'undefined') return
    window.removeEventListener('pointermove', onPointerMove)
    window.removeEventListener('pointerup', onPointerUp)
    window.removeEventListener('pointercancel', onPointerCancel)
    window.removeEventListener('blur', onWindowBlur)
    hasDragListeners = false
  }

  function addDragListeners(): void {
    if (hasDragListeners || typeof window === 'undefined') return
    window.addEventListener('pointermove', onPointerMove, { passive: false })
    window.addEventListener('pointerup', onPointerUp)
    window.addEventListener('pointercancel', onPointerCancel)
    window.addEventListener('blur', onWindowBlur)
    hasDragListeners = true
  }

  function resetDragSession(): void {
    removeDragListeners()
    activePointerId = null
    samples = []
    if (isDragging.value) {
      isDragging.value = false
      restoreBodyInteraction()
    }
  }

  function isDraggableTarget(target: EventTarget | null): boolean {
    const root = rootEl.value
    if (!root) return false
    const el = resolveEventElement(target)
    if (!el || !root.contains(el)) return false
    if (isDragScrollIgnoredElement(el, ignoreSelector)) return false
    return true
  }

  function onNativeDragStart(ev: DragEvent): void {
    if (!canDrag.value) return
    ev.preventDefault()
  }

  function onPointerDown(ev: PointerEvent): void {
    const brake = resolvePointerDownBrakeDecision({
      isCoasting: isCoasting.value,
      hasActiveInertiaVelocity: inertiaRafId !== null || Math.abs(inertiaVelocity) > 0,
      isExternalInertiaActive: Boolean(isExternalInertiaActive?.()),
      button: ev.button,
      pointerType: ev.pointerType,
    })
    if (brake.shouldStopInertia) {
      stopInertia(true, 'cancelled')
    }
    if (brake.shouldSuppressClick) {
      armBrakeClickHold(ev.pointerId)
    } else if (ev.button === 0 && !holdClickSuppressUntilRelease) {
      clearClickSuppression()
    }

    if (!canDrag.value) return
    if (ev.button !== 0 || ev.pointerType === 'touch') return
    if (ev.ctrlKey || ev.metaKey || ev.altKey) return
    if (activePointerId !== null) return
    if (!isDraggableTarget(ev.target)) return
    if (!scrollEl.value) return

    const t = nowMs()
    activePointerId = ev.pointerId
    startX = ev.clientX
    dragAnchorX = ev.clientX
    dragAnchorScrollLeft = scrollEl.value.scrollLeft
    samples = [{ x: ev.clientX, t }]
    addDragListeners()
  }

  function finalizeDragSession(releaseX: number, releaseTimeMs: number): void {
    const wasDragging = isDragging.value
    const wasBraking = holdClickSuppressUntilRelease || brakePointerId !== null
    const rawSamples = samples
    resetDragSession()

    if (!wasDragging) {
      if (wasBraking) releaseBrakeClickHold()
      onPointerRelease?.()
      return
    }
    armClickSuppression()

    const releaseSamples = appendReleaseSample(
      rawSamples,
      { x: releaseX, t: releaseTimeMs },
      cfg,
    )
    const releaseVelocity = computeReleaseScrollVelocity(releaseSamples, releaseTimeMs, cfg)
    const willCoast =
      releaseVelocity !== 0 &&
      Boolean(scrollEl.value && maxScrollLeft.value > 0 && typeof requestAnimationFrame === 'function') &&
      Math.abs(releaseVelocity) >= cfg.stopVelocityPxPerMs
    onDragEnd?.(releaseVelocity, willCoast, scrollEl.value?.scrollLeft ?? 0)
    if (willCoast) {
      startInertia(releaseVelocity)
    } else {
      onPointerRelease?.()
    }
  }

  function onPointerMove(ev: PointerEvent): void {
    if (ev.pointerId !== activePointerId) return
    const el = scrollEl.value
    const max = maxScrollLeft.value
    if (!el || !enabled.value || paused?.value || max <= 0) {
      resetDragSession()
      return
    }

    if (ev.buttons === 0) {
      finalizeDragSession(ev.clientX, nowMs())
      return
    }

    const t = nowMs()
    if (!isDragging.value) {
      if (!shouldStartRailDrag(ev.clientX - startX, cfg.deadzonePx)) {
        samples = appendDragSample(samples, { x: ev.clientX, t }, cfg.velocityWindowMs)
        return
      }
      isDragging.value = true
      dragAnchorX = ev.clientX
      dragAnchorScrollLeft = el.scrollLeft
      samples = appendDragSample(samples, { x: ev.clientX, t }, cfg.velocityWindowMs)
      lockBodyInteraction()
      onDragStart?.()
    } else {
      samples = appendDragSample(samples, { x: ev.clientX, t }, cfg.velocityWindowMs)
    }

    ev.preventDefault()
    const nextScroll = clampScrollLeft(dragAnchorScrollLeft - (ev.clientX - dragAnchorX), max)
    const prevScroll = el.scrollLeft
    el.scrollLeft = nextScroll
    onDragMove?.(nextScroll, nextScroll - prevScroll, t)
  }

  function onPointerUp(ev: PointerEvent): void {
    if (ev.pointerId !== activePointerId) return
    finalizeDragSession(ev.clientX, nowMs())
  }

  function onPointerCancel(ev: PointerEvent): void {
    if (ev.pointerId !== activePointerId) return
    const wasDragging = isDragging.value
    const wasBraking = holdClickSuppressUntilRelease || brakePointerId !== null
    resetDragSession()
    if (wasDragging || wasBraking) {
      armClickSuppression()
    }
    if (wasDragging) {
      onDragEnd?.(0, false, scrollEl.value?.scrollLeft ?? 0)
    }
    onPointerRelease?.()
  }

  function onWindowBlur(): void {
    cancelAll()
  }

  function cancelAll(): void {
    const wasDragging = isDragging.value
    const endPos = scrollEl.value?.scrollLeft ?? inertiaPos
    stopInertia(true, 'cancelled')
    resetDragSession()
    if (wasDragging) {
      onDragEnd?.(0, false, endPos)
    }
    clearClickSuppression()
  }

  function detachRoot(): void {
    if (attachedRoot) {
      attachedRoot.removeEventListener('pointerdown', onPointerDown, true)
      attachedRoot.removeEventListener('dragstart', onNativeDragStart)
      attachedRoot = null
    }
  }

  watch(
    rootEl,
    (el) => {
      if (el === attachedRoot) return
      detachRoot()
      cancelAll()
      if (el) {
        el.addEventListener('pointerdown', onPointerDown, true)
        el.addEventListener('dragstart', onNativeDragStart)
        attachedRoot = el
      }
    },
    { immediate: true },
  )

  watch([enabled, () => paused?.value], ([isEnabled, isPaused]) => {
    if (!isEnabled || isPaused) {
      cancelAll()
    }
  })

  watch(maxScrollLeft, (max) => {
    if (max <= 0) {
      const wasDragging = isDragging.value
      const endPos = scrollEl.value?.scrollLeft ?? inertiaPos
      stopInertia(true, 'cancelled')
      if (wasDragging) {
        resetDragSession()
        onDragEnd?.(0, false, endPos)
      }
    }
  })

  onBeforeUnmount(() => {
    detachRoot()
    cancelAll()
  })

  return {
    canDrag,
    isDragging,
    isCoasting,
    stopInertia,
    cancelAll,
    shouldSuppressClick,
  }
}
