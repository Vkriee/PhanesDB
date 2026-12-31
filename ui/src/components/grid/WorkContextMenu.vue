<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '../../api'
import { useWorkActionBus, type FolderCapabilities } from '../../composables/workActionBus'
import { openSeriesDialog } from '../../composables/useSeriesDialogs'
import { ICONS } from '../../icons'
import type { WorkDetail, WorkItem } from '../../types'
import { getPluginManifest } from '../../utils/pluginRegistry'
import { resolveWorkAuthorUrl, resolveWorkWebUrl } from '../../utils/workUrls'

const props = defineProps<{
  item: WorkItem | null
  x: number
  y: number
  folderHints?: FolderCapabilities
  hideWorkActions?: boolean
  isPageItem?: boolean
  canToggleSelectMode?: boolean
  selectMode?: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'toggleSelectMode'): void
}>()

const workActions = useWorkActionBus()

const menuEl = ref<HTMLElement | null>(null)
const pos = ref({ x: 0, y: 0 })
const positioned = ref(false)
const detail = ref<WorkDetail | null>(null)
const detailLoaded = ref(false)

let layoutSeq = 0
let detailSeq = 0
let detailPromise: Promise<WorkDetail | null> | null = null

const EDGE_MARGIN = 10
const NATIVE_CAPTION_H = 44
const NATIVE_CAPTION_W = 150

const sourceManifest = computed(() => (props.item ? getPluginManifest(props.item.source) : undefined))

const isGalleryFolderWork = computed<boolean>(() => Boolean(sourceManifest.value?.work_as_folder && !props.isPageItem))

const copyPathLabel = computed(() => isGalleryFolderWork.value ? '复制文件夹路径' : '复制文件路径')

const capabilitiesReady = computed(() => Boolean(props.folderHints || detailLoaded.value))

const effectiveIsLikesFolder = computed<boolean>(() => {
  if (detail.value && typeof detail.value.is_likes_folder === 'boolean') {
    return detail.value.is_likes_folder
  }
  if (props.folderHints) return props.folderHints.isLikesFolder
  return false
})

const effectiveSupportsOnlineUnfav = computed<boolean>(() => {
  if (detail.value && typeof detail.value.supports_online_unfavorite === 'boolean') {
    return detail.value.supports_online_unfavorite
  }
  if (props.folderHints) return props.folderHints.supportsOnlineUnfavorite
  return Boolean(sourceManifest.value?.supports_online_unfavorite)
})

const effectiveSupportsMoveFav = computed<boolean>(() => {
  if (detail.value && typeof detail.value.supports_move_favorite === 'boolean') {
    return detail.value.supports_move_favorite
  }
  if (props.folderHints) return props.folderHints.supportsMoveFavorite
  return Boolean(sourceManifest.value?.supports_move_favorite)
})

const effectiveCanMoveFavorite = computed<boolean>(() => {
  if (detail.value && typeof detail.value.can_move_favorite === 'boolean') {
    return detail.value.can_move_favorite
  }
  if (props.folderHints && typeof props.folderHints.canMoveFavorite === 'boolean') {
    return props.folderHints.canMoveFavorite
  }
  return Boolean(effectiveIsLikesFolder.value && effectiveSupportsMoveFav.value)
})

const workUrl = computed(() => (props.item ? resolveWorkWebUrl(props.item, detail.value) : ''))
const authorUrl = computed(
  () => props.item ? resolveWorkAuthorUrl(props.item, detail.value, effectiveIsLikesFolder.value) : '')

const showOpenWork = computed(() => {
  if (!props.item) return false
  if (workUrl.value) return true
  if (!detailLoaded.value) {
    const urls = sourceManifest.value?.urls
    if (!urls || !urls.work_url) return true
  }
  return false
})

const showOpenAuthor = computed(() => {
  if (!props.item) return false
  if (authorUrl.value) return true
  if (!detailLoaded.value) {
    const urls = sourceManifest.value?.urls
    if (!urls || urls.author_url || urls.author_tag_search || Object.keys(urls).length === 0) {
      return true
    }
  }
  return false
})

const showUnfavorite = computed(() =>
  Boolean(
    props.item &&
      !props.hideWorkActions &&
      capabilitiesReady.value &&
      effectiveIsLikesFolder.value &&
      effectiveSupportsOnlineUnfav.value,
  ),
)

const showMoveFavorite = computed(() =>
  Boolean(
    props.item &&
      !props.hideWorkActions &&
      capabilitiesReady.value &&
      effectiveCanMoveFavorite.value &&
      effectiveSupportsMoveFav.value,
  ),
)

