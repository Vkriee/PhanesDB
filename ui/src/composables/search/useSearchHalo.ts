// @role: 搜索框鼠标跟随幻彩光圈指针坐标追踪与显隐状态 composable

import { onBeforeUnmount, toValue, watch, type MaybeRefOrGetter, type Ref } from 'vue'

export interface UseSearchHaloOptions {
  /** 是否禁用光圈（如关闭动效或输入坞自动下沉态） */
  disabled?: MaybeRefOrGetter<boolean>
  /** 指针移出容器边界后的平滑衰减距离（px） */
  falloffPx?: number
}

const DEFAULT_FALLOFF_PX = 48

function isReducedMotionPreferred(el: HTMLElement): boolean {
  if (el.closest('.is-no-motion')) return true
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches
  }
  return false
}

export function useSearchHalo(
  targetRef: Ref<HTMLElement | null>,
  options: UseSearchHaloOptions = {},
) {
  const falloffPx = Math.max(12, options.falloffPx ?? DEFAULT_FALLOFF_PX)
  let rafId: number | null = null
  let pendingClientX = 0
  let pendingClientY = 0
  let active = false

  function cancelPendingFrame(): void {
    if (rafId !== null && typeof window !== 'undefined') {
      window.cancelAnimationFrame(rafId)
      rafId = null
    }
  }

  function resetHalo(): void {
    active = false
    cancelPendingFrame()
    const el = targetRef.value
    if (!el) return
    el.style.setProperty('--halo-opacity', '0')
  }

  function isDisabled(el: HTMLElement): boolean {
    if (toValue(options.disabled)) return true
    return isReducedMotionPreferred(el)
  }

  function applyPointerFrame(): void {
    rafId = null
    const el = targetRef.value
    if (!el || !active || isDisabled(el)) {
      resetHalo()
      return
    }
    const rect = el.getBoundingClientRect()
    if (rect.width <= 0 || rect.height <= 0) {
      el.style.setProperty('--halo-opacity', '0')
      return
    }
    const x = pendingClientX - rect.left
    const y = pendingClientY - rect.top
    const dx = Math.max(rect.left - pendingClientX, 0, pendingClientX - rect.right)
    const dy = Math.max(rect.top - pendingClientY, 0, pendingClientY - rect.bottom)
    const dist = Math.hypot(dx, dy)
    const opacity = dist <= 0 ? 1 : Math.max(0, 1 - dist / falloffPx)

    const rx = Math.round(Math.min(340, Math.max(150, rect.width * 0.44)))
    const ry = Math.round(Math.min(180, Math.max(92, rect.height * 1.45)))

    el.style.setProperty('--halo-x', `${x.toFixed(1)}px`)
    el.style.setProperty('--halo-y', `${y.toFixed(1)}px`)
    el.style.setProperty('--halo-rx', `${rx}px`)
    el.style.setProperty('--halo-ry', `${ry}px`)
    el.style.setProperty('--halo-opacity', opacity.toFixed(3))
  }

  function scheduleUpdate(clientX: number, clientY: number): void {
    const el = targetRef.value
    if (!el || isDisabled(el)) {
      resetHalo()
      return
    }
    pendingClientX = clientX
    pendingClientY = clientY
    active = true
    if (rafId !== null) return
    if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
      rafId = window.requestAnimationFrame(applyPointerFrame)
    } else {
      applyPointerFrame()
    }
  }

  function onPointerEnter(ev: PointerEvent): void {
    scheduleUpdate(ev.clientX, ev.clientY)
  }

  function onPointerMove(ev: PointerEvent): void {
    scheduleUpdate(ev.clientX, ev.clientY)
  }

  function onPointerLeave(): void {
    resetHalo()
  }

  watch(
    () => Boolean(toValue(options.disabled)),
    (disabled) => {
      if (disabled) resetHalo()
    },
  )

  onBeforeUnmount(() => {
    cancelPendingFrame()
  })

  return {
    onPointerEnter,
    onPointerMove,
    onPointerLeave,
    resetHalo,
  }
}
