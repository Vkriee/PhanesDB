// @role: 纵向滚动容器鼠标左键拖拽滚动与惯性驱动 Composable（复用画廊物理核心）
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

export const DEFAULT_VERTICAL_DRAG_IGNORE_SELECTOR = DEFAULT_RAIL_DRAG_IGNORE_SELECTOR

export interface UseVerticalDragScrollOptions {
  rootEl: Ref<HTMLElement | null>
  scrollEl: Ref<HTMLElement | null>
  enabled: Ref<boolean>
  maxScrollTop?: Ref<number>
  paused?: Ref<boolean | undefined>
  ignoreSelector?: string
  config?: Partial<RailDragScrollConfig>
  onPointerRelease?: () => void
  onDragStart?: () => void
  onDragMove?: (scrollTop: number, deltaY: number, timeMs: number) => void
  onDragEnd?: (releaseVelocityPxPerMs: number, willCoast: boolean, scrollTop: number) => void
  onInertiaStart?: (initialVelocityPxPerMs: number, scrollTop: number) => void
  onInertiaEnd?: (scrollTop: number, reason: 'stopped' | 'boundary' | 'cancelled') => void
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

/**
 * 判断指针是否落在纵向滚动容器的原生滚动条轨道上，避免劫持原生滚动条拖拽。
 * overlay 滚动条（rect.width === clientWidth）返回 false，不误伤内容区。
 */
export function isPointerOnVerticalScrollbar(
  scrollEl: {
    clientWidth: number
    clientLeft?: number
    scrollHeight?: number
    clientHeight?: number
    getBoundingClientRect?: () => { left: number; width: number }
  } | null | undefined,
  clientX: number,
): boolean {
  if (!scrollEl || !Number.isFinite(clientX)) return false
  if (
    typeof scrollEl.scrollHeight === 'number' &&
    typeof scrollEl.clientHeight === 'number' &&
    scrollEl.scrollHeight <= scrollEl.clientHeight
  ) {
    return false
  }
  if (typeof scrollEl.getBoundingClientRect !== 'function') return false
  const rect = scrollEl.getBoundingClientRect()
  if (!rect || !Number.isFinite(rect.left) || !Number.isFinite(rect.width) || rect.width <= 0) return false
  if (!Number.isFinite(scrollEl.clientWidth) || scrollEl.clientWidth <= 0) return false
  const borderLeft = Number.isFinite(scrollEl.clientLeft) ? Math.max(0, scrollEl.clientLeft!) : 0
  const scrollbarWidth = rect.width - borderLeft - scrollEl.clientWidth
  if (scrollbarWidth <= 0) return false
  return clientX >= rect.left + borderLeft + scrollEl.clientWidth
}

export function useVerticalDragScroll(options: UseVerticalDragScrollOptions) {
  const {
    rootEl,
    scrollEl,
    enabled,
    maxScrollTop,
    paused,
    ignoreSelector = DEFAULT_VERTICAL_DRAG_IGNORE_SELECTOR,
    config,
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
  const canDrag = computed(
    () => enabled.value && !paused?.value && (maxScrollTop ? maxScrollTop.value > 0 : true),
  )

  let attachedRoot: HTMLElement | null = null
  let activePointerId: number | null = null
  let capturedEl: HTMLElement | null = null
  let capturedPointerId: number | null = null
  let startY = 0
  let dragAnchorY = 0
  let dragAnchorScrollTop = 0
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

  function resolveMaxScrollTop(): number {
    const el = scrollEl.value
    if (el && Number.isFinite(el.scrollHeight) && Number.isFinite(el.clientHeight)) {
      if (el.scrollHeight > 0 || el.clientHeight > 0) {
        return Math.max(0, el.scrollHeight - el.clientHeight)
      }
    }
    return maxScrollTop ? Math.max(0, maxScrollTop.value) : 0
  }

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

  function acquirePointerCapture(pointerId: number): void {
    if (capturedEl !== null || !attachedRoot || typeof attachedRoot.setPointerCapture !== 'function') return
    try {
      attachedRoot.setPointerCapture(pointerId)
      capturedEl = attachedRoot
      capturedPointerId = pointerId
    } catch {
      capturedEl = null
      capturedPointerId = null
    }
  }

  function releasePointerCaptureIfHeld(): void {
    if (capturedEl && capturedPointerId !== null && typeof capturedEl.releasePointerCapture === 'function') {
      try {
        if (typeof capturedEl.hasPointerCapture !== 'function' || capturedEl.hasPointerCapture(capturedPointerId)) {
          capturedEl.releasePointerCapture(capturedPointerId)
        }
      } catch {
        // ignore released or detached capture errors
      }
    }
    capturedEl = null
    capturedPointerId = null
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
    const endPos = scrollEl.value?.scrollTop ?? inertiaPos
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
    const max = resolveMaxScrollTop()
    if (!el || !enabled.value || paused?.value || max <= 0) {
      stopInertia(true, 'cancelled')
      return
    }

    const dt = resolveInertiaStepDt(frameTime, inertiaLastTime, inertiaStartWallTime, 16)
    if (dt === null) {
      if (!Number.isFinite(frameTime)) {
        stopInertia(true, 'cancelled')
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
    el.scrollTop = step.scrollLeft

    if (!step.active) {
      stopInertia(true, step.hitBoundary ? 'boundary' : 'stopped')
      return
    }

    inertiaRafId = requestAnimationFrame(tickInertia)
  }

  function startInertia(initialVelocity: number): void {
    stopInertia()
    const el = scrollEl.value
    const max = resolveMaxScrollTop()
    if (!el || max <= 0 || typeof requestAnimationFrame !== 'function') return
    if (Math.abs(initialVelocity) < cfg.stopVelocityPxPerMs) return

    inertiaPos = clampScrollLeft(el.scrollTop, max)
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
    releasePointerCaptureIfHeld()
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

  function onWheelCapture(): void {
    if (isCoasting.value || inertiaRafId !== null || Math.abs(inertiaVelocity) > 0) {
      stopInertia(true, 'cancelled')
    }
  }

  function onPointerDown(ev: PointerEvent): void {
    const onScrollbar = isPointerOnVerticalScrollbar(scrollEl.value, ev.clientX)
    const brake = resolvePointerDownBrakeDecision({
      isCoasting: isCoasting.value,
      hasActiveInertiaVelocity: inertiaRafId !== null || Math.abs(inertiaVelocity) > 0,
      button: ev.button,
      pointerType: ev.pointerType,
    })
    if (brake.shouldStopInertia) {
      stopInertia(true, 'cancelled')
    }
    if (onScrollbar) {
      if (ev.button === 0 && !holdClickSuppressUntilRelease) clearClickSuppression()
      return
    }
    if (brake.shouldSuppressClick) {
      armBrakeClickHold(ev.pointerId)
    } else if (ev.button === 0 && !holdClickSuppressUntilRelease) {
      clearClickSuppression()
    }

    if (!enabled.value || paused?.value) return
    if (ev.button !== 0 || ev.pointerType === 'touch') return
    if (ev.ctrlKey || ev.metaKey || ev.altKey) return
    if (activePointerId !== null) return
    if (!isDraggableTarget(ev.target)) return
    const el = scrollEl.value
    if (!el || resolveMaxScrollTop() <= 0) return

    const t = nowMs()
    activePointerId = ev.pointerId
    startY = ev.clientY
    dragAnchorY = ev.clientY
    dragAnchorScrollTop = el.scrollTop
    samples = [{ x: ev.clientY, t }]
    addDragListeners()
  }

  function finalizeDragSession(releaseY: number, releaseTimeMs: number): void {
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
      { x: releaseY, t: releaseTimeMs },
      cfg,
    )
    const releaseVelocity = computeReleaseScrollVelocity(releaseSamples, releaseTimeMs, cfg)
    const willCoast =
      releaseVelocity !== 0 &&
      Boolean(scrollEl.value && resolveMaxScrollTop() > 0 && typeof requestAnimationFrame === 'function') &&
      Math.abs(releaseVelocity) >= cfg.stopVelocityPxPerMs
    onDragEnd?.(releaseVelocity, willCoast, scrollEl.value?.scrollTop ?? 0)
    if (willCoast) {
      startInertia(releaseVelocity)
    } else {
      onPointerRelease?.()
    }
  }

  function onPointerMove(ev: PointerEvent): void {
    if (ev.pointerId !== activePointerId) return
    const el = scrollEl.value
    const max = resolveMaxScrollTop()
    if (!el || !enabled.value || paused?.value || max <= 0) {
      resetDragSession()
      return
    }

    if (ev.buttons === 0) {
      finalizeDragSession(ev.clientY, nowMs())
      return
    }

    const t = nowMs()
    if (!isDragging.value) {
      if (!shouldStartRailDrag(ev.clientY - startY, cfg.deadzonePx)) {
        samples = appendDragSample(samples, { x: ev.clientY, t }, cfg.velocityWindowMs)
        return
      }
      isDragging.value = true
      dragAnchorY = ev.clientY
      dragAnchorScrollTop = el.scrollTop
      samples = appendDragSample(samples, { x: ev.clientY, t }, cfg.velocityWindowMs)
      acquirePointerCapture(ev.pointerId)
      lockBodyInteraction()
      onDragStart?.()
    } else {
      samples = appendDragSample(samples, { x: ev.clientY, t }, cfg.velocityWindowMs)
    }

    ev.preventDefault()
    const nextScroll = clampScrollLeft(dragAnchorScrollTop - (ev.clientY - dragAnchorY), max)
    const prevScroll = el.scrollTop
    el.scrollTop = nextScroll
    onDragMove?.(nextScroll, nextScroll - prevScroll, t)
  }

  function onPointerUp(ev: PointerEvent): void {
    if (ev.pointerId !== activePointerId) return
    finalizeDragSession(ev.clientY, nowMs())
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
      onDragEnd?.(0, false, scrollEl.value?.scrollTop ?? 0)
    }
    onPointerRelease?.()
  }

  function onWindowBlur(): void {
    cancelAll()
  }

  function cancelAll(): void {
    const wasDragging = isDragging.value
    const endPos = scrollEl.value?.scrollTop ?? inertiaPos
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
      attachedRoot.removeEventListener('wheel', onWheelCapture, true)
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
        el.addEventListener('wheel', onWheelCapture, { capture: true, passive: true })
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

  if (maxScrollTop) {
    watch(maxScrollTop, (max) => {
      if (max <= 0) {
        const wasDragging = isDragging.value
        const endPos = scrollEl.value?.scrollTop ?? inertiaPos
        stopInertia(true, 'cancelled')
        if (wasDragging) {
          resetDragSession()
          onDragEnd?.(0, false, endPos)
        }
      }
    })
  }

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
