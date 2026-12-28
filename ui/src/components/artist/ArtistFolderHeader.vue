<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { api, avatarUrl, formatBytes, formatNumber, formatRelativeSync } from '../../api'
import { ICONS } from '../../icons'
import type { ToastAction } from '../../composables/useAppShellState'
import {
  findTargetTaskState,
  summarizeCrawlResults,
} from '../../composables/useSingleTargetCrawl'
import type {
  AiFolderStats,
  AiTaggingOptions,
  ArtistMediaFilter,
  CreatorItem,
  PluginItem,
} from '../../types'
import { formatDouyinSecUid } from '../../utils/targetExtractor'
import { getPluginBadgeLabel, getPluginBadgeTone, getPluginManifest, isLocalFolderSource } from '../../utils/pluginRegistry'
import { requestDeleteFolder } from '../../composables/useFolderDelete'
import { isDouyinFavoritesCreator, resolveCreatorProfileUrl } from '../../utils/workUrls'
import FluentSelect from '../FluentSelect.vue'
import type { FolderRoleLinkResult } from '../../api/folderLinks'
import AiTagConfigPopover from './AiTagConfigPopover.vue'
import FolderRoleBadgeBar from './FolderRoleBadgeBar.vue'

const props = defineProps<{
  creator: CreatorItem
  plugin?: PluginItem | null
  total: number
  itemCount: number
  effectiveSortBy: string
  mediaType: ArtistMediaFilter
  targetRowHeight: number
  selectMode: boolean
  selectedCount: number
  isAllSelected: boolean
  seriesRunning?: boolean
  seriesProgress?: string
  aiTagRunning?: boolean
  aiTagProgress?: string
  aiFolderStats?: AiFolderStats | null
  aiStatsLoading?: boolean
}>()

const emit = defineEmits<{
  (e: 'toggleSelectMode'): void
  (e: 'toggleSelectAll'): void
  (e: 'batchDelete'): void
  (e: 'batchUnfavorite'): void
  (e: 'batchMoveFavorite'): void
  (e: 'batchBlacklist'): void
  (e: 'autoLinkSeries', mode: 'incremental' | 'full'): void
  (e: 'cancelAutoLink'): void
  (e: 'batchMergeSeries'): void
  (e: 'batchAddToSeries'): void
  (e: 'startAiTag', payload: { options: AiTaggingOptions; scope: 'selected' | 'folder' }): void
  (e: 'cancelAiTag'): void
  (e: 'requestAiStats'): void
  (e: 'openAiSettings'): void
  (e: 'update:sortBy', val: string): void
  (e: 'update:mediaType', val: ArtistMediaFilter): void
  (e: 'update:targetRowHeight', val: number): void
  (e: 'openPluginConfig', pluginId: string): void
  (e: 'notify', msg: string, action?: ToastAction): void
}>()

const artistSortOptions = [
  { label: '最新作品', value: 'published_desc' },
  { label: '最早作品', value: 'published_asc' },
  { label: '页码顺序', value: 'page_asc' },
  { label: '最高点赞', value: 'likes_desc' },
  { label: '最近入库', value: 'crawled_desc' },
]

const rowHeightOptions = [
  { label: '紧凑视图', value: 170 },
  { label: '标准视图', value: 247 },
  { label: '大图视图', value: 344 },
]

const mediaFilterOptions = computed(() => {
  if (props.creator.source === 'douyin') {
    return [
      { label: `全部 (${props.total})`, value: 'all' },
      { label: '图片', value: 'image' },
      { label: '视频', value: 'video' },
      { label: '图文', value: 'live_images' },
      { label: '文字', value: 'text' },
    ]
  }
  return [
    { label: `全部 (${props.total})`, value: 'all' },
    { label: '仅图片', value: 'image' },
    { label: '仅视频', value: 'video' },
  ]
})

const normalizedRowHeight = computed(() => {
  const sizes = [170, 247, 344]
  return sizes.reduce(
    (best, val) => (Math.abs(val - props.targetRowHeight) < Math.abs(best - props.targetRowHeight) ? val : best),
    247,
  )
})

const isLikesUnfavMode = computed(
  () => Boolean(props.creator.is_likes_folder && props.creator.supports_online_unfavorite),
)
const isLikesMoveMode = computed(() =>
  Boolean(
    (props.creator.can_move_favorite ?? props.creator.is_likes_folder) &&
      props.creator.supports_move_favorite,
  ),
)

