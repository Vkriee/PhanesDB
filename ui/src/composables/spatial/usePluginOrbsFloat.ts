// @role: 插件悬浮球边缘随机慢飘、拖拽钳制与无障碍降级状态管理
import {
  computed,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
  type ComputedRef,
} from 'vue'
import {
  DEFAULT_ORB_FLOAT_METRICS,
  applyOrbRepulsion,
  clampDraggedAnchorOnResize,
  clampOrbPoint,
  computeDefaultOrbAnchors,
  computeOrbLocalDriftRect,
  computeOrbSideSafeRect,
  computeOrbViewportSafeRect,
  exceedsOrbDragThreshold,
  pickNextOrbTarget,
  resolveOrbDisplaySide,
  stepOrbPosition,
  type OrbPoint,
  type OrbRect,
  type OrbSide,
} from './pluginOrbsCore.ts'

export interface UsePluginOrbsFloatOptions {
  leftIds: ComputedRef<string[]>
  rightIds: ComputedRef<string[]>
  visible: ComputedRef<boolean>
  enableAnimations: ComputedRef<boolean>
}

interface OrbMotionState {
  side: OrbSide
  anchor: OrbPoint
  x: number
  y: number
  target: OrbPoint
  retargetIn: number
  isDragged: boolean
}

interface ActiveDragState {
  pluginId: string
  pointerId: number
  startClient: OrbPoint
  startPos: OrbPoint
  dragged: boolean
}

const RETARGET_MIN_SEC = 3.2
const RETARGET_MAX_SEC = 5.8
const ARRIVAL_EPS_PX = 1.2
const DRIFT_SMOOTHING_RATE = 0.62
const REPULSION_STRENGTH = 0.18
const CLICK_SUPPRESS_CLEAR_MS = 180

function nextRetargetDelay(): number {
  return RETARGET_MIN_SEC + Math.random() * (RETARGET_MAX_SEC - RETARGET_MIN_SEC)
}

function getFallbackSize(): { width: number; height: number } {
  if (typeof window === 'undefined') {
    return { width: 1280, height: 640 }
  }
  return {
    width: Math.max(0, window.innerWidth),
    height: Math.max(200, window.innerHeight - 184),
  }
}

function formatOrbTransform(x: number, y: number): string {
  return `translate3d(${x.toFixed(2)}px, ${y.toFixed(2)}px, 0)`
}