const showDelete = computed(
  () => Boolean(props.item && !props.hideWorkActions && capabilitiesReady.value && !effectiveIsLikesFolder.value))

const showBlacklist = computed(
  () => Boolean(props.item && !props.hideWorkActions && capabilitiesReady.value && !effectiveIsLikesFolder.value))

async function ensureDetail(): Promise<WorkDetail | null> {
  if (detail.value) return detail.value
  if (detailPromise) return detailPromise
  return null
}

async function copyTextToClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // WebView2 无焦点或权限受限时走 execCommand 兜底
  }
  try {
    const ta = document.createElement('textarea')
    ta.value = text
    ta.style.position = 'fixed'
    ta.style.left = '-9999px'
    ta.style.top = '-9999px'
    document.body.appendChild(ta)
    ta.focus()
    ta.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(ta)
    return ok
  } catch {
    return false
  }
}

async function updatePosition() {
  const seq = ++layoutSeq
  if (!props.item) return

  await nextTick()
  if (seq !== layoutSeq || !props.item || !menuEl.value) return

  const box = menuEl.value.getBoundingClientRect()
  const bw = Math.max(1, box.width)
  const bh = Math.max(1, box.height)
  const vw = document.documentElement.clientWidth || window.innerWidth
  const vh = document.documentElement.clientHeight || window.innerHeight

  let x = props.x
  let y = props.y

  if (x + bw > vw - EDGE_MARGIN) {
    x = Math.max(EDGE_MARGIN, props.x - bw)
  }
  if (y + bh > vh - EDGE_MARGIN) {
    y = Math.max(EDGE_MARGIN, props.y - bh)
  }

  x = Math.min(Math.max(EDGE_MARGIN, vw - bw - EDGE_MARGIN), Math.max(EDGE_MARGIN, x))
  y = Math.min(Math.max(EDGE_MARGIN, vh - bh - EDGE_MARGIN), Math.max(EDGE_MARGIN, y))

  // 避开右上角原生窗口控制三键区域
  if (y < NATIVE_CAPTION_H && x + bw > vw - NATIVE_CAPTION_W) {
    const pushedY = Math.min(Math.max(EDGE_MARGIN, vh - bh - EDGE_MARGIN), NATIVE_CAPTION_H)
    y = pushedY
    if (y < NATIVE_CAPTION_H) {
      x = Math.max(EDGE_MARGIN, vw - NATIVE_CAPTION_W - bw - EDGE_MARGIN)
    }
  }

  pos.value = { x: Math.round(x), y: Math.round(y) }
  positioned.value = true
}

watch(
  [() => props.item, () => props.x, () => props.y],
  ([nextItem]) => {
    positioned.value = false
    detail.value = null
    detailLoaded.value = false
    detailPromise = null

    if (!nextItem) return

    const seq = ++detailSeq
    detailPromise = api
      .workDetail(nextItem.id, nextItem.source)
      .then((res) => {
        if (seq === detailSeq) {
          detail.value = res
          detailLoaded.value = true
          updatePosition()
        }
        return res
      })
      .catch(() => {
        if (seq === detailSeq) {
          detailLoaded.value = true
          updatePosition()
        }
        return null
      })

    updatePosition()
  },
  { immediate: true },
)

function parentDirPath(pathStr: string): string {
  const clean = pathStr.trim().replace(/[\\/]+$/, '')
  const sepIdx = Math.max(clean.lastIndexOf('\\'), clean.lastIndexOf('/'))
  return sepIdx > 0 ? clean.slice(0, sepIdx) : ''
}

function resolveLocalTargetPath(current: WorkItem, d: WorkDetail | null, isFolderWork: boolean): string {
  if (isFolderWork) {
    const folderPath = (d?.full_folder_path || '').trim()
    if (folderPath) return folderPath
  }
  const targetMediaIdx = Math.max(0, Number(current.media_index ?? 0))
  const targetMedia =
    d?.media_files?.find((m) => m.media_index === targetMediaIdx) ||
    d?.media_files?.[targetMediaIdx] ||
    d?.media_files?.[0]
  const fp = (targetMedia?.full_path || '').trim()
  if (!fp) return ''
  return isFolderWork ? parentDirPath(fp) : fp
}

async function onOpenLocalPath() {
  const current = props.item
  if (!current) return
  const isFolderWork = isGalleryFolderWork.value
  emit('close')
  const d = await ensureDetail()
  const targetPath = resolveLocalTargetPath(current, d, isFolderWork)
  if (!targetPath) {
    workActions.notify(isFolderWork ? '未找到该图集的本地文件夹路径' : '未找到该作品的本地文件路径')
    return
  }
  try {
    await api.systemOpen('select_file', targetPath)
  } catch (e: any) {
    workActions.notify(`打开本地路径失败: ${e?.message || e}`)
  }
}

