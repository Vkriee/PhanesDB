import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch, type ComputedRef, type Ref } from 'vue'
import { api } from '../api.ts'
import type { DetailContext, MediaFileItem, WorkDetail, WorkItem } from '../types'

export interface LongVideoShortcutActions {
  togglePlay?: () => void
  seekBy?: (deltaSec: number) => void
  adjustVolume?: (delta: number) => void
  toggleMute?: () => void
  toggleFullscreen?: () => void
  toggleDanmaku?: () => void
  toggleSubtitle?: () => void
}

interface UseDetailNavigationDeps {
  context: ComputedRef<DetailContext>
  detail: Ref<WorkDetail | null>
  mediaPageIdx: Ref<number>
  activeVideoProgressPct: Ref<number>
  detailScrollEl: Ref<HTMLElement | null>
  currentSummaryItem: ComputedRef<WorkItem | undefined>
  currentMedia: ComputedRef<MediaFileItem | undefined>
  hasAudio: ComputedRef<boolean>
  onResetPanAndExpand: () => void
  onNotifyManualPageChange: () => void
  onToggleAudioPause: () => void
  onToggleVideoPlay: () => void
  onScrollThumbStrip: (smooth: boolean) => void
  onEmitClose: () => void
  onEmitChangeIndex: (newIndex: number, mediaIdx?: number) => void
  onEmitChangeMediaIndex: (mediaIdx: number) => void
  /** 条漫阅读模式：键盘改为纵向滚动 + 左右切话；单页模式翻至首尾页及 Shift+←/→ 亦复用切话回调 */
  stripMode?: ComputedRef<boolean>
  onStripChapter?: (dir: -1 | 1) => void
  hasPrevChapter?: ComputedRef<boolean>
  hasNextChapter?: ComputedRef<boolean>
  shortcutsPaused?: Ref<boolean> | ComputedRef<boolean>
  /** 长视频模式：快捷键切换为定位/音量/弹幕/字幕/全屏路由，Shift+←/→ 与 PgUp/PgDn 切作品 */
  isLongVideoMode?: Ref<boolean> | ComputedRef<boolean>
  longVideoActions?: LongVideoShortcutActions
}

/** 根据期望的 media_index 在作品媒体列表中查找目标分页下标，未命中时安全钳位到 [0, list.length - 1] */
export function resolveTargetMediaPageIndex(mediaFiles: ReadonlyArray<Pick<MediaFileItem, 'media_index'>> | undefined,
  preferredMediaIndex: number | undefined, fallbackMediaIndex?: number): number {
  const list = mediaFiles || []
  if (list.length === 0) return 0
  const wanted = preferredMediaIndex !== undefined ? preferredMediaIndex : fallbackMediaIndex
  if (wanted === undefined || !Number.isFinite(wanted)) return 0
  const pos = list.findIndex((m) => m.media_index === wanted)
  if (pos >= 0) return pos
  return Math.min(list.length - 1, Math.max(0, Math.floor(wanted)))
}

/** 计算左右切作品时应传递的目标 mediaIndex 与是否落到上一作品末页（搜索命中优先定位命中页） */
export function resolveWorkStepTarget(targetItem: Pick<WorkItem, 'media_index'> | undefined,
  direction: 'next' | 'prev'): { mediaIndex: number | undefined; landOnLastMedia: boolean } {
  const hitMediaIdx = targetItem?.media_index
  if (typeof hitMediaIdx === 'number' && Number.isFinite(hitMediaIdx)) {
    return { mediaIndex: hitMediaIdx, landOnLastMedia: false }
  }
  return direction === 'prev'
    ? { mediaIndex: undefined, landOnLastMedia: true }
    : { mediaIndex: 0, landOnLastMedia: false }
}