const profileUrl = computed(() => resolveCreatorProfileUrl(props.creator))

// AI 关联多话：按 manifest.work_as_folder 能力与图集数 ≥ 2 启用（禁止站点名硬编码）
const canSeriesLink = computed(
  () => Boolean(getPluginManifest(props.creator.source)?.work_as_folder) && props.creator.work_count >= 2,
)
const seriesMenuOpen = ref(false)

function onSeriesMenuOutside() {
  seriesMenuOpen.value = false
}
function toggleSeriesMenu() {
  seriesMenuOpen.value = !seriesMenuOpen.value
  if (seriesMenuOpen.value) {
    window.setTimeout(() => window.addEventListener('click', onSeriesMenuOutside, { once: true }), 0)
  }
}
function triggerAutoLink(mode: 'incremental' | 'full') {
  seriesMenuOpen.value = false
  emit('autoLinkSeries', mode)
}
const aiTagPopoverOpen = ref(false)
const aiTagWrapRef = ref<HTMLElement | null>(null)
function closeAiTagPopover() {
  aiTagPopoverOpen.value = false
  window.removeEventListener('click', onAiTagOutside)
}
function onAiTagOutside(e: MouseEvent) {
  const target = e.target as HTMLElement | null
  if (target) {
    if (aiTagWrapRef.value?.contains(target)) return
    if (target.closest('.fselect-menu')) return
  }
  closeAiTagPopover()
}
function toggleAiTagPopover() {
  if (aiTagPopoverOpen.value) {
    closeAiTagPopover()
    return
  }
  aiTagPopoverOpen.value = true
  seriesMenuOpen.value = false
  syncMenuOpen.value = false
  emit('requestAiStats')
  window.setTimeout(() => {
    if (aiTagPopoverOpen.value) {
      window.addEventListener('click', onAiTagOutside)
    }
  }, 0)
}
function onStartAiTag(payload: { options: AiTaggingOptions; scope: 'selected' | 'folder' }) {
  closeAiTagPopover()
  emit('startAiTag', payload)
}

onBeforeUnmount(() => {
  window.removeEventListener('click', onSeriesMenuOutside)
  window.removeEventListener('click', onSyncMenuOutside)
  window.removeEventListener('click', onAiTagOutside)
})

const syncMenuOpen = ref(false)
const syncSubmitting = ref(false)

const canSingleSync = computed(() =>
  Boolean(props.plugin?.manifest?.supports_single_creator_crawl),
)

const syncTaskState = computed(() => {
  const c = props.creator
  const favToken =
    typeof c.favcat === 'number' && c.favcat >= 0 && c.favcat <= 9 ? `favcat_${c.favcat}` : null
  return findTargetTaskState(props.plugin, [c.handle, c.external_id, favToken], {
    creatorId: c.id,
  })
})

function onSyncMenuOutside() {
  syncMenuOpen.value = false
}

function toggleSyncMenu() {
  syncMenuOpen.value = !syncMenuOpen.value
  if (syncMenuOpen.value) {
    window.addEventListener('click', onSyncMenuOutside, { once: true })
  }
}

async function triggerSingleSync(mode: 'update' | 'traverse') {
  syncMenuOpen.value = false
  const plugin = props.plugin
  if (!plugin || syncSubmitting.value) return
  syncSubmitting.value = true
  try {
    const res = await api.crawlPluginTarget(plugin.id, {
      target_ref: {
        kind: 'creator',
        creator_id: props.creator.id,
        label: props.creator.display_name || props.creator.handle,
      },
      mode,
      trigger: 'manual',
    })
    if (res.status) Object.assign(plugin.status, res.status)
    const summary = summarizeCrawlResults(
      plugin.manifest.short_name || plugin.id,
      res.results || [],
      'manual',
    )
    if (summary.hasNotReady) {
      emit('notify', summary.message, {
        label: '前往配置',
        onClick: () => emit('openPluginConfig', plugin.id),
      })
    } else if (summary.message) {
      emit('notify', summary.message)
    }
  } catch (err: any) {
    emit('notify', `触发同步失败: ${err?.message || err}`)
  } finally {
    syncSubmitting.value = false
  }
}