async function onCopyFilePath() {
  const current = props.item
  if (!current) return
  const isFolderWork = isGalleryFolderWork.value
  emit('close')
  const d = await ensureDetail()
  const targetPath = resolveLocalTargetPath(current, d, isFolderWork)
  if (!targetPath) {
    workActions.notify(isFolderWork ? '未找到该图集的本地文件夹路径' : '未找到该作品的本地文件路径')
    return
  }
  const ok = await copyTextToClipboard(targetPath)
  if (isFolderWork) {
    workActions.notify(ok ? '已复制文件夹路径' : '复制文件夹路径失败')
  } else {
    workActions.notify(ok ? '已复制文件路径' : '复制文件路径失败')
  }
}

async function onOpenWork() {
  const current = props.item
  if (!current) return
  emit('close')
  const d = await ensureDetail()
  const url = resolveWorkWebUrl(current, d)
  if (!url) {
    workActions.notify('该作品暂无可用的网页链接')
    return
  }
  try {
    await api.systemOpen('url', url)
  } catch (e: any) {
    workActions.notify(`打开作品链接失败: ${e?.message || e}`)
  }
}

async function onOpenAuthor() {
  const current = props.item
  if (!current) return
  emit('close')
  const d = await ensureDetail()
  const isLikes =
    typeof d?.is_likes_folder === 'boolean' ? d.is_likes_folder : effectiveIsLikesFolder.value
  const url = resolveWorkAuthorUrl(current, d, isLikes)
  if (!url) {
    workActions.notify('该作品暂无可用的作者主页链接')
    return
  }
  try {
    await api.systemOpen('url', url)
  } catch (e: any) {
    workActions.notify(`打开作者链接失败: ${e?.message || e}`)
  }
}

function onUnfavorite() {
  const current = props.item
  if (!current) return
  emit('close')
  workActions.onlineUnfavoriteSingle(current)
}

function onMoveFavorite() {
  const current = props.item
  if (!current) return
  const resolvedCreatorId = detail.value?.creator_id ?? current.creator_id ?? null
  emit('close')
  workActions.moveFavoriteSingle(current, resolvedCreatorId)
}

const showSeriesManage = computed(() => Boolean(props.item?.series_id && !props.isPageItem))
const showAddToSeries = computed(() =>
  Boolean(
    props.item &&
      !props.item.series_id &&
      props.item.creator_id > 0 &&
      isGalleryFolderWork.value &&
      !props.hideWorkActions,
  ),
)

function onRenameSeries() {
  const current = props.item
  if (!current?.series_id) return
  emit('close')
  openSeriesDialog({ kind: 'rename', source: current.source, creatorId: current.creator_id, seriesId: current.series_id,
    title: current.series_title || current.title })
}

function onDissolveSeries() {
  const current = props.item
  if (!current?.series_id) return
  emit('close')
  openSeriesDialog({ kind: 'dissolve', source: current.source, creatorId: current.creator_id,
    seriesId: current.series_id, title: current.series_title || current.title })
}

function onAddToSeries() {
  const current = props.item
  if (!current) return
  emit('close')
  openSeriesDialog({ kind: 'add', source: current.source, creatorId: current.creator_id, workIds: [current.id] })
}

function onDelete() {
  const current = props.item
  if (!current) return
  emit('close')
  workActions.deleteSingleWork(current)
}

function onBlacklist() {
  const current = props.item
  if (!current) return
  emit('close')
  workActions.blacklistSingleWork(current)
}

function onToggleSelectMode() {
  emit('close')
  emit('toggleSelectMode')
}

function onGlobalPointerDown(ev: MouseEvent) {
  if (!props.item) return
  const target = ev.target as Node | null
  if (target && menuEl.value?.contains(target)) return
  emit('close')
}

function onGlobalKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && props.item) {
    ev.preventDefault()
    emit('close')
  }
}

function onGlobalDismiss() {
  if (props.item) emit('close')
}

onMounted(() => {
  window.addEventListener('mousedown', onGlobalPointerDown, true)
  window.addEventListener('keydown', onGlobalKeydown)
  window.addEventListener('resize', onGlobalDismiss)
  window.addEventListener('blur', onGlobalDismiss)
})

onBeforeUnmount(() => {
  window.removeEventListener('mousedown', onGlobalPointerDown, true)
  window.removeEventListener('keydown', onGlobalKeydown)
  window.removeEventListener('resize', onGlobalDismiss)
  window.removeEventListener('blur', onGlobalDismiss)
})
</script>

