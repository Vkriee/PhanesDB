<!-- @role: 沉浸空间动态壁纸渲染层（极光画布与206本地媒体流） -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch, type CSSProperties } from 'vue'
import {
  buildWallpaperMediaUrl,
  createWallpaperVersionToken,
  onWallpaperReload,
} from '../../api/wallpaper'
import type { WallpaperMediaKind, WallpaperPreferences } from '../../types'
import { clampWallpaperDim, WALLPAPER_DIM_MAX } from '../../composables/spatial/topBarScrim'
import { createLightAuroraRenderer, type LightAuroraRenderer } from '../../composables/spatial/lightAuroraRenderer'

interface WebViewBridge {
  addEventListener?: (type: 'message', listener: (ev: { data?: unknown }) => void) => void
  removeEventListener?: (type: 'message', listener: (ev: { data?: unknown }) => void) => void
}
interface ChromeHostWindow extends Window { chrome?: { webview?: WebViewBridge } }
interface AuroraPalette { bg: string; canvas: string; primary: string; secondary: string; accent: string; accentLight: string; cool: string; ink: string }
type AuroraColorKey = Exclude<keyof AuroraPalette, 'bg'>
interface AuroraBlob {
  cx: number; cy: number; rx: number; ry: number
  dx: number; dy: number; sx: number; sy: number
  rot: number; rotSpeed: number; breathAmp: number; breathSpeed: number
  phase: number; alpha: number; color: AuroraColorKey
}
interface AuroraRibbon {
  baseY: number; tilt: number; amp1: number; amp2: number
  freq1: number; freq2: number; speed1: number; speed2: number
  thickness: number; breathAmp: number; breathSpeed: number
  phase: number; alpha: number; color: AuroraColorKey
}

