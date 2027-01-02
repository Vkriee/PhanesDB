// @role: 弹幕轨道避让调度、二分定位、字幕区间查找与请求代际守卫（纯无 DOM 逻辑）

import type { DanmakuTuple, SubtitleCueTuple } from '../../api/videoSidecars.ts'

export type { DanmakuTuple, SubtitleCueTuple }

export type DanmakuMode = 'scroll' | 'top' | 'bottom'

export interface DanmakuFilterOptions {
  blockTop?: boolean
  blockBottom?: boolean
  blockScroll?: boolean
  blockColor?: boolean
}

export interface DanmakuScheduleOptions extends DanmakuFilterOptions {
  area?: number
  fontSize?: number
  speed?: number
  subtitleSafeBottomPx?: number
  maxActive?: number
  scrollDurationMs?: number
  fixedDurationMs?: number
}

export interface ActiveDanmaku {
  id: number
  mode: DanmakuMode
  text: string
  colorInt: number
  isColored: boolean
  fontSize: number
  trackIndex: number
  startMs: number
  durationMs: number
  x: number
  y: number
  width: number
  speedPxPerMs: number
}

export interface LatestRequestHandle {
  readonly generation: number
  readonly signal: AbortSignal
  isCurrent: () => boolean
}

export interface LatestRequestGuard {
  next: () => LatestRequestHandle
  isCurrent: (generation: number) => boolean
  abort: () => void
  currentGeneration: () => number
}

const DEFAULT_FONT_SIZE = 22
const DEFAULT_AREA = 0.5
const DEFAULT_SPEED = 1.0
const DEFAULT_SUBTITLE_SAFE_PX = 48
const DEFAULT_MAX_ACTIVE = 120
const DEFAULT_SCROLL_MS = 7500
const DEFAULT_FIXED_MS = 4200
const TOP_MARGIN_PX = 8
const TRACK_GAP_PX = 16
const WHITE_COLOR_INT = 0xffffff

export function createLatestRequestGuard(): LatestRequestGuard {
  let generation = 0
  let controller: AbortController | null = null

  return {
    next() {
      if (controller) {
        controller.abort()
      }
      generation += 1
      const gen = generation
      const nextCtrl = new AbortController()
      controller = nextCtrl
      return {
        generation: gen,
        signal: nextCtrl.signal,
        isCurrent: () => gen === generation && !nextCtrl.signal.aborted,
      }
    },
    isCurrent(gen: number) {
      return gen === generation && !(controller?.signal.aborted ?? false)
    },
    abort() {
      generation += 1
      if (controller) {
        controller.abort()
        controller = null
      }
    },
    currentGeneration() {
      return generation
    },
  }
}

export function binarySearchDanmakuIndex(items: ReadonlyArray<DanmakuTuple>, timeMs: number): number {
  let lo = 0
  let hi = items.length
  while (lo < hi) {
    const mid = (lo + hi) >> 1
    if (items[mid][0] < timeMs) lo = mid + 1
    else hi = mid
  }
  return lo
}

export function binarySearchSubtitleCue(cues: ReadonlyArray<SubtitleCueTuple>, timeMs: number): string {
  const n = cues.length
  if (n === 0 || !Number.isFinite(timeMs)) return ''
  let lo = 0
  let hi = n - 1
  let candidate = -1
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    if (cues[mid][0] <= timeMs) {
      candidate = mid
      lo = mid + 1
    } else {
      hi = mid - 1
    }
  }
  if (candidate < 0) return ''
  const cue = cues[candidate]
  return timeMs <= cue[1] ? cue[2] : ''
}

function estimateTextWidth(text: string, fontSize: number): number {
  let width = 0
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i)
    width += code > 0xff ? fontSize : fontSize * 0.58
  }
  return Math.max(fontSize, width)
}

function resolveMode(rawMode: number): DanmakuMode | null {
  if (rawMode === 1 || rawMode === 2 || rawMode === 3) return 'scroll'
  if (rawMode === 5) return 'top'
  if (rawMode === 4) return 'bottom'
  return null
}

function clamp(v: number, min: number, max: number): number {
  if (!Number.isFinite(v)) return min
  return Math.min(max, Math.max(min, v))
}

function computeScrollX(item: ActiveDanmaku, nowMs: number, viewportW: number): number {
  const elapsed = Math.max(0, nowMs - item.startMs)
  return viewportW - elapsed * item.speedPxPerMs
}

