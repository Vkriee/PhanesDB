<script setup lang="ts">
import { computed, ref } from 'vue'
import { api, formatBytes, formatDateTime, formatNumber, thumbUrl } from '../../api'
import { useWorkActionBus } from '../../composables/workActionBus'
import { ICONS } from '../../icons'
import type { WorkChapterGroup, WorkFolderSortBy } from '../../composables/useWorkFolderLoader'
import type { TagItem, WorkDetail, WorkSeriesDetail } from '../../types'
import { getPluginBadgeLabel, getPluginBadgeTone, getPluginManifest } from '../../utils/pluginRegistry'
import { resolveWorkWebUrl } from '../../utils/workUrls'
import DetailAiTagsPanel from '../detail/DetailAiTagsPanel.vue'
import FluentSelect, { type FluentSelectOption } from '../FluentSelect.vue'

const props = defineProps<{
  detail: WorkDetail
  pageCount: number
  totalPageCount?: number
  totalBytes: number
  sortBy: WorkFolderSortBy
  targetRowHeight: number
  canGoBack?: boolean
  isMultiChapter?: boolean
  chapterCount?: number
  firstChapter?: WorkChapterGroup | null
  activeChapter?: WorkChapterGroup | null
  prevChapter?: WorkChapterGroup | null
  nextChapter?: WorkChapterGroup | null
  /** 系列展平模式：detail.title 为系列名，章节来自多个底层图集 */
  series?: WorkSeriesDetail | null
}>()

const emit = defineEmits<{
  (e: 'goBack'): void
  (e: 'exitChapter'): void
  (e: 'selectChapter', chapterKey: string): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'searchTag', tag: string): void
  (e: 'update:sortBy', val: WorkFolderSortBy): void
  (e: 'update:targetRowHeight', val: number): void
  (e: 'renameSeries', title: string): void
  (e: 'manageSeries'): void
}>()

const workActions = useWorkActionBus()

const tagsExpanded = ref(false)
const heartBouncing = ref(false)

const isChapterListMode = computed(() => Boolean(props.isMultiChapter && !props.activeChapter))
const isSeries = computed(() => Boolean(props.series))
const renaming = ref(false)
const renameInput = ref('')

function startRename() {
  if (!isSeries.value || props.activeChapter) return
  renameInput.value = props.detail.title || ''
  renaming.value = true
}

function commitRename() {
  if (!renaming.value) return
  renaming.value = false
  const next = renameInput.value.trim()
  if (next && next !== (props.detail.title || '')) emit('renameSeries', next)
}
const sourceManifest = computed(() => getPluginManifest(props.detail.source))
const showBookmarkedBtn = computed(() =>
  Boolean(
    !isSeries.value &&
    props.detail.is_likes_folder &&
      (props.detail.supports_online_unfavorite ?? sourceManifest.value?.supports_online_unfavorite),
  ),
)
const showMoveFavoriteBtn = computed(() =>
  Boolean(
    !isSeries.value &&
      (props.detail.can_move_favorite ?? props.detail.is_likes_folder) &&
      (props.detail.supports_move_favorite ?? sourceManifest.value?.supports_move_favorite),
  ),
)
const isUnfavoritedInTrash = computed(() =>
  Boolean(
    Number(props.detail.trashed_at || 0) > 0 &&
      props.detail.trash_info?.action_type === 'unfavorite',
  ),
)
const onlineUnfavTip = computed(() =>
  isUnfavoritedInTrash.value
    ? '已取消收藏（回收站中）· 点击还原'
    : sourceManifest.value?.online_unfav_ui?.button_tip || '已收藏 · 点击取消收藏',
)

async function onBookmarkClick() {
  if (isUnfavoritedInTrash.value) {
    const target = props.detail
    const ok = await workActions.restoreTrashItems([{ id: target.id, source: target.source }])
    if (ok) {
      target.trashed_at = 0
      target.trash_info = null
    }
    return
  }
  workActions.onlineUnfavoriteSingle(props.detail)
}

const sortOptions = computed<FluentSelectOption[]>(() =>
  isChapterListMode.value
    ? [
        { value: 'page_asc', label: '话序正序' },
        { value: 'page_desc', label: '话序倒序' },
      ]
    : [
        { value: 'page_asc', label: '页序正序' },
        { value: 'page_desc', label: '页序倒序' },
      ],
)

