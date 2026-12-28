// @role: 横向画廊多层可视探测与缩略图自愈 Composable（含纯函数判定）
import { nextTick, onBeforeUnmount, watch, type ComputedRef, type Ref } from 'vue'
import { subscribeLibraryDelta } from '../libraryDeltaBus.ts'
import type { SpatialRailCard } from './spatialRailLayoutCore.ts'

export interface RectLike {
  left: number
  top: number
  right: number
  bottom: number
}

export type CardHealAction =
  | 'ok'
  | 'hydrate-loaded'
  | 'enqueue'
  | 'retry-broken'
  | 'skip-active'
  | 'skip-failed'

export interface MountedCardDomStateInput {
  isLoadedKey: boolean
  imgPresent: boolean
  imgComplete: boolean
  imgNaturalWidth: number
  hasCache: boolean
  inFlight: boolean
  queued: boolean
  failed: boolean
  canRetryFailed: boolean
}

export interface WatchdogHealInput {
  paused: boolean
  interactionActive: boolean
  missingCount: number
  activeCount: number
}

export interface RailViewportProbeConfig {
  intersectionMarginPx: number
  settleDelayMs: number
  watchdogDelaysMs: readonly number[]
}

export const DEFAULT_PROBE_CONFIG: Readonly<RailViewportProbeConfig> = {
  intersectionMarginPx: 120,
  settleDelayMs: 90,
  watchdogDelaysMs: [180, 520],
}

export type ProbeReason = 'resume' | 'pointerup' | 'inertia-stop' | 'settle' | 'resize' | 'watchdog' | 'manual'

export interface UseRailViewportProbeOptions {
  scrollEl: Ref<HTMLElement | null>
  visibleCards: ComputedRef<SpatialRailCard[]>
  itemsLength?: Ref<number | undefined>
  paused: Ref<boolean | undefined>
  isInteractionActive: () => boolean
  isLoadedKey: (cardKey: string) => boolean
  isCardFailed: (card: SpatialRailCard) => boolean
  hasCardCache: (card: SpatialRailCard) => boolean
  isCardInFlight: (card: SpatialRailCard) => boolean
  isCardQueued: (card: SpatialRailCard) => boolean
  canRetryCard: (card: SpatialRailCard) => boolean
  onHydrateLoaded: (cardKey: string) => void
  onRetryBroken: (card: SpatialRailCard) => boolean
  onFileSaved?: (source: string, workIds: number[]) => number | void
  onHealIndices: (indices: number[], reason: 'resume' | 'probe' | 'settle' | 'inertia-stop' | 'manual') => number
  config?: Partial<RailViewportProbeConfig>
}

/** 判定卡片矩形是否与视口矩形（含水平扩展容差）相交 */
export function isRectIntersectingViewport(
  rect: RectLike,
  viewport: RectLike,
  marginPx = 0,
): boolean {
  if (
    !Number.isFinite(rect.left) ||
    !Number.isFinite(rect.right) ||
    !Number.isFinite(rect.top) ||
    !Number.isFinite(rect.bottom) ||
    !Number.isFinite(viewport.left) ||
    !Number.isFinite(viewport.right) ||
    !Number.isFinite(viewport.top) ||
    !Number.isFinite(viewport.bottom)
  ) {
    return false
  }
  const pad = Number.isFinite(marginPx) ? Math.max(0, marginPx) : 0
  return (
    rect.right >= viewport.left - pad &&
    rect.left <= viewport.right + pad &&
    rect.bottom >= viewport.top &&
    rect.top <= viewport.bottom
  )
}

/** 根据 DOM <img> 状态与队列账本判定可视卡片的自愈动作 */
export function classifyMountedCardDomState(input: MountedCardDomStateInput): CardHealAction {
  if (input.imgPresent && input.imgComplete && input.imgNaturalWidth > 0) {
    return input.isLoadedKey ? 'ok' : 'hydrate-loaded'
  }
  if (input.imgPresent && input.imgComplete && input.imgNaturalWidth === 0) {
    return input.canRetryFailed ? 'retry-broken' : 'skip-failed'
  }
  if (input.inFlight || input.queued) {
    return 'skip-active'
  }
  if (!input.hasCache) {
    if (input.failed && !input.canRetryFailed) return 'skip-failed'
    return 'enqueue'
  }
  return 'ok'
}

