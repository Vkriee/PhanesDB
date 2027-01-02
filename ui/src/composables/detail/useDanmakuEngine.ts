// @role: 长视频弹幕 Canvas 渲染引擎与自适应轨道调度

import { computed, onUnmounted, ref, watch, type Ref } from 'vue'
import { fetchWorkDanmaku, type DanmakuTuple } from '../../api/videoSidecars.ts'
import type { LongVideoPreferences } from '../../types.ts'
import {
  createLatestRequestGuard,
  DanmakuTrackScheduler,
  type DanmakuScheduleOptions,
} from './danmakuScheduler.ts'

export interface UseDanmakuEngineOptions {
  canvasRef: Ref<HTMLCanvasElement | null>
  playing: Ref<boolean>
  enabled: Ref<boolean>
  getTimeMs: () => number
  prefs: Ref<LongVideoPreferences>
  subtitleSafeBottomPx?: Ref<number> | number
}

function readThemeDanmakuColors(canvas: HTMLCanvasElement): { fg: string; scrim: string } {
  const cs = getComputedStyle(canvas)
  const rootCs = getComputedStyle(document.documentElement)
  const fg = cs.getPropertyValue('--media-fg').trim() || rootCs.getPropertyValue('--media-fg').trim() || 'currentColor'
  const scrim = cs.getPropertyValue('--media-scrim').trim() || rootCs.getPropertyValue('--media-scrim').trim()
  return { fg, scrim }
}

function formatDanmakuColor(colorInt: number, defaultFg: string): string {
  if (!Number.isFinite(colorInt) || colorInt <= 0 || colorInt === 0xffffff) {
    return defaultFg
  }
  const r = (colorInt >> 16) & 0xff
  const g = (colorInt >> 8) & 0xff
  const b = colorInt & 0xff
  return `rgb(${r}, ${g}, ${b})`
}