const rowHeightOptions: FluentSelectOption[] = [
  { value: 170, label: '紧凑网格' },
  { value: 247, label: '舒适网格' },
  { value: 344, label: '大图网格' },
]

const normalizedRowHeight = computed(() => {
  const sizes = [170, 247, 344]
  return sizes.reduce((best, val) =>
    Math.abs(val - props.targetRowHeight) < Math.abs(best - props.targetRowHeight) ? val : best,
  )
})

const siteBadgeLabel = computed(() => getPluginBadgeLabel(props.detail.source))

const webUrl = computed(() => {
  if (isSeries.value) return props.activeChapter?.sourceUrl || ''
  return resolveWorkWebUrl(props.detail, props.detail)
})

const showBackBtn = computed(() => Boolean(props.canGoBack || props.activeChapter))

const coverMediaIndex = computed(() => {
  if (isSeries.value && !props.activeChapter) return props.firstChapter?.coverMedia.media_index ?? 0
  return props.activeChapter?.coverMedia.media_index ?? 0
})
const coverWorkId = computed(() =>
  props.activeChapter?.workRowId ?? props.firstChapter?.workRowId ?? props.detail.id,
)

function parentDir(pathStr: string, levels = 1): string {
  let cur = pathStr.trim().replace(/[\\/]+$/, '')
  for (let i = 0; i < levels; i++) {
    const sepIdx = Math.max(cur.lastIndexOf('\\'), cur.lastIndexOf('/'))
    if (sepIdx <= 0) break
    cur = cur.slice(0, sepIdx)
  }
  return cur
}

const localFolderTarget = computed(() => {
  if (isSeries.value) {
    const ch = props.activeChapter || props.firstChapter
    const full = (ch?.mediaFiles[0]?.full_path || '').trim()
    if (props.activeChapter) return full ? parentDir(full, 1) : ch?.fullFolderPath || ''
    return ch?.fullFolderPath || ''
  }
  if (props.activeChapter) {
    const chFull = (props.activeChapter.mediaFiles[0]?.full_path || '').trim()
    return chFull ? parentDir(chFull, 1) : ''
  }
  if (props.isMultiChapter && props.firstChapter?.dirName) {
    const chFull = (props.firstChapter.mediaFiles[0]?.full_path || '').trim()
    if (chFull) {
      const segs = props.firstChapter.dirName.split('/').filter(Boolean).length
      return parentDir(chFull, 1 + Math.max(1, segs))
    }
  }
  const firstFull = (props.detail.media_files?.[0]?.full_path || '').trim()
  return firstFull ? parentDir(firstFull, 1) : ''
})

const publishedLabel = computed(() => {
  const ts = props.detail.published_at || props.detail.crawled_at || 0
  return ts > 0 ? formatDateTime(ts) : ''
})

const displayTags = computed<TagItem[]>(() => props.detail.tags || [])

function onHeartClick() {
  heartBouncing.value = true
  setTimeout(() => {
    heartBouncing.value = false
  }, 360)
  void workActions.toggleFavorite(props.detail)
}

function openLocalFolder() {
  const target = localFolderTarget.value
  if (target) {
    api.systemOpen('folder', target)
    return
  }
  const firstFull = (props.detail.media_files?.[0]?.full_path || '').trim()
  if (firstFull) {
    api.systemOpen('select_file', firstFull)
  }
}

function openExternalWeb() {
  if (webUrl.value) api.systemOpen('url', webUrl.value)
}

function onClickTag(tag: TagItem) {
  const clean = (tag.name || '').trim()
  if (!clean) return
  emit('searchTag', /\s/.test(clean) ? `"#${clean}"` : `#${clean}`)
}
</script>