async function cancelQueuedSync() {
  const plugin = props.plugin
  const task = syncTaskState.value.task
  if (!plugin || !task || syncSubmitting.value) return
  syncSubmitting.value = true
  try {
    const res = await api.removePluginQueueTask(plugin.id, task.task_id)
    if (res.status) Object.assign(plugin.status, res.status)
    emit('notify', `已取消排队：${task.display_label}`)
  } catch (err: any) {
    emit('notify', `取消排队失败: ${err?.message || err}`)
  } finally {
    syncSubmitting.value = false
  }
}

const handleDisplay = computed(() => {
  const c = props.creator
  if (c.source === 'ehentai') return ''
  if (c.source === 'douyin') {
    if (isDouyinFavoritesCreator(c)) return ''
    return formatDouyinSecUid(c.handle)
  }
  return c.handle ? `@${c.handle}` : ''
})

function openLocalFolder() {
  const p =
    props.creator.full_folder_path ||
    `${props.creator.library_root}\\${props.creator.folder_rel_path}`
  api.systemOpen('folder', p)
}

function openExternalHome() {
  if (profileUrl.value) api.systemOpen('url', profileUrl.value)
}

function onNameClick() {
  if (!profileUrl.value) return
  if (window.getSelection?.()?.toString().trim()) return
  openExternalHome()
}

function openExternalUrl(u: string) {
  if (u) api.systemOpen('url', u)
}

function onFolderLinked(res: FolderRoleLinkResult) {
  if (props.creator.id === res.creator_id && props.creator.source === res.source) {
    Object.assign(props.creator, {
      folder_role: res.folder_role,
      folder_role_label: res.folder_role_label,
      in_target_list: res.in_target_list,
      can_link_to_config: res.can_link_to_config,
    })
  }
}
</script>

