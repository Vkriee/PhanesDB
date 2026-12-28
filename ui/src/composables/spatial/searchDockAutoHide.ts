// @role: 沉浸空间大图页底部搜索坞自动下沉显隐纯函数状态机

export const DOCK_BOTTOM_MARGIN_PX = 16
export const DOCK_PEEK_VISIBLE_PX = 16
export const DOCK_REVEAL_HOTZONE_PX = 42
export const DOCK_COLLAPSE_DELAY_MS = 280
export const DOCK_MAX_HIDDEN_OFFSET_PX = 420
export const DOCK_DETAIL_SAFE_BOTTOM_PX = 56
export const DOCK_MIN_PEEK_VISIBLE_PX = 12

export interface DockHiddenOffsetOptions {
  bottomOffsetPx?: number
  peekPx?: number
  maxOffsetPx?: number
}

export interface DockInteractionSnapshot {
  hovered: boolean
  focused: boolean
  dropdownOpen: boolean
}

export interface DockAutoHideInputs extends DockInteractionSnapshot {
  detailOpen: boolean
  pointerInHotzone: boolean
  aiBusy: boolean
  overlayOpen?: boolean
}

export interface DockAutoHideState {
  revealed: boolean
  autoHidden: boolean
  shouldScheduleCollapse: boolean
  shouldCancelCollapse: boolean
}

export function computeDockHiddenOffsetPx(
  dockHeightPx: number,
  options: DockHiddenOffsetOptions = {},
): number {
  if (!Number.isFinite(dockHeightPx) || dockHeightPx <= 0) return 0
  const bottomOffsetPx = Number.isFinite(options.bottomOffsetPx)
    ? Math.max(0, options.bottomOffsetPx as number)
    : DOCK_BOTTOM_MARGIN_PX
  const rawPeekPx = Number.isFinite(options.peekPx)
    ? (options.peekPx as number)
    : DOCK_PEEK_VISIBLE_PX
  const peekPx = Math.max(DOCK_MIN_PEEK_VISIBLE_PX, rawPeekPx)
  const maxOffsetPx = Number.isFinite(options.maxOffsetPx)
    ? Math.max(0, options.maxOffsetPx as number)
    : DOCK_MAX_HIDDEN_OFFSET_PX

  const offset = dockHeightPx + bottomOffsetPx - peekPx
  if (offset <= 0) return 0
  return Math.round(Math.min(offset, maxOffsetPx))
}

export function isPointerInDockRevealHotzone(
  clientY: number,
  viewportHeight: number,
  hotzonePx: number = DOCK_REVEAL_HOTZONE_PX,
): boolean {
  if (
    !Number.isFinite(clientY) ||
    !Number.isFinite(viewportHeight) ||
    !Number.isFinite(hotzonePx) ||
    viewportHeight <= 0 ||
    hotzonePx <= 0
  ) {
    return false
  }
  if (clientY < 0 || clientY > viewportHeight) return false
  return viewportHeight - clientY <= hotzonePx
}

export function isDockInteractionLocked(
  inputs: Pick<DockAutoHideInputs, 'hovered' | 'focused' | 'dropdownOpen' | 'aiBusy'>,
): boolean {
  return Boolean(inputs.hovered || inputs.focused || inputs.dropdownOpen || inputs.aiBusy)
}

export function shouldDockStayRevealed(inputs: DockAutoHideInputs): boolean {
  if (!inputs.detailOpen) return true
  if (isDockInteractionLocked(inputs)) return true
  return Boolean(inputs.pointerInHotzone && !inputs.overlayOpen)
}

export function resolveDockAutoHideEnterDetail(inputs: DockAutoHideInputs): DockAutoHideState {
  if (!inputs.detailOpen || shouldDockStayRevealed(inputs)) {
    return {
      revealed: true,
      autoHidden: false,
      shouldScheduleCollapse: false,
      shouldCancelCollapse: true,
    }
  }
  return {
    revealed: false,
    autoHidden: true,
    shouldScheduleCollapse: false,
    shouldCancelCollapse: true,
  }
}

export function evaluateDockAutoHideState(
  inputs: DockAutoHideInputs,
  currentRevealed: boolean,
): DockAutoHideState {
  if (!inputs.detailOpen || shouldDockStayRevealed(inputs)) {
    return {
      revealed: true,
      autoHidden: false,
      shouldScheduleCollapse: false,
      shouldCancelCollapse: true,
    }
  }
  if (currentRevealed) {
    return {
      revealed: true,
      autoHidden: false,
      shouldScheduleCollapse: true,
      shouldCancelCollapse: false,
    }
  }
  return {
    revealed: false,
    autoHidden: true,
    shouldScheduleCollapse: false,
    shouldCancelCollapse: true,
  }
}

