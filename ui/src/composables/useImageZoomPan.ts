import { computed, onBeforeUnmount, onMounted, ref, type ComputedRef, type Ref, type WritableComputedRef } from 'vue'
import type { MediaFileItem } from '../types'

// 默认 100% 浏览基准比例系数（对齐舒适留白视野，等价原 72% 观感）
const DEFAULT_DETAIL_SCALE = 0.72
// 自定义连续双击判定窗口与允许的手部轻微抖动容差
const DBLCLICK_WINDOW_MS = 360
const DBLCLICK_MAX_DIST_PX = 16

const HOTZONE_EXCLUDED_SELECTOR = ['button', 'a', 'input', 'textarea', 'select', 'label', '[role="button"]',
  '.vid-progress-hit', '.long-video-controls', '.long-video-popover', '.multi-seg-bar', '.thumb-strip-wrap',
  '.sh-ava', '.sh-name', '.sh-pill', '.selectable-text',
  '.url-chip', '.eh-tag-pill', '.t-item', '.dual-attr'].join(', ')

export type StageClickOutcome = 'ignored' | 'edge' | 'dblclick' | 'center'

interface UseImageZoomPanDeps {
  detailRootEl: Ref<HTMLElement | null>
  detailScrollEl: Ref<HTMLElement | null>
  currentMedia: ComputedRef<MediaFileItem | undefined>
  zoom: WritableComputedRef<number>
  baseHeightMultiplier?: ComputedRef<number>
  edgeNavEnabled?: ComputedRef<boolean>
  canGoPrev: ComputedRef<boolean>
  canGoNext: ComputedRef<boolean>
  onGoPrev: () => void
  onGoNext: () => void
}

