<!-- @role: 沉浸空间文件夹与多话图集横向滑动浏览舞台 -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { captureElementRect, computeFolderExpandClip, shouldRunFolderExpandAnimation,
  type FolderExpandTransitionPayload } from '../../composables/spatial/folderExpandTransition'
import type { SpatialSettingsSectionId } from '../../composables/spatial/settingsNavCore'
import type { ToastAction } from '../../composables/useAppShellState'
import type { WorkChapterGroup, WorkFolderSortBy } from '../../composables/useWorkFolderLoader'
import type { ArtistMediaFilter, FavoriteSyncEvent, PluginItem, WorkItem } from '../../types'
import SpatialAiFailedFolderBody from './SpatialAiFailedFolderBody.vue'
import SpatialArtistFolderBody from './SpatialArtistFolderBody.vue'
import SpatialFavoritesFolderBody from './SpatialFavoritesFolderBody.vue'
import SpatialVirtualAuthorFolderBody from './SpatialVirtualAuthorFolderBody.vue'
import SpatialWorkFolderBody from './SpatialWorkFolderBody.vue'

const props = defineProps<{
  kind: 'artist' | 'work_folder' | 'ai_failed' | 'favorites'
  creatorId?: number | null
  creatorSource?: string
  authorHandle?: string
  authorLabel?: string
  plugin?: PluginItem | null
  workId?: number | null
  workSource?: string
  seriesId?: number | null
  chapterKey?: string | null
  artistSortBy: string
  mediaType: ArtistMediaFilter
  favoritesSortBy?: string
  favoritesMediaType?: 'all' | 'image' | 'video'
  workFolderSortBy: WorkFolderSortBy
  targetRowHeight: number
  enableTooltips: boolean
  refreshTick: number
  initialScrollLeft?: number
  scrollKey?: string
  scrollPositions?: Record<string, number>
  paused?: boolean
  canGoBack?: boolean
  autoStrip?: boolean
  favoriteSync?: FavoriteSyncEvent | null
  expandTransition?: FolderExpandTransitionPayload | null
  enableAnimations?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:artistSortBy', val: string): void
  (e: 'update:mediaType', val: ArtistMediaFilter): void
  (e: 'update:favoritesSortBy', val: string): void
  (e: 'update:favoritesMediaType', val: 'all' | 'image' | 'video'): void
  (e: 'update:workFolderSortBy', val: WorkFolderSortBy): void
  (e: 'update:targetRowHeight', val: number): void
  (e: 'selectChapter', chapterKey: string | null, replaceHistory?: boolean): void
  (e: 'goBack'): void
  (e: 'notFound'): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'openWorkInList', payload: { listTitle: string; items: WorkItem[]; index: number; workFolderMode?: boolean; seriesChapters?: WorkChapterGroup[]; seriesTitle?: string }): void
  (e: 'openPluginConfig', pluginId: string): void
  (e: 'openSettings', section?: SpatialSettingsSectionId): void
  (e: 'searchTag', tag: string): void
  (e: 'notify', msg: string, action?: ToastAction): void
  (e: 'scrollPositionChange', left: number, key?: string): void
  (e: 'expandTransitionConsumed', seq: number): void
}>()

const stageRef = ref<HTMLElement | null>(null)
let activeAnimation: Animation | null = null
let lastPlayedSeq = 0

function cancelExpandAnimation(): void {
  if (activeAnimation) {
    try {
      activeAnimation.cancel()
    } catch {
      // ignore animation cancellation failures in headless environments
    }
    activeAnimation = null
  }
}

function tryPlayExpandAnimation(payload: FolderExpandTransitionPayload | null | undefined): void {
  if (!payload || payload.seq === lastPlayedSeq) return
  if (props.kind === 'artist' && props.creatorId === payload.creatorId && props.creatorSource === payload.source) {
    lastPlayedSeq = payload.seq
    emit('expandTransitionConsumed', payload.seq)

    const el = stageRef.value
    if (!el || typeof el.animate !== 'function' || !shouldRunFolderExpandAnimation(props.enableAnimations ?? true)) {
      return
    }
    const targetRect = captureElementRect(el)
    const kf = computeFolderExpandClip(payload.origin, targetRect)
    if (!kf) return

    cancelExpandAnimation()
    const anim = el.animate(
      [{ clipPath: kf.fromClipPath, transform: kf.fromTransform, opacity: kf.fromOpacity }, { clipPath: kf.toClipPath, transform: kf.toTransform, opacity: kf.toOpacity }],
      { duration: kf.durationMs, easing: kf.easing, fill: 'none' })
    activeAnimation = anim
    anim.onfinish = () => {
      if (activeAnimation === anim) activeAnimation = null
    }
    anim.oncancel = () => {
      if (activeAnimation === anim) activeAnimation = null
    }
  }
}

watch(
  () => [props.expandTransition?.seq, props.kind, props.creatorId, props.creatorSource],
  async () => {
    if (!props.expandTransition) return
    await nextTick()
    tryPlayExpandAnimation(props.expandTransition)
  },
)

onMounted(async () => {
  if (!props.expandTransition) return
  await nextTick()
  tryPlayExpandAnimation(props.expandTransition)
})

onBeforeUnmount(() => {
  cancelExpandAnimation()
})