export function useDetailNavigation(deps: UseDetailNavigationDeps) {
  let pendingLandOnLastMedia = false
  let fetchSeq = 0

  const isWorkFolderMode = computed(() => Boolean(deps.context.value.workFolderMode))

  const canGoPrev = computed(() =>
    isWorkFolderMode.value
      ? deps.context.value.currentIndex > 0 || Boolean(deps.hasPrevChapter?.value)
      : deps.mediaPageIdx.value > 0 || deps.context.value.currentIndex > 0,
  )

  const canGoNext = computed(() => {
    if (isWorkFolderMode.value) {
      return (
        deps.context.value.currentIndex < deps.context.value.items.length - 1 || Boolean(deps.hasNextChapter?.value))
    }
    const mediaLen = deps.detail.value?.media_files.length || deps.currentSummaryItem.value?.media_count || 1
    return (
      deps.mediaPageIdx.value < mediaLen - 1 || deps.context.value.currentIndex < deps.context.value.items.length - 1)
  })

  function resolveFolderMediaPos(loaded: WorkDetail): number {
    return resolveTargetMediaPageIndex(loaded.media_files, deps.currentSummaryItem.value?.media_index,
      deps.context.value.initialMediaIndex)
  }

  async function fetchDetail(preserveInitialMedia = false) {
    const item = deps.currentSummaryItem.value
    if (!item) return
    deps.onResetPanAndExpand()

    if (
      isWorkFolderMode.value &&
      deps.detail.value &&
      deps.detail.value.id === item.id &&
      deps.detail.value.source === item.source
    ) {
      deps.mediaPageIdx.value = resolveFolderMediaPos(deps.detail.value)
      deps.onEmitChangeMediaIndex(deps.mediaPageIdx.value)
      deps.detailScrollEl.value?.scrollTo({ top: 0 })
      await nextTick()
      deps.onScrollThumbStrip(!preserveInitialMedia)
      return
    }

    const seq = ++fetchSeq
    const loaded = await api.workDetail(item.id, item.source)
    if (seq !== fetchSeq) return
    deps.detail.value = loaded
    const mLen = Math.max(1, loaded.media_files?.length || 1)
    if (isWorkFolderMode.value) {
      deps.mediaPageIdx.value = resolveFolderMediaPos(loaded)
    } else if (pendingLandOnLastMedia) {
      pendingLandOnLastMedia = false
      deps.mediaPageIdx.value = mLen - 1
    } else {
      deps.mediaPageIdx.value = resolveTargetMediaPageIndex(loaded.media_files,
        deps.currentSummaryItem.value?.media_index,
        preserveInitialMedia ? deps.context.value.initialMediaIndex : undefined)
    }
    deps.onEmitChangeMediaIndex(deps.mediaPageIdx.value)
    deps.detailScrollEl.value?.scrollTo({ top: 0 })

    await nextTick()
    deps.onScrollThumbStrip(!preserveInitialMedia)
  }

  function goNext() {
    deps.onNotifyManualPageChange()
    if (isWorkFolderMode.value) {
      if (deps.context.value.currentIndex < deps.context.value.items.length - 1) {
        const nextIdx = deps.context.value.currentIndex + 1
        deps.onEmitChangeIndex(nextIdx, deps.context.value.items[nextIdx]?.media_index ?? 0)
      } else if (deps.hasNextChapter?.value) {
        deps.onStripChapter?.(1)
      }
      return
    }
    const mLen = deps.detail.value?.media_files.length || 1
    if (deps.mediaPageIdx.value < mLen - 1) {
      deps.mediaPageIdx.value++
      deps.onEmitChangeMediaIndex(deps.mediaPageIdx.value)
      deps.onResetPanAndExpand()
      deps.detailScrollEl.value?.scrollTo({ top: 0, behavior: 'smooth' })
      return
    }
    if (deps.context.value.currentIndex < deps.context.value.items.length - 1) {
      const nextIdx = deps.context.value.currentIndex + 1
      const target = resolveWorkStepTarget(deps.context.value.items[nextIdx], 'next')
      pendingLandOnLastMedia = target.landOnLastMedia
      deps.onEmitChangeIndex(nextIdx, target.mediaIndex)
    }
  }

  function goPrev() {
    deps.onNotifyManualPageChange()
    if (isWorkFolderMode.value) {
      if (deps.context.value.currentIndex > 0) {
        const prevIdx = deps.context.value.currentIndex - 1
        deps.onEmitChangeIndex(prevIdx, deps.context.value.items[prevIdx]?.media_index ?? 0)
      } else if (deps.hasPrevChapter?.value) {
        deps.onStripChapter?.(-1)
      }
      return
    }
    if (deps.mediaPageIdx.value > 0) {
      deps.mediaPageIdx.value--
      deps.onEmitChangeMediaIndex(deps.mediaPageIdx.value)
      deps.onResetPanAndExpand()
      deps.detailScrollEl.value?.scrollTo({ top: 0, behavior: 'smooth' })
      return
    }
    if (deps.context.value.currentIndex > 0) {
      const prevIdx = deps.context.value.currentIndex - 1
      const target = resolveWorkStepTarget(deps.context.value.items[prevIdx], 'prev')
      pendingLandOnLastMedia = target.landOnLastMedia
      deps.onEmitChangeIndex(prevIdx, target.mediaIndex)
    }
  }

  function selectMediaSubPage(idx: number) {
    deps.onNotifyManualPageChange()
    deps.mediaPageIdx.value = idx
    deps.onEmitChangeMediaIndex(idx)
    deps.onResetPanAndExpand()
    deps.detailScrollEl.value?.scrollTo({ top: 0, behavior: 'smooth' })
  }

  // 条漫模式键盘：↑↓ 小步滚动，Space/PgUp/PgDn 整屏滚动，Home/End 跳首尾，←/→ 上一话/下一话
  function handleStripKey(ev: KeyboardEvent): boolean {
    if (ev.ctrlKey || ev.altKey || ev.metaKey) return false
    const el = deps.detailScrollEl.value
    const page = el ? el.clientHeight * 0.9 : 600
    let dy: number | null = null
    switch (ev.key) {
      case 'ArrowLeft':
        ev.preventDefault()
        deps.onStripChapter?.(-1)
        return true
      case 'ArrowRight':
        ev.preventDefault()
        deps.onStripChapter?.(1)
        return true
      case 'ArrowUp': dy = -90; break
      case 'ArrowDown': dy = 90; break
      case 'PageUp': dy = -page; break
      case 'PageDown': dy = page; break
      case 'Home':
        ev.preventDefault()
        el?.scrollTo({ top: 0, behavior: 'smooth' })
        return true
      case 'End':
        ev.preventDefault()
        el?.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
        return true
      case ' ': dy = ev.shiftKey ? -page : page; break
      default: return false
    }
    ev.preventDefault()
    el?.scrollBy({ top: dy ?? 0, behavior: 'smooth' })
    return true
  }

  function stepWork(dir: -1 | 1) {
    deps.onNotifyManualPageChange()
    const targetIdx = deps.context.value.currentIndex + dir
    if (targetIdx < 0 || targetIdx >= deps.context.value.items.length) return
    const target = resolveWorkStepTarget(deps.context.value.items[targetIdx], dir < 0 ? 'prev' : 'next')
    pendingLandOnLastMedia = target.landOnLastMedia
    deps.onEmitChangeIndex(targetIdx, target.mediaIndex)
  }

  function handleLongVideoKey(ev: KeyboardEvent): boolean {
    const acts = deps.longVideoActions
    if (!acts) return false
    const hasMod = ev.ctrlKey || ev.altKey || ev.metaKey
    if (hasMod) return false
    switch (ev.key) {
      case 'ArrowLeft':
        ev.preventDefault()
        if (ev.shiftKey) stepWork(-1)
        else acts.seekBy?.(-5)
        return true
      case 'ArrowRight':
        ev.preventDefault()
        if (ev.shiftKey) stepWork(1)
        else acts.seekBy?.(5)
        return true
      case 'PageUp':
        ev.preventDefault()
        stepWork(-1)
        return true
      case 'PageDown':
        ev.preventDefault()
        stepWork(1)
        return true
      case 'ArrowUp':
        ev.preventDefault()
        acts.adjustVolume?.(0.05)
        return true
      case 'ArrowDown':
        ev.preventDefault()
        acts.adjustVolume?.(-0.05)
        return true
      case 'm':
      case 'M':
        ev.preventDefault()
        acts.toggleMute?.()
        return true
      case 'f':
      case 'F':
        ev.preventDefault()
        acts.toggleFullscreen?.()
        return true
      case 'd':
      case 'D':
        ev.preventDefault()
        acts.toggleDanmaku?.()
        return true
      case 'c':
      case 'C':
        ev.preventDefault()
        acts.toggleSubtitle?.()
        return true
      default:
        if (ev.code === 'Space' || ev.key === ' ') {
          ev.preventDefault()
          acts.togglePlay?.()
          return true
        }
        return false
    }
  }

  function onKeydown(ev: KeyboardEvent) {
    if (ev.defaultPrevented || deps.shortcutsPaused?.value) return
    const target = ev.target as HTMLElement | null
    const tag = target?.tagName
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target?.isContentEditable) return
    if (deps.stripMode?.value && handleStripKey(ev)) return
    if (deps.isLongVideoMode?.value && handleLongVideoKey(ev)) return
    if (ev.key === 'Escape') {
      ev.preventDefault()
      deps.onEmitClose()
    } else if (ev.key === 'ArrowLeft') {
      ev.preventDefault()
      if (isWorkFolderMode.value && ev.shiftKey) {
        deps.onStripChapter?.(-1)
      } else {
        goPrev()
      }
    } else if (ev.key === 'ArrowRight') {
      ev.preventDefault()
      if (isWorkFolderMode.value && ev.shiftKey) {
        deps.onStripChapter?.(1)
      } else {
        goNext()
      }
    } else if (isWorkFolderMode.value && !ev.ctrlKey && !ev.altKey && !ev.metaKey && ev.key === '[') {
      ev.preventDefault()
      deps.onStripChapter?.(-1)
    } else if (isWorkFolderMode.value && !ev.ctrlKey && !ev.altKey && !ev.metaKey && ev.key === ']') {
      ev.preventDefault()
      deps.onStripChapter?.(1)
    } else if (ev.code === 'Space' || ev.key === ' ') {
      if (deps.hasAudio.value) {
        ev.preventDefault()
        deps.onToggleAudioPause()
      } else if (deps.currentMedia.value?.media_type === 'video') {
        ev.preventDefault()
        deps.onToggleVideoPlay()
      }
    }
  }

  watch(
    () => [deps.context.value.currentIndex, deps.currentSummaryItem.value?.id, deps.currentSummaryItem.value?.source,
      deps.currentSummaryItem.value?.media_index, deps.context.value.loadingFull] as const,
    ([, nextId, nextSource, nextMediaIndex, nextLoadingFull], [, prevId, prevSource, , prevLoadingFull]) => {
      if (
        !isWorkFolderMode.value &&
        prevLoadingFull &&
        !nextLoadingFull &&
        nextId !== undefined &&
        nextId === prevId &&
        nextSource === prevSource &&
        nextMediaIndex === undefined
      ) {
        if (deps.detail.value && deps.detail.value.id === nextId && deps.detail.value.source === nextSource) {
          return
        }
        fetchDetail(true)
        return
      }
      fetchDetail(false)
    },
  )
  watch(
    () => [deps.detail.value?.source, deps.detail.value?.id, deps.mediaPageIdx.value],
    () => {
      deps.activeVideoProgressPct.value = 0
    },
  )
  watch(
    () => deps.currentSummaryItem.value?.is_favorite,
    (val) => {
      if (deps.detail.value && val !== undefined) deps.detail.value.is_favorite = val
    },
  )

  onMounted(async () => {
    await fetchDetail(true)
    window.addEventListener('keydown', onKeydown)
  })

  onBeforeUnmount(() => {
    window.removeEventListener('keydown', onKeydown)
  })

  return { isWorkFolderMode, canGoPrev, canGoNext, goNext, goPrev, selectMediaSubPage }
}