export function usePluginOrbsFloat(options: UsePluginOrbsFloatOptions) {
  const containerRef = ref<HTMLElement | null>(null)
  const draggingId = ref<string | null>(null)
  const displaySides = ref<Record<string, OrbSide>>({})
  const prefersReducedMotion = ref(false)
  const pageHidden = ref(false)

  const initialSize = getFallbackSize()
  let containerWidth = initialSize.width
  let containerHeight = initialSize.height

  const orbStates = new Map<string, OrbMotionState>()
  const draggedAnchors = new Map<string, OrbPoint>()
  const orbEls = new Map<string, HTMLElement>()
  const hoveredIds = new Set<string>()
  const focusedIds = new Set<string>()

  let activeDrag: ActiveDragState | null = null
  let suppressClickPluginId: string | null = null
  let suppressClickTimer: number | null = null
  let rafId: number | null = null
  let lastTimestamp = 0
  let resizeObserver: ResizeObserver | null = null
  let motionMediaQuery: MediaQueryList | null = null

  const allIds = computed(() => [...options.leftIds.value, ...options.rightIds.value])

  const shouldAnimate = computed(
    () =>
      options.visible.value
      && options.enableAnimations.value
      && !prefersReducedMotion.value
      && !pageHidden.value
      && allIds.value.length > 0,
  )

  function getOrbBounds(state: OrbMotionState): OrbRect {
    if (state.isDragged) {
      return computeOrbViewportSafeRect(containerWidth, containerHeight)
    }
    return computeOrbSideSafeRect(state.side, containerWidth, containerHeight)
  }

  function syncDisplaySide(pluginId: string, x: number): void {
    const nextSide = resolveOrbDisplaySide(x, containerWidth, DEFAULT_ORB_FLOAT_METRICS.orbSize)
    if (displaySides.value[pluginId] !== nextSide) {
      displaySides.value = {
        ...displaySides.value,
        [pluginId]: nextSide,
      }
    }
  }

  function applyDomTransform(pluginId: string, state: OrbMotionState): void {
    const el = orbEls.get(pluginId)
    if (el) {
      el.style.transform = formatOrbTransform(state.x, state.y)
    }
    syncDisplaySide(pluginId, state.x)
  }

  function syncAllDomTransforms(): void {
    for (const [id, state] of orbStates.entries()) {
      applyDomTransform(id, state)
    }
  }

  function clearSuppressClickTimer(): void {
    if (suppressClickTimer !== null && typeof window !== 'undefined') {
      window.clearTimeout(suppressClickTimer)
      suppressClickTimer = null
    }
  }

  function scheduleSuppressClick(pluginId: string): void {
    suppressClickPluginId = pluginId
    clearSuppressClickTimer()
    if (typeof window !== 'undefined') {
      suppressClickTimer = window.setTimeout(() => {
        if (suppressClickPluginId === pluginId) {
          suppressClickPluginId = null
        }
        suppressClickTimer = null
      }, CLICK_SUPPRESS_CLEAR_MS)
    }
  }

  function consumeSuppressedClick(pluginId: string): boolean {
    if (suppressClickPluginId !== pluginId) {
      return false
    }
    suppressClickPluginId = null
    clearSuppressClickTimer()
    return true
  }

  function reconcileLayout(snapWhenStatic = false): void {
    const groups: Array<{ side: OrbSide; ids: string[] }> = [
      { side: 'left', ids: options.leftIds.value },
      { side: 'right', ids: options.rightIds.value },
    ]
    const nextIdSet = new Set<string>()
    const nextSides: Record<string, OrbSide> = {}

    for (const group of groups) {
      const defaults = computeDefaultOrbAnchors(
        group.side,
        group.ids.length,
        containerWidth,
        containerHeight,
      )

      group.ids.forEach((id, index) => {
        nextIdSet.add(id)
        const savedAnchor = draggedAnchors.get(id)
        const existing = orbStates.get(id)
        const isDragged = Boolean(savedAnchor)
        const anchor = savedAnchor
          ? clampDraggedAnchorOnResize(savedAnchor, containerWidth, containerHeight)
          : defaults[index]

        if (savedAnchor) {
          draggedAnchors.set(id, anchor)
        }

        const bounds = isDragged
          ? computeOrbViewportSafeRect(containerWidth, containerHeight)
          : computeOrbSideSafeRect(group.side, containerWidth, containerHeight)

        if (!existing) {
          const driftRect = computeOrbLocalDriftRect(anchor, bounds)
          const initialPos = clampOrbPoint(anchor, bounds)
          orbStates.set(id, {
            side: group.side,
            anchor,
            x: initialPos.x,
            y: initialPos.y,
            target: pickNextOrbTarget(driftRect, initialPos),
            retargetIn: nextRetargetDelay() * (0.4 + Math.random() * 0.6),
            isDragged,
          })
        } else {
          existing.side = group.side
          existing.isDragged = isDragged
          existing.anchor = anchor
          const isPinnedByDrag = activeDrag?.pluginId === id && activeDrag.dragged
          const targetPos = snapWhenStatic && !isPinnedByDrag && !shouldAnimate.value
            ? anchor
            : { x: existing.x, y: existing.y }
          const clamped = clampOrbPoint(targetPos, bounds)
          existing.x = clamped.x
          existing.y = clamped.y
          const driftRect = computeOrbLocalDriftRect(anchor, bounds)
          existing.target = clampOrbPoint(existing.target, driftRect)
        }

        const cur = orbStates.get(id)!
        nextSides[id] = resolveOrbDisplaySide(
          cur.x,
          containerWidth,
          DEFAULT_ORB_FLOAT_METRICS.orbSize,
        )
      })
    }

    for (const id of Array.from(orbStates.keys())) {
      if (!nextIdSet.has(id)) {
        orbStates.delete(id)
        hoveredIds.delete(id)
        focusedIds.delete(id)
        if (activeDrag?.pluginId === id) {
          activeDrag = null
          draggingId.value = null
        }
      }
    }

    displaySides.value = nextSides
    syncAllDomTransforms()
  }

  function measureContainer(): boolean {
    const el = containerRef.value
    if (el) {
      const rect = el.getBoundingClientRect()
      if (rect.width > 0 && rect.height > 0) {
        const changed = Math.abs(rect.width - containerWidth) > 0.5
          || Math.abs(rect.height - containerHeight) > 0.5
        containerWidth = rect.width
        containerHeight = rect.height
        return changed
      }
    }
    const fallback = getFallbackSize()
    const changed = Math.abs(fallback.width - containerWidth) > 0.5
      || Math.abs(fallback.height - containerHeight) > 0.5
    containerWidth = fallback.width
    containerHeight = fallback.height
    return changed
  }

  function handleResize(): void {
    measureContainer()
    reconcileLayout(true)
  }

  function isOrbPaused(pluginId: string): boolean {
    return (
      hoveredIds.has(pluginId)
      || focusedIds.has(pluginId)
      || (activeDrag?.pluginId === pluginId && activeDrag.dragged)
    )
  }

  function stepFrame(timestamp: number): void {
    if (!shouldAnimate.value) {
      rafId = null
      lastTimestamp = 0
      return
    }

    const dtSeconds = lastTimestamp > 0 ? Math.min(0.1, (timestamp - lastTimestamp) / 1000) : 0
    lastTimestamp = timestamp

    if (dtSeconds > 0) {
      const ids: string[] = []
      const positions: OrbPoint[] = []
      const boundsList: OrbRect[] = []
      const pinnedIndices = new Set<number>()

      for (const [id, state] of orbStates.entries()) {
        const bounds = getOrbBounds(state)
        const paused = isOrbPaused(id)

        if (paused) {
          pinnedIndices.add(ids.length)
        } else {
          const driftRect = computeOrbLocalDriftRect(state.anchor, bounds)
          state.retargetIn -= dtSeconds
          const distToTarget = Math.hypot(state.target.x - state.x, state.target.y - state.y)
          if (state.retargetIn <= 0 || distToTarget < ARRIVAL_EPS_PX) {
            state.target = pickNextOrbTarget(driftRect, { x: state.x, y: state.y })
            state.retargetIn = nextRetargetDelay()
          }
          const stepped = stepOrbPosition(
            { x: state.x, y: state.y },
            state.target,
            dtSeconds,
            DRIFT_SMOOTHING_RATE,
          )
          const clamped = clampOrbPoint(stepped, driftRect)
          state.x = clamped.x
          state.y = clamped.y
        }

        ids.push(id)
        positions.push({ x: state.x, y: state.y })
        boundsList.push(bounds)
      }

      const separated = applyOrbRepulsion(
        positions,
        boundsList,
        DEFAULT_ORB_FLOAT_METRICS.minSeparation,
        REPULSION_STRENGTH,
        pinnedIndices,
      )

      ids.forEach((id, idx) => {
        const state = orbStates.get(id)
        if (!state) return
        if (!pinnedIndices.has(idx)) {
          state.x = separated[idx].x
          state.y = separated[idx].y
        }
        applyDomTransform(id, state)
      })
    }

    rafId = window.requestAnimationFrame(stepFrame)
  }

  function startLoop(): void {
    if (typeof window === 'undefined' || rafId !== null || !shouldAnimate.value) {
      return
    }
    lastTimestamp = 0
    rafId = window.requestAnimationFrame(stepFrame)
  }

  function stopLoop(): void {
    if (rafId !== null && typeof window !== 'undefined') {
      window.cancelAnimationFrame(rafId)
      rafId = null
    }
    lastTimestamp = 0
  }

  function registerOrbEl(pluginId: string, el: HTMLElement | null): void {
    if (el) {
      orbEls.set(pluginId, el)
      const state = orbStates.get(pluginId)
      if (state) {
        el.style.transform = formatOrbTransform(state.x, state.y)
      }
    } else {
      orbEls.delete(pluginId)
    }
  }

  function getOrbStyle(pluginId: string): Record<string, string> {
    const state = orbStates.get(pluginId)
    if (!state) {
      return {}
    }
    return { transform: formatOrbTransform(state.x, state.y) }
  }

  function getOrbDisplaySide(pluginId: string, fallback: OrbSide): OrbSide {
    return displaySides.value[pluginId] ?? fallback
  }

  function setOrbHovered(pluginId: string, hovered: boolean): void {
    if (hovered) {
      hoveredIds.add(pluginId)
    } else {
      hoveredIds.delete(pluginId)
    }
  }

  function setOrbFocused(pluginId: string, focused: boolean): void {
    if (focused) {
      focusedIds.add(pluginId)
    } else {
      focusedIds.delete(pluginId)
    }
  }

  function onOrbPointerDown(pluginId: string, event: PointerEvent): void {
    if (event.pointerType === 'mouse' && event.button !== 0) {
      return
    }
    const state = orbStates.get(pluginId)
    if (!state) return

    activeDrag = {
      pluginId,
      pointerId: event.pointerId,
      startClient: { x: event.clientX, y: event.clientY },
      startPos: { x: state.x, y: state.y },
      dragged: false,
    }

    const target = event.currentTarget as HTMLElement | null
    try {
      target?.setPointerCapture(event.pointerId)
    } catch {
      // Ignore synthetic or already-released pointers
    }
  }

  function onOrbPointerMove(pluginId: string, event: PointerEvent): void {
    if (!activeDrag || activeDrag.pluginId !== pluginId || activeDrag.pointerId !== event.pointerId) {
      return
    }
    const state = orbStates.get(pluginId)
    if (!state) return

    const currentClient = { x: event.clientX, y: event.clientY }
    if (!activeDrag.dragged) {
      if (!exceedsOrbDragThreshold(activeDrag.startClient, currentClient)) {
        return
      }
      activeDrag.dragged = true
      draggingId.value = pluginId
      state.isDragged = true
    }

    const dx = currentClient.x - activeDrag.startClient.x
    const dy = currentClient.y - activeDrag.startClient.y
    const viewport = computeOrbViewportSafeRect(containerWidth, containerHeight)
    const clamped = clampOrbPoint(
      {
        x: activeDrag.startPos.x + dx,
        y: activeDrag.startPos.y + dy,
      },
      viewport,
    )

    state.x = clamped.x
    state.y = clamped.y
    state.anchor = { x: clamped.x, y: clamped.y }
    state.target = { x: clamped.x, y: clamped.y }
    applyDomTransform(pluginId, state)
  }

  function finishOrbPointer(pluginId: string, event: PointerEvent): void {
    if (!activeDrag || activeDrag.pluginId !== pluginId || activeDrag.pointerId !== event.pointerId) {
      return
    }

    const wasDragged = activeDrag.dragged
    activeDrag = null
    draggingId.value = null

    const target = event.currentTarget as HTMLElement | null
    try {
      if (target?.hasPointerCapture(event.pointerId)) {
        target.releasePointerCapture(event.pointerId)
      }
    } catch {
      // Ignore release errors on detached pointers
    }

    if (!wasDragged) {
      return
    }

    const state = orbStates.get(pluginId)
    if (state) {
      const viewport = computeOrbViewportSafeRect(containerWidth, containerHeight)
      const anchor = clampOrbPoint({ x: state.x, y: state.y }, viewport)
      state.isDragged = true
      state.anchor = anchor
      state.x = anchor.x
      state.y = anchor.y
      draggedAnchors.set(pluginId, anchor)
      const driftRect = computeOrbLocalDriftRect(anchor, viewport)
      state.target = pickNextOrbTarget(driftRect, anchor)
      state.retargetIn = nextRetargetDelay() * 0.6
      applyDomTransform(pluginId, state)
    }

    scheduleSuppressClick(pluginId)
  }

  function handleVisibilityChange(): void {
    if (typeof document !== 'undefined') {
      pageHidden.value = document.hidden
    }
  }

  function handleMotionPreferenceChange(event?: MediaQueryListEvent): void {
    if (event) {
      prefersReducedMotion.value = event.matches
    } else if (motionMediaQuery) {
      prefersReducedMotion.value = motionMediaQuery.matches
    }
  }

  function detachResizeObserver(): void {
    if (resizeObserver) {
      resizeObserver.disconnect()
      resizeObserver = null
    }
  }

  watch(
    containerRef,
    (el) => {
      detachResizeObserver()
      if (!el) return
      measureContainer()
      reconcileLayout(true)
      if (typeof ResizeObserver !== 'undefined') {
        resizeObserver = new ResizeObserver(() => {
          handleResize()
        })
        resizeObserver.observe(el)
      }
    },
    { flush: 'post' },
  )

  watch(
    [options.leftIds, options.rightIds],
    () => {
      reconcileLayout(false)
    },
    { immediate: true },
  )

  watch(shouldAnimate, (active) => {
    if (active) {
      startLoop()
    } else {
      stopLoop()
    }
  })

  onMounted(() => {
    if (typeof document !== 'undefined') {
      pageHidden.value = document.hidden
      document.addEventListener('visibilitychange', handleVisibilityChange)
    }
    if (typeof window !== 'undefined') {
      if (typeof window.matchMedia === 'function') {
        motionMediaQuery = window.matchMedia('(prefers-reduced-motion: reduce)')
        prefersReducedMotion.value = motionMediaQuery.matches
        if (typeof motionMediaQuery.addEventListener === 'function') {
          motionMediaQuery.addEventListener('change', handleMotionPreferenceChange)
        }
      }
      window.addEventListener('resize', handleResize)
    }
    measureContainer()
    reconcileLayout(true)
    if (shouldAnimate.value) {
      startLoop()
    }
  })

  onBeforeUnmount(() => {
    stopLoop()
    clearSuppressClickTimer()
    detachResizeObserver()
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', handleVisibilityChange)
    }
    if (typeof window !== 'undefined') {
      window.removeEventListener('resize', handleResize)
    }
    if (motionMediaQuery && typeof motionMediaQuery.removeEventListener === 'function') {
      motionMediaQuery.removeEventListener('change', handleMotionPreferenceChange)
    }
    motionMediaQuery = null
    activeDrag = null
    orbEls.clear()
  })

  return {
    containerRef,
    draggingId,
    registerOrbEl,
    getOrbStyle,
    getOrbDisplaySide,
    setOrbHovered,
    setOrbFocused,
    onOrbPointerDown,
    onOrbPointerMove,
    onOrbPointerUp: finishOrbPointer,
    onOrbPointerCancel: finishOrbPointer,
    consumeSuppressedClick,
  }
}