const RIBBON_SEGMENTS = 12
const SPRITE_SIZE = 128
const SPRITE_HALF = SPRITE_SIZE / 2
const STATIC_AURORA_TIME_MS = 18000
const AURORA_COLOR_KEYS: readonly AuroraColorKey[] = ['canvas', 'primary', 'secondary', 'accent', 'accentLight', 'cool', 'ink']
const AURORA_AMBIENT_GLOWS: readonly AuroraBlob[] = [
  { cx: 0.22, cy: 0.26, rx: 0.86, ry: 0.72, dx: 0.08, dy: 0.06, sx: 0.00028, sy: 0.00023, rot: -0.18, rotSpeed: 0.00018, breathAmp: 0.08, breathSpeed: 0.00031, phase: 0.6, alpha: 0.14, color: 'primary' },
  { cx: 0.78, cy: 0.30, rx: 0.84, ry: 0.70, dx: 0.08, dy: 0.07, sx: 0.00024, sy: 0.00030, rot: 0.22, rotSpeed: -0.00020, breathAmp: 0.09, breathSpeed: 0.00027, phase: 2.8, alpha: 0.13, color: 'secondary' },
  { cx: 0.50, cy: 0.78, rx: 0.92, ry: 0.68, dx: 0.07, dy: 0.05, sx: 0.00021, sy: 0.00026, rot: -0.08, rotSpeed: 0.00016, breathAmp: 0.07, breathSpeed: 0.00029, phase: 4.9, alpha: 0.10, color: 'accent' },
  { cx: 0.50, cy: 0.44, rx: 0.68, ry: 0.54, dx: 0.06, dy: 0.05, sx: 0.00032, sy: 0.00022, rot: 0.12, rotSpeed: -0.00019, breathAmp: 0.08, breathSpeed: 0.00035, phase: 1.5, alpha: 0.07, color: 'accentLight' },
]
const AURORA_BLOBS: readonly AuroraBlob[] = [
  { cx: 0.28, cy: 0.30, rx: 0.52, ry: 0.36, dx: 0.20, dy: 0.16, sx: 0.00062, sy: 0.00047, rot: -0.28, rotSpeed: 0.00038, breathAmp: 0.16, breathSpeed: 0.00056, phase: 0.0, alpha: 0.80, color: 'primary' },
  { cx: 0.72, cy: 0.34, rx: 0.50, ry: 0.38, dx: 0.19, dy: 0.18, sx: 0.00051, sy: 0.00068, rot: 0.34, rotSpeed: -0.00042, breathAmp: 0.18, breathSpeed: 0.00049, phase: 2.1, alpha: 0.76, color: 'secondary' },
  { cx: 0.50, cy: 0.74, rx: 0.56, ry: 0.34, dx: 0.22, dy: 0.15, sx: 0.00046, sy: 0.00059, rot: -0.14, rotSpeed: 0.00034, breathAmp: 0.15, breathSpeed: 0.00062, phase: 4.2, alpha: 0.56, color: 'accent' },
  { cx: 0.38, cy: 0.54, rx: 0.40, ry: 0.26, dx: 0.18, dy: 0.17, sx: 0.00074, sy: 0.00053, rot: 0.22, rotSpeed: -0.00051, breathAmp: 0.20, breathSpeed: 0.00070, phase: 1.1, alpha: 0.34, color: 'accentLight' },
  { cx: 0.60, cy: 0.48, rx: 0.34, ry: 0.20, dx: 0.16, dy: 0.14, sx: 0.00084, sy: 0.00061, rot: -0.40, rotSpeed: 0.00045, breathAmp: 0.14, breathSpeed: 0.00078, phase: 3.5, alpha: 0.13, color: 'ink' },
]
const AURORA_RIBBONS: readonly AuroraRibbon[] = [
  { baseY: 0.38, tilt: -0.22, amp1: 0.10, amp2: 0.045, freq1: 4.4, freq2: 8.2, speed1: 0.00058, speed2: 0.00084, thickness: 0.13, breathAmp: 0.22, breathSpeed: 0.00064, phase: 0.4, alpha: 0.115, color: 'primary' },
  { baseY: 0.58, tilt: 0.18, amp1: 0.12, amp2: 0.05, freq1: 3.9, freq2: 7.4, speed1: 0.00049, speed2: 0.00073, thickness: 0.15, breathAmp: 0.24, breathSpeed: 0.00055, phase: 2.5, alpha: 0.125, color: 'secondary' },
  { baseY: 0.46, tilt: -0.10, amp1: 0.085, amp2: 0.04, freq1: 5.1, freq2: 9.0, speed1: 0.00072, speed2: 0.00090, thickness: 0.08, breathAmp: 0.26, breathSpeed: 0.00080, phase: 4.7, alpha: 0.068, color: 'accentLight' },
]

const props = withDefaults(defineProps<{ wallpaper: WallpaperPreferences; paused?: boolean; enableAnimations?: boolean; suppressScrim?: boolean }>(), { paused: false, enableAnimations: true, suppressScrim: false })
const emit = defineEmits<{ (e: 'mediaError', detail: { path: string; kind: WallpaperMediaKind }): void; (e: 'mediaReady'): void }>()
const canvasEl = ref<HTMLCanvasElement | null>(null)
const lightCanvasEl = ref<HTMLCanvasElement | null>(null)
const videoEl = ref<HTMLVideoElement | null>(null)
const docHidden = ref(false)
const hostHidden = ref(false)
const mediaFailed = ref(false)
const reloadSalt = ref(0)
let rafId = 0, lastDrawTime = 0
let resizeObserver: ResizeObserver | null = null
let mutationObserver: MutationObserver | null = null
let webviewBridge: WebViewBridge | null = null
let stopWallpaperReload: (() => void) | null = null
let lightRenderer: LightAuroraRenderer | null = null
let lightCoolToken = ''
let palette: AuroraPalette = { bg: '', canvas: '', primary: '', secondary: '', accent: '', accentLight: '', cool: '', ink: '' }
const glowSprites: Record<AuroraColorKey, HTMLCanvasElement | null> = {
  canvas: null,
  primary: null,
  secondary: null,
  accent: null,
  accentLight: null,
  cool: null,
  ink: null,
}
const readIsLightTheme = () =>
  typeof document !== 'undefined'
  && (document.documentElement.dataset.themeMode === 'light'
    || document.documentElement.classList.contains('theme-light'))
