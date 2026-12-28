<!-- @role: 沉浸空间画师文件夹顶部精简单行悬浮工具栏 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { api, avatarUrl, formatNumber } from '../../api'
import { ICONS } from '../../icons'
import { useSpatialDensity } from '../../composables/spatial/spatialDensity'
import type { ToastAction } from '../../composables/useAppShellState'
import { findTargetTaskState, summarizeCrawlResults } from '../../composables/useSingleTargetCrawl'
import type { AiFolderStats, AiTaggingOptions, ArtistMediaFilter, CreatorItem, PluginItem } from '../../types'
import { getPluginBadgeLabel, getPluginBadgeTone, getPluginManifest } from '../../utils/pluginRegistry'
import { resolveCreatorProfileUrl } from '../../utils/workUrls'
import FluentSelect from '../FluentSelect.vue'
import AiTagConfigPopover from '../artist/AiTagConfigPopover.vue'

const props = defineProps<{
  creator: CreatorItem
  plugin?: PluginItem | null
  total: number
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

const { densityLabel, densityTitle, cycleDensity } = useSpatialDensity()
const artistSortOptions = [
  { label: '最新作品', value: 'published_desc' },
  { label: '最早作品', value: 'published_asc' },
  { label: '页码顺序', value: 'page_asc' },
  { label: '最高点赞', value: 'likes_desc' },
  { label: '最近入库', value: 'crawled_desc' },
]

const avatarFailed = ref(false)
const seriesMenuOpen = ref(false)
const aiTagPopoverOpen = ref(false)
const aiTagWrapRef = ref<HTMLElement | null>(null)
const syncSubmitting = ref(false)

const manifestObj = computed(() => getPluginManifest(props.creator.source))
const hasSidecarAudio = computed(() =>
  Boolean((manifestObj.value as unknown as Record<string, unknown> | null)?.supports_sidecar_audio),
)
const supportsSeries = computed(() => Boolean(manifestObj.value?.work_as_folder))
const canSeriesLink = computed(() => supportsSeries.value && props.creator.work_count >= 2)
const canSingleSync = computed(() => Boolean(props.plugin?.manifest?.supports_single_creator_crawl))
const isLikesUnfavMode = computed(() => Boolean(props.creator.is_likes_folder && props.creator.supports_online_unfavorite))
const isLikesMoveMode = computed(() =>
  Boolean((props.creator.can_move_favorite ?? props.creator.is_likes_folder) && props.creator.supports_move_favorite),
)
const profileUrl = computed(() => resolveCreatorProfileUrl(props.creator))
const badgeLabel = computed(() => getPluginBadgeLabel(props.creator.source))
const badgeTone = computed(() => getPluginBadgeTone(props.creator.source))
const fallbackChar = computed(() => (props.creator.display_name || props.creator.handle || '?').trim().charAt(0).toUpperCase())

const mediaFilterOptions = computed(() =>
  hasSidecarAudio.value
    ? [
        { label: `全部 (${props.total})`, value: 'all' },
        { label: '图片', value: 'image' },
        { label: '视频', value: 'video' },
        { label: '图文', value: 'live_images' },
        { label: '文字', value: 'text' },
      ]
    : [
        { label: `全部 (${props.total})`, value: 'all' },
        { label: '仅图片', value: 'image' },
        { label: '仅视频', value: 'video' },
      ],
)

const syncTaskState = computed(() => {
  const c = props.creator
  const favToken = c.favcat !== undefined && c.favcat >= 0 ? `favcat_${c.favcat}` : null
  return findTargetTaskState(props.plugin, [c.handle, c.external_id, favToken], { creatorId: c.id })
})

const localFolderPath = computed(() => {
  const c = props.creator
  if (c.full_folder_path) return c.full_folder_path
  if (c.library_root && c.folder_rel_path) return `${c.library_root}\\${c.folder_rel_path}`
  return c.folder_rel_path || ''
})

function onSeriesOutside() {
  seriesMenuOpen.value = false
}

function toggleSeriesMenu() {
  seriesMenuOpen.value = !seriesMenuOpen.value
  if (seriesMenuOpen.value) {
    closeAiTagPopover()
    window.setTimeout(() => window.addEventListener('click', onSeriesOutside, { once: true }), 0)
  }
}

function triggerAutoLink(mode: 'incremental' | 'full') {
  seriesMenuOpen.value = false
  emit('autoLinkSeries', mode)
}

function closeAiTagPopover() {
  aiTagPopoverOpen.value = false
  window.removeEventListener('click', onAiTagOutside)
}

function onAiTagOutside(ev: MouseEvent) {
  const target = ev.target as HTMLElement | null
  if (target && (aiTagWrapRef.value?.contains(target) || target.closest('.fselect-menu'))) return
  closeAiTagPopover()
}

function toggleAiTagPopover() {
  if (aiTagPopoverOpen.value) {
    closeAiTagPopover()
    return
  }
  aiTagPopoverOpen.value = true
  seriesMenuOpen.value = false
  emit('requestAiStats')
  window.setTimeout(() => {
    if (aiTagPopoverOpen.value) window.addEventListener('click', onAiTagOutside)
  }, 0)
}

function onStartAiTag(payload: { options: AiTaggingOptions; scope: 'selected' | 'folder' }) {
  closeAiTagPopover()
  emit('startAiTag', payload)
}

async function triggerSingleSync(mode: 'update' | 'traverse' = 'update') {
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
    const summary = summarizeCrawlResults(plugin.manifest.short_name || plugin.id, res.results || [], 'manual')
    if (summary.hasNotReady) {
      emit('notify', summary.message, { label: '前往配置', onClick: () => emit('openPluginConfig', plugin.id) })
    } else if (summary.message) {
      emit('notify', summary.message)
    }
  } catch (err: unknown) {
    emit('notify', `触发同步失败: ${err instanceof Error ? err.message : String(err)}`)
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
  } catch (err: unknown) {
    emit('notify', `取消排队失败: ${err instanceof Error ? err.message : String(err)}`)
  } finally {
    syncSubmitting.value = false
  }
}

