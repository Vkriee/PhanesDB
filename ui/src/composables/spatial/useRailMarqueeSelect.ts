// @role: 沉浸空间横向画廊 Shift+左键无框矩形框选与 Ctrl+Shift 反选 Composable
import { onBeforeUnmount, ref, watch, type Ref } from 'vue'
import {
  areSetsEqual,
  computeEdgeScrollSpeed,
  computeHorizontalEdgeScroll,
  computeMarqueeSelection,
  DEFAULT_MARQUEE_IGNORE_SELECTOR,
  isMarqueeIgnoredElement,
  MARQUEE_CLICK_SUPPRESS_MS,
  MARQUEE_DRAG_ACTIVATE_PX,
  normalizeMarqueeRect,
  resolveMarqueeTriggerMode,
  shouldActivateMarqueeDrag,
  type MarqueeCardBox,
} from './railMarqueeSelectCore.ts'

export interface UseRailMarqueeSelectOptions<TItem, TKey> {
  rootEl: Ref<HTMLElement | null>
  scrollEl: Ref<HTMLElement | null>
  canvasEl: Ref<HTMLElement | null>
  cards: Ref<readonly MarqueeCardBox<TItem>[]>
  enabled: Ref<boolean>
  paused?: Ref<boolean | undefined>
  ignoreSelector?: string
  getItemKey: (item: TItem) => TKey | null
  getSelectedSnapshot: () => ReadonlySet<TKey>
  applySelection: (next: Set<TKey>) => void
  onDragStart?: () => void
  onPointerRelease?: () => void
}

function resolveEventElement(target: EventTarget | null): Element | null {
  if (typeof Element !== 'undefined' && target instanceof Element) return target
  if (typeof Node !== 'undefined' && target instanceof Node) return target.parentElement
  return null
}