export class DanmakuTrackScheduler {
  private readonly measureTextFn: (text: string, fontSize: number) => number
  private active: ActiveDanmaku[] = []
  private scrollTrackLast: Array<ActiveDanmaku | null> = []
  private topTrackLast: Array<ActiveDanmaku | null> = []
  private bottomTrackLast: Array<ActiveDanmaku | null> = []
  private cursor = 0

  constructor(measureText?: (text: string, fontSize: number) => number) {
    this.measureTextFn = measureText ?? estimateTextWidth
  }

  clear(): void {
    this.active = []
    this.scrollTrackLast = []
    this.topTrackLast = []
    this.bottomTrackLast = []
    this.cursor = 0
  }

  getActive(): ReadonlyArray<ActiveDanmaku> {
    return this.active
  }

  getCursor(): number {
    return this.cursor
  }

  private pruneExpired(nowMs: number): void {
    if (this.active.length === 0) return
    const next: ActiveDanmaku[] = []
    for (let i = 0; i < this.active.length; i++) {
      const item = this.active[i]
      if (nowMs >= item.startMs && nowMs < item.startMs + item.durationMs) {
        next.push(item)
      }
    }
    this.active = next
    for (let i = 0; i < this.scrollTrackLast.length; i++) {
      const prev = this.scrollTrackLast[i]
      if (prev && (nowMs < prev.startMs || nowMs >= prev.startMs + prev.durationMs)) {
        this.scrollTrackLast[i] = null
      }
    }
    for (let i = 0; i < this.topTrackLast.length; i++) {
      const prev = this.topTrackLast[i]
      if (prev && (nowMs < prev.startMs || nowMs >= prev.startMs + prev.durationMs)) {
        this.topTrackLast[i] = null
      }
    }
    for (let i = 0; i < this.bottomTrackLast.length; i++) {
      const prev = this.bottomTrackLast[i]
      if (prev && (nowMs < prev.startMs || nowMs >= prev.startMs + prev.durationMs)) {
        this.bottomTrackLast[i] = null
      }
    }
  }

  private trySpawn(
    tuple: DanmakuTuple,
    id: number,
    viewportW: number,
    viewportH: number,
    opts: DanmakuScheduleOptions,
  ): void {
    const maxActive = Math.max(1, Math.trunc(opts.maxActive ?? DEFAULT_MAX_ACTIVE))
    if (this.active.length >= maxActive) return
    if (viewportW <= 0 || viewportH <= 0) return

    const mode = resolveMode(tuple[1])
    if (!mode) return
    if (mode === 'scroll' && opts.blockScroll) return
    if (mode === 'top' && opts.blockTop) return
    if (mode === 'bottom' && opts.blockBottom) return

    const colorInt = Number.isFinite(tuple[3]) ? Math.trunc(tuple[3]) : WHITE_COLOR_INT
    const isColored = colorInt > 0 && colorInt !== WHITE_COLOR_INT
    if (opts.blockColor && isColored) return

    const text = String(tuple[4] ?? '')
    if (!text) return

    const startMs = tuple[0]
    const baseFontSize = clamp(opts.fontSize ?? DEFAULT_FONT_SIZE, 12, 48)
    const itemScale = tuple[2] > 0 ? clamp(tuple[2] / 25, 0.75, 1.35) : 1
    const fontSize = Math.round(baseFontSize * itemScale)
    const lineHeight = Math.max(16, Math.round(baseFontSize * 1.32))
    const safeBottom = Math.max(0, opts.subtitleSafeBottomPx ?? DEFAULT_SUBTITLE_SAFE_PX)
    const area = clamp(opts.area ?? DEFAULT_AREA, 0.25, 1.0)
    const speed = clamp(opts.speed ?? DEFAULT_SPEED, 0.5, 2.0)

    const availableH = Math.max(0, viewportH - safeBottom - TOP_MARGIN_PX)
    if (availableH < lineHeight) return

    const scrollUsableH = Math.max(lineHeight, availableH * area)
    const scrollTracks = Math.max(1, Math.floor(scrollUsableH / lineHeight))
    const fixedTracks = Math.max(1, Math.floor(availableH / lineHeight))

    const width = this.measureTextFn(text, fontSize)

    if (mode === 'scroll') {
      const durationMs = Math.max(1500, Math.round((opts.scrollDurationMs ?? DEFAULT_SCROLL_MS) / speed))
      const speedPxPerMs = (viewportW + width) / durationMs
      let chosen = -1
      for (let t = 0; t < scrollTracks; t++) {
        const prev = this.scrollTrackLast[t] ?? null
        if (!prev) {
          chosen = t
          break
        }
        const prevX = computeScrollX(prev, startMs, viewportW)
        const prevRight = prevX + prev.width
        if (prevRight + TRACK_GAP_PX > viewportW) continue
        const prevEndMs = prev.startMs + prev.durationMs
        const currXAtPrevEnd = viewportW - (prevEndMs - startMs) * speedPxPerMs
        if (currXAtPrevEnd >= TRACK_GAP_PX) {
          chosen = t
          break
        }
      }
      if (chosen < 0) return
      const item: ActiveDanmaku = {
        id,
        mode,
        text,
        colorInt,
        isColored,
        fontSize,
        trackIndex: chosen,
        startMs,
        durationMs,
        x: viewportW,
        y: TOP_MARGIN_PX + chosen * lineHeight,
        width,
        speedPxPerMs,
      }
      this.scrollTrackLast[chosen] = item
      this.active.push(item)
      return
    }

    const durationMs = Math.max(1000, Math.round(opts.fixedDurationMs ?? DEFAULT_FIXED_MS))
    const x = Math.max(8, (viewportW - width) / 2)

    if (mode === 'top') {
      let chosen = -1
      for (let t = 0; t < fixedTracks; t++) {
        const prev = this.topTrackLast[t] ?? null
        if (!prev || startMs >= prev.startMs + prev.durationMs) {
          chosen = t
          break
        }
      }
      if (chosen < 0) return
      const item: ActiveDanmaku = {
        id,
        mode,
        text,
        colorInt,
        isColored,
        fontSize,
        trackIndex: chosen,
        startMs,
        durationMs,
        x,
        y: TOP_MARGIN_PX + chosen * lineHeight,
        width,
        speedPxPerMs: 0,
      }
      this.topTrackLast[chosen] = item
      this.active.push(item)
      return
    }

    let chosen = -1
    for (let t = 0; t < fixedTracks; t++) {
      const prev = this.bottomTrackLast[t] ?? null
      if (!prev || startMs >= prev.startMs + prev.durationMs) {
        chosen = t
        break
      }
    }
    if (chosen < 0) return
    const y = viewportH - safeBottom - (chosen + 1) * lineHeight
    if (y < TOP_MARGIN_PX) return
    const item: ActiveDanmaku = {
      id,
      mode,
      text,
      colorInt,
      isColored,
      fontSize,
      trackIndex: chosen,
      startMs,
      durationMs,
      x,
      y,
      width,
      speedPxPerMs: 0,
    }
    this.bottomTrackLast[chosen] = item
    this.active.push(item)
  }