export function resolveDockAutoHideCollapseTimeout(inputs: DockAutoHideInputs): DockAutoHideState {
  if (!inputs.detailOpen || shouldDockStayRevealed(inputs)) {
    return {
      revealed: true,
      autoHidden: false,
      shouldScheduleCollapse: false,
      shouldCancelCollapse: true,
    }
  }
  return {
    revealed: false,
    autoHidden: true,
    shouldScheduleCollapse: false,
    shouldCancelCollapse: false,
  }
}

export interface DockAutoHideControllerState {
  revealed: boolean
  autoHidden: boolean
  pointerInHotzone: boolean
}

export interface DockAutoHideControllerOptions {
  collapseDelayMs?: number
  setTimer?: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>
  clearTimer?: (id: ReturnType<typeof setTimeout>) => void
  onChange: (state: DockAutoHideControllerState) => void
}

export interface DockAutoHideController {
  setDetailOpen(open: boolean): void
  setPointerInHotzone(inZone: boolean): void
  setInteraction(snapshot: DockInteractionSnapshot): void
  setAiBusy(busy: boolean): void
  setOverlayOpen(open: boolean): void
  getState(): DockAutoHideControllerState
  dispose(): void
}

export function createDockAutoHideController(
  options: DockAutoHideControllerOptions,
): DockAutoHideController {
  const delayMs = options.collapseDelayMs ?? DOCK_COLLAPSE_DELAY_MS
  const schedule = options.setTimer ?? ((fn, ms) => setTimeout(fn, ms))
  const cancel = options.clearTimer ?? ((id) => clearTimeout(id))
  const inputs: DockAutoHideInputs = {
    detailOpen: false,
    pointerInHotzone: false,
    hovered: false,
    focused: false,
    dropdownOpen: false,
    aiBusy: false,
    overlayOpen: false,
  }
  let revealed = true
  let collapseTimer: ReturnType<typeof setTimeout> | null = null

  function clearCollapseTimer(): void {
    if (collapseTimer !== null) {
      cancel(collapseTimer)
      collapseTimer = null
    }
  }

  function snapshot(): DockAutoHideControllerState {
    return {
      revealed,
      autoHidden: inputs.detailOpen && !revealed,
      pointerInHotzone: inputs.pointerInHotzone,
    }
  }

  function apply(next: DockAutoHideState): void {
    const prevHidden = inputs.detailOpen && !revealed
    const prevRevealed = revealed
    revealed = next.revealed
    if (next.shouldCancelCollapse) clearCollapseTimer()
    if (next.shouldScheduleCollapse && collapseTimer === null) {
      collapseTimer = schedule(() => {
        collapseTimer = null
        apply(resolveDockAutoHideCollapseTimeout(inputs))
      }, delayMs)
    }
    const nextHidden = inputs.detailOpen && !revealed
    if (prevRevealed !== revealed || prevHidden !== nextHidden) {
      options.onChange(snapshot())
    }
  }

  function sync(enteringDetail = false): void {
    apply(enteringDetail ? resolveDockAutoHideEnterDetail(inputs) : evaluateDockAutoHideState(inputs, revealed))
  }

  return {
    setDetailOpen(open: boolean): void {
      if (open === inputs.detailOpen) return
      const entering = open && !inputs.detailOpen
      inputs.detailOpen = open
      if (!open) inputs.pointerInHotzone = false
      sync(entering)
    },
    setPointerInHotzone(inZone: boolean): void {
      if (inZone === inputs.pointerInHotzone) return
      inputs.pointerInHotzone = inZone
      if (inputs.detailOpen) sync(false)
    },
    setInteraction(next: DockInteractionSnapshot): void {
      inputs.hovered = next.hovered
      inputs.focused = next.focused
      inputs.dropdownOpen = next.dropdownOpen
      if (inputs.detailOpen) sync(false)
    },
    setAiBusy(busy: boolean): void {
      if (busy === inputs.aiBusy) return
      inputs.aiBusy = busy
      if (inputs.detailOpen) sync(false)
    },
    setOverlayOpen(open: boolean): void {
      if (open === Boolean(inputs.overlayOpen)) return
      inputs.overlayOpen = open
      if (inputs.detailOpen) sync(false)
    },
    getState: snapshot,
    dispose: clearCollapseTimer,
  }
}
