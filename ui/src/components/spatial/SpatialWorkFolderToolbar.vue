<!-- @role: 沉浸空间图集与多话系列顶部单行悬浮工具栏 -->
<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import { api, formatBytes, formatNumber } from '../../api'
import { useSpatialDensity } from '../../composables/spatial/spatialDensity'
import { useWorkActionBus } from '../../composables/workActionBus'
import type { WorkChapterGroup, WorkFolderSortBy } from '../../composables/useWorkFolderLoader'
import { ICONS } from '../../icons'
import type { WorkDetail, WorkSeriesDetail } from '../../types'
import { getPluginBadgeLabel, getPluginBadgeTone, getPluginManifest } from '../../utils/pluginRegistry'
import { resolveWorkWebUrl } from '../../utils/workUrls'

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
  series?: WorkSeriesDetail | null
}>()

const emit = defineEmits<{
  (e: 'goBack'): void
  (e: 'exitChapter'): void
  (e: 'selectChapter', chapterKey: string): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'update:sortBy', val: WorkFolderSortBy): void
  (e: 'update:targetRowHeight', val: number): void
  (e: 'renameSeries', title: string): void
  (e: 'manageSeries'): void
  (e: 'seriesFavoriteChanged'): void
}>()

const { densityLabel, densityTitle, cycleDensity } = useSpatialDensity()
const workActions = useWorkActionBus()

const heartBouncing = ref(false)
const favSubmitting = ref(false)
const renaming = ref(false)
const renameInput = ref('')
const renameInputRef = ref<HTMLInputElement | null>(null)

const isSeries = computed(() => Boolean(props.series))
const sourceManifest = computed(() => getPluginManifest(props.detail.source))
const badgeLabel = computed(() => getPluginBadgeLabel(props.detail.source))
const badgeTone = computed(() => getPluginBadgeTone(props.detail.source))
const showBackBtn = computed(() => Boolean(props.canGoBack || props.activeChapter))
const displayTitle = computed(() => props.activeChapter ? props.activeChapter.title : props.detail.title || props.detail.work_id)
const webUrl = computed(() => (isSeries.value ? props.activeChapter?.sourceUrl || '' : resolveWorkWebUrl(props.detail, props.detail)))

const showBookmarkedBtn = computed(() =>
  Boolean(!isSeries.value && props.detail.is_likes_folder && (props.detail.supports_online_unfavorite ?? sourceManifest.value?.supports_online_unfavorite)),
)
const showMoveFavoriteBtn = computed(() =>
  Boolean(!isSeries.value && (props.detail.can_move_favorite ?? props.detail.is_likes_folder) && (props.detail.supports_move_favorite ?? sourceManifest.value?.supports_move_favorite)),
)
const isUnfavoritedInTrash = computed(() =>
  Boolean(Number(props.detail.trashed_at || 0) > 0 && props.detail.trash_info?.action_type === 'unfavorite'),
)
const onlineUnfavTip = computed(() =>
  isUnfavoritedInTrash.value
    ? '已取消收藏（回收站中）· 点击还原'
    : sourceManifest.value?.online_unfav_ui?.button_tip || '已收藏 · 点击取消收藏',
)

const statsLabel = computed(() => {
  const parts: string[] = []
  if (props.isMultiChapter && !props.activeChapter) {
    parts.push(`${formatNumber(props.chapterCount || 0)} 话`)
    parts.push(`${formatNumber(props.totalPageCount || props.pageCount)} 页`)
  } else {
    parts.push(`${formatNumber(props.pageCount)} 页`)
  }
  if (props.totalBytes > 0) parts.push(formatBytes(props.totalBytes))
  return parts.join(' · ')
})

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
    return props.activeChapter ? (full ? parentDir(full, 1) : ch?.fullFolderPath || '') : ch?.fullFolderPath || ''
  }
  if (props.activeChapter) {
    const chFull = (props.activeChapter.mediaFiles[0]?.full_path || '').trim()
    return chFull ? parentDir(chFull, 1) : ''
  }
  if (props.isMultiChapter && props.firstChapter?.dirName) {
    const chFull = (props.firstChapter.mediaFiles[0]?.full_path || '').trim()
    if (chFull) return parentDir(chFull, 1 + Math.max(1, props.firstChapter.dirName.split('/').filter(Boolean).length))
  }
  const firstFull = (props.detail.media_files?.[0]?.full_path || '').trim()
  return firstFull ? parentDir(firstFull, 1) : ''
})