function openLocalFolder() {
  if (localFolderPath.value) api.systemOpen('folder', localFolderPath.value)
}

function openExternalHome() {
  if (profileUrl.value) api.systemOpen('url', profileUrl.value)
}

onBeforeUnmount(() => {
  window.removeEventListener('click', onSeriesOutside)
  window.removeEventListener('click', onAiTagOutside)
})
</script>

<template>
  <header class="sft-bar" aria-label="画师文件夹工具栏">
    <div class="sft-left">
      <button
        type="button"
        class="sft-avatar-btn"
        :class="{ clickable: Boolean(profileUrl) }"
        :data-tip="profileUrl ? '访问原主页' : undefined"
        @click="openExternalHome"
      >
        <img
          v-if="!avatarFailed"
          class="sft-avatar"
          :src="avatarUrl(creator.id, creator.source)"
          :alt="creator.display_name || creator.handle"
          @error="avatarFailed = true"
        />
        <span v-else class="sft-avatar-fallback">{{ fallbackChar }}</span>
      </button>

      <div class="sft-identity">
        <span
          class="sft-name"
          :class="{ clickable: Boolean(profileUrl) }"
          :data-tip="profileUrl ? '访问原主页' : undefined"
          @click="openExternalHome"
        >{{ creator.display_name || creator.handle }}</span>
        <span class="sft-badge" :class="`tone-${badgeTone}`">{{ badgeLabel }}</span>
        <span class="sft-stats">{{ formatNumber(creator.work_count) }} 作品 · {{ formatNumber(creator.media_count) }} 媒体</span>
      </div>
    </div>

    <div class="sft-right">
      <div v-if="selectMode" class="sft-batch-group">
        <button type="button" class="sft-pill" :data-tip="isAllSelected ? '取消全选' : '全选已载入'" @click="emit('toggleSelectAll')">
          <span class="sft-ico" v-html="ICONS.tbSelectAll"></span>
          <span>{{ isAllSelected ? '全不选' : '全选' }}</span>
        </button>
        <button v-if="supportsSeries && selectedCount >= 2" type="button" class="sft-pill" data-tip="合并为新系列" @click="emit('batchMergeSeries')">
          <span>合并系列</span>
        </button>
        <button v-if="supportsSeries && selectedCount >= 1" type="button" class="sft-pill" data-tip="加入已有系列" @click="emit('batchAddToSeries')">
          <span>加入系列</span>
        </button>
        <button v-if="isLikesMoveMode" type="button" class="sft-pill" :disabled="selectedCount === 0" data-tip="移动收藏夹" @click="emit('batchMoveFavorite')">
          <span class="sft-ico" v-html="ICONS.folderMove"></span>
          <span>移动</span>
        </button>
        <button v-if="isLikesUnfavMode" type="button" class="sft-pill" :disabled="selectedCount === 0" data-tip="在线取消收藏" @click="emit('batchUnfavorite')">
          <span class="sft-ico" v-html="ICONS.bookmark"></span>
          <span>取消收藏</span>
        </button>
        <button type="button" class="sft-pill" :disabled="selectedCount === 0" data-tip="加入黑名单" @click="emit('batchBlacklist')">
          <span class="sft-ico" v-html="ICONS.ban"></span>
          <span>拉黑</span>
        </button>
        <button type="button" class="sft-pill danger" :disabled="selectedCount === 0" data-tip="移入回收站" @click="emit('batchDelete')">
          <span class="sft-ico" v-html="ICONS.trash"></span>
          <span>删除({{ selectedCount }})</span>
        </button>
      </div>

      <span v-if="selectMode" class="sft-sep" aria-hidden="true"></span>

      <div class="sft-controls">
        <FluentSelect :model-value="effectiveSortBy" :options="artistSortOptions" :icon="ICONS.tbSort" icon-only tip="排序方式" @update:model-value="emit('update:sortBy', $event)" />
        <FluentSelect :model-value="mediaType" :options="mediaFilterOptions" :icon="ICONS.tbFilter" icon-only tip="媒体筛选" @update:model-value="emit('update:mediaType', $event)" />

        <button type="button" class="sft-icon-btn" :data-tip="densityTitle" :aria-label="`切换视图密度（当前：${densityLabel}）`" @click="cycleDensity" v-html="ICONS.tbGrid"></button>

        <template v-if="canSingleSync">
          <button v-if="syncTaskState.state === 'running'" type="button" class="sft-pill active" data-tip="正在后台同步最新作品">
            <span class="sft-ico spin" v-html="ICONS.refresh"></span>
            <span>同步中</span>
          </button>
          <button v-else-if="syncTaskState.state === 'queued'" type="button" class="sft-pill active" :disabled="syncSubmitting" data-tip="点击取消排队" @click="cancelQueuedSync">
            <span class="sft-ico" v-html="ICONS.clear"></span>
            <span>排队 #{{ syncTaskState.position }}</span>
          </button>
          <button v-else type="button" class="sft-icon-btn" :disabled="syncSubmitting" data-tip="同步该目标最新作品" @click="triggerSingleSync('update')">
            <span class="sft-ico" :class="{ spin: syncSubmitting }" v-html="ICONS.syncUpdate"></span>
          </button>
        </template>

        <div ref="aiTagWrapRef" class="sft-pop-anchor">
          <button v-if="aiTagRunning" type="button" class="sft-pill active" data-tip="点击取消 AI 打标" @click="emit('cancelAiTag')">
            <span class="sft-ico" v-html="ICONS.sparkle"></span>
            <span>{{ aiTagProgress || '打标中' }} · 取消</span>
          </button>
          <button v-else type="button" class="sft-icon-btn" :class="{ active: aiTagPopoverOpen }" data-tip="AI 自动打标" @click.stop="toggleAiTagPopover" v-html="ICONS.sparkle"></button>
          <AiTagConfigPopover
            v-if="aiTagPopoverOpen && !aiTagRunning"
            class="sft-ai-pop"
            :stats="aiFolderStats ?? null"
            :stats-loading="aiStatsLoading"
            :select-mode="selectMode"
            :selected-count="selectedCount"
            @start="onStartAiTag"
            @open-settings="emit('openAiSettings')"
            @close="closeAiTagPopover"
          />
        </div>

        <div v-if="canSeriesLink" class="sft-pop-anchor">
          <button v-if="seriesRunning" type="button" class="sft-pill active" data-tip="点击取消多话关联" @click="emit('cancelAutoLink')">
            <span class="sft-ico" v-html="ICONS.sliders"></span>
            <span>{{ seriesProgress || '关联中' }} · 取消</span>
          </button>
          <button v-else type="button" class="sft-pill" data-tip="AI 多话系列关联" @click.stop="toggleSeriesMenu">
            <span>关联多话</span>
            <span class="sft-caret" v-html="ICONS.chevDown"></span>
          </button>
          <div v-if="seriesMenuOpen && !seriesRunning" class="sft-menu" @click.stop>
            <button type="button" class="sft-menu-item" @click="triggerAutoLink('incremental')">增量关联</button>
            <button type="button" class="sft-menu-item" @click="triggerAutoLink('full')">全量重跑</button>
          </div>
        </div>

        <button type="button" class="sft-icon-btn" :class="{ active: selectMode }" :data-tip="selectMode ? '退出多选' : '批量选择'" @click="emit('toggleSelectMode')" v-html="ICONS.tbSelect"></button>
        <button v-if="localFolderPath" type="button" class="sft-icon-btn" :data-tip="localFolderPath" @click="openLocalFolder" v-html="ICONS.folderExplorer"></button>
      </div>
    </div>
  </header>