const isLightTheme = ref(readIsLightTheme())

const clamp = (v: number, min: number, max: number) => (Number.isFinite(v) ? Math.min(max, Math.max(min, v)) : min)
const trimmedPath = computed(() => props.wallpaper.media_path.trim())
const effectivePaused = computed(() => Boolean(props.paused) || (props.wallpaper.pause_when_hidden && (docHidden.value || hostHidden.value)))
const showMedia = computed(() => props.wallpaper.enabled && props.wallpaper.mode === 'media' && trimmedPath.value.length > 0 && !mediaFailed.value)
const showStaticAurora = computed(() => !props.wallpaper.enabled)
const showAurora = computed(
  () =>
    showStaticAurora.value
    || (props.wallpaper.enabled
      && (props.wallpaper.mode === 'aurora'
        || (props.wallpaper.mode === 'media' && (!trimmedPath.value || mediaFailed.value)))),
)
const shouldAnimateAurora = computed(
  () => showAurora.value && !showStaticAurora.value && props.enableAnimations && !effectivePaused.value,
)
const mediaSrc = computed(() =>
  buildWallpaperMediaUrl(createWallpaperVersionToken(trimmedPath.value, reloadSalt.value)),
)
const mediaStyle = computed<CSSProperties>(() => {
  const blur = clamp(props.wallpaper.blur_px, 0, 40)
  return blur > 0 ? { filter: `blur(${blur}px)`, transform: 'scale(1.04)' } : { filter: 'none', transform: 'none' }
})
const layerStyle = computed<CSSProperties>(() => ({
  '--wp-dim-opacity': String(isLightTheme.value ? 0 : clampWallpaperDim(props.wallpaper.dim_opacity, WALLPAPER_DIM_MAX)),
}))

function releaseSprite(key: AuroraColorKey) {
  const prev = glowSprites[key]
  if (prev) { prev.width = 0; prev.height = 0 }
  glowSprites[key] = null
}

function clearGlowSprites() {
  for (const key of AURORA_COLOR_KEYS) releaseSprite(key)
}

function buildGlowSprite(color: string): HTMLCanvasElement | null {
  if (!color || typeof document === 'undefined') return null
  const off = document.createElement('canvas')
  off.width = SPRITE_SIZE
  off.height = SPRITE_SIZE
  const octx = off.getContext('2d')
  if (!octx) return null
  try {
    const grad = octx.createRadialGradient(SPRITE_HALF, SPRITE_HALF, 0, SPRITE_HALF, SPRITE_HALF, SPRITE_HALF)
    grad.addColorStop(0, color)
    grad.addColorStop(1, 'transparent')
    octx.fillStyle = grad
    octx.fillRect(0, 0, SPRITE_SIZE, SPRITE_SIZE)
    return off
  } catch {
    // 主题切换瞬间若令牌暂不可解析则跳过该光团
    return null
  }
}

function readPalette(): AuroraPalette {
  const root = document.documentElement
  isLightTheme.value = readIsLightTheme()
  const cs = getComputedStyle(root)
  const get = (n: string) => cs.getPropertyValue(n).trim()
  const next: AuroraPalette = {
    bg: get('--bg-window-solid'),
    canvas: get('--pal-canvas'),
    primary: get('--spatial-aurora-primary'),
    secondary: get('--spatial-aurora-secondary'),
    accent: get('--accent'),
    accentLight: get('--pal-accent-light'),
    cool: get('--search-halo-3'),
    ink: get('--pal-ink'),
  }
  lightCoolToken = get('--spatial-aurora-cool')
  if (lightRenderer) {
    lightRenderer.setPalette({
      canvas: next.canvas || next.bg,
      primary: next.primary,
      secondary: next.secondary,
      cool: lightCoolToken || next.cool,
    })
  }
  for (const key of AURORA_COLOR_KEYS) {
    const color = next[key]
    if (!color) {
      releaseSprite(key)
    } else if (color !== palette[key] || !glowSprites[key]) {
      releaseSprite(key)
      glowSprites[key] = buildGlowSprite(color)
    }
  }
  return next
}

