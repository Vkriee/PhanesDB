import { computed, onBeforeUnmount, onMounted, ref, watch, type ComputedRef, type Ref } from 'vue'
import { audioUrl } from '../api'
import type { CompanionAudioInfo, WorkDetail } from '../types'

const DEFAULT_SLIDESHOW_INTERVAL_MS = 3000

export interface UseDetailAudioSlideshowDeps {
  detail: Ref<WorkDetail | null>
  mediaCount: ComputedRef<number>
  zoom: ComputedRef<number>
  dragging: Ref<boolean>
  onAutoAdvancePage: () => void
}

/**
 * 详情页伴随音频自动播音 + 多页自动翻页联动（无独立音频控制条）：
 * 用户点击画面中心或按空格暂停时，同步暂停音频播放与多页自动翻页；再次触发时同步恢复。
 */
export function useDetailAudioSlideshow(deps: UseDetailAudioSlideshowDeps) {
  const { detail, mediaCount, zoom, dragging, onAutoAdvancePage } = deps

  const userPaused = ref(false)
  const autoplayBlocked = ref(false)
  const isPageHidden = ref(typeof document !== 'undefined' ? document.hidden : false)

  let audioEl: HTMLAudioElement | null = null
  let playToken = 0
  let rafId: number | null = null
  let lastRafTs = 0
  let slideshowElapsedMs = 0

  const audioMeta = computed<CompanionAudioInfo | null>(() => {
    const d = detail.value
    if (!d) return null
    const extra = d.extra_metadata
    if (!extra || typeof extra !== 'object') return null
    const raw = (extra as Record<string, unknown>).audio
    if (!raw || typeof raw !== 'object') return null
    const info = raw as Partial<CompanionAudioInfo>
    const relPath = typeof info.rel_path === 'string' ? info.rel_path.trim() : ''
    if (!relPath) return null
    return {
      rel_path: relPath,
      original_url: typeof info.original_url === 'string' ? info.original_url : '',
      title: typeof info.title === 'string' ? info.title : '',
      author: typeof info.author === 'string' ? info.author : '',
      duration_ms: typeof info.duration_ms === 'number' ? info.duration_ms : 0,
      file_size: typeof info.file_size === 'number' ? info.file_size : 0,
    }
  })

  const hasAudio = computed(() => Boolean(audioMeta.value))

  // 以 (source, id, rel_path) 唯一标识伴随音频：同一作品内翻页不断流，切作品即时切换
  const audioWorkKey = computed(() => {
    const d = detail.value
    if (!d || !audioMeta.value) return ''
    return `${d.source}:${d.id}:${audioMeta.value.rel_path}`
  })

  const isPaused = computed(() => hasAudio.value && (userPaused.value || autoplayBlocked.value))

  const canAutoFlip = computed(() => hasAudio.value && mediaCount.value > 1)

  const autoFlipRunning = computed(
    () =>
      canAutoFlip.value &&
      !isPaused.value &&
      !isPageHidden.value &&
      !dragging.value &&
      zoom.value <= 1.01,
  )

  function ensureAudioElement(): HTMLAudioElement {
    if (audioEl) return audioEl
    const el = new Audio()
    el.preload = 'auto'
    el.loop = true
    el.volume = 0.85
    el.muted = false
    el.addEventListener('play', () => {
      autoplayBlocked.value = false
    })
    audioEl = el
    return el
  }

  function stopSlideshowLoop() {
    if (rafId !== null) {
      cancelAnimationFrame(rafId)
      rafId = null
    }
    lastRafTs = 0
  }

  function resetSlideshowTimer() {
    slideshowElapsedMs = 0
    lastRafTs = 0
  }

  function stepSlideshow(ts: number) {
    if (!autoFlipRunning.value) {
      stopSlideshowLoop()
      return
    }
    if (lastRafTs === 0) {
      lastRafTs = ts
    } else {
      const dt = Math.min(250, Math.max(0, ts - lastRafTs))
      lastRafTs = ts
      slideshowElapsedMs += dt
      if (slideshowElapsedMs >= DEFAULT_SLIDESHOW_INTERVAL_MS) {
        slideshowElapsedMs = 0
        onAutoAdvancePage()
      }
    }
    rafId = requestAnimationFrame(stepSlideshow)
  }

  function syncSlideshowLoop() {
    if (autoFlipRunning.value) {
      if (rafId === null) {
        lastRafTs = 0
        rafId = requestAnimationFrame(stepSlideshow)
      }
    } else {
      stopSlideshowLoop()
    }
  }

  function stopAndReleaseAudio() {
    playToken++
    stopSlideshowLoop()
    slideshowElapsedMs = 0
    userPaused.value = false
    autoplayBlocked.value = false
    if (audioEl) {
      try {
        audioEl.pause()
        audioEl.removeAttribute('src')
        audioEl.load()
      } catch {
        // ignore audio reset error
      }
    }
  }

  function loadAndAutoPlay() {
    const d = detail.value
    const meta = audioMeta.value
    if (!d || !meta) {
      stopAndReleaseAudio()
      return
    }

    const token = ++playToken
    const el = ensureAudioElement()
    const src = audioUrl(d.id, d.source)

    userPaused.value = false
    autoplayBlocked.value = false
    slideshowElapsedMs = 0

    try {
      el.pause()
      el.loop = true
      el.src = src
      el.currentTime = 0
    } catch {
      autoplayBlocked.value = true
      return
    }

    const playPromise = el.play()
    if (playPromise && typeof playPromise.catch === 'function') {
      playPromise.catch(() => {
        if (token === playToken) {
          autoplayBlocked.value = true
        }
      })
    }
  }

  function setPaused(paused: boolean) {
    if (!hasAudio.value) return
    const el = ensureAudioElement()
    if (paused) {
      playToken++
      userPaused.value = true
      stopSlideshowLoop()
      try {
        el.pause()
      } catch {
        // ignore pause error
      }
      return
    }

    userPaused.value = false
    autoplayBlocked.value = false
    if (!el.getAttribute('src') && detail.value) {
      loadAndAutoPlay()
      syncSlideshowLoop()
      return
    }
    const token = ++playToken
    const playPromise = el.play()
    if (playPromise && typeof playPromise.catch === 'function') {
      playPromise.catch(() => {
        if (token === playToken) {
          autoplayBlocked.value = true
        }
      })
    }
    syncSlideshowLoop()
  }

  function togglePause() {
    if (!hasAudio.value) return
    setPaused(!isPaused.value)
  }

  function notifyManualPageChange() {
    resetSlideshowTimer()
  }

  function onVisibilityChange() {
    isPageHidden.value = document.hidden
  }

  function pauseForWindowHide() {
    if (hasAudio.value) {
      setPaused(true)
      return
    }
    playToken++
    stopSlideshowLoop()
    if (audioEl) {
      try {
        audioEl.pause()
      } catch {
        // ignore pause error
      }
    }
  }

  function onHostMessage(ev: MessageEvent) {
    if (ev.data === 'window_hidden') {
      pauseForWindowHide()
    }
  }

  watch(
    audioWorkKey,
    (nextKey, prevKey) => {
      if (nextKey === prevKey) return
      if (!nextKey) {
        stopAndReleaseAudio()
      } else {
        loadAndAutoPlay()
      }
      syncSlideshowLoop()
    },
    { immediate: true },
  )

  watch(autoFlipRunning, () => {
    syncSlideshowLoop()
  })

  watch(canAutoFlip, (allowed) => {
    if (!allowed) {
      stopSlideshowLoop()
      slideshowElapsedMs = 0
    } else {
      syncSlideshowLoop()
    }
  })

  onMounted(() => {
    document.addEventListener('visibilitychange', onVisibilityChange)
    ;(window as any).chrome?.webview?.addEventListener?.('message', onHostMessage)
    window.addEventListener('pagehide', pauseForWindowHide)
  })

  onBeforeUnmount(() => {
    document.removeEventListener('visibilitychange', onVisibilityChange)
    ;(window as any).chrome?.webview?.removeEventListener?.('message', onHostMessage)
    window.removeEventListener('pagehide', pauseForWindowHide)
    stopAndReleaseAudio()
    audioEl = null
  })

  return {
    hasAudio,
    isPaused,
    canAutoFlip,
    togglePause,
    setPaused,
    notifyManualPageChange,
    stopAndReleaseAudio,
  }
}