export function useRailMarqueeSelect<TItem, TKey>(options: UseRailMarqueeSelectOptions<TItem, TKey>) {
  const {
    rootEl,
    scrollEl,
    canvasEl,
    cards,
    enabled,
    paused,
    ignoreSelector = DEFAULT_MARQUEE_IGNORE_SELECTOR,
    getItemKey,
    getSelectedSnapshot,
    applySelection,
    onDragStart,
    onPointerRelease,
  } = options

  const isDragging = ref(false)

  let attachedRoot: HTMLElement | null = null
  let activePointerId: number | null = null
  let dragActivated = false
  let invertMode = false
  let startClientX = 0
  let startClientY = 0
  let lastClientX = 0
  let lastClientY = 0
  let startCanvasX = 0
  let startCanvasY = 0
  let baseline = new Set<TKey>()
  let lastApplied = new Set<TKey>()
  let hasDragListeners = false

  let autoScrollRafId: number | null = null
  let autoScrollDir: -1 | 0 | 1 = 0
  let autoScrollStartTs = 0
  let autoScrollLastFrameTs = 0

  let clickSuppressTimer: ReturnType<typeof setTimeout> | null = null
  let hasClickSuppressListener = false
  let clickSuppressUntilMs = 0

  let savedBodyCursor: string | null = null
  let savedBodyUserSelect: string | null = null

  function nowMs(): number {
    return typeof performance !== 'undefined' && typeof performance.now === 'function'
      ? performance.now()
      : Date.now()
  }

  function lockBodyInteraction(): void {
    if (typeof document === 'undefined' || !document.body) return
    if (savedBodyCursor === null) savedBodyCursor = document.body.style.cursor
    if (savedBodyUserSelect === null) savedBodyUserSelect = document.body.style.userSelect
    document.body.style.cursor = 'crosshair'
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

  function clearClickSuppression(): void {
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
    clearClickSuppression()
  }

  function armClickSuppression(): void {
    clearClickSuppression()
    clickSuppressUntilMs = nowMs() + MARQUEE_CLICK_SUPPRESS_MS
    if (typeof window !== 'undefined') {
      hasClickSuppressListener = true
      window.addEventListener('click', onClickCapture, true)
    }
    clickSuppressTimer = setTimeout(() => {
      clearClickSuppression()
    }, MARQUEE_CLICK_SUPPRESS_MS)
  }

  function shouldSuppressClick(): boolean {
    return isDragging.value || nowMs() < clickSuppressUntilMs
  }

  function stopAutoScroll(): void {
    if (autoScrollRafId !== null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(autoScrollRafId)
    }
    autoScrollRafId = null
    autoScrollDir = 0
    autoScrollStartTs = 0
    autoScrollLastFrameTs = 0
  }

  function updateSelectionFromPointer(): void {
    const canvas = canvasEl.value
    if (!canvas) return
    const rect = canvas.getBoundingClientRect()
    const currentCanvasX = lastClientX - rect.left
    const currentCanvasY = lastClientY - rect.top
    const marquee = normalizeMarqueeRect(startCanvasX, startCanvasY, currentCanvasX, currentCanvasY)
    const next = computeMarqueeSelection(cards.value, marquee, baseline, invertMode, getItemKey)
    if (!areSetsEqual(next, lastApplied)) {
      lastApplied = next
      applySelection(new Set(next))
    }
  }

  function stepAutoScroll(now: number): void {
    autoScrollRafId = null
    if (activePointerId === null || !dragActivated || !enabled.value || paused?.value) {
      stopAutoScroll()
      return
    }
    const el = scrollEl.value
    if (!el) {
      stopAutoScroll()
      return
    }
    const vr = el.getBoundingClientRect()
    const { dir, edgeFactor } = computeHorizontalEdgeScroll(lastClientX, vr.left, vr.right)
    if (dir === 0) {
      stopAutoScroll()
      return
    }
    if (dir !== autoScrollDir) {
      autoScrollDir = dir
      autoScrollStartTs = now
      autoScrollLastFrameTs = now
    }
    const dtSec = Math.min(0.05, Math.max(0, (now - autoScrollLastFrameTs) / 1000))
    autoScrollLastFrameTs = now
    const speed = computeEdgeScrollSpeed(now - autoScrollStartTs)
    const maxScrollLeft = Math.max(0, el.scrollWidth - el.clientWidth)
    const prevLeft = el.scrollLeft
    const nextLeft = Math.max(0, Math.min(maxScrollLeft, prevLeft + dir * speed * edgeFactor * dtSec))
    if (nextLeft !== prevLeft) {
      el.scrollLeft = nextLeft
      updateSelectionFromPointer()
    }
    autoScrollRafId = requestAnimationFrame(stepAutoScroll)
  }

  function ensureAutoScrollLoop(): void {
    const el = scrollEl.value
    if (!el || !dragActivated || typeof requestAnimationFrame !== 'function') {
      stopAutoScroll()
      return
    }
    const vr = el.getBoundingClientRect()
    const { dir } = computeHorizontalEdgeScroll(lastClientX, vr.left, vr.right)
    if (dir === 0) {
      stopAutoScroll()
      return
    }
    if (autoScrollRafId === null) {
      autoScrollRafId = requestAnimationFrame(stepAutoScroll)
    }
  }

  function removeDragListeners(): void {
    if (!hasDragListeners || typeof window === 'undefined') return
    window.removeEventListener('pointermove', onPointerMove)
    window.removeEventListener('pointerup', onPointerUp)
    window.removeEventListener('pointercancel', onPointerCancel)
    window.removeEventListener('blur', onWindowBlur)
    hasDragListeners = false
  }

  function resetSession(): void {
    stopAutoScroll()
    removeDragListeners()
    activePointerId = null
    dragActivated = false
    baseline = new Set<TKey>()
    lastApplied = new Set<TKey>()
    if (isDragging.value) {
      isDragging.value = false
      restoreBodyInteraction()
    }
  }

  function onPointerDown(ev: PointerEvent): void {
    if (!enabled.value || paused?.value) return
    const mode = resolveMarqueeTriggerMode(ev)
    if (mode === null) return
    if (activePointerId !== null) return
    const root = rootEl.value
    const canvas = canvasEl.value
    const targetEl = resolveEventElement(ev.target)
    if (!root || !canvas || !targetEl || !root.contains(targetEl)) return
    if (isMarqueeIgnoredElement(targetEl, ignoreSelector)) return

    clearClickSuppression()
    const rect = canvas.getBoundingClientRect()
    activePointerId = ev.pointerId
    dragActivated = false
    invertMode = mode === 'invert'
    startClientX = ev.clientX
    startClientY = ev.clientY
    lastClientX = ev.clientX
    lastClientY = ev.clientY
    startCanvasX = ev.clientX - rect.left
    startCanvasY = ev.clientY - rect.top
    baseline = new Set(getSelectedSnapshot())
    lastApplied = new Set(baseline)

    if (typeof window !== 'undefined') {
      window.addEventListener('pointermove', onPointerMove, { passive: false })
      window.addEventListener('pointerup', onPointerUp)
      window.addEventListener('pointercancel', onPointerCancel)
      window.addEventListener('blur', onWindowBlur)
      hasDragListeners = true
    }
  }

  function onPointerMove(ev: PointerEvent): void {
    if (ev.pointerId !== activePointerId) return
    if (!enabled.value || paused?.value) {
      resetSession()
      return
    }
    if (ev.buttons === 0) {
      const wasActive = dragActivated
      resetSession()
      if (wasActive) {
        armClickSuppression()
        onPointerRelease?.()
      }
      return
    }
    lastClientX = ev.clientX
    lastClientY = ev.clientY
    if (!dragActivated) {
      if (!shouldActivateMarqueeDrag(ev.clientX - startClientX, ev.clientY - startClientY, MARQUEE_DRAG_ACTIVATE_PX)) {
        return
      }
      dragActivated = true
      isDragging.value = true
      lockBodyInteraction()
      onDragStart?.()
    }
    ev.preventDefault()
    updateSelectionFromPointer()
    ensureAutoScrollLoop()
  }

  function onPointerUp(ev: PointerEvent): void {
    if (ev.pointerId !== activePointerId) return
    lastClientX = ev.clientX
    lastClientY = ev.clientY
    const wasActive = dragActivated
    if (wasActive) {
      updateSelectionFromPointer()
    }
    resetSession()
    if (wasActive) {
      armClickSuppression()
      onPointerRelease?.()
    }
  }

  function onPointerCancel(ev: PointerEvent): void {
    if (ev.pointerId !== activePointerId) return
    const wasActive = dragActivated
    resetSession()
    if (wasActive) {
      armClickSuppression()
      onPointerRelease?.()
    }
  }

  function onWindowBlur(): void {
    resetSession()
    clearClickSuppression()
  }

  function detachRoot(): void {
    if (attachedRoot) {
      attachedRoot.removeEventListener('pointerdown', onPointerDown, true)
      attachedRoot = null
    }
  }

  watch(
    rootEl,
    (el) => {
      if (el === attachedRoot) return
      detachRoot()
      resetSession()
      clearClickSuppression()
      if (el) {
        el.addEventListener('pointerdown', onPointerDown, true)
        attachedRoot = el
      }
    },
    { immediate: true },
  )

  watch([enabled, () => paused?.value], ([isEnabled, isPaused]) => {
    if (!isEnabled || isPaused) {
      resetSession()
    }
  })

  onBeforeUnmount(() => {
    detachRoot()
    resetSession()
    clearClickSuppression()
  })

  return { isDragging, shouldSuppressClick, cancelAll: onWindowBlur }
}