function disposeLightRenderer() {
  if (lightRenderer) { lightRenderer.dispose(); lightRenderer = null }
}

function resizeCanvas() {
  if (isLightTheme.value) {
    const el = lightCanvasEl.value
    if (!el || !lightRenderer) return
    const rect = el.getBoundingClientRect()
    lightRenderer.resize(rect.width || window.innerWidth, rect.height || window.innerHeight)
    return
  }
  const canvas = canvasEl.value
  if (!canvas) return
  const rect = canvas.getBoundingClientRect()
  const w = Math.round(clamp((rect.width || window.innerWidth) * 0.4, 320, 960))
  const h = Math.round(clamp((rect.height || window.innerHeight) * 0.4, 180, 540))
  if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h }
}

function drawSoftEllipse(
  ctx: CanvasRenderingContext2D,
  sprite: HTMLCanvasElement,
  x: number,
  y: number,
  rx: number,
  ry: number,
  angle: number,
  alpha: number,
) {
  if (alpha <= 0.001) return
  ctx.save()
  ctx.translate(x, y)
  if (angle !== 0) ctx.rotate(angle)
  ctx.scale(Math.max(1, rx), Math.max(1, ry))
  ctx.globalAlpha = alpha
  ctx.drawImage(sprite, -1, -1, 2, 2)
  ctx.restore()
}

function renderAuroraFrame(timeMs: number) {
  if (isLightTheme.value) {
    lightRenderer?.render(timeMs)
    return
  }
  const canvas = canvasEl.value
  const ctx = canvas?.getContext('2d')
  if (!canvas || !ctx || canvas.width <= 0 || canvas.height <= 0) return
  const { width: w, height: h } = canvas
  ctx.clearRect(0, 0, w, h)
  if (palette.bg) {
    ctx.globalCompositeOperation = 'source-over'
    ctx.globalAlpha = 1
    ctx.fillStyle = palette.bg
    ctx.fillRect(0, 0, w, h)
  }

  // 深色广域环境光基底微弱辉光 + 主副大气光团：screen 发光叠加抬升暗部层次
  ctx.globalCompositeOperation = 'screen'
  for (const g of AURORA_AMBIENT_GLOWS) {
    const sprite = glowSprites[g.color]
    if (!sprite) continue
    const x = (g.cx + Math.sin(timeMs * g.sx + g.phase) * g.dx) * w
    const y = (g.cy + Math.cos(timeMs * g.sy + g.phase * 1.1) * g.dy) * h
    const breath = 1 + Math.sin(timeMs * g.breathSpeed + g.phase * 0.6) * g.breathAmp
    drawSoftEllipse(ctx, sprite, x, y, g.rx * w * breath, g.ry * h * (1 + (1 - breath) * 0.5), g.rot + Math.sin(timeMs * g.rotSpeed + g.phase) * 0.16, g.alpha)
  }
  for (const b of AURORA_BLOBS) {
    const sprite = glowSprites[b.color]
    if (!sprite) continue
    const x = (b.cx + Math.sin(timeMs * b.sx + b.phase) * b.dx) * w
    const y = (b.cy + Math.cos(timeMs * b.sy + b.phase * 1.3) * b.dy) * h
    const breath = 1 + Math.sin(timeMs * b.breathSpeed + b.phase * 0.7) * b.breathAmp
    const rx = b.rx * w * breath
    const ry = b.ry * h * (1 + (1 - breath) * 0.65)
    const angle = b.rot + Math.sin(timeMs * b.rotSpeed + b.phase) * 0.28
    const passAlpha = b.alpha * 0.52
    drawSoftEllipse(ctx, sprite, x, y, rx, ry, angle, passAlpha)
    drawSoftEllipse(ctx, sprite, x, y, rx * 0.58, ry * 0.58, angle * 0.6, passAlpha)
  }

  // 流动极光丝带：沿正弦波脊线绘制切线对齐的羽化光带，呈现层次分明的丝绸波动
  ctx.globalCompositeOperation = 'lighter'
  const ribbonLen = w * 0.145
  for (const r of AURORA_RIBBONS) {
    const sprite = glowSprites[r.color]
    if (!sprite) continue
    const baseThick = h * r.thickness * (1 + Math.sin(timeMs * r.breathSpeed + r.phase) * r.breathAmp)
    const stepU = 1 / (RIBBON_SEGMENTS - 1)
    for (let i = 0; i < RIBBON_SEGMENTS; i++) {
      const u = i * stepU
      const edgeFade = Math.sin(u * Math.PI)
      if (edgeFade <= 0.04) continue
      const sx = -0.06 + u * 1.12
      const tiltOffset = (u - 0.5) * r.tilt
      const wave1 = Math.sin(u * r.freq1 + timeMs * r.speed1 + r.phase) * r.amp1
      const wave2 = Math.sin(u * r.freq2 - timeMs * r.speed2 + r.phase * 1.7) * r.amp2
      const sy = r.baseY + tiltOffset + wave1 + wave2
      const dWave = (
        r.tilt
        + Math.cos(u * r.freq1 + timeMs * r.speed1 + r.phase) * r.amp1 * r.freq1
        + Math.cos(u * r.freq2 - timeMs * r.speed2 + r.phase * 1.7) * r.amp2 * r.freq2
      ) * (h / Math.max(1, w * 1.12))
      const angle = Math.atan(dWave)
      const thick = baseThick * (0.55 + edgeFade * 0.65)
      const alpha = r.alpha * (0.45 + edgeFade * 0.55)
      drawSoftEllipse(ctx, sprite, sx * w, sy * h, ribbonLen, thick, angle, alpha)
    }
  }
  ctx.globalCompositeOperation = 'source-over'
  ctx.globalAlpha = 1
}