/** 判定当前可视卡片中是否存在匹配 `(source, workIds)` 的条目 */
export function hasVisibleCardMatchingDelta(
  cards: readonly SpatialRailCard[],
  source: string,
  workIds: readonly number[],
): boolean {
  const srcLower = typeof source === 'string' ? source.trim().toLowerCase() : ''
  if (!srcLower || workIds.length === 0 || cards.length === 0) return false
  const idSet = new Set<number>()
  for (let i = 0; i < workIds.length; i++) {
    const id = workIds[i]
    if (Number.isInteger(id) && id > 0) idSet.add(id)
  }
  if (idSet.size === 0) return false
  for (let i = 0; i < cards.length; i++) {
    const item = cards[i].item
    if ((item.source || '').trim().toLowerCase() === srcLower && idSet.has(item.id)) return true
  }
  return false
}

/** 判定稳定期 watchdog 是否需要继续调度复查补载 */
export function shouldTriggerWatchdogHeal(input: WatchdogHealInput): boolean {
  if (input.paused || input.interactionActive) return false
  return input.missingCount > 0 || input.activeCount > 0
}

function mapProbeReason(
  reason: ProbeReason,
): 'resume' | 'probe' | 'settle' | 'inertia-stop' | 'manual' {
  if (reason === 'resume') return 'resume'
  if (reason === 'settle') return 'settle'
  if (reason === 'inertia-stop') return 'inertia-stop'
  if (reason === 'manual') return 'manual'
  return 'probe'
}

function parseCardIndex(el: Element): number | null {
  const raw = el.getAttribute('data-item-index')
  if (!raw) return null
  const idx = Number.parseInt(raw, 10)
  return Number.isInteger(idx) && idx >= 0 ? idx : null
}

/**
 * 多层主动可视探测与自愈 Composable：
 * 1. IntersectionObserver 零 reflow 追踪真实进入视口的已挂载卡片；
 * 2. MutationObserver 自动接管虚拟切片新挂载的卡片节点；
 * 3. 仅在非热路径触发点（恢复、刹停、抬起、静止、缩放、短暂 watchdog）校验 DOM <img> 状态并强行补队。
 */
