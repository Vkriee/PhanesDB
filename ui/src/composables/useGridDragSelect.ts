// @role: 网格多选拖动区间选择与边缘自动加速滚动
import { onBeforeUnmount, ref, watch, type ComputedRef, type Ref } from 'vue'
import type { WorkItem } from '../types'

const DRAG_ACTIVATE_DIST_PX = 6
const EDGE_ZONE_PX = 84
const SCROLL_BASE_SPEED_PX_S = 140
const SCROLL_MAX_SPEED_PX_S = 1600
const SCROLL_ACCEL_DELAY_MS = 450
const SCROLL_RAMP_DURATION_MS = 2200

export interface UseGridDragSelectDeps {
  scrollEl: Ref<HTMLElement | null>
  items: ComputedRef<WorkItem[]>
  selectMode: ComputedRef<boolean>
  itemKey: (item: WorkItem) => string
  isItemSelected: (item: WorkItem) => boolean
  toggleItem: (item: WorkItem) => void
  onDragActivate?: () => void
}

export function useGridDragSelect(deps: UseGridDragSelectDeps) {
  const {
    scrollEl,
    items,
    selectMode,
    itemKey,
    isItemSelected,
    toggleItem,
    onDragActivate,
  } = deps

  const isDragSelecting = ref(false)
  let dragTracking = false
  let dragMoved = false
  let dragStartIndex = -1
  let dragTargetSelected = true
  let dragLastRangeMin = -1
  let dragLastRangeMax = -1
  let dragStartX = 0
  let dragStartY = 0
  let lastPointerX = 0
  let lastPointerY = 0
  let suppressNextClick = false
  let suppressClickTimer: ReturnType<typeof setTimeout> | null = null
  const dragBaselineSelected = new Map<string, boolean>()

  let autoScrollRafId: number | null = null
  let autoScrollDir: -1 | 0 | 1 = 0
  let autoScrollStartTs = 0
  let autoScrollLastFrameTs = 0

  function stopAutoScroll() {
    if (autoScrollRafId !== null) {
      cancelAnimationFrame(autoScrollRafId)
      autoScrollRafId = null
    }
    autoScrollDir = 0
    autoScrollStartTs = 0
    autoScrollLastFrameTs = 0
  }

  function applyRange(endIndex: number) {
    const list = items.value
    if (list.length === 0 || dragStartIndex < 0) return
    const clampedEnd = Math.max(0, Math.min(list.length - 1, endIndex))
    const clampedStart = Math.max(0, Math.min(list.length - 1, dragStartIndex))
    const newMin = Math.min(clampedStart, clampedEnd)
    const newMax = Math.max(clampedStart, clampedEnd)

    const sweepMin = dragLastRangeMin === -1 ? newMin : Math.min(dragLastRangeMin, newMin)
    const sweepMax = dragLastRangeMax === -1 ? newMax : Math.max(dragLastRangeMax, newMax)

    for (let i = sweepMin; i <= sweepMax; i++) {
      const item = list[i]
      if (!item) continue
      const inRange = i >= newMin && i <= newMax
      const desired = inRange
        ? dragTargetSelected
        : (dragBaselineSelected.get(itemKey(item)) ?? false)
      if (isItemSelected(item) !== desired) {
        toggleItem(item)
      }
    }

    dragLastRangeMin = newMin
    dragLastRangeMax = newMax
  }

  function resolveItemIndexAtPoint(clientX: number, clientY: number): number | null {
    const el = scrollEl.value
    if (!el) return null
    const rect = el.getBoundingClientRect()
    if (rect.width <= 0 || rect.height <= 0) return null

    const clampedX = Math.max(rect.left + 6, Math.min(rect.right - 6, clientX))
    const clampedY = Math.max(rect.top + 6, Math.min(rect.bottom - 6, clientY))

    const hit = document.elementFromPoint(clampedX, clampedY)?.closest('.j-item[data-item-index]') as HTMLElement | null
    if (hit && el.contains(hit)) {
      const parsed = Number(hit.dataset.itemIndex)
      if (Number.isInteger(parsed) && parsed >= 0) return parsed
    }

    // 指针落在卡片间隙或容器外侧时，在当前已渲染卡片中按行优先找最近卡片
    const cards = el.querySelectorAll<HTMLElement>('.j-item[data-item-index]')
    if (cards.length === 0) return null

    let bestIndex: number | null = null
    let bestDy = Number.POSITIVE_INFINITY
    let bestDx = Number.POSITIVE_INFINITY

    for (let i = 0; i < cards.length; i++) {
      const card = cards[i]
      const r = card.getBoundingClientRect()
      const idx = Number(card.dataset.itemIndex)
      if (!Number.isInteger(idx) || idx < 0) continue

      const dy = clampedY < r.top ? r.top - clampedY : clampedY > r.bottom ? clampedY - r.bottom : 0
      const dx = clampedX < r.left ? r.left - clampedX : clampedX > r.right ? clampedX - r.right : 0

      if (dy < bestDy - 1 || (Math.abs(dy - bestDy) <= 1 && dx < bestDx)) {
        bestDy = dy
        bestDx = dx
        bestIndex = idx
      }
    }

    return bestIndex
  }

  function updateRangeFromPointer() {
    if (!dragMoved) return
    const idx = resolveItemIndexAtPoint(lastPointerX, lastPointerY)
    if (idx !== null) {
      applyRange(idx)
    }
  }

  function computeEdgeScroll(): { dir: -1 | 0 | 1; edgeFactor: number } {
    const el = scrollEl.value
    if (!el || !dragMoved) return { dir: 0, edgeFactor: 0 }
    const rect = el.getBoundingClientRect()
    const distFromBottom = rect.bottom - lastPointerY
    if (distFromBottom < EDGE_ZONE_PX) {
      const raw = (EDGE_ZONE_PX - distFromBottom) / EDGE_ZONE_PX
      return { dir: 1, edgeFactor: Math.max(0.25, Math.min(1.35, raw)) }
    }
    const distFromTop = lastPointerY - rect.top
    if (distFromTop < EDGE_ZONE_PX) {
      const raw = (EDGE_ZONE_PX - distFromTop) / EDGE_ZONE_PX
      return { dir: -1, edgeFactor: Math.max(0.25, Math.min(1.35, raw)) }
    }
    return { dir: 0, edgeFactor: 0 }
  }

  function stepAutoScroll(now: number) {
    autoScrollRafId = null
    if (!dragTracking || !dragMoved || !selectMode.value) {
      stopAutoScroll()
      return
    }
    const el = scrollEl.value
    if (!el) {
      stopAutoScroll()
      return
    }

    const { dir, edgeFactor } = computeEdgeScroll()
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

    const elapsed = now - autoScrollStartTs
    let speed = SCROLL_BASE_SPEED_PX_S
    if (elapsed > SCROLL_ACCEL_DELAY_MS) {
      const ramp = Math.min(1, (elapsed - SCROLL_ACCEL_DELAY_MS) / SCROLL_RAMP_DURATION_MS)
      speed = SCROLL_BASE_SPEED_PX_S + (SCROLL_MAX_SPEED_PX_S - SCROLL_BASE_SPEED_PX_S) * (ramp * ramp)
    }

    const prevTop = el.scrollTop
    const maxScrollTop = Math.max(0, el.scrollHeight - el.clientHeight)
    const nextTop = Math.max(0, Math.min(maxScrollTop, prevTop + dir * speed * edgeFactor * dtSec))
    if (nextTop !== prevTop) {
      el.scrollTop = nextTop
      updateRangeFromPointer()
    }

    autoScrollRafId = requestAnimationFrame(stepAutoScroll)
  }

  function ensureAutoScrollLoop() {
    if (!dragMoved) return
    const { dir } = computeEdgeScroll()
    if (dir === 0) {
      stopAutoScroll()
      return
    }
    if (autoScrollRafId === null) {
      autoScrollRafId = requestAnimationFrame(stepAutoScroll)
    }
  }

  function activateDragSelect() {
    if (dragMoved) return
    dragMoved = true
    isDragSelecting.value = true
    onDragActivate?.()
    if (dragStartIndex >= 0) {
      applyRange(dragStartIndex)
    }
  }

  function onGlobalPointerMove(ev: PointerEvent) {
    if (!dragTracking) return
    lastPointerX = ev.clientX
    lastPointerY = ev.clientY
    if (!dragMoved) {
      if (Math.hypot(ev.clientX - dragStartX, ev.clientY - dragStartY) > DRAG_ACTIVATE_DIST_PX) {
        activateDragSelect()
      } else {
        return
      }
    }
    updateRangeFromPointer()
    ensureAutoScrollLoop()
  }

  function endDragSelect(fromUserRelease = true) {
    if (!dragTracking) return
    const hadDrag = dragMoved
    stopAutoScroll()
    dragTracking = false
    dragMoved = false
    isDragSelecting.value = false
    dragStartIndex = -1
    dragLastRangeMin = -1
    dragLastRangeMax = -1
    dragBaselineSelected.clear()
    window.removeEventListener('pointermove', onGlobalPointerMove)
    window.removeEventListener('pointerup', onGlobalPointerUp)
    window.removeEventListener('pointercancel', onGlobalPointerCancel)
    window.removeEventListener('blur', onGlobalPointerCancel)
    if (fromUserRelease && hadDrag) {
      suppressNextClick = true
      if (suppressClickTimer) clearTimeout(suppressClickTimer)
      suppressClickTimer = setTimeout(() => {
        suppressNextClick = false
        suppressClickTimer = null
      }, 0)
    }
  }

  function onGlobalPointerUp() {
    endDragSelect(true)
  }

  function onGlobalPointerCancel() {
    endDragSelect(false)
  }

  function onCardPointerDown(ev: PointerEvent, index: number, item: WorkItem) {
    if (!selectMode.value || ev.button !== 0) return
    const target = ev.target as HTMLElement | null
    if (target?.closest('.heart-btn, .j-cell-actions')) return
    ev.preventDefault()

    dragTracking = true
    dragMoved = false
    dragStartIndex = index
    dragTargetSelected = !isItemSelected(item)
    dragLastRangeMin = -1
    dragLastRangeMax = -1
    dragStartX = ev.clientX
    dragStartY = ev.clientY
    lastPointerX = ev.clientX
    lastPointerY = ev.clientY

    dragBaselineSelected.clear()
    const list = items.value
    for (let i = 0; i < list.length; i++) {
      const it = list[i]
      dragBaselineSelected.set(itemKey(it), isItemSelected(it))
    }

    window.addEventListener('pointermove', onGlobalPointerMove)
    window.addEventListener('pointerup', onGlobalPointerUp)
    window.addEventListener('pointercancel', onGlobalPointerCancel)
    window.addEventListener('blur', onGlobalPointerCancel)
  }

  function onCardPointerEnter(index: number) {
    if (!dragTracking || !selectMode.value) return
    if (!dragMoved) {
      activateDragSelect()
    }
    applyRange(index)
  }

  function consumeSuppressedClick(): boolean {
    if (!suppressNextClick) return false
    suppressNextClick = false
    return true
  }

  watch(selectMode, (enabled) => {
    if (!enabled) endDragSelect(false)
  })

  onBeforeUnmount(() => {
    endDragSelect(false)
    if (suppressClickTimer) clearTimeout(suppressClickTimer)
  })

  return {
    isDragSelecting,
    onCardPointerDown,
    onCardPointerEnter,
    endDragSelect,
    consumeSuppressedClick,
  }
}