function getStaticDrawTime() {
  return lastDrawTime > 0 ? lastDrawTime : STATIC_AURORA_TIME_MS
}

function stopAuroraLoop() {
  if (rafId !== 0) { cancelAnimationFrame(rafId); rafId = 0 }
}

function stepAurora(now: number) {
  rafId = 0
  if (!shouldAnimateAurora.value) return
  lastDrawTime = now
  renderAuroraFrame(now)
  rafId = requestAnimationFrame(stepAurora)
}

function syncAuroraLifecycle() {
  stopAuroraLoop()
  if (!showAurora.value) return
  resizeCanvas()
  if (shouldAnimateAurora.value) {
    rafId = requestAnimationFrame(stepAurora)
  } else {
    renderAuroraFrame(getStaticDrawTime())
  }
}

function releaseVideo(el: HTMLVideoElement | null) {
  if (!el) return
  el.pause()
  el.removeAttribute('src')
  el.load()
}

function syncVideoPlayback() {
  const el = videoEl.value
  if (!el) return
  el.muted = props.wallpaper.muted
  const rate = clamp(props.wallpaper.playback_rate, 0.25, 4)
  if (Math.abs(el.playbackRate - rate) > 0.001) el.playbackRate = rate
  if (effectivePaused.value) el.pause()
  else if (showMedia.value && props.wallpaper.media_kind === 'video') el.play().catch(() => {})
}

function handleMediaReady() {
  if (props.wallpaper.media_kind === 'video') syncVideoPlayback()
  emit('mediaReady')
}

function handleMediaError() {
  if (!showMedia.value) return
  mediaFailed.value = true
  emit('mediaError', { path: props.wallpaper.media_path, kind: props.wallpaper.media_kind })
}

function handleVisibilityChange() { docHidden.value = document.hidden }