const bodyTransitionName = computed(
  () => props.enableAnimations === false || Boolean(props.expandTransition) ? '' : 'spatial-fade')
</script>

<template>
  <section ref="stageRef" class="spatial-folder-stage" aria-label="沉浸空间文件夹舞台">
    <Transition :name="bodyTransitionName" :mode="bodyTransitionName ? 'out-in' : undefined">
    <SpatialArtistFolderBody v-if="kind === 'artist' && creatorId && creatorId > 0 && creatorSource"
      :key="`artist:${creatorSource}:${creatorId}`" :creator-id="creatorId" :creator-source="creatorSource"
      :plugin="plugin" :sort-by="artistSortBy" :media-type="mediaType" :target-row-height="targetRowHeight"
      :enable-tooltips="enableTooltips" :refresh-tick="refreshTick" :initial-scroll-left="initialScrollLeft"
      :scroll-key="scrollKey" :paused="paused" :favorite-sync="favoriteSync"
      @update:sort-by="emit('update:artistSortBy', $event)" @update:media-type="emit('update:mediaType', $event)"
      @update:target-row-height="emit('update:targetRowHeight', $event)"
      @open-work-in-list="emit('openWorkInList', $event)" @open-plugin-config="emit('openPluginConfig', $event)"
      @open-settings="(section) => emit('openSettings', section)" @notify="(msg, action) => emit('notify', msg, action)"
      @scroll-position-change="(left, key) => emit('scrollPositionChange', left, key)" />

    <SpatialVirtualAuthorFolderBody v-else-if="kind === 'artist' && creatorSource && authorHandle"
      :key="`vauthor:${creatorSource}:${authorHandle.toLowerCase()}`" :source="creatorSource"
      :author-handle="authorHandle" :author-label="authorLabel" :sort-by="artistSortBy" :media-type="mediaType"
      :target-row-height="targetRowHeight" :enable-tooltips="enableTooltips" :refresh-tick="refreshTick"
      :initial-scroll-left="initialScrollLeft" :scroll-key="scrollKey" :paused="paused" :favorite-sync="favoriteSync"
      @update:sort-by="emit('update:artistSortBy', $event)" @update:media-type="emit('update:mediaType', $event)"
      @update:target-row-height="emit('update:targetRowHeight', $event)"
      @open-work-in-list="emit('openWorkInList', $event)"
      @scroll-position-change="(left, key) => emit('scrollPositionChange', left, key)" />

    <SpatialWorkFolderBody v-else-if="kind === 'work_folder' && workId && workSource"
      :key="`work:${workSource}:${workId}:${seriesId ?? ''}`" :work-id="workId" :work-source="workSource"
      :series-id="seriesId" :chapter-key="chapterKey" :sort-by="workFolderSortBy" :target-row-height="targetRowHeight"
      :enable-tooltips="enableTooltips" :refresh-tick="refreshTick" :initial-scroll-left="initialScrollLeft"
      :scroll-key="scrollKey" :scroll-positions="scrollPositions" :paused="paused" :can-go-back="canGoBack"
      :auto-strip="autoStrip" :favorite-sync="favoriteSync" @update:sort-by="emit('update:workFolderSortBy', $event)"
      @update:target-row-height="emit('update:targetRowHeight', $event)"
      @select-chapter="(key, replace) => emit('selectChapter', key, replace)" @go-back="emit('goBack')"
      @not-found="emit('notFound')" @select-creator="(cid, src) => emit('selectCreator', cid, src)"
      @open-work-in-list="emit('openWorkInList', $event)"
      @scroll-position-change="(left, key) => emit('scrollPositionChange', left, key)" />

    <SpatialAiFailedFolderBody v-else-if="kind === 'ai_failed'" key="ai_failed" :target-row-height="targetRowHeight"
      :enable-tooltips="enableTooltips" :refresh-tick="refreshTick" :initial-scroll-left="initialScrollLeft"
      :paused="paused" :favorite-sync="favoriteSync" @go-back="emit('goBack')"
      @open-work-in-list="emit('openWorkInList', $event)"
      @scroll-position-change="(left, key) => emit('scrollPositionChange', left, key)" />

    <SpatialFavoritesFolderBody v-else-if="kind === 'favorites'" key="favorites_folder"
      :sort-by="favoritesSortBy || 'published_desc'" :media-type="favoritesMediaType || 'all'"
      :target-row-height="targetRowHeight" :enable-tooltips="enableTooltips" :refresh-tick="refreshTick"
      :initial-scroll-left="initialScrollLeft" :scroll-key="scrollKey || 'favorites_folder'" :paused="paused"
      :favorite-sync="favoriteSync" @go-back="emit('goBack')"
      @update:sort-by="emit('update:favoritesSortBy', $event)"
      @update:media-type="emit('update:favoritesMediaType', $event)"
      @open-work-in-list="emit('openWorkInList', $event)"
      @scroll-position-change="(left, key) => emit('scrollPositionChange', left, key)" />
    </Transition>
  </section>
</template>

<style scoped>
.spatial-folder-stage { position: relative; display: flex; flex-direction: column; width: 100%; height: 100%; min-width: 0; min-height: 0;
  padding: 12px 16px 76px 232px; overflow: hidden; transform-origin: left center; }

@media (max-width: 1100px) {
  .spatial-folder-stage { padding-left: 186px; }
}
</style>
