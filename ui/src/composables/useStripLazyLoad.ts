// @role: 条漫懒加载：页码同步、加载队列、播放限流
import { nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch, type Ref } from 'vue'
import {
  buildOffsets,
  findPageAt,
  isFlying,
  pagesInRange,
  planLoads,
  resolveRatios,
  type StripPageMeta,
} from './stripLayout'

const WINDOW_SCREENS = 2.5 // 落地态加载窗口：视口上下各 2.5 屏
const PLAY_MARGIN_SCREENS = 0.25 // 视频/GIF 播放判定的视口外边距
const MAX_INFLIGHT = 6
const MAX_PLAYING = 2
const SETTLE_MS = 120
const SPEED_WINDOW_MS = 100
const RATIO_EPS = 0.01

interface UseStripLazyLoadDeps {
  scrollEl: Ref<HTMLElement | null>
  pages: Ref<StripPageMeta[]>
  /** 单页渲染宽度（像素，已含缩放倍率） */
  width: Ref<number>
  /** 页列表上方的额外内容高度（如顶部信息区），页偏移 = 内容偏移 - inset */
  inset?: Ref<number>
  /** 延迟首次 pump，由宿主在测量 header 与初始定位后再调用 refresh() */
  deferInitialPump?: boolean
}

/** 条漫懒加载：占位盒前缀和、页码二分同步、飞行/落地态、加载队列与取消、视频播放限流 */
export function useStripLazyLoad(deps: UseStripLazyLoadDeps) {
  const { scrollEl, pages, width } = deps
  const insetPx = () => deps.inset?.value || 0

  let ratios = resolveRatios(pages.value)
  const offsets = shallowRef<Float64Array>(buildOffsets(ratios, width.value))
  const currentPage = ref(0)
  const flying = ref(false)
  const granted = shallowRef<Set<number>>(new Set())
  const doneSet = shallowRef<Set<number>>(new Set())
  const playing = shallowRef<Set<number>>(new Set())
  /** 已进入落地窗口（可升级为 preload=auto）的页 */
  const landed = shallowRef<Set<number>>(new Set())

  let rafId = 0
  let settleTimer: ReturnType<typeof setTimeout> | null = null
  let samples: Array<{ t: number; top: number }> = []
  let suppressScrollUntil = 0
  let boundScrollEl: HTMLElement | null = null
  let initialized = false

  function viewport() {
    const el = scrollEl.value
    return { top: el ? el.scrollTop - insetPx() : 0, h: el ? el.clientHeight : 0 }
  }

  function rebuildOffsets() {
    offsets.value = buildOffsets(ratios, width.value)
  }

  function syncCurrentPage() {
    const { top } = viewport()
    currentPage.value = findPageAt(offsets.value, top + 1)
  }

  function replaceSet(target: Ref<Set<number>>, next: Set<number>) {
    target.value = next
  }

  function pump() {
    const el = scrollEl.value
    if (!el || flying.value) return
    const { top, h } = viewport()
    const off = offsets.value
    const win = pagesInRange(off, top - h * WINDOW_SCREENS, top + h * (1 + WINDOW_SCREENS))
    const vis = pagesInRange(off, top, top + h)
    const windowPages: number[] = []
    const visiblePages = new Set<number>()
    if (win) for (let i = win[0]; i <= win[1]; i++) windowPages.push(i)
    if (vis) for (let i = vis[0]; i <= vis[1]; i++) visiblePages.add(i)

    const plan = planLoads({
      windowPages,
      visiblePages,
      granted: granted.value,
      done: doneSet.value,
      offsets: off,
      viewportCenter: top + h / 2,
      maxInflight: MAX_INFLIGHT,
    })
    if (plan.grant.length || plan.revoke.length) {
      const next = new Set(granted.value)
      let doneDirty = false
      const nextDone = new Set(doneSet.value)
      for (const i of plan.revoke) {
        next.delete(i)
        if (nextDone.delete(i)) doneDirty = true
      }
      for (const i of plan.grant) {
        next.add(i)
        if (nextDone.delete(i)) doneDirty = true
      }
      if (doneDirty) replaceSet(doneSet, nextDone)
      replaceSet(granted, next)
    }
    replaceSet(landed, new Set(windowPages))
    updatePlaying(top, h)
  }

  function updatePlaying(top: number, h: number) {
    const off = offsets.value
    const range = pagesInRange(off, top - h * PLAY_MARGIN_SCREENS, top + h * (1 + PLAY_MARGIN_SCREENS))
    const next = new Set<number>()
    if (range && !flying.value) {
      const center = top + h / 2
      const dyn: number[] = []
      for (let i = range[0]; i <= range[1]; i++) {
        const t = pages.value[i]?.type
        if (t === 'video' || t === 'gif') dyn.push(i)
      }
      dyn.sort((a, b) => Math.abs((off[a] + off[a + 1]) / 2 - center) - Math.abs((off[b] + off[b + 1]) / 2 - center))
      for (const i of dyn.slice(0, MAX_PLAYING)) next.add(i)
    }
    const cur = playing.value
    if (next.size !== cur.size || [...next].some((i) => !cur.has(i))) replaceSet(playing, next)
  }

  function tick() {
    rafId = 0
    const el = scrollEl.value
    if (!el) return
    const now = performance.now()
    const top = el.scrollTop - insetPx()
    samples.push({ t: now, top })
    while (samples.length > 1 && now - samples[0].t > SPEED_WINDOW_MS) samples.shift()
    syncCurrentPage()
    if (samples.length > 1) {
      const first = samples[0]
      const wasFlying = flying.value
      flying.value = isFlying(top - first.top, now - first.t, el.clientHeight)
      if (flying.value && !wasFlying) updatePlaying(top, el.clientHeight)
    }
    if (!flying.value) pump()
  }

  function scheduleSettle() {
    if (settleTimer) clearTimeout(settleTimer)
    settleTimer = setTimeout(() => {
      settleTimer = null
      flying.value = false
      samples = []
      syncCurrentPage()
      pump()
    }, SETTLE_MS)
  }

  function onScroll() {
    scheduleSettle()
    if (performance.now() < suppressScrollUntil) return
    if (!rafId) rafId = requestAnimationFrame(tick)
  }

  function markDone(i: number) {
    if (!granted.value.has(i) || doneSet.value.has(i)) return
    const next = new Set(doneSet.value)
    next.add(i)
    replaceSet(doneSet, next)
    pump()
  }

  /** 加载失败：释放并发槽位（保持授权以显示重试占位，由页组件感知） */
  function markFailed(i: number) {
    if (!granted.value.has(i) || doneSet.value.has(i)) return
    const next = new Set(doneSet.value)
    next.add(i)
    replaceSet(doneSet, next)
    pump()
  }

  function retry(i: number) {
    const d = new Set(doneSet.value)
    d.delete(i)
    replaceSet(doneSet, d)
    const g = new Set(granted.value)
    g.delete(i)
    replaceSet(granted, g)
    pump()
  }

  /** 图片 load 后回写真实比例；上方页修正时补偿 scrollTop，避免内容跳动 */
  function reportNaturalSize(i: number, w: number, h: number) {
    if (!(w > 0 && h > 0) || i < 0 || i >= ratios.length) return
    const real = h / w
    if (Math.abs(real - ratios[i]) / ratios[i] < RATIO_EPS) return
    const el = scrollEl.value
    const oldBottom = offsets.value[i + 1]
    const oldTop = offsets.value[i]
    ratios[i] = real
    rebuildOffsets()
    if (el && oldBottom <= el.scrollTop - insetPx()) {
      const delta = offsets.value[i + 1] - offsets.value[i] - (oldBottom - oldTop)
      if (delta !== 0) {
        suppressScrollUntil = performance.now() + 50
        el.scrollTop += delta
      }
    }
    syncCurrentPage()
  }

  function scrollToPage(i: number, behavior: ScrollBehavior = 'auto') {
    const el = scrollEl.value
    if (!el) return
    const idx = Math.min(Math.max(0, i), Math.max(0, ratios.length - 1))
    el.scrollTo({ top: offsets.value[idx] + insetPx(), behavior })
    if (behavior === 'auto') syncCurrentPage()
  }

  function refresh() {
    syncCurrentPage()
    pump()
  }

  function syncScrollListener(el: HTMLElement | null) {
    if (boundScrollEl === el) return
    boundScrollEl?.removeEventListener('scroll', onScroll)
    boundScrollEl = el
    boundScrollEl?.addEventListener('scroll', onScroll, { passive: true })
  }

  watch(scrollEl, (el) => {
    if (!initialized) return
    syncScrollListener(el)
    if (el) refresh()
  })

  if (deps.inset) {
    watch(deps.inset, () => {
      if (!initialized) return
      refresh()
    })
  }

  watch(pages, (nextPages) => {
    ratios = resolveRatios(nextPages)
    rebuildOffsets()
    const n = nextPages.length
    if (granted.value.size) {
      const nextG = new Set<number>()
      for (const i of granted.value) if (i < n) nextG.add(i)
      if (nextG.size !== granted.value.size) replaceSet(granted, nextG)
    }
    if (doneSet.value.size) {
      const nextD = new Set<number>()
      for (const i of doneSet.value) if (i < n && granted.value.has(i)) nextD.add(i)
      if (nextD.size !== doneSet.value.size) replaceSet(doneSet, nextD)
    }
    if (initialized) refresh()
  })

  // 宽度变化（窗口缩放 / Ctrl+滚轮调宽）：以当前页内相对位置为锚，重算前缀和后回写 scrollTop
  watch(width, async () => {
    const el = scrollEl.value
    const old = offsets.value
    let page = 0
    let frac = 0
    if (el && ratios.length > 0) {
      const y = el.scrollTop - insetPx()
      page = findPageAt(old, y)
      const span = old[page + 1] - old[page]
      frac = span > 0 ? (y - old[page]) / span : 0
    }
    rebuildOffsets()
    if (!el) return
    await nextTick()
    const nb = offsets.value
    suppressScrollUntil = performance.now() + 50
    el.scrollTop = nb[page] + frac * (nb[page + 1] - nb[page]) + insetPx()
    syncCurrentPage()
    pump()
  })

  onMounted(() => {
    initialized = true
    syncScrollListener(scrollEl.value)
    if (!deps.deferInitialPump) refresh()
  })

  onBeforeUnmount(() => {
    initialized = false
    syncScrollListener(null)
    if (rafId) cancelAnimationFrame(rafId)
    if (settleTimer) clearTimeout(settleTimer)
  })

  return {
    offsets,
    currentPage,
    flying,
    granted,
    doneSet,
    playing,
    landed,
    markDone,
    markFailed,
    retry,
    reportNaturalSize,
    scrollToPage,
    pump,
    refresh,
  }
}