</template>

<style scoped>
.sft-bar {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  min-height: 46px; padding: 6px 12px; border-radius: 12px; flex-shrink: 0;
  background: var(--surface-transparent); border: none;
  box-shadow: none; flex-wrap: nowrap; position: relative; z-index: 20;
}
.sft-left { display: flex; align-items: center; gap: 10px; min-width: 0; flex: 0 1 auto; }
.sft-avatar-btn {
  width: 30px; height: 30px; border-radius: 50%; padding: 0; border: 1px solid var(--border-strong);
  background: var(--bg-elevated); overflow: hidden; flex-shrink: 0;
  display: inline-flex; align-items: center; justify-content: center;
}
.sft-avatar-btn.clickable { cursor: pointer; }
.sft-avatar-btn.clickable:hover { border-color: var(--accent); }
.sft-avatar { width: 100%; height: 100%; object-fit: cover; display: block; }
.sft-avatar-fallback { font-size: 12px; font-weight: 700; color: var(--text-primary); }

.sft-identity { display: flex; align-items: center; gap: 8px; min-width: 0; white-space: nowrap; }
.sft-name { font-size: 13.5px; font-weight: 600; color: var(--text-primary); overflow: hidden; text-overflow: ellipsis; max-width: 220px; }
.sft-name.clickable { cursor: pointer; }
.sft-name.clickable:hover { color: var(--accent); }
.sft-badge {
  font-size: 10.5px; font-weight: 600; padding: 1px 7px; border-radius: 999px; flex-shrink: 0;
  background: var(--accent-soft); color: var(--accent); border: 1px solid var(--accent-border);
}
.sft-badge.tone-info { background: var(--status-info-bg); color: var(--status-info); border-color: var(--status-info-border); }
.sft-badge.tone-warning { background: var(--status-warning-bg); color: var(--status-warning); border-color: var(--status-warning-border); }
.sft-badge.tone-danger { background: var(--status-danger-bg); color: var(--status-danger); border-color: var(--status-danger-border); }
.sft-badge.tone-purple { background: var(--status-purple-bg); color: var(--status-purple); border-color: var(--status-purple-border); }
.sft-stats { font-size: 11.5px; color: var(--text-muted); flex-shrink: 0; }