function startRename() {
  if (!isSeries.value || props.activeChapter) return
  renameInput.value = props.detail.title || ''
  renaming.value = true
  void nextTick(() => {
    renameInputRef.value?.focus()
    renameInputRef.value?.select()
  })
}

function commitRename() {
  if (!renaming.value) return
  renaming.value = false
  const next = renameInput.value.trim()
  if (next && next !== (props.detail.title || '')) emit('renameSeries', next)
}

function bounceHeart() {
  heartBouncing.value = true
  window.setTimeout(() => {
    heartBouncing.value = false
  }, 360)
}

async function onHeartClick() {
  bounceHeart()
  if (props.series) {
    if (favSubmitting.value) return
    favSubmitting.value = true
    try {
      const desired = !props.detail.is_favorite
      await api.toggleSeriesFavorite(props.series.id, props.series.source, desired)
      props.detail.is_favorite = desired
      emit('seriesFavoriteChanged')
    } catch (err: unknown) {
      workActions.notify(`系列收藏操作失败: ${err instanceof Error ? err.message : String(err)}`)
    } finally {
      favSubmitting.value = false
    }
    return
  }
  void workActions.toggleFavorite(props.detail)
}

async function onBookmarkClick() {
  if (isUnfavoritedInTrash.value) {
    const ok = await workActions.restoreTrashItems([{ id: props.detail.id, source: props.detail.source }])
    if (ok) {
      props.detail.trashed_at = 0
      props.detail.trash_info = null
    }
    return
  }
  workActions.onlineUnfavoriteSingle(props.detail)
}

function toggleSortOrder() {
  emit('update:sortBy', props.sortBy === 'page_desc' ? 'page_asc' : 'page_desc')
}

function openLocalFolder() {
  if (localFolderTarget.value) {
    api.systemOpen('folder', localFolderTarget.value)
    return
  }
  const firstFull = (props.detail.media_files?.[0]?.full_path || '').trim()
  if (firstFull) api.systemOpen('select_file', firstFull)
}

function openExternalWeb() {
  if (webUrl.value) api.systemOpen('url', webUrl.value)
}
</script>