  private updatePositions(nowMs: number, viewportW: number): void {
    for (let i = 0; i < this.active.length; i++) {
      const item = this.active[i]
      if (item.mode === 'scroll') {
        item.x = computeScrollX(item, nowMs, viewportW)
      }
    }
  }

  step(
    items: ReadonlyArray<DanmakuTuple>,
    nowMs: number,
    viewportW: number,
    viewportH: number,
    opts: DanmakuScheduleOptions = {},
  ): ReadonlyArray<ActiveDanmaku> {
    this.pruneExpired(nowMs)
    while (this.cursor < items.length && items[this.cursor][0] <= nowMs) {
      const tuple = items[this.cursor]
      this.trySpawn(tuple, this.cursor, viewportW, viewportH, opts)
      this.cursor += 1
    }
    this.updatePositions(nowMs, viewportW)
    return this.active
  }

  rebuildAtTime(
    items: ReadonlyArray<DanmakuTuple>,
    timeMs: number,
    viewportW: number,
    viewportH: number,
    opts: DanmakuScheduleOptions = {},
  ): ReadonlyArray<ActiveDanmaku> {
    this.clear()
    if (items.length === 0 || !Number.isFinite(timeMs) || timeMs < 0) return this.active

    const speed = clamp(opts.speed ?? DEFAULT_SPEED, 0.5, 2.0)
    const maxScrollMs = Math.max(1500, Math.round((opts.scrollDurationMs ?? DEFAULT_SCROLL_MS) / speed))
    const maxFixedMs = Math.max(1000, Math.round(opts.fixedDurationMs ?? DEFAULT_FIXED_MS))
    const windowMs = Math.max(maxScrollMs, maxFixedMs)

    const startIdx = binarySearchDanmakuIndex(items, Math.max(0, timeMs - windowMs))
    const endIdx = binarySearchDanmakuIndex(items, timeMs + 0.0001)

    for (let i = startIdx; i < endIdx; i++) {
      const tuple = items[i]
      this.pruneExpired(tuple[0])
      this.trySpawn(tuple, i, viewportW, viewportH, opts)
    }

    this.pruneExpired(timeMs)
    this.updatePositions(timeMs, viewportW)
    this.cursor = endIdx
    return this.active
  }
}