function handleHostMessage(ev: { data?: unknown }) {
  const d = ev?.data
  const kind = typeof d === 'string' ? d : (d && typeof d === 'object' && typeof (d as { type?: unknown }).type === 'string' ? (d as { type: string }).type : '')
  if (kind === 'window_hidden') hostHidden.value = true
  else if (kind === 'window_visible') hostHidden.value = false
}

function handleThemeMutation() {
  palette = readPalette()
  if (showAurora.value) renderAuroraFrame(getStaticDrawTime())
}

watch(() => [props.wallpaper.media_path, props.wallpaper.mode, props.wallpaper.media_kind], () => { mediaFailed.value = false })
watch(() => [showAurora.value, shouldAnimateAurora.value], syncAuroraLifecycle)
watch(canvasEl, (el, prev) => {
  if (resizeObserver && prev) resizeObserver.unobserve(prev)
  if (resizeObserver && el) resizeObserver.observe(el)
  if (el) { palette = readPalette(); syncAuroraLifecycle() } else if (!lightCanvasEl.value) stopAuroraLoop()
})
watch(lightCanvasEl, (el, prev) => {
  if (resizeObserver && prev) resizeObserver.unobserve(prev)
  disposeLightRenderer()
  if (resizeObserver && el) resizeObserver.observe(el)
  if (el) {
    lightRenderer = createLightAuroraRenderer(el)
    palette = readPalette()
    syncAuroraLifecycle()
  } else if (!canvasEl.value) {
    stopAuroraLoop()
  }
})
watch(videoEl, (el, prev) => { if (prev && prev !== el) releaseVideo(prev); if (el) syncVideoPlayback() })
watch(() => [props.wallpaper.muted, props.wallpaper.playback_rate, effectivePaused.value, showMedia.value, props.wallpaper.media_kind], syncVideoPlayback)

onMounted(() => {
  docHidden.value = document.hidden
  palette = readPalette()
  document.addEventListener('visibilitychange', handleVisibilityChange)
  webviewBridge = (window as ChromeHostWindow).chrome?.webview ?? null
  webviewBridge?.addEventListener?.('message', handleHostMessage)
  stopWallpaperReload = onWallpaperReload(() => {
    reloadSalt.value += 1
    mediaFailed.value = false
  })
  if (typeof ResizeObserver !== 'undefined') {
    resizeObserver = new ResizeObserver(() => {
      if (showAurora.value) { resizeCanvas(); renderAuroraFrame(getStaticDrawTime()) }
    })
    if (canvasEl.value) resizeObserver.observe(canvasEl.value)
    if (lightCanvasEl.value) resizeObserver.observe(lightCanvasEl.value)
  }
  if (lightCanvasEl.value) {
    lightRenderer = createLightAuroraRenderer(lightCanvasEl.value)
    palette = readPalette()
  }
  if (typeof MutationObserver !== 'undefined') {
    mutationObserver = new MutationObserver(handleThemeMutation)
    mutationObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['style', 'class', 'data-theme-mode'] })
  }
  syncAuroraLifecycle()
  syncVideoPlayback()
})

onBeforeUnmount(() => {
  stopAuroraLoop()
  disposeLightRenderer()
  clearGlowSprites()
  resizeObserver?.disconnect(); resizeObserver = null
  mutationObserver?.disconnect(); mutationObserver = null
  document.removeEventListener('visibilitychange', handleVisibilityChange)
  webviewBridge?.removeEventListener?.('message', handleHostMessage); webviewBridge = null
  stopWallpaperReload?.(); stopWallpaperReload = null
  releaseVideo(videoEl.value)
})
</script>