<template>
  <div class="pinned-work-header">
    <div class="pw-top-row">
      <div class="pw-left">
        <button
          v-if="showBackBtn"
          type="button"
          class="pw-back-btn"
          :data-tip="activeChapter ? '返回章节列表' : '返回上一级'"
          @click="emit('goBack')"
          v-html="ICONS.arrowLeft"
        ></button>

        <img
          class="pw-cover"
          :class="{ clickable: Boolean(webUrl) }"
          :src="thumbUrl(coverWorkId, coverMediaIndex, 240, detail.source)"
          :alt="activeChapter ? activeChapter.title : detail.title || detail.work_id"
          :data-tip="webUrl ? '访问原网页' : undefined"
          @click="openExternalWeb"
        />

        <div class="pw-info">
          <div class="pw-title-row">
            <input
              v-if="renaming"
              v-model="renameInput"
              class="pw-title-input"
              type="text"
              maxlength="120"
              autofocus
              @keydown.enter.prevent="commitRename"
              @keydown.esc.prevent="renaming = false"
              @blur="commitRename"
            />
            <span
              v-else
              class="pw-title selectable-text"
              :class="{ clickable: Boolean(webUrl) || (isSeries && !activeChapter) }"
              :data-tip="isSeries && !activeChapter ? '双击重命名系列' : webUrl ? '访问原网页' : undefined"
              @click="openExternalWeb"
              @dblclick="startRename"
            >
              {{ activeChapter ? activeChapter.title : detail.title || detail.work_id }}
            </span>
            <span v-if="isSeries" class="series-pill">系列{{ series?.is_locked ? ' · 已锁定' : '' }}</span>
            <span class="site-pill" :class="`tone-${getPluginBadgeTone(detail.source)}`">{{ siteBadgeLabel }}</span>
          </div>

          <div class="pw-stats">
            <template v-if="activeChapter">
              <div class="pw-breadcrumb">
                <button
                  v-if="detail.creator_id"
                  type="button"
                  class="pw-parent-link"
                  data-tip="进入所属文件夹"
                  @click="emit('selectCreator', detail.creator_id, detail.source)"
                >
                  <span class="pw-parent-ico" v-html="ICONS.folder"></span>
                  <span>{{ detail.creator_display_name || detail.creator_handle }}</span>
                </button>
                <span v-if="detail.creator_id" class="pw-crumb-sep">/</span>
                <button
                  type="button"
                  class="pw-parent-link pw-crumb-work"
                  :data-tip="`返回章节列表：${detail.title || detail.work_id}`"
                  @click="emit('exitChapter')"
                >
                  <span class="pw-crumb-text">{{ detail.title || detail.work_id }}</span>
                </button>
                <span class="pw-crumb-sep">/</span>
                <span class="pw-crumb-current">{{ activeChapter.title }}</span>
              </div>
              <span>{{ formatNumber(pageCount) }} 页</span>
              <span v-if="totalBytes > 0">本地占用 {{ formatBytes(totalBytes) }}</span>
            </template>
            <template v-else>
              <button
                v-if="detail.creator_id"
                type="button"
                class="pw-parent-link"
                data-tip="进入所属文件夹"
                @click="emit('selectCreator', detail.creator_id, detail.source)"
              >
                <span class="pw-parent-ico" v-html="ICONS.folder"></span>
                <span>{{ detail.creator_display_name || detail.creator_handle }}</span>
              </button>
              <span v-if="isMultiChapter">
                共 {{ formatNumber(chapterCount || 0) }} 话 · {{ formatNumber(totalPageCount || pageCount) }} 页
              </span>
              <span v-else>{{ formatNumber(pageCount) }} 页</span>
              <span v-if="totalBytes > 0">本地占用 {{ formatBytes(totalBytes) }}</span>
              <span v-if="publishedLabel">{{ publishedLabel }}</span>
            </template>
          </div>
        </div>
      </div>

      <div class="pw-right">
        <div class="toolbar">
          <div v-if="activeChapter" class="pw-chapter-nav">
            <button
              type="button"
              class="pw-ch-btn"
              :disabled="!prevChapter"
              :data-tip="prevChapter ? `上一话：${prevChapter.title}` : '已是第一话'"
              @click="prevChapter && emit('selectChapter', prevChapter.key)"
              v-html="ICONS.chevLeft"
            ></button>
            <button
              type="button"
              class="pw-ch-index-btn"
              data-tip="返回章节列表"
              @click="emit('exitChapter')"
            >
              {{ activeChapter.index }} / {{ chapterCount || 1 }}
            </button>
            <button
              type="button"
              class="pw-ch-btn"
              :disabled="!nextChapter"
              :data-tip="nextChapter ? `下一话：${nextChapter.title}` : '已是最后一话'"
              @click="nextChapter && emit('selectChapter', nextChapter.key)"
              v-html="ICONS.chevRight"
            ></button>
          </div>
          <button
            type="button"
            class="tb-icon fav-icon-btn"
            :class="{ liked: detail.is_favorite, bouncing: heartBouncing }"
            :data-tip="isSeries ? (detail.is_favorite ? '取消收藏整个系列' : '收藏整个系列') : detail.is_favorite ? '取消收藏图集' : '收藏图集'"
            @click="onHeartClick"
            v-html="detail.is_favorite ? ICONS.heartFill : ICONS.heart"
          ></button>

          <button
            v-if="showBookmarkedBtn"
            type="button"
            class="tb-icon"
            :class="{ 'bookmarked-icon-btn': !isUnfavoritedInTrash }"
            :data-tip="onlineUnfavTip"
            @click="onBookmarkClick"
            v-html="isUnfavoritedInTrash ? ICONS.bookmark : ICONS.bookmarkFilled"
          ></button>

          <button
            v-if="showMoveFavoriteBtn"
            type="button"
            class="tb-icon"
            data-tip="移动到收藏夹"
            @click="workActions.moveFavoriteSingle(detail, detail.creator_id)"
            v-html="ICONS.folderMove"
          ></button>

          <button
            v-if="displayTags.length > 0"
            type="button"
            class="tb-icon tags-toggle-btn"
            :class="{ active: tagsExpanded }"
            :data-tip="tagsExpanded ? '收起标签' : `展开标签 (${displayTags.length})`"
            @click="tagsExpanded = !tagsExpanded"
          >
            <span class="tags-hash">#</span>
            <span class="tags-count">{{ displayTags.length }}</span>
          </button>

          <FluentSelect
            :model-value="sortBy"
            :options="sortOptions"
            :icon="ICONS.tbSort"
            icon-only
            tip="排序方式"
            @update:model-value="emit('update:sortBy', $event as WorkFolderSortBy)"
          />

          <FluentSelect
            :model-value="normalizedRowHeight"
            :options="rowHeightOptions"
            :icon="ICONS.tbGrid"
            icon-only
            tip="视图尺寸"
            @update:model-value="emit('update:targetRowHeight', Number($event))"
          />

          <button
            v-if="localFolderTarget"
            type="button"
            class="tb-icon"
            :data-tip="localFolderTarget"
            @click="openLocalFolder"
            v-html="ICONS.folderExplorer"
          ></button>

          <button
            v-if="webUrl"
            type="button"
            class="tb-icon"
            :data-tip="webUrl"
            @click="openExternalWeb"
            v-html="ICONS.share"
          ></button>

          <button
            v-if="isSeries"
            type="button"
            class="tb-icon"
            data-tip="管理系列（调序 / 移出单话 / 解散）"
            @click="emit('manageSeries')"
            v-html="ICONS.sliders"
          ></button>

          <button
            v-else
            type="button"
            class="tb-icon danger-icon-btn"
            data-tip="删除整本图集及本地文件"
            @click="workActions.deleteSingleWork(detail)"
            v-html="ICONS.trash"
          ></button>
        </div>
      </div>
    </div>

    <Transition name="tags-collapse">
      <div v-if="tagsExpanded && displayTags.length > 0" class="pw-tags-panel">
        <button
          v-for="tg in displayTags"
          :key="`${tg.namespace || ''}:${tg.name}`"
          type="button"
          class="pw-tag-chip"
          :data-tip="tg.namespace ? `${tg.namespace}:${tg.name}` : tg.name"
          @click="onClickTag(tg)"
        >
          <span v-if="tg.namespace" class="pw-tag-ns">{{ tg.namespace }}</span>
          <span>{{ tg.translated_name || tg.name }}</span>
        </button>
      </div>
    </Transition>

    <div v-if="detail?.ai_tags && detail.ai_tags.length > 0" class="pw-ai-tags-row">
      <DetailAiTagsPanel
        :detail="detail"
        :current-media="null"
        @search-tag="emit('searchTag', $event)"
      />
    </div>
  </div>
</template>

<style scoped src="./WorkFolderHeader.css"></style>
<style scoped>
.pw-ai-tags-row {
  padding-top: 8px;
  border-top: 1px solid var(--border-subtle);
}
</style>