<template>
  <Teleport to="body">
    <Transition name="spatial-menu-pop" @after-leave="positioned = false">
    <div v-if="item" ref="menuEl" class="work-ctx-menu"
      :style="{
        left: `${pos.x}px`,
        top: `${pos.y}px`,
        visibility: positioned ? 'visible' : 'hidden',
      }"
      @contextmenu.prevent>
      <button type="button" class="wcm-item" @click="onOpenLocalPath">
        <span class="wcm-ico" v-html="ICONS.folderExplorer"></span>
        <span>打开路径</span>
      </button>

      <button v-if="showOpenWork" type="button" class="wcm-item" @click="onOpenWork">
        <span class="wcm-ico" v-html="ICONS.share"></span>
        <span>打开作品</span>
      </button>

      <button v-if="showOpenAuthor" type="button" class="wcm-item" @click="onOpenAuthor">
        <span class="wcm-ico" v-html="ICONS.users"></span>
        <span>打开作者</span>
      </button>

      <button type="button" class="wcm-item" @click="onCopyFilePath">
        <span class="wcm-ico" v-html="ICONS.copy"></span>
        <span>{{ copyPathLabel }}</span>
      </button>

      <div v-if="showSeriesManage || showAddToSeries" class="wcm-sep"></div>

      <button v-if="showSeriesManage" type="button" class="wcm-item" @click="onRenameSeries">
        <span class="wcm-ico" v-html="ICONS.sparkle"></span>
        <span>重命名系列</span>
      </button>
      <button v-if="showSeriesManage" type="button" class="wcm-item danger" @click="onDissolveSeries">
        <span class="wcm-ico" v-html="ICONS.trash"></span>
        <span>解散系列</span>
      </button>
      <button v-if="showAddToSeries" type="button" class="wcm-item" @click="onAddToSeries">
        <span class="wcm-ico" v-html="ICONS.sparkle"></span>
        <span>加入已有系列</span>
      </button>

      <div v-if="showMoveFavorite || showUnfavorite || showDelete || showBlacklist" class="wcm-sep"></div>

      <button v-if="showMoveFavorite" type="button" class="wcm-item" @click="onMoveFavorite">
        <span class="wcm-ico" v-html="ICONS.folderMove"></span>
        <span>移动到收藏夹</span>
      </button>

      <button v-if="showUnfavorite" type="button" class="wcm-item danger" @click="onUnfavorite">
        <span class="wcm-ico" v-html="ICONS.bookmarkFilled"></span>
        <span>取消收藏</span>
      </button>

      <button v-if="showDelete" type="button" class="wcm-item danger" @click="onDelete">
        <span class="wcm-ico" v-html="ICONS.trash"></span>
        <span>删除</span>
      </button>

      <button v-if="showBlacklist" type="button" class="wcm-item danger" @click="onBlacklist">
        <span class="wcm-ico" v-html="ICONS.ban"></span>
        <span>加入黑名单</span>
      </button>

      <template v-if="canToggleSelectMode">
        <div class="wcm-sep"></div>
        <button type="button" class="wcm-item" @click="onToggleSelectMode">
          <span class="wcm-ico" v-html="ICONS.tbSelect"></span>
          <span>{{ selectMode ? '退出多选' : '批量选择' }}</span>
        </button>
      </template>
    </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.work-ctx-menu { position: fixed; z-index: 9600; min-width: 172px; padding: 5px; border-radius: 8px; background: var(--bg-menu);
  border: 1px solid var(--border-menu); box-shadow: var(--shadow-menu); backdrop-filter: blur(26px) saturate(155%); display: flex;
  flex-direction: column; gap: 2px; user-select: none; }

.wcm-item { width: 100%; border: none; background: transparent; color: var(--text-primary); font-size: 12.5px; line-height: 1.3;
  padding: 7px 10px; border-radius: 5px; display: flex; align-items: center; gap: 9px; cursor: pointer; text-align: left;
  transition: background 0.12s ease, color 0.12s ease; }

.wcm-item:hover { background: var(--bg-hover); }

.wcm-item:active { background: var(--bg-active); }

.wcm-item.danger { color: var(--status-danger); }

.wcm-item.danger:hover { background: var(--status-danger-bg); color: var(--status-danger); }

.wcm-ico { width: 15px; height: 15px; display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; opacity: 0.88; }

.wcm-ico :deep(svg) { width: 14px; height: 14px; }

.wcm-sep { height: 1px; margin: 3px 6px; background: var(--border-subtle); }
</style>