<template>
  <!-- 顶部固定不可移动画师信息区 (Pinned Non-Scrolling Header) -->
  <div class="pinned-artist-header">
    <div class="pa-left">
      <img
        class="pa-avatar"
        :class="{ clickable: Boolean(profileUrl) }"
        :src="avatarUrl(creator.id, creator.source)"
        :alt="creator.display_name"
        :data-tip="profileUrl ? '访问原主页' : undefined"
        @click="openExternalHome"
      />
      <div class="pa-info">
        <div class="pa-name-row">
          <span
            class="pa-name selectable-text"
            :class="{ clickable: Boolean(profileUrl) }"
            :data-tip="profileUrl ? '访问原主页' : undefined"
            @click="onNameClick"
          >
            {{ creator.display_name || creator.handle }}
          </span>
          <span
            v-if="handleDisplay"
            class="pa-handle selectable-text"
            :data-tip="creator.source === 'douyin' && handleDisplay !== creator.handle ? creator.handle : undefined"
          >
            {{ handleDisplay }}
          </span>
          <span class="site-pill" :class="`tone-${getPluginBadgeTone(creator.source)}`">
            {{ getPluginBadgeLabel(creator.source) }}
          </span>
          <FolderRoleBadgeBar
            :creator-id="creator.id"
            :source="creator.source"
            :folder-role="creator.folder_role"
            :folder-role-label="creator.folder_role_label"
            :can-link-to-config="creator.can_link_to_config"
            @linked="onFolderLinked"
            @notify="(msg) => emit('notify', msg)"
          />
        </div>

        <div v-if="creator.bio || (creator.external_urls && creator.external_urls.length)" class="pa-bio selectable-text">
          <template v-if="creator.bio">{{ creator.bio }}</template>
          <template v-if="creator.external_urls && creator.external_urls.length">
            <span
              v-for="u in creator.external_urls"
              :key="u.expanded_url"
              class="pa-ext-link"
              @click="openExternalUrl(u.expanded_url)"
            >
              · {{ u.display_url || u.expanded_url }}
            </span>
          </template>
        </div>

        <div class="pa-stats">
          <span>
            {{ formatNumber(creator.work_count) }}
            {{ creator.source === 'twitter' ? '条推文' : creator.source === 'ehentai' ? '本图集' : '件作品' }}
          </span>
          <span v-if="creator.source === 'ehentai'">
            {{ formatNumber(creator.photo_count) }} 页
          </span>
          <span v-else>
            {{ formatNumber(creator.photo_count) }} 张照片,
            {{ formatNumber(creator.video_count) }} 个视频
          </span>
          <span>本地占用 {{ formatBytes(creator.total_bytes) }}</span>
          <span>{{ formatRelativeSync(creator.updated_at) }}</span>
        </div>
      </div>
    </div>

    <div class="pa-right">
      <div class="toolbar">
        <button
          type="button"
          class="tb-icon"
          :class="{ active: selectMode }"
          :data-tip="selectMode ? '退出多选' : '多选'"
          @click="emit('toggleSelectMode')"
        >
          <span class="tb-ico-svg" v-html="ICONS.tbSelect"></span>
          <span v-if="selectMode && selectedCount > 0" class="select-count">{{ selectedCount }}</span>
        </button>

        <button
          v-if="selectMode && itemCount > 0"
          type="button"
          class="tb-icon"
          :class="{ active: isAllSelected }"
          :data-tip="isAllSelected ? '取消全选' : '全选'"
          @click="emit('toggleSelectAll')"
          v-html="ICONS.tbSelectAll"
        ></button>

        <template v-if="selectMode && selectedCount > 0 && canSeriesLink">
          <button
            v-if="selectedCount > 1"
            type="button"
            class="tb-pill"
            data-tip="将所选图集合并为一个多话系列"
            @click="emit('batchMergeSeries')"
          >
            <span>合并为系列</span>
          </button>
          <button
            type="button"
            class="tb-pill"
            data-tip="将所选图集加入本文件夹已有系列"
            @click="emit('batchAddToSeries')"
          >
            <span>加入已有系列</span>
          </button>
        </template>

        <template v-if="selectMode && selectedCount > 0">
          <button
            v-if="isLikesMoveMode"
            type="button"
            class="tb-pill"
            data-tip="将所选作品移动到其他收藏夹"
            @click="emit('batchMoveFavorite')"
          >
            <span class="tb-ico-svg" v-html="ICONS.folderMove"></span>
            <span>移动收藏夹</span>
          </button>

          <button
            v-if="isLikesUnfavMode"
            type="button"
            class="tb-danger"
            data-tip="取消在线收藏并移入回收站"
            @click="emit('batchUnfavorite')"
          >
            <span class="tb-ico-svg" v-html="ICONS.bookmarkFilled"></span>
            <span>取消收藏</span>
          </button>

          <template v-else>
            <button
              type="button"
              class="tb-danger"
              @click="emit('batchDelete')"
            >
              <span class="tb-ico-svg" v-html="ICONS.trash"></span>
              <span>删除</span>
            </button>

            <button
              v-if="!creator.is_likes_folder"
              type="button"
              class="tb-pill tb-blacklist"
              data-tip="删除本地文件并拉黑，后续爬取将自动跳过"
              @click="emit('batchBlacklist')"
            >
              <span class="tb-ico-svg" v-html="ICONS.ban"></span>
              <span>加入黑名单</span>
            </button>
          </template>
        </template>

        <div ref="aiTagWrapRef" class="series-link-wrap">
          <button
            v-if="aiTagRunning"
            type="button"
            class="tb-pill series-running"
            data-tip="点击取消当前文件夹的 AI 自动打标任务"
            @click="emit('cancelAiTag')"
          >
            <span class="tb-ico-svg" v-html="ICONS.sparkle"></span>
            <span>{{ aiTagProgress || '打标中…' }} · 取消</span>
          </button>
          <button
            v-else
            type="button"
            class="tb-pill"
            data-tip="本地 AI 自动打标、提取语义向量与自适应分级"
            @click.stop="toggleAiTagPopover"
          >
            <span class="tb-ico-svg" v-html="ICONS.sparkle"></span>
            <span>AI 自动打标</span>
          </button>
          <AiTagConfigPopover
            v-if="aiTagPopoverOpen && !aiTagRunning"
            :stats="aiFolderStats ?? null"
            :stats-loading="aiStatsLoading"
            :select-mode="selectMode"
            :selected-count="selectedCount"
            @start="onStartAiTag"
            @open-settings="emit('openAiSettings')"
            @close="closeAiTagPopover"
          />
        </div>

        <div v-if="canSeriesLink" class="series-link-wrap">
          <button
            v-if="seriesRunning"
            type="button"
            class="tb-pill series-running"
            data-tip="点击取消 AI 关联多话"
            @click="emit('cancelAutoLink')"
          >
            <span class="tb-ico-svg" v-html="ICONS.sparkle"></span>
            <span>{{ seriesProgress || '分析中…' }} · 取消</span>
          </button>
          <div v-else class="series-split">
            <button
              type="button"
              class="tb-pill series-main"
              data-tip="用 AI 自动识别同一部作品的多话图集并合为系列（仅检查新增）"
              @click="triggerAutoLink('incremental')"
            >
              <span class="tb-ico-svg" v-html="ICONS.sparkle"></span>
              <span>AI 关联多话</span>
            </button>
            <button
              type="button"
              class="tb-pill series-caret"
              data-tip="更多选项"
              @click.stop="toggleSeriesMenu"
            >
              ▾
            </button>
          </div>
          <div v-if="seriesMenuOpen && !seriesRunning" class="series-menu" @click.stop>
            <button type="button" class="series-menu-item" @click="triggerAutoLink('full')">
              重新整理全部未锁定图集
            </button>
          </div>
        </div>

        <FluentSelect
          :model-value="effectiveSortBy"
          :options="artistSortOptions"
          :icon="ICONS.tbSort"
          icon-only
          tip="排序方式"
          @update:model-value="emit('update:sortBy', $event)"
        />

        <FluentSelect
          :model-value="mediaType"
          :options="mediaFilterOptions"
          :icon="ICONS.tbFilter"
          icon-only
          tip="媒体筛选"
          @update:model-value="emit('update:mediaType', $event)"
        />

        <FluentSelect
          :model-value="normalizedRowHeight"
          :options="rowHeightOptions"
          :icon="ICONS.tbGrid"
          icon-only
          tip="视图尺寸"
          @update:model-value="emit('update:targetRowHeight', Number($event))"
        />

        <div v-if="canSingleSync" class="series-link-wrap">
          <button
            v-if="syncTaskState.state === 'running'"
            type="button"
            class="tb-pill series-running"
            data-tip="正在后台同步该目标的最新作品"
          >
            <span class="tb-ico-svg sync-spin" v-html="ICONS.refresh"></span>
            <span>同步中</span>
          </button>
          <button
            v-else-if="syncTaskState.state === 'queued'"
            type="button"
            class="tb-pill series-running"
            :disabled="syncSubmitting"
            :data-tip="`排队第 ${syncTaskState.position ?? 1} 位，点击取消排队`"
            @click="cancelQueuedSync"
          >
            <span class="tb-ico-svg" v-html="ICONS.clear"></span>
            <span>排队 #{{ syncTaskState.position }} · 取消</span>
          </button>
          <div v-else class="series-split">
            <button
              type="button"
              class="tb-pill series-main"
              :disabled="syncSubmitting"
              data-tip="立即获取该画师/收藏夹的最新作品（不会改动固定抓取名单）"
              @click="triggerSingleSync('update')"
            >
              <span class="tb-ico-svg" :class="{ 'sync-spin': syncSubmitting }" v-html="ICONS.refresh"></span>
              <span>同步最新</span>
            </button>
            <button
              type="button"
              class="tb-pill series-caret"
              :disabled="syncSubmitting"
              data-tip="更多同步模式"
              @click.stop="toggleSyncMenu"
            >
              ▾
            </button>
          </div>
          <div v-if="syncMenuOpen && syncTaskState.state === 'idle'" class="series-menu" @click.stop>
            <button type="button" class="series-menu-item" @click="triggerSingleSync('traverse')">
              全部补齐（检查遗漏作品）
            </button>
          </div>
        </div>

        <button
          type="button"
          class="tb-icon"
          :data-tip="creator.full_folder_path || creator.folder_rel_path || '打开本地目录'"
          @click="openLocalFolder"
          v-html="ICONS.folderExplorer"
        ></button>

        <button
          v-if="!isLocalFolderSource(creator.source)"
          type="button"
          class="tb-icon"
          data-tip="删除本地文件夹"
          aria-label="删除本地文件夹"
          @click="requestDeleteFolder({ source: creator.source, creatorId: creator.id, displayName: creator.display_name || creator.handle, fullFolderPath: creator.full_folder_path || creator.folder_rel_path })"
          v-html="ICONS.trash"
        ></button>

        <button
          v-if="profileUrl"
          type="button"
          class="tb-icon"
          :data-tip="profileUrl"
          @click="openExternalHome"
          v-html="ICONS.share"
        ></button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.pinned-artist-header {
  flex-shrink: 0;
  background: var(--bg-surface);
  border: 1px solid var(--border-subtle);
  border-radius: 8px;
  padding: 15px 18px;
  margin-bottom: 13px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
}