.sft-right { display: flex; align-items: center; gap: 6px; flex: 1 1 auto; justify-content: flex-end; min-width: 0; flex-wrap: nowrap; }
.sft-batch-group, .sft-controls { display: flex; align-items: center; gap: 4px; flex-wrap: nowrap; }
.sft-sep { width: 1px; height: 18px; background: var(--border-strong); margin: 0 2px; flex-shrink: 0; }

.sft-icon-btn {
  width: 30px; height: 30px; padding: 0; border-radius: 8px; border: 1px solid transparent;
  background: transparent; color: var(--text-secondary); cursor: pointer; flex-shrink: 0;
  display: inline-flex; align-items: center; justify-content: center;
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease;
}
.sft-icon-btn:hover { background: var(--bg-hover); color: var(--text-primary); }
.sft-icon-btn.active { background: var(--accent-soft); color: var(--accent); border-color: var(--accent-border); }
.sft-icon-btn:disabled { opacity: 0.45; cursor: not-allowed; }
.sft-icon-btn :deep(svg), .sft-ico :deep(svg) { width: 15px; height: 15px; }
.sft-ico { display: inline-flex; align-items: center; justify-content: center; }
.sft-caret { display: inline-flex; align-items: center; opacity: 0.75; }

.sft-pill {
  height: 28px; padding: 0 9px; border-radius: 999px; border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle); color: var(--text-primary); font-size: 11.5px; font-weight: 500;
  display: inline-flex; align-items: center; gap: 4px; cursor: pointer; white-space: nowrap; flex-shrink: 0;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}
.sft-pill:hover { background: var(--bg-hover); border-color: var(--border-strong); }
.sft-pill.active { background: var(--accent-soft); color: var(--accent); border-color: var(--accent-border); }
.sft-pill.danger { color: var(--status-danger); border-color: var(--status-danger-border); background: var(--status-danger-bg); }
.sft-pill.danger:hover { background: var(--status-danger-hover); }
.sft-pill:disabled { opacity: 0.45; cursor: not-allowed; }

.sft-pop-anchor { position: relative; display: inline-flex; align-items: center; flex-shrink: 0; }
.sft-ai-pop { position: absolute; top: calc(100% + 8px); right: 0; z-index: 60; }
.sft-menu {
  position: absolute; top: calc(100% + 8px); right: 0; z-index: 60; min-width: 120px; padding: 4px;
  border-radius: 10px; background: var(--bg-menu); border: 1px solid var(--border-menu);
  box-shadow: var(--shadow-menu); display: flex; flex-direction: column; gap: 2px;
}
.sft-menu-item {
  width: 100%; text-align: left; padding: 6px 10px; border: none; border-radius: 6px;
  background: transparent; color: var(--text-primary); font-size: 12px; cursor: pointer; white-space: nowrap;
}
.sft-menu-item:hover { background: var(--bg-hover); }

@keyframes sftSpin { to { transform: rotate(360deg); } }
.spin { animation: sftSpin 0.9s linear infinite; }
</style>