<template>
  <header class="swt-bar" aria-label="图集与系列工具栏">
    <div class="swt-left">
      <button
        v-if="showBackBtn"
        type="button"
        class="swt-icon-btn"
        :data-tip="activeChapter ? '返回章节列表' : '返回上一级'"
        @click="emit('goBack')"
        v-html="ICONS.arrowLeft"
      ></button>

      <input
        v-if="renaming"
        ref="renameInputRef"
        v-model="renameInput"
        class="swt-title-input"
        type="text"
        maxlength="120"
        @keydown.enter.prevent="commitRename"
        @keydown.esc.prevent="renaming = false"
        @blur="commitRename"
      />
      <template v-else-if="activeChapter">
        <nav class="swt-crumb" aria-label="章节路径">
          <button
            v-if="detail.creator_id"
            type="button"
            class="swt-crumb-link"
            @click="emit('selectCreator', detail.creator_id, detail.source)"
          >{{ detail.creator_display_name || detail.creator_handle }}</button>
          <span v-if="detail.creator_id" class="swt-crumb-sep">/</span>
          <button type="button" class="swt-crumb-link" @click="emit('exitChapter')">{{ detail.title || detail.work_id }}</button>
          <span class="swt-crumb-sep">/</span>
          <span class="swt-crumb-cur">{{ activeChapter.title }}</span>
        </nav>
      </template>
      <span
        v-else
        class="swt-title"
        :class="{ clickable: isSeries }"
        :data-tip="isSeries ? '点击重命名系列' : undefined"
        @click="isSeries ? startRename() : undefined"
      >{{ displayTitle }}</span>

      <span class="swt-badge" :class="`tone-${badgeTone}`">{{ badgeLabel }}</span>
      <span class="swt-stats">{{ statsLabel }}</span>
    </div>

    <div class="swt-right">
      <div v-if="activeChapter" class="swt-ch-nav">
        <button
          type="button"
          class="swt-icon-btn sm"
          :disabled="!prevChapter"
          :data-tip="prevChapter ? `上一话：${prevChapter.title}` : '已是第一话'"
          @click="prevChapter && emit('selectChapter', prevChapter.key)"
          v-html="ICONS.chevLeft"
        ></button>
        <button type="button" class="swt-ch-idx" data-tip="返回章节列表" @click="emit('exitChapter')">
          {{ activeChapter.index }} / {{ chapterCount || 1 }}
        </button>
        <button
          type="button"
          class="swt-icon-btn sm"
          :disabled="!nextChapter"
          :data-tip="nextChapter ? `下一话：${nextChapter.title}` : '已是最后一话'"
          @click="nextChapter && emit('selectChapter', nextChapter.key)"
          v-html="ICONS.chevRight"
        ></button>
      </div>

      <button
        type="button"
        class="swt-icon-btn"
        :class="{ liked: detail.is_favorite, bouncing: heartBouncing }"
        :disabled="favSubmitting"
        :data-tip="isSeries ? (detail.is_favorite ? '取消收藏整个系列' : '收藏整个系列') : detail.is_favorite ? '取消收藏图集' : '收藏图集'"
        @click="onHeartClick"
        v-html="detail.is_favorite ? ICONS.heartFill : ICONS.heart"
      ></button>

      <button
        v-if="showBookmarkedBtn"
        type="button"
        class="swt-icon-btn"
        :data-tip="onlineUnfavTip"
        @click="onBookmarkClick"
        v-html="isUnfavoritedInTrash ? ICONS.bookmark : ICONS.bookmarkFilled"
      ></button>

      <button
        v-if="showMoveFavoriteBtn"
        type="button"
        class="swt-icon-btn"
        data-tip="移动到收藏夹"
        @click="workActions.moveFavoriteSingle(detail, detail.creator_id)"
        v-html="ICONS.folderMove"
      ></button>

      <button
        v-if="isSeries"
        type="button"
        class="swt-icon-btn"
        data-tip="管理系列（调序/移出/解散）"
        @click="emit('manageSeries')"
        v-html="ICONS.sliders"
      ></button>

      <button
        type="button"
        class="swt-pill"
        :data-tip="sortBy === 'page_desc' ? '当前倒序 · 点击切换正序' : '当前正序 · 点击切换倒序'"
        @click="toggleSortOrder"
      >
        <span class="swt-ico" v-html="ICONS.tbSort"></span>
        <span>{{ sortBy === 'page_desc' ? '倒序' : '正序' }}</span>
      </button>

      <button type="button" class="swt-icon-btn" :data-tip="densityTitle" :aria-label="`切换视图密度（当前：${densityLabel}）`" @click="cycleDensity" v-html="ICONS.tbGrid"></button>
      <button v-if="localFolderTarget" type="button" class="swt-icon-btn" :data-tip="localFolderTarget" @click="openLocalFolder" v-html="ICONS.folderExplorer"></button>
      <button v-if="webUrl" type="button" class="swt-icon-btn" :data-tip="webUrl" @click="openExternalWeb" v-html="ICONS.share"></button>
    </div>
  </header>
</template>

<style scoped>
.swt-bar {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  min-height: 46px; padding: 6px 12px; border-radius: 12px; flex-shrink: 0;
  background: var(--surface-transparent); border: none;
  box-shadow: none; flex-wrap: nowrap; position: relative; z-index: 20;
}
.swt-left { display: flex; align-items: center; gap: 8px; min-width: 0; flex: 1 1 auto; white-space: nowrap; }
.swt-right { display: flex; align-items: center; gap: 4px; flex: 0 0 auto; flex-wrap: nowrap; }

