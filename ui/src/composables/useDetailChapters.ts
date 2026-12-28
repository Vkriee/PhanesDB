// @role: 大图内章节推导与切话
import { computed, markRaw, ref, type ComputedRef, type Ref } from 'vue'
import type { DetailContext, WorkDetail, WorkItem } from '../types'
import {
  extractWorkChapters,
  projectMediaListToPageItems,
  projectSeriesChapterPages,
  type WorkChapterGroup,
} from './useWorkFolderLoader'

export interface DetailChapterSwitchPayload {
  chapterKey: string
  listTitle: string
  items: WorkItem[]
}

interface UseDetailChaptersDeps {
  detail: Ref<WorkDetail | null>
  context: ComputedRef<DetailContext>
  onSwitch: (payload: DetailChapterSwitchPayload) => void
  onNotify: (msg: string) => void
}

const SWITCH_LOCK_MS = 350

/** 图集大图内的章节导航：单图集由 WorkDetail 推导；系列模式直接复用跨图集展平章节（seriesChapters） */
export function useDetailChapters(deps: UseDetailChaptersDeps) {
  const seriesChapters = computed<WorkChapterGroup[]>(() => {
    const ctx = deps.context.value
    return ctx.workFolderMode && ctx.seriesChapters && ctx.seriesChapters.length > 0 ? ctx.seriesChapters : []
  })
  const isSeries = computed(() => seriesChapters.value.length > 0)

  const chapters = computed<WorkChapterGroup[]>(() => {
    if (isSeries.value) return seriesChapters.value
    if (!deps.context.value.workFolderMode || !deps.detail.value) return []
    return extractWorkChapters(deps.detail.value)
  })

  const activeIdx = computed(() => {
    const first = deps.context.value.items[0]
    if (!first || chapters.value.length < (isSeries.value ? 1 : 2)) return -1
    if (isSeries.value) {
      return chapters.value.findIndex(
        (ch) => ch.workRowId === first.id && ch.mediaFiles.some((m) => m.media_index === first.media_index),
      )
    }
    return chapters.value.findIndex((ch) => ch.mediaFiles.some((m) => m.media_index === first.media_index))
  })

  const hasChapters = computed(() => activeIdx.value >= 0 && (isSeries.value || chapters.value.length >= 2))
  const activeChapterKey = computed(() => (activeIdx.value >= 0 ? chapters.value[activeIdx.value]?.key || '' : ''))
  const prevChapter = computed(() => (activeIdx.value > 0 ? chapters.value[activeIdx.value - 1] : null))
  const nextChapter = computed(() =>
    activeIdx.value >= 0 && activeIdx.value + 1 < chapters.value.length ? chapters.value[activeIdx.value + 1] : null,
  )

  const locked = ref(false)

  function switchChapter(dir: -1 | 1) {
    if (locked.value || !hasChapters.value || !deps.detail.value) return
    const target = dir < 0 ? prevChapter.value : nextChapter.value
    if (!target) {
      deps.onNotify(dir < 0 ? '已是第一话' : '已是最后一话')
      return
    }
    if (!target.mediaFiles.length) {
      deps.onNotify('目标章节没有可用页面')
      return
    }
    locked.value = true
    setTimeout(() => {
      locked.value = false
    }, SWITCH_LOCK_MS)
    const d = deps.detail.value
    const items = deps.context.value.items
    const firstItem = items[0]
    const lastItem = items[items.length - 1]
    const desc = Boolean(firstItem && lastItem && items.length > 1 && (firstItem.media_index ?? 0) > (lastItem.media_index ?? 0))
    const sortBy = desc ? 'page_desc' : 'page_asc'

    if (isSeries.value) {
      const groupTitle = deps.context.value.seriesTitle || d.title || d.work_id
      const projected = markRaw(projectSeriesChapterPages(d, target, sortBy, groupTitle))
      deps.onSwitch({
        chapterKey: target.key,
        listTitle: `${groupTitle} · ${target.title}`,
        items: projected,
      })
      return
    }

    const workTitle = d.title || d.work_id
    const projected = markRaw(
      projectMediaListToPageItems(d, target.mediaFiles, sortBy, `${workTitle} · ${target.title}`),
    )
    deps.onSwitch({
      chapterKey: target.key,
      listTitle: `${workTitle} · ${target.title}`,
      items: projected,
    })
  }

  return { hasChapters, activeChapterKey, prevChapter, nextChapter, switchChapter }
}