<template>
  <div
    class="spatial-wallpaper-layer"
    :class="{ 'is-scrim-suppressed': suppressScrim, 'is-no-motion': !enableAnimations }"
    :style="layerStyle"
    aria-hidden="true"
  >
    <canvas v-if="showAurora && !isLightTheme" ref="canvasEl" class="wp-canvas" />
    <canvas v-if="showAurora && isLightTheme" ref="lightCanvasEl" class="wp-canvas" />
    <video
      v-if="showMedia && wallpaper.media_kind === 'video'"
      ref="videoEl"
      :key="`video-${mediaSrc}`"
      class="wp-media"
      :style="mediaStyle"
      autoplay
      loop
      playsinline
      preload="metadata"
      :muted="wallpaper.muted"
      :src="mediaSrc"
      @loadeddata="handleMediaReady"
      @error="handleMediaError"
    />
    <img
      v-else-if="showMedia && wallpaper.media_kind === 'image'"
      :key="`image-${mediaSrc}`"
      class="wp-media"
      :style="mediaStyle"
      :src="mediaSrc"
      decoding="async"
      alt=""
      @load="handleMediaReady"
      @error="handleMediaError"
    />
    <div v-if="(showMedia || showAurora) && !isLightTheme" class="wp-dim-scrim" />
    <div v-if="showAurora && !isLightTheme" class="wp-aurora-bloom" :class="{ 'is-animated': shouldAnimateAurora }" />
    <div v-if="showMedia || showAurora" class="wp-vignette" />
  </div>
</template>

<style scoped>
.spatial-wallpaper-layer {
  position: fixed;
  inset: 0;
  z-index: 0;
  pointer-events: none;
  overflow: hidden;
  background: var(--bg-window-solid);
}

.wp-canvas,
.wp-media,
.wp-dim-scrim,
.wp-aurora-bloom,
.wp-vignette {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
}

.wp-canvas {
  display: block;
  pointer-events: none;
}

.wp-media {
  object-fit: cover;
  object-position: center;
  pointer-events: none;
  will-change: transform;
}

.wp-dim-scrim {
  background: var(--wallpaper-dim-color);
  opacity: var(--wp-dim-opacity);
  pointer-events: none;
  transition: opacity 0.18s ease;
}

.theme-light .wp-dim-scrim {
  display: none;
}

.wp-aurora-bloom {
  background:
    radial-gradient(ellipse 68% 58% at 24% 26%, color-mix(in srgb, var(--spatial-aurora-primary) 11%, transparent) 0%, transparent 70%),
    radial-gradient(ellipse 66% 56% at 78% 30%, color-mix(in srgb, var(--spatial-aurora-secondary) 10%, transparent) 0%, transparent 72%),
    radial-gradient(ellipse 74% 54% at 50% 78%, color-mix(in srgb, var(--accent) 8%, transparent) 0%, transparent 74%),
    radial-gradient(ellipse 52% 44% at 52% 46%, color-mix(in srgb, var(--pal-accent-light) 6%, transparent) 0%, transparent 68%);
  mix-blend-mode: screen;
  opacity: 0.9;
  pointer-events: none;
  transition: opacity 0.18s ease;
}

.wp-aurora-bloom.is-animated { animation: wp-aurora-bloom-breathe 22s ease-in-out infinite; will-change: transform; }
@keyframes wp-aurora-bloom-breathe { 0%, 100% { transform: scale(1); } 50% { transform: scale(1.045); } }
.theme-light .wp-aurora-bloom { display: none; }

.wp-vignette {
  background: radial-gradient(ellipse at 50% 48%, transparent 54%, var(--wallpaper-vignette) 100%);
  opacity: 0.65;
  pointer-events: none;
  transition: opacity 0.18s ease;
}

.spatial-wallpaper-layer.is-scrim-suppressed .wp-dim-scrim,
.spatial-wallpaper-layer.is-scrim-suppressed .wp-vignette {
  opacity: 0;
}

.spatial-wallpaper-layer.is-scrim-suppressed .wp-aurora-bloom {
  opacity: 0.32;
}

.spatial-wallpaper-layer.is-no-motion .wp-dim-scrim,
.spatial-wallpaper-layer.is-no-motion .wp-aurora-bloom,
.spatial-wallpaper-layer.is-no-motion .wp-vignette {
  transition: none;
  animation: none;
}

@media (prefers-reduced-motion: reduce) {
  .wp-dim-scrim,
  .wp-aurora-bloom,
  .wp-vignette {
    transition: none;
    animation: none;
  }
}
</style>