.pa-left {
  display: flex;
  align-items: center;
  gap: 15px;
  min-width: 0;
  flex: 1;
}

.pa-avatar {
  width: 66px;
  height: 66px;
  border-radius: 50%;
  object-fit: cover;
  background: var(--bg-elevated);
  border: 2px solid var(--border-strong);
  flex-shrink: 0;
  transition: border-color 0.16s ease, transform 0.16s ease;
}
.pa-avatar.clickable {
  cursor: pointer;
}
.pa-avatar.clickable:hover {
  border-color: var(--accent);
  transform: scale(1.03);
}

.pa-info {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
}

.pa-name-row {
  display: flex;
  align-items: center;
  gap: 9px;
  flex-wrap: wrap;
}
.pa-name {
  font-size: 18.5px;
  font-weight: 600;
  color: var(--text-primary);
  transition: color 0.14s ease;
}
.pa-name.clickable {
  cursor: pointer;
}
.pa-name.clickable:hover {
  color: var(--accent);
}
.pa-handle {
  font-size: 13px;
  color: var(--text-muted);
}
.site-pill {
  font-size: 11px;
  padding: 1px 8px;
  border-radius: 4px;
  background: var(--accent-soft);
  color: var(--accent);
  border: 1px solid var(--accent-border);
  font-weight: 600;
}
.site-pill.tone-info {
  background: var(--status-info-bg);
  color: var(--status-info);
  border-color: var(--status-info-border);
}
.site-pill.tone-warning {
  background: var(--status-warning-bg);
  color: var(--status-warning);
  border-color: var(--status-warning-border);
}
.site-pill.tone-danger {
  background: var(--status-danger-bg);
  color: var(--status-danger);
  border-color: var(--status-danger-border);
}
.site-pill.tone-purple {
  background: var(--status-purple-bg);
  color: var(--status-purple);
  border-color: var(--status-purple-border);
}
.group-pill {
  font-size: 11px;
  padding: 1px 8px;
  border-radius: 4px;
  background: var(--status-purple-bg);
  color: var(--status-purple);
  border: 1px solid var(--status-purple-border);
}

