import { computed, onBeforeUnmount, onMounted, ref, watch, type ComputedRef, type Ref } from 'vue'
import { ICONS } from '../icons'
import type { HuntCandidateItem } from '../types'
import { ESCAPE_PRIORITY, useEscapeHandler } from './useEscapeStack'

export type DropZoneType = 'favorite' | 'accept' | 'reject'

interface UseHunterDragReviewDeps {
  activeCandidate: ComputedRef<HuntCandidateItem | null>
  modalOpen: ComputedRef<boolean>
  onExecuteZone: (zone: DropZoneType, cand?: HuntCandidateItem | null) => void
  onStepCandidate: (delta: number) => void
}

export function useHunterDragReview(deps: UseHunterDragReviewDeps) {
  const { activeCandidate, modalOpen, onExecuteZone, onStepCandidate } = deps

  const heroZoom = ref(1)
  const heroPan = ref({ x: 0, y: 0 })
  const isPanningHero = ref(false)
  const isDraggingHero = ref(false)
  const dragOverZone = ref<DropZoneType | null>(null)
  const dragPillPos = ref({ x: 0, y: 0 })
  const dropZoneEls: Ref<Partial<Record<DropZoneType, HTMLElement | null>>> = ref({})

  let dragSession: {
    startX: number
    startY: number
    cand: HuntCandidateItem
    rects: Array<{ zone: DropZoneType; rect: DOMRect }>
    moved: boolean
  } | null = null

  let panSession: {
    startX: number
    startY: number
    originX: number
    originY: number
  } | null = null

  function setDropZoneEl(zone: DropZoneType, el: unknown) {
    dropZoneEls.value[zone] = el instanceof HTMLElement ? el : null
  }

  const dragPillLabel = computed(() => {
    if (dragOverZone.value === 'favorite') return '松手 · 收藏'
    if (dragOverZone.value === 'accept') return '松手 · 入库'
    if (dragOverZone.value === 'reject') return '松手 · 丢弃'
    return '拖到上方槽位'
  })

  const dragPillIcon = computed(() => {
    if (dragOverZone.value === 'favorite') return ICONS.star
    if (dragOverZone.value === 'accept') return ICONS.check
    if (dragOverZone.value === 'reject') return ICONS.clear
    return ICONS.paw
  })

  function resetHeroZoom() {
    heroZoom.value = 1
    heroPan.value = { x: 0, y: 0 }
    isPanningHero.value = false
    panSession = null
  }

  function toggleHeroZoomAt(ev?: MouseEvent) {
    if (!activeCandidate.value) return
    if (heroZoom.value > 1) {
      resetHeroZoom()
      return
    }
    const targetZoom = 2.2
    const card = ev?.currentTarget instanceof HTMLElement ? ev.currentTarget : null
    if (ev && card) {
      const rect = card.getBoundingClientRect()
      const dx = ev.clientX - (rect.left + rect.width / 2)
      const dy = ev.clientY - (rect.top + rect.height / 2)
      heroPan.value = {
        x: Math.round(-dx * (targetZoom - 1) * 0.65),
        y: Math.round(-dy * (targetZoom - 1) * 0.65),
      }
    } else {
      heroPan.value = { x: 0, y: 0 }
    }
    heroZoom.value = targetZoom
  }

  function onHeroWheel(ev: WheelEvent) {
    if (!activeCandidate.value) return
    if (heroZoom.value <= 1 && !ev.ctrlKey) return
    ev.preventDefault()
    const step = ev.deltaY < 0 ? 0.25 : -0.25
    const next = Math.min(4, Math.max(1, Number((heroZoom.value + step).toFixed(2))))
    if (next <= 1.01) {
      resetHeroZoom()
    } else {
      heroZoom.value = next
    }
  }

  function cleanupPointerDrag() {
    window.removeEventListener('pointermove', onWindowPointerMove)
    window.removeEventListener('pointerup', onWindowPointerUp)
    window.removeEventListener('pointercancel', onWindowPointerCancel)
    dragSession = null
    panSession = null
    isDraggingHero.value = false
    isPanningHero.value = false
    dragOverZone.value = null
  }

  function onWindowPointerMove(ev: PointerEvent) {
    if (panSession) {
      heroPan.value = {
        x: panSession.originX + (ev.clientX - panSession.startX),
        y: panSession.originY + (ev.clientY - panSession.startY),
      }
      return
    }
    if (!dragSession) return
    const dx = ev.clientX - dragSession.startX
    const dy = ev.clientY - dragSession.startY
    if (!dragSession.moved) {
      if (dx * dx + dy * dy < 36) return
      dragSession.moved = true
      isDraggingHero.value = true
    }
    dragPillPos.value = { x: ev.clientX, y: ev.clientY }
    let hit: DropZoneType | null = null
    for (const item of dragSession.rects) {
      const r = item.rect
      if (
        ev.clientX >= r.left - 4 &&
        ev.clientX <= r.right + 4 &&
        ev.clientY >= r.top - 4 &&
        ev.clientY <= r.bottom + 4
      ) {
        hit = item.zone
        break
      }
    }
    if (hit && (hit === 'favorite' || hit === 'accept') && dragSession.cand.decision !== 'pending') {
      hit = null
    }
    dragOverZone.value = hit
  }

  function onWindowPointerUp() {
    if (panSession) {
      cleanupPointerDrag()
      return
    }
    if (!dragSession) return
    const shouldFire = dragSession.moved && dragOverZone.value !== null
    const targetZone = dragOverZone.value
    const targetCand = dragSession.cand
    cleanupPointerDrag()
    if (shouldFire && targetZone) {
      onExecuteZone(targetZone, targetCand)
    }
  }

  function onWindowPointerCancel() {
    cleanupPointerDrag()
  }

  function onHeroPointerDown(ev: PointerEvent) {
    if (ev.button !== 0 || !activeCandidate.value) return
    const target = ev.target as HTMLElement | null
    if (target && target.closest('button')) return
    if (heroZoom.value > 1) {
      panSession = {
        startX: ev.clientX,
        startY: ev.clientY,
        originX: heroPan.value.x,
        originY: heroPan.value.y,
      }
      isPanningHero.value = true
      window.addEventListener('pointermove', onWindowPointerMove, { passive: true })
      window.addEventListener('pointerup', onWindowPointerUp)
      window.addEventListener('pointercancel', onWindowPointerCancel)
      return
    }
    const zones: DropZoneType[] = ['favorite', 'accept', 'reject']
    const rects: Array<{ zone: DropZoneType; rect: DOMRect }> = []
    for (const z of zones) {
      const el = dropZoneEls.value[z]
      if (el) rects.push({ zone: z, rect: el.getBoundingClientRect() })
    }
    dragSession = {
      startX: ev.clientX,
      startY: ev.clientY,
      cand: activeCandidate.value,
      rects,
      moved: false,
    }
    dragPillPos.value = { x: ev.clientX, y: ev.clientY }
    window.addEventListener('pointermove', onWindowPointerMove, { passive: true })
    window.addEventListener('pointerup', onWindowPointerUp)
    window.addEventListener('pointercancel', onWindowPointerCancel)
  }

  useEscapeHandler({
    priority: ESCAPE_PRIORITY.LIGHTBOX_ZOOM,
    enabled: () => !modalOpen.value && heroZoom.value > 1,
    onEscape: () => {
      resetHeroZoom()
      return true
    },
  })

  function onGlobalKeydown(ev: KeyboardEvent) {
    if (ev.defaultPrevented) return
    if (modalOpen.value) return
    const tag = (ev.target as HTMLElement | null)?.tagName?.toLowerCase()
    if (tag === 'input' || tag === 'textarea' || tag === 'select') return
    if (!activeCandidate.value) return

    if (ev.key === 'ArrowLeft') {
      ev.preventDefault()
      onStepCandidate(-1)
    } else if (ev.key === 'ArrowRight') {
      ev.preventDefault()
      onStepCandidate(1)
    } else if (ev.key.toLowerCase() === 'd') {
      ev.preventDefault()
      onExecuteZone('favorite')
    } else if (ev.key.toLowerCase() === 'f') {
      ev.preventDefault()
      onExecuteZone('accept')
    } else if (ev.key.toLowerCase() === 'j') {
      ev.preventDefault()
      onExecuteZone('reject')
    }
  }

  watch(() => activeCandidate.value?.id, () => resetHeroZoom())

  onMounted(() => {
    window.addEventListener('keydown', onGlobalKeydown)
  })

  onBeforeUnmount(() => {
    cleanupPointerDrag()
    window.removeEventListener('keydown', onGlobalKeydown)
  })

  return {
    heroZoom,
    heroPan,
    isPanningHero,
    isDraggingHero,
    dragOverZone,
    dragPillPos,
    dragPillLabel,
    dragPillIcon,
    setDropZoneEl,
    resetHeroZoom,
    toggleHeroZoomAt,
    onHeroWheel,
    onHeroPointerDown,
  }
}
