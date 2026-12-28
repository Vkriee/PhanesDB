import { computed, onBeforeUnmount, ref, type Ref } from 'vue'
import type { PluginItem } from '../types'

const DRAG_THRESHOLD_PX = 5

export function useCatsDragReorder(
  plugins: Ref<PluginItem[]>,
  onReorder: (order: string[]) => void,
) {
  const groupContainerRef = ref<HTMLElement | null>(null)
  const draggingId = ref<string | null>(null)
  const draftOrder = ref<string[] | null>(null)

  let pendingDragId: string | null = null
  let dragStartX = 0
  let dragStartY = 0
  let suppressClick = false
  let suppressClickTimer: ReturnType<typeof setTimeout> | null = null

  const displayPlugins = computed<PluginItem[]>(() => {
    const list = plugins.value
    const order = draftOrder.value
    if (!order || order.length === 0) return list
    const byId = new Map<string, PluginItem>()
    for (const p of list) byId.set(p.id, p)
    const out: PluginItem[] = []
    const seen = new Set<string>()
    for (const pid of order) {
      const item = byId.get(pid)
      if (item && !seen.has(pid)) {
        out.push(item)
        seen.add(pid)
      }
    }
    for (const p of list) {
      if (!seen.has(p.id)) out.push(p)
    }
    return out
  })

  function setContainerEl(el: unknown) {
    if (el instanceof HTMLElement) {
      groupContainerRef.value = el
    } else if (
      el &&
      typeof el === 'object' &&
      '$el' in el &&
      (el as { $el?: unknown }).$el instanceof HTMLElement
    ) {
      groupContainerRef.value = (el as { $el: HTMLElement }).$el
    } else {
      groupContainerRef.value = null
    }
  }

  function clearWindowListeners() {
    window.removeEventListener('pointermove', onWindowPointerMove)
    window.removeEventListener('pointerup', onWindowPointerUp)
    window.removeEventListener('pointercancel', onWindowPointerCancel)
    window.removeEventListener('keydown', onWindowKeyDown)
  }

  function scheduleResetSuppressClick() {
    if (suppressClickTimer) clearTimeout(suppressClickTimer)
    suppressClickTimer = setTimeout(() => {
      suppressClick = false
      suppressClickTimer = null
    }, 60)
  }

  function finishDrag(commit: boolean) {
    clearWindowListeners()
    const wasDragging = draggingId.value !== null
    const finalOrder = draftOrder.value ? [...draftOrder.value] : null
    pendingDragId = null
    draggingId.value = null
    draftOrder.value = null

    if (wasDragging) {
      suppressClick = true
      scheduleResetSuppressClick()
    }

    if (commit && wasDragging && finalOrder) {
      const prevOrder = plugins.value.map((p) => p.id)
      const changed =
        finalOrder.length === prevOrder.length &&
        finalOrder.some((id, idx) => id !== prevOrder[idx])
      if (changed) {
        onReorder(finalOrder)
      }
    }
  }

  function updateDraftOrderForPointer(clientY: number) {
    const activeId = draggingId.value
    const order = draftOrder.value
    const container = groupContainerRef.value
    if (!activeId || !order || !container) return

    const curIdx = order.indexOf(activeId)
    if (curIdx < 0) return

    const containerTop = container.getBoundingClientRect().top
    const itemEls = Array.from(container.querySelectorAll<HTMLElement>('.cat-group[data-plugin-id]'))
    const elById = new Map<string, HTMLElement>()
    for (const el of itemEls) {
      const pid = el.dataset.pluginId
      if (pid) elById.set(pid, el)
    }

    let targetIdx = curIdx
    for (let i = 0; i < curIdx; i++) {
      const el = elById.get(order[i])
      if (!el) continue
      const midY = containerTop + el.offsetTop + el.offsetHeight / 2
      if (clientY < midY) {
        targetIdx = i
        break
      }
    }
    if (targetIdx === curIdx) {
      for (let i = order.length - 1; i > curIdx; i--) {
        const el = elById.get(order[i])
        if (!el) continue
        const midY = containerTop + el.offsetTop + el.offsetHeight / 2
        if (clientY > midY) {
          targetIdx = i
          break
        }
      }
    }

    if (targetIdx !== curIdx) {
      const next = [...order]
      const [moved] = next.splice(curIdx, 1)
      next.splice(targetIdx, 0, moved)
      draftOrder.value = next
    }
  }

  function onWindowPointerMove(ev: PointerEvent) {
    if (!pendingDragId) return
    if (!draggingId.value) {
      const dist = Math.hypot(ev.clientX - dragStartX, ev.clientY - dragStartY)
      if (dist < DRAG_THRESHOLD_PX) return
      draggingId.value = pendingDragId
      draftOrder.value = plugins.value.map((p) => p.id)
    }
    ev.preventDefault()
    updateDraftOrderForPointer(ev.clientY)
  }

  function onWindowPointerUp() {
    finishDrag(true)
  }

  function onWindowPointerCancel() {
    finishDrag(false)
  }

  function onWindowKeyDown(ev: KeyboardEvent) {
    if (ev.key === 'Escape' && (draggingId.value || pendingDragId)) {
      ev.preventDefault()
      finishDrag(false)
    }
  }

  function onPluginPointerDown(pluginId: string, ev: PointerEvent) {
    if (ev.button !== 0 || plugins.value.length <= 1) return
    const target = ev.target as HTMLElement | null
    if (target?.closest('button')) return

    clearWindowListeners()
    pendingDragId = pluginId
    dragStartX = ev.clientX
    dragStartY = ev.clientY
    window.addEventListener('pointermove', onWindowPointerMove)
    window.addEventListener('pointerup', onWindowPointerUp)
    window.addEventListener('pointercancel', onWindowPointerCancel)
    window.addEventListener('keydown', onWindowKeyDown)
  }

  function shouldSuppressClick(): boolean {
    if (!suppressClick) return false
    suppressClick = false
    return true
  }

  onBeforeUnmount(() => {
    clearWindowListeners()
    if (suppressClickTimer) {
      clearTimeout(suppressClickTimer)
      suppressClickTimer = null
    }
  })

  return {
    draggingId,
    displayPlugins,
    setContainerEl,
    onPluginPointerDown,
    shouldSuppressClick,
  }
}