export function useDanmakuEngine(options: UseDanmakuEngineOptions) {
  const { canvasRef, playing, enabled, getTimeMs, prefs, subtitleSafeBottomPx } = options

  const items = ref<DanmakuTuple[]>([])
  const loading = ref(false)
  const count = computed(() => items.value.length)

  const requestGuard = createLatestRequestGuard()
  let rafId: number | null = null
  let resizeObserver: ResizeObserver | null = null
  let themeObserver: MutationObserver | null = null
  let viewportW = 0
  let viewportH = 0
  let lastRenderTimeMs = -1
  let cachedFg = 'currentColor'
  let cachedScrim = ''

  function refreshThemeColors(): void {
    const canvas = canvasRef.value
    if (!canvas) return
    const next = readThemeDanmakuColors(canvas)
    cachedFg = next.fg
    cachedScrim = next.scrim
  }

  const scheduler = new DanmakuTrackScheduler((text, fontSize) => {
    const ctx = canvasRef.value?.getContext('2d')
    if (!ctx) return text.length * fontSize * 0.72
    ctx.font = `600 ${fontSize}px system-ui, -apple-system, "Segoe UI", sans-serif`
    return ctx.measureText(text).width
  })

  function buildScheduleOpts(): DanmakuScheduleOptions {
    const p = prefs.value
    const safeBottom = typeof subtitleSafeBottomPx === 'number'
      ? subtitleSafeBottomPx
      : (subtitleSafeBottomPx?.value ?? 48)
    return {
      area: p.danmaku_area,
      fontSize: p.danmaku_font_size,
      speed: p.danmaku_speed,
      blockTop: p.danmaku_block_top,
      blockBottom: p.danmaku_block_bottom,
      blockScroll: p.danmaku_block_scroll,
      blockColor: p.danmaku_block_color,
      subtitleSafeBottomPx: safeBottom,
    }
  }

  function syncCanvasSize(): void {
    const canvas = canvasRef.value
    if (!canvas) return
    const rect = canvas.getBoundingClientRect()
    const w = Math.max(0, Math.round(rect.width))
    const h = Math.max(0, Math.round(rect.height))
    const dpr = Math.max(1, window.devicePixelRatio || 1)
    viewportW = w
    viewportH = h
    const targetW = Math.round(w * dpr)
    const targetH = Math.round(h * dpr)
    if (canvas.width !== targetW || canvas.height !== targetH) {
      canvas.width = targetW
      canvas.height = targetH
    }
    refreshThemeColors()
  }

  function clearCanvas(): void {
    const canvas = canvasRef.value
    if (!canvas) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return
    ctx.setTransform(1, 0, 0, 1, 0, 0)
    ctx.clearRect(0, 0, canvas.width, canvas.height)
  }

  function renderFrame(forceRebuild = false): void {
    const canvas = canvasRef.value
    if (!canvas) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return

    if (!enabled.value || items.value.length === 0 || viewportW <= 0 || viewportH <= 0) {
      clearCanvas()
      return
    }

    const nowMs = Math.max(0, getTimeMs())
    const opts = buildScheduleOpts()
    const jumped = forceRebuild || lastRenderTimeMs < 0 || nowMs < lastRenderTimeMs || nowMs - lastRenderTimeMs > 1500
    const active = jumped
      ? scheduler.rebuildAtTime(items.value, nowMs, viewportW, viewportH, opts)
      : scheduler.step(items.value, nowMs, viewportW, viewportH, opts)
    lastRenderTimeMs = nowMs

    const dpr = Math.max(1, window.devicePixelRatio || 1)
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
    ctx.clearRect(0, 0, viewportW, viewportH)

    if (active.length === 0) return

    const fg = cachedFg
    const scrim = cachedScrim
    const alpha = Math.min(1, Math.max(0.1, prefs.value.danmaku_opacity ?? 0.85))
    ctx.save()
    ctx.globalAlpha = alpha
    ctx.textBaseline = 'top'
    ctx.lineJoin = 'round'
    ctx.lineWidth = 2.4

    for (let i = 0; i < active.length; i++) {
      const d = active[i]
      ctx.font = `600 ${d.fontSize}px system-ui, -apple-system, "Segoe UI", sans-serif`
      if (scrim) {
        ctx.strokeStyle = scrim
        ctx.strokeText(d.text, d.x, d.y)
      }
      ctx.fillStyle = d.isColored ? formatDanmakuColor(d.colorInt, fg) : fg
      ctx.fillText(d.text, d.x, d.y)
    }

    ctx.restore()
  }

  function stopLoop(): void {
    if (rafId !== null) {
      cancelAnimationFrame(rafId)
      rafId = null
    }
  }

  function tick(): void {
    if (!playing.value || !enabled.value || items.value.length === 0) {
      rafId = null
      return
    }
    renderFrame(false)
    rafId = requestAnimationFrame(tick)
  }

  function ensureLoop(): void {
    if (playing.value && enabled.value && items.value.length > 0 && canvasRef.value) {
      if (rafId === null) {
        rafId = requestAnimationFrame(tick)
      }
    } else {
      stopLoop()
    }
  }

  async function load(workId: number, mediaIndex: number, source: string): Promise<void> {
    const req = requestGuard.next()
    stopLoop()
    loading.value = true
    items.value = []
    scheduler.clear()
    lastRenderTimeMs = -1
    clearCanvas()

    try {
      const res = await fetchWorkDanmaku(workId, mediaIndex, source, req.signal)
      if (!req.isCurrent()) return
      items.value = Array.isArray(res?.items) ? res.items : []
      syncCanvasSize()
      refreshThemeColors()
      renderFrame(true)
      ensureLoop()
    } catch (err) {
      if ((err as { name?: string })?.name === 'AbortError' || !req.isCurrent()) return
      items.value = []
      clearCanvas()
    } finally {
      if (req.isCurrent()) {
        loading.value = false
      }
    }
  }

  function seekTo(timeMs?: number): void {
    if (!enabled.value || items.value.length === 0) {
      clearCanvas()
      return
    }
    if (typeof timeMs === 'number' && Number.isFinite(timeMs)) {
      lastRenderTimeMs = timeMs
    }
    renderFrame(true)
  }

  function clear(): void {
    requestGuard.abort()
    stopLoop()
    loading.value = false
    items.value = []
    lastRenderTimeMs = -1
    scheduler.clear()
    clearCanvas()
  }

  watch(canvasRef, (el) => {
    resizeObserver?.disconnect()
    resizeObserver = null
    themeObserver?.disconnect()
    themeObserver = null
    if (!el) {
      stopLoop()
      return
    }
    syncCanvasSize()
    refreshThemeColors()
    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(() => {
        syncCanvasSize()
        renderFrame(true)
      })
      resizeObserver.observe(el)
    }
    if (typeof MutationObserver !== 'undefined' && typeof document !== 'undefined') {
      themeObserver = new MutationObserver(() => {
        refreshThemeColors()
        if (enabled.value && items.value.length > 0 && !playing.value) {
          renderFrame(true)
        }
      })
      themeObserver.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ['data-theme', 'data-theme-mode', 'class', 'style'],
      })
    }
    renderFrame(true)
    ensureLoop()
  }, { immediate: true })

  watch([playing, enabled, items], () => {
    if (!enabled.value) {
      stopLoop()
      clearCanvas()
      return
    }
    if (playing.value) {
      ensureLoop()
    } else {
      stopLoop()
      renderFrame(false)
    }
  })

  watch(
    () => [
      prefs.value.danmaku_opacity,
      prefs.value.danmaku_font_size,
      prefs.value.danmaku_area,
      prefs.value.danmaku_speed,
      prefs.value.danmaku_block_top,
      prefs.value.danmaku_block_bottom,
      prefs.value.danmaku_block_scroll,
      prefs.value.danmaku_block_color,
    ],
    () => {
      if (enabled.value && items.value.length > 0) {
        renderFrame(true)
      }
    },
  )

  onUnmounted(() => {
    clear()
    resizeObserver?.disconnect()
    resizeObserver = null
    themeObserver?.disconnect()
    themeObserver = null
  })

  return {
    items,
    loading,
    count,
    load,
    seekTo,
    renderFrame,
    clear,
  }
}