.swt-title {
  font-size: 13.5px; font-weight: 600; color: var(--text-primary);
  overflow: hidden; text-overflow: ellipsis; max-width: 340px;
}
.swt-title.clickable { cursor: pointer; }
.swt-title.clickable:hover { color: var(--accent); }
.swt-title-input {
  height: 28px; min-width: 180px; max-width: 320px; padding: 0 8px; border-radius: 6px;
  border: 1px solid var(--accent); background: var(--bg-input); color: var(--text-primary);
  font-size: 13px; font-weight: 600; outline: none;
}

.swt-crumb { display: flex; align-items: center; gap: 4px; min-width: 0; font-size: 12.5px; }
.swt-crumb-link {
  border: none; background: transparent; color: var(--text-secondary); padding: 2px 4px;
  border-radius: 4px; cursor: pointer; font-size: 12.5px; max-width: 140px; overflow: hidden; text-overflow: ellipsis;
}
.swt-crumb-link:hover { background: var(--bg-hover); color: var(--text-primary); }
.swt-crumb-sep { color: var(--text-muted); font-size: 11px; }
.swt-crumb-cur { color: var(--text-primary); font-weight: 600; max-width: 220px; overflow: hidden; text-overflow: ellipsis; }

.swt-badge {
  font-size: 10.5px; font-weight: 600; padding: 1px 7px; border-radius: 999px; flex-shrink: 0;
  background: var(--accent-soft); color: var(--accent); border: 1px solid var(--accent-border);
}
.swt-badge.tone-info { background: var(--status-info-bg); color: var(--status-info); border-color: var(--status-info-border); }
.swt-badge.tone-warning { background: var(--status-warning-bg); color: var(--status-warning); border-color: var(--status-warning-border); }
.swt-badge.tone-danger { background: var(--status-danger-bg); color: var(--status-danger); border-color: var(--status-danger-border); }
.swt-badge.tone-purple { background: var(--status-purple-bg); color: var(--status-purple); border-color: var(--status-purple-border); }
.swt-stats { font-size: 11.5px; color: var(--text-muted); flex-shrink: 0; }

.swt-ch-nav {
  display: inline-flex; align-items: center; gap: 2px; padding: 0 4px; height: 28px;
  border-radius: 999px; background: var(--bg-surface-subtle); border: 1px solid var(--border-subtle);
  margin-right: 4px;
}
.swt-ch-idx {
  border: none; background: transparent; color: var(--text-primary); font-size: 11.5px; font-weight: 600;
  padding: 0 6px; cursor: pointer; white-space: nowrap;
}
.swt-ch-idx:hover { color: var(--accent); }

.swt-icon-btn {
  width: 30px; height: 30px; padding: 0; border-radius: 8px; border: 1px solid transparent;
  background: transparent; color: var(--text-secondary); cursor: pointer; flex-shrink: 0;
  display: inline-flex; align-items: center; justify-content: center;
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease, transform 140ms ease;
}
.swt-icon-btn.sm { width: 22px; height: 22px; border-radius: 999px; }
.swt-icon-btn:hover { background: var(--bg-hover); color: var(--text-primary); }
.swt-icon-btn.liked { color: var(--status-favorite); }
.swt-icon-btn:disabled { opacity: 0.4; cursor: not-allowed; }
.swt-icon-btn :deep(svg), .swt-ico :deep(svg) { width: 15px; height: 15px; }
.swt-ico { display: inline-flex; align-items: center; justify-content: center; }

.swt-pill {
  height: 28px; padding: 0 9px; border-radius: 999px; border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle); color: var(--text-primary); font-size: 11.5px; font-weight: 500;
  display: inline-flex; align-items: center; gap: 4px; cursor: pointer; white-space: nowrap; flex-shrink: 0;
}
.swt-pill:hover { background: var(--bg-hover); border-color: var(--border-strong); }

@keyframes swtBounce { 0%, 100% { transform: scale(1); } 45% { transform: scale(1.26); } }
.swt-icon-btn.bouncing { animation: swtBounce 360ms cubic-bezier(0.16, 1, 0.3, 1); }
</style>