export function useImageZoomPan(deps: UseImageZoomPanDeps) {
  const {
    detailRootEl,
    detailScrollEl,
    currentMedia,
    zoom,
    baseHeightMultiplier,
    edgeNavEnabled,
    canGoPrev,
    canGoNext,
    onGoPrev,
    onGoNext,
  } = deps

  const panX = ref(0)
  const panY = ref(0)
  const dragging = ref(false)
  const paneWidth = ref(1100)
  const paneHeight = ref(760)
  const imgNaturalW = ref(0)
  const imgNaturalH = ref(0)
  const stageHoverZone = ref<'prev' | 'next' | 'center'>('center')
  const pageHoverBlocked = ref(false)

  let rootResizeObs: ResizeObserver | null = null
  let didDragMove = false
  let dragStartX = 0
  let dragStartY = 0
  let panOriginX = 0
  let panOriginY = 0
  let lastCenterClickTime = 0
  let lastCenterClickX = 0
  let lastCenterClickY = 0

  const isVideoMedia = computed(() => currentMedia.value?.media_type === 'video')

  const effectiveImgDims = computed(() => {
    const fallbackW = isVideoMedia.value ? 1280 : 1200
    const fallbackH = isVideoMedia.value ? 720 : 900
    const w = imgNaturalW.value || currentMedia.value?.width || fallbackW
    const h = imgNaturalH.value || currentMedia.value?.height || fallbackH
    return { w: Math.max(1, w), h: Math.max(1, h) }
  })

  const imgHeightOverWidth = computed(() => effectiveImgDims.value.h / effectiveImgDims.value.w)

  const maxMediaViewportHeight = computed(() => Math.max(300, paneHeight.value))

  const baseImageBox = computed(() => {
    const pw = Math.max(320, paneWidth.value)
    const ph = Math.max(300, paneHeight.value)
    const maxH = maxMediaViewportHeight.value
    const hw = imgHeightOverWidth.value
    const mult = Math.max(0.5, baseHeightMultiplier?.value ?? 1)
    const effectiveScale = DEFAULT_DETAIL_SCALE * mult

    const fitW = Math.min(pw, pw * effectiveScale)
    const fitH = Math.min(maxH, ph * effectiveScale)
    const fullWHeight = fitW * hw
    if (fullWHeight > fitH) {
      const h = Math.max(120, Math.round(fitH))
      const w = Math.min(pw, Math.max(120, Math.round(h / hw)))
      return { w, h }
    }

    return { w: Math.max(120, Math.round(fitW)), h: Math.max(120, Math.round(fullWHeight)) }
  })

  const scaledImageBox = computed(() => {
    const z = zoom.value
    return { w: Math.max(80, Math.round(baseImageBox.value.w * z)),
      h: Math.max(80, Math.round(baseImageBox.value.h * z)) }
  })

  // 缩放时舞台容器高度随媒体高度实时变矮/变高；上限为视口高度
  const stageViewportHeight = computed(() => {
    const maxH = maxMediaViewportHeight.value
    const sh = scaledImageBox.value.h
    return Math.min(maxH, Math.max(120, sh))
  })

  const canPanImage = computed(
    () => scaledImageBox.value.w > paneWidth.value + 2 || scaledImageBox.value.h > stageViewportHeight.value + 2)

  const isEdgeNavEnabled = computed(() => (edgeNavEnabled ? edgeNavEnabled.value : true))

  const isHoveringActiveEdge = computed(
    () =>
      isEdgeNavEnabled.value &&
      !pageHoverBlocked.value &&
      ((stageHoverZone.value === 'prev' && canGoPrev.value) || (stageHoverZone.value === 'next' && canGoNext.value)),
  )

  const pageEdgeNavCursor = computed(() => !dragging.value && isHoveringActiveEdge.value)

  const stageCursorClass = computed(() => {
    if (dragging.value) return 'dragging'
    if (isHoveringActiveEdge.value) return 'edge-nav'
    if (canPanImage.value && stageHoverZone.value === 'center') return 'zoomed'
    return ''
  })

  function resetClickPair() {
    lastCenterClickTime = 0
  }

  function resetZoom() {
    zoom.value = 1
    panX.value = 0
    panY.value = 0
    resetClickPair()
  }

  function resetPanAndExpand() {
    panX.value = 0
    panY.value = 0
    imgNaturalW.value = 0
    imgNaturalH.value = 0
    didDragMove = false
    resetClickPair()
  }

  function onMainImgLoad(ev: Event) {
    const img = ev.target as HTMLImageElement
    if (img && img.naturalWidth > 0 && img.naturalHeight > 0) {
      imgNaturalW.value = img.naturalWidth
      imgNaturalH.value = img.naturalHeight
    }
  }

  function onVideoMetaLoad(width: number, height: number) {
    if (width > 0 && height > 0) {
      imgNaturalW.value = width
      imgNaturalH.value = height
    }
  }

  function zoomInStep(step = 0.25) {
    zoom.value = Math.min(5, Number((zoom.value + step).toFixed(2)))
  }

  // 仅当按住 Ctrl 键滚动滚轮时才放大或缩小；未按住 Ctrl 时正常滚动页面
  function onDetailWheel(ev: WheelEvent) {
    if (!ev.ctrlKey) return
    ev.preventDefault()
    const delta = ev.deltaY < 0 ? 0.14 : -0.14
    const next = Math.min(5, Math.max(0.25, Number((zoom.value + delta).toFixed(2))))
    zoom.value = next
    if (next <= 1) {
      panX.value = 0
      panY.value = 0
    }
  }

  function isHotzoneBlockedTarget(target: EventTarget | null): boolean {
    if (!(target instanceof Element)) return false
    return Boolean(target.closest(HOTZONE_EXCLUDED_SELECTOR))
  }

  // 以整个详情页可用宽度（不含右侧滚动条）为基准计算横向比例
  function getPageRelX(ev: MouseEvent): number | null {
    const container = detailScrollEl.value || detailRootEl.value
    if (!container) return null
    const rect = container.getBoundingClientRect()
    const usableW = container.clientWidth
    if (usableW <= 0) return null
    const offsetX = ev.clientX - rect.left
    if (offsetX < 0 || offsetX > usableW) return null
    return offsetX / usableW
  }

  function updateHoverState(ev: MouseEvent) {
    const blocked = isHotzoneBlockedTarget(ev.target)
    pageHoverBlocked.value = blocked
    if (!isEdgeNavEnabled.value) {
      stageHoverZone.value = 'center'
      return
    }
    const relX = getPageRelX(ev)
    if (blocked || relX === null) {
      stageHoverZone.value = 'center'
      return
    }
    if (relX < 0.2) stageHoverZone.value = 'prev'
    else if (relX > 0.8) stageHoverZone.value = 'next'
    else stageHoverZone.value = 'center'
  }

  function onPageMouseMove(ev: MouseEvent) {
    updateHoverState(ev)
  }

  function onPageMouseLeave() {
    stageHoverZone.value = 'center'
    pageHoverBlocked.value = false
  }

  function onStageMouseMove(ev: MouseEvent) {
    updateHoverState(ev)
  }

  // 整页左右 20% 区域单击触发“上一张 / 下一张”（自动排除交互控件与文本选择）
  function onPageClick(ev: MouseEvent) {
    if (didDragMove) {
      didDragMove = false
      return
    }
    if (!isEdgeNavEnabled.value) return
    if (ev.button !== 0) return
    if (window.getSelection()?.toString()) return
    if (isHotzoneBlockedTarget(ev.target)) return
    const relX = getPageRelX(ev)
    if (relX === null) return
    if (relX < 0.2 && canGoPrev.value) {
      resetClickPair()
      onGoPrev()
    } else if (relX > 0.8 && canGoNext.value) {
      resetClickPair()
      onGoNext()
    }
  }

  // 自定义成对连续双击判定：每完成一对双击立即清零计时，避免 Chromium detail=3/4/5... 不再派发 dblclick
  function checkRapidCenterDblClick(ev: MouseEvent): boolean {
    const now = performance.now()
    const dt = now - lastCenterClickTime
    const dist = Math.hypot(ev.clientX - lastCenterClickX, ev.clientY - lastCenterClickY)
    if (lastCenterClickTime > 0 && dt <= DBLCLICK_WINDOW_MS && dist <= DBLCLICK_MAX_DIST_PX) {
      lastCenterClickTime = 0
      return true
    }
    lastCenterClickTime = now
    lastCenterClickX = ev.clientX
    lastCenterClickY = ev.clientY
    return false
  }

  // 统一舞台点击分发：区分拖拽屏蔽、整页左右 20% 翻页、中间 60% 连续双击放大与单击
  function resolveStageClick(ev: MouseEvent): StageClickOutcome {
    if (didDragMove) {
      didDragMove = false
      resetClickPair()
      return 'ignored'
    }
    if (ev.button !== 0) return 'ignored'
    if (isHotzoneBlockedTarget(ev.target)) return 'ignored'
    const relX = getPageRelX(ev)
    if (relX === null) return 'ignored'
    if (isEdgeNavEnabled.value) {
      if (relX < 0.2) {
        resetClickPair()
        if (canGoPrev.value) onGoPrev()
        return 'edge'
      }
      if (relX > 0.8) {
        resetClickPair()
        if (canGoNext.value) onGoNext()
        return 'edge'
      }
    }
    if (checkRapidCenterDblClick(ev)) {
      zoomInStep(0.25)
      return 'dblclick'
    }
    return 'center'
  }

  function onImgMouseDown(ev: MouseEvent) {
    didDragMove = false
    if (!canPanImage.value || ev.button !== 0) return
    ev.preventDefault()
    dragging.value = true
    dragStartX = ev.clientX
    dragStartY = ev.clientY
    panOriginX = panX.value
    panOriginY = panY.value
  }

  function onWinMouseMove(ev: MouseEvent) {
    if (!dragging.value) return
    const dx = ev.clientX - dragStartX
    const dy = ev.clientY - dragStartY
    if (Math.abs(dx) > 5 || Math.abs(dy) > 5) {
      didDragMove = true
    }
    panX.value = panOriginX + dx
    panY.value = panOriginY + dy
  }

  function onWinMouseUp() {
    if (!dragging.value) return
    dragging.value = false
    if (didDragMove) {
      // 同步 click 会在当前宏任务立即触发并消费 didDragMove；若松手在窗口外未触发 click，下一轮自动清零
      setTimeout(() => {
        didDragMove = false
      }, 0)
    }
  }

  function measureDetailPane() {
    if (!detailRootEl.value) return
    paneWidth.value = Math.max(320, detailRootEl.value.clientWidth)
    paneHeight.value = Math.max(300, detailRootEl.value.clientHeight)
  }

  onMounted(() => {
    measureDetailPane()
    if (detailRootEl.value) {
      rootResizeObs = new ResizeObserver(() => measureDetailPane())
      rootResizeObs.observe(detailRootEl.value)
    }
    window.addEventListener('mousemove', onWinMouseMove)
    window.addEventListener('mouseup', onWinMouseUp)
  })

  onBeforeUnmount(() => {
    rootResizeObs?.disconnect()
    window.removeEventListener('mousemove', onWinMouseMove)
    window.removeEventListener('mouseup', onWinMouseUp)
  })

  return { paneWidth, paneHeight, panX, panY, dragging, scaledImageBox, stageViewportHeight, stageCursorClass,
    pageEdgeNavCursor, resetZoom, resetPanAndExpand, onMainImgLoad, onVideoMetaLoad, onDetailWheel, onPageMouseMove,
    onPageMouseLeave, onPageClick, onStageMouseMove, resolveStageClick, onImgMouseDown }
}