export function useRailViewportProbe(options: UseRailViewportProbeOptions) {
  const cfg: RailViewportProbeConfig = {
    intersectionMarginPx: options.config?.intersectionMarginPx ?? DEFAULT_PROBE_CONFIG.intersectionMarginPx,
    settleDelayMs: options.config?.settleDelayMs ?? DEFAULT_PROBE_CONFIG.settleDelayMs,
    watchdogDelaysMs: options.config?.watchdogDelaysMs ?? DEFAULT_PROBE_CONFIG.watchdogDelaysMs,
  }

  const observedVisibleIndices = new Set<number>()
  let intersectionObserver: IntersectionObserver | null = null
  let mutationObserver: MutationObserver | null = null
  let resizeObserver: ResizeObserver | null = null
  let observeSyncScheduled = false
  let probeTimer: ReturnType<typeof setTimeout> | null = null
  let watchdogTimer: ReturnType<typeof setTimeout> | null = null
  let watchdogStep = 0
  let disposed = false

  function clearProbeTimer(): void {
    if (probeTimer !== null) {
      clearTimeout(probeTimer)
      probeTimer = null
    }
  }

  function clearWatchdogTimer(): void {
    if (watchdogTimer !== null) {
      clearTimeout(watchdogTimer)
      watchdogTimer = null
    }
  }

  function clearTimers(): void {
    clearProbeTimer()
    clearWatchdogTimer()
  }

  function disconnectObservers(): void {
    if (intersectionObserver) {
      intersectionObserver.disconnect()
      intersectionObserver = null
    }
    if (mutationObserver) {
      mutationObserver.disconnect()
      mutationObserver = null
    }
    if (resizeObserver) {
      resizeObserver.disconnect()
      resizeObserver = null
    }
    observedVisibleIndices.clear()
    observeSyncScheduled = false
  }

  function syncObservedCardElements(): void {
    observeSyncScheduled = false
    const io = intersectionObserver
    const el = options.scrollEl.value
    if (disposed || !io || !el) return
    io.disconnect()
    observedVisibleIndices.clear()
    const nodes = el.querySelectorAll('.rail-card[data-item-index]')
    for (let i = 0; i < nodes.length; i++) {
      io.observe(nodes[i])
    }
  }

  function scheduleObserveSync(): void {
    if (disposed || observeSyncScheduled || !intersectionObserver) return
    observeSyncScheduled = true
    if (typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(syncObservedCardElements)
    } else {
      queueMicrotask(syncObservedCardElements)
    }
  }

  function attachObservers(el: HTMLElement): void {
    disconnectObservers()
    if (typeof IntersectionObserver !== 'undefined') {
      intersectionObserver = new IntersectionObserver(
        (entries) => {
          for (let i = 0; i < entries.length; i++) {
            const entry = entries[i]
            const idx = parseCardIndex(entry.target)
            if (idx === null) continue
            if (entry.isIntersecting) observedVisibleIndices.add(idx)
            else observedVisibleIndices.delete(idx)
          }
        },
        {
          root: el,
          rootMargin: `0px ${cfg.intersectionMarginPx}px 0px ${cfg.intersectionMarginPx}px`,
          threshold: 0.01,
        },
      )
      syncObservedCardElements()
    }

    if (typeof MutationObserver !== 'undefined') {
      mutationObserver = new MutationObserver(() => {
        scheduleObserveSync()
      })
      mutationObserver.observe(el, { childList: true, subtree: true })
    }

    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(() => {
        scheduleProbe('resize', 40)
      })
      resizeObserver.observe(el)
    }
  }

  function scheduleNextWatchdog(): void {
    clearWatchdogTimer()
    if (disposed || options.paused.value) return
    if (watchdogStep >= cfg.watchdogDelaysMs.length) return
    const delay = cfg.watchdogDelaysMs[watchdogStep]
    watchdogStep += 1
    watchdogTimer = setTimeout(() => {
      watchdogTimer = null
      probeNow('watchdog', true)
    }, delay)
  }

  function probeNow(reason: ProbeReason = 'manual', fromWatchdog = false): number {
    if (disposed || options.paused.value) return 0
    if (options.isInteractionActive()) return 0
    const el = options.scrollEl.value
    if (!el) return 0

    const mappedReason = mapProbeReason(reason)
    const cards = options.visibleCards.value
    if (cards.length === 0) {
      return options.onHealIndices([], mappedReason)
    }

    const cardByIndex = new Map<number, SpatialRailCard>()
    for (let i = 0; i < cards.length; i++) {
      cardByIndex.set(cards[i].index, cards[i])
    }

    const vpRect = el.getBoundingClientRect()
    const hasVpRect = vpRect.width > 0 && vpRect.height > 0
    const cardEls = el.querySelectorAll('.rail-card[data-item-index]')
    const healIndices: number[] = []
    const seenIndices = new Set<number>()
    let activeCount = 0
    let missingCount = 0

    for (let i = 0; i < cardEls.length; i++) {
      const cardEl = cardEls[i] as HTMLElement
      const idx = parseCardIndex(cardEl)
      if (idx === null) continue
      const card = cardByIndex.get(idx)
      if (!card) continue

      const isObserved = observedVisibleIndices.has(idx)
      const isGeomVisible = hasVpRect
        ? isRectIntersectingViewport(
            cardEl.getBoundingClientRect(),
            vpRect,
            cfg.intersectionMarginPx * 0.5,
          )
        : false
      if (!isObserved && !isGeomVisible) continue

      seenIndices.add(idx)
      const imgEl = cardEl.querySelector('img.rail-img') as HTMLImageElement | null
      const inFlight = options.isCardInFlight(card)
      const queued = options.isCardQueued(card)
      if (inFlight || queued) activeCount += 1

      const action = classifyMountedCardDomState({
        isLoadedKey: options.isLoadedKey(card.key),
        imgPresent: Boolean(imgEl),
        imgComplete: Boolean(imgEl?.complete),
        imgNaturalWidth: imgEl?.naturalWidth ?? 0,
        hasCache: options.hasCardCache(card),
        inFlight,
        queued,
        failed: options.isCardFailed(card),
        canRetryFailed: options.canRetryCard(card),
      })

      if (action === 'hydrate-loaded') {
        options.onHydrateLoaded(card.key)
      } else if (action === 'retry-broken') {
        missingCount += 1
        options.onRetryBroken(card)
      } else if (action === 'enqueue') {
        missingCount += 1
        healIndices.push(idx)
      }
    }

    const healed = options.onHealIndices(healIndices, mappedReason)
    if (!fromWatchdog) {
      watchdogStep = 0
    }
    if (
      shouldTriggerWatchdogHeal({
        paused: Boolean(options.paused.value),
        interactionActive: options.isInteractionActive(),
        missingCount: missingCount + healed,
        activeCount,
      })
    ) {
      scheduleNextWatchdog()
    }
    return healed
  }

  function scheduleProbe(reason: ProbeReason, delayMs = cfg.settleDelayMs): void {
    clearProbeTimer()
    if (disposed || options.paused.value) return
    if (reason !== 'watchdog') watchdogStep = 0
    if (delayMs <= 0) {
      void nextTick(() => probeNow(reason))
      return
    }
    probeTimer = setTimeout(() => {
      probeTimer = null
      probeNow(reason)
    }, delayMs)
  }

  function triggerProbeNow(reason: ProbeReason = 'manual'): number {
    clearProbeTimer()
    watchdogStep = 0
    if (disposed || options.paused.value) return 0
    syncObservedCardElements()
    return probeNow(reason)
  }

  function notifyScrollActivity(): void {
    clearWatchdogTimer()
    watchdogStep = 0
    scheduleProbe('settle', cfg.settleDelayMs + 50)
  }

  if (options.itemsLength) {
    watch(options.itemsLength, (len, prevLen) => {
      if (typeof len !== 'number' || len === prevLen || len <= 0) return
      if (disposed || options.paused.value) return
      void nextTick(() => {
        if (disposed || options.paused.value) return
        syncObservedCardElements()
        probeNow('settle')
      })
    })
  }

  const unsubLibraryDelta = subscribeLibraryDelta((payload) => {
    if (disposed || payload.file_saved_work_ids.length === 0) return
    const matched = options.onFileSaved?.(payload.source, payload.file_saved_work_ids)
    const shouldProbe =
      typeof matched === 'number'
        ? matched > 0
        : hasVisibleCardMatchingDelta(options.visibleCards.value, payload.source, payload.file_saved_work_ids)
    if (!shouldProbe || options.paused.value) return
    void nextTick(() => {
      if (disposed || options.paused.value) return
      triggerProbeNow('manual')
    })
  })

  watch(
    options.scrollEl,
    (el) => {
      if (el) attachObservers(el)
      else disconnectObservers()
    },
    { immediate: true },
  )

  watch(
    () => Boolean(options.paused.value),
    (isPaused, wasPaused) => {
      if (isPaused) {
        clearTimers()
        return
      }
      if (wasPaused) {
        watchdogStep = 0
        void nextTick(() => {
          syncObservedCardElements()
          probeNow('resume')
        })
      }
    },
  )

  onBeforeUnmount(() => {
    disposed = true
    unsubLibraryDelta()
    clearTimers()
    disconnectObservers()
  })

  return {
    probeNow,
    triggerProbeNow,
    scheduleProbe,
    notifyScrollActivity,
    syncObservedCardElements,
    clearTimers,
  }
}