.pa-bio {
  font-size: 12.5px;
  color: var(--text-secondary);
  line-height: 1.45;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  word-break: break-word;
}
.pa-ext-link {
  color: var(--text-link);
  cursor: pointer;
  margin-left: 4px;
}
.pa-ext-link:hover {
  text-decoration: underline;
}

.pa-stats {
  font-size: 12px;
  color: var(--text-muted);
  display: flex;
  gap: 14px;
  flex-wrap: wrap;
}

.pa-right {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-shrink: 0;
}

.tb-ico-svg {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.sync-spin {
  animation: artist-sync-spin 0.9s linear infinite;
}
@keyframes artist-sync-spin {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
}

.select-count {
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.series-link-wrap {
  position: relative;
  display: inline-flex;
}
.series-split {
  display: inline-flex;
}
.series-main {
  border-top-right-radius: 0;
  border-bottom-right-radius: 0;
}
.series-caret {
  border-top-left-radius: 0;
  border-bottom-left-radius: 0;
  border-left: none;
  padding-left: 7px;
  padding-right: 7px;
}
.series-running {
  color: var(--accent);
  border-color: var(--accent-border);
  background: var(--accent-soft);
}
.series-menu {
  position: absolute;
  top: calc(100% + 4px);
  right: 0;
  z-index: 20;
  min-width: 180px;
  padding: 4px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  box-shadow: var(--shadow-menu);
}
.series-menu-item {
  width: 100%;
  text-align: left;
  padding: 7px 10px;
  border: none;
  border-radius: 5px;
  background: transparent;
  color: var(--text-primary);
  font-size: 12.5px;
  cursor: pointer;
}
.series-menu-item:hover {
  background: var(--bg-hover);
}

.tb-blacklist {
  color: var(--status-warning);
  border-color: var(--status-warning-border);
  background: var(--status-warning-bg);
  transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}
.tb-blacklist:hover {
  color: var(--status-warning);
  border-color: var(--status-warning);
  background: color-mix(in srgb, var(--status-warning) 22%, transparent);
}
</style>
