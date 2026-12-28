<!-- @role: 沉浸空间无边框透明图库组件（左侧插件列表+子文件夹展开态与文件夹态纯插件导轨） -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { avatarUrl, formatNumber } from '../../api'
import { pickAndAddLocalFolder, removeLocalFolder } from '../../api/localFolders'
import { ICONS, resolvePluginBadgeSvg } from '../../icons'
import type { CreatorItem, PluginItem, SummaryCounts } from '../../types'
import { getAllSourceMeta, isLocalFolderSource } from '../../utils/pluginRegistry'
import { captureElementRect, type FolderExpandRect } from '../../composables/spatial/folderExpandTransition'
import {
  buildMindMapBezierPath, buildMindMapSites, computeDockedMindMapLayout, DOCKED_TREE_BREAKPOINT_PX,
  normalizeMindMapPanelHeight, resolveInitialSelectedSource, type DockedMindMapNodePos,
} from '../../composables/spatial/mindMapTreeCore'
import { useVerticalDragScroll } from '../../composables/spatial/useVerticalDragScroll'
import { buildMindMapCreatorRulerMarkers } from '../../composables/spatial/verticalRulerCore'
import { ESCAPE_PRIORITY, useEscapeHandler } from '../../composables/useEscapeStack'
import { openFolderContextMenu } from '../../composables/useFolderDelete'
import { useWorkActionBus } from '../../composables/workActionBus'
import VerticalScrollRuler from './VerticalScrollRuler.vue'
import FolderRoleBadgeBar from '../artist/FolderRoleBadgeBar.vue'

const props = defineProps<{
  mode: 'expanded' | 'docked'
  creatorsTree: Record<string, CreatorItem[]>
  plugins: PluginItem[]
  activeCreatorId: number | null
  activeCreatorSource?: string
  preferredSource?: string
  summary?: SummaryCounts
  panelHeight?: number
}>()

const emit = defineEmits<{
  (e: 'selectCreator', creatorId: number, source: string, originRect?: FolderExpandRect | null): void
  (e: 'openPlugin', source: string): void
  (e: 'close'): void
}>()

const workActions = useWorkActionBus()
const CREATORS_PAGE_SIZE = 120
const localFolderBusy = ref(false)
const treeData = computed(() => buildMindMapSites(props.creatorsTree, props.plugins, getAllSourceMeta()))
const sites = computed(() => treeData.value.sites)
const selectedSource = ref('')
const visibleLimit = ref(CREATORS_PAGE_SIZE)

watch([sites, () => props.activeCreatorSource], ([nextSites, activeSrc]) => {
  if (!selectedSource.value || !nextSites.some((s) => s.source === selectedSource.value)) {
    selectedSource.value = resolveInitialSelectedSource(nextSites, props.preferredSource || activeSrc)
  }
}, { immediate: true })

watch(() => props.preferredSource, (pref) => {
  if (pref && pref !== selectedSource.value && sites.value.some((s) => s.source === pref)) {
    selectedSource.value = pref
    visibleLimit.value = CREATORS_PAGE_SIZE
  }
}, { immediate: true })

const activeSite = computed(() => sites.value.find((s) => s.source === selectedSource.value) ?? sites.value[0] ?? null)
const creators = computed(() => activeSite.value?.creators ?? [])
const visibleCreators = computed(() => creators.value.slice(0, visibleLimit.value))
const hasMoreCreators = computed(() => visibleLimit.value < creators.value.length)
const selectSource = (src: string) => { if (src && src !== selectedSource.value) { selectedSource.value = src; visibleLimit.value = CREATORS_PAGE_SIZE } }
const loadMoreCreators = () => { if (hasMoreCreators.value) visibleLimit.value += CREATORS_PAGE_SIZE }

async function onAddLocalFolder(): Promise<void> {
  if (localFolderBusy.value) return
  localFolderBusy.value = true
  try {
    const res = await pickAndAddLocalFolder()
    if (!res.added) return
    const localSite = sites.value.find((s) => s.isLocalFolder)
    if (localSite) selectSource(localSite.source)
    workActions.notify('已添加本地文件夹并完成扫描')
  } catch (err: unknown) {
    workActions.notify(`添加本地文件夹失败: ${err instanceof Error ? err.message : String(err)}`)
  } finally {
    localFolderBusy.value = false
  }
}

async function onRemoveLocalFolder(creator: CreatorItem): Promise<void> {
  const targetPath = (creator.folder_rel_path || creator.full_folder_path || '').trim()
  if (!targetPath || localFolderBusy.value) return
  const label = creator.display_name || creator.handle || targetPath
  if (!window.confirm(`仅从图库列表移出「${label}」，不会删除本地磁盘文件，确定移出？`)) return
  localFolderBusy.value = true
  try {
    await removeLocalFolder(targetPath)
    workActions.notify(`已从图库移出「${label}」（本地磁盘文件未删除）`)
  } catch (err: unknown) {
    workActions.notify(`移出本地文件夹失败: ${err instanceof Error ? err.message : String(err)}`)
  } finally {
    localFolderBusy.value = false
  }
}

const CREATOR_LIST_DRAG_IGNORE_SELECTOR =
  'button:not(.mm-creator-row):not(.mm-load-more), a, input, textarea, select, label, [role="button"], [role="checkbox"], [role="slider"], [role="menu"], [role="menuitem"], [contenteditable="true"], [data-no-drag-scroll]'

const stageEl = ref<HTMLElement | null>(null)
const panelEl = ref<HTMLElement | null>(null)
const sitesListEl = ref<HTMLElement | null>(null)
const dockScrollEl = ref<HTMLElement | null>(null)
const creatorListEl = ref<HTMLElement | null>(null)
const creatorListMaxScrollTop = ref(0)
const siteEls = new Map<string, HTMLElement>()
const activeCurvePath = ref('')
const failedAvatars = ref<Set<string>>(new Set())
const isCompactViewport = ref(
  typeof window !== 'undefined' ? window.innerWidth <= DOCKED_TREE_BREAKPOINT_PX : false,
)

const dragScroll = useVerticalDragScroll({
  rootEl: creatorListEl,
  scrollEl: creatorListEl,
  enabled: computed(() => props.mode === 'expanded'),
  maxScrollTop: creatorListMaxScrollTop,
  ignoreSelector: CREATOR_LIST_DRAG_IGNORE_SELECTOR,
})

function measureCreatorListOverflow(): void {
  const el = creatorListEl.value
  creatorListMaxScrollTop.value = el ? Math.max(0, el.scrollHeight - el.clientHeight) : 0
}

let resizeObserver: ResizeObserver | null = null
let rafId: number | null = null

const resolvedPanelHeight = computed(() => normalizeMindMapPanelHeight(props.panelHeight))
const creatorRulerMarkers = computed(() => buildMindMapCreatorRulerMarkers(visibleCreators.value))
const libraryStyle = computed(() => ({ '--mm-panel-height': `${resolvedPanelHeight.value}px` }))

const dockedLayout = computed(() =>
  computeDockedMindMapLayout(sites.value, {
    activeSource: props.activeCreatorSource || activeSite.value?.source || selectedSource.value,
    activeCreatorSource: props.activeCreatorSource,
    compact: isCompactViewport.value,
  }),
)

const dockedSitePosMap = computed(() => {
  const map = new Map<string, DockedMindMapNodePos>()
  for (const pos of dockedLayout.value.sites) map.set(pos.source, pos)
  return map
})

const setSiteEl = (source: string, el: unknown) => { if (el instanceof HTMLElement) siteEls.set(source, el); else siteEls.delete(source) }
const creatorKey = (c: CreatorItem) => `${c.source}:${c.id}`
const isCreatorActive = (c: CreatorItem) =>
  props.activeCreatorId !== null && (!props.activeCreatorSource || c.source === props.activeCreatorSource) && c.id === props.activeCreatorId
const creatorInitial = (c: CreatorItem) => ((c.display_name || c.handle || '?').trim().charAt(0).toUpperCase() || '?')

function onAvatarError(c: CreatorItem): void {
  const key = creatorKey(c)
  if (!failedAvatars.value.has(key)) failedAvatars.value = new Set(failedAvatars.value).add(key)
}

function onCreatorClick(creator: CreatorItem, ev: MouseEvent): void {
  if (dragScroll.shouldSuppressClick()) return
  emit('selectCreator', creator.id, creator.source, captureElementRect(ev.currentTarget as Element | null))
}

const onLoadMoreClick = () => { if (!dragScroll.shouldSuppressClick()) loadMoreCreators() }
const onDockedSiteClick = (source: string) => { if (source) { selectSource(source); emit('openPlugin', source) } }

function measureCurves(): void {
  if (props.mode !== 'expanded') {
    activeCurvePath.value = ''
    return
  }
  const stage = stageEl.value
  const panel = panelEl.value
  const currentSource = activeSite.value?.source ?? selectedSource.value
  const siteEl = currentSource ? siteEls.get(currentSource) : undefined
  if (!stage || !panel || !siteEl) {
    activeCurvePath.value = ''
    return
  }
  const stageRect = stage.getBoundingClientRect()
  if (stageRect.width === 0 || stageRect.height === 0) return

  const sRect = siteEl.getBoundingClientRect()
  const pRect = panel.getBoundingClientRect()
  const x1 = sRect.right - stageRect.left
  const y1 = sRect.top + sRect.height * 0.5 - stageRect.top
  const panelTop = pRect.top - stageRect.top
  const x2 = pRect.left - stageRect.left
  const y2 = panelTop + Math.min(pRect.height * 0.5, Math.max(28, y1 - panelTop))
  activeCurvePath.value = buildMindMapBezierPath(x1, y1, x2, y2)
}

function scheduleMeasure(): void {
  if (typeof window !== 'undefined') {
    isCompactViewport.value = window.innerWidth <= DOCKED_TREE_BREAKPOINT_PX
  }
  if (rafId !== null) cancelAnimationFrame(rafId)
  rafId = requestAnimationFrame(() => {
    rafId = null
    measureCreatorListOverflow()
    measureCurves()
  })
}

function bindObserver(): void {
  resizeObserver?.disconnect()
  if (props.mode !== 'expanded' || !stageEl.value || typeof ResizeObserver === 'undefined') return
  resizeObserver = new ResizeObserver(() => scheduleMeasure())
  resizeObserver.observe(stageEl.value)
  if (panelEl.value) resizeObserver.observe(panelEl.value)
}

const onCreatorRulerScrub = () => { dragScroll.stopInertia(true, 'cancelled') }
const onCreatorRulerLoadMore = () => { if (hasMoreCreators.value) loadMoreCreators() }

function onCreatorsScroll(ev: Event): void {
  if (!hasMoreCreators.value) return
  const target = ev.target as HTMLElement | null
  if (target && target.scrollHeight - target.scrollTop - target.clientHeight < 140) loadMoreCreators()
}

useEscapeHandler({ priority: ESCAPE_PRIORITY.MINDMAP, enabled: () => props.mode === 'expanded', onEscape: () => emit('close') })

watch(selectedSource, async () => {
  dragScroll.cancelAll()
  if (creatorListEl.value) creatorListEl.value.scrollTop = 0
  await nextTick()
  measureCreatorListOverflow()
})

watch(
  [() => props.mode, sites, selectedSource, visibleCreators, () => props.creatorsTree, () => props.panelHeight],
  async ([mode]) => {
    if (mode !== 'expanded') dragScroll.cancelAll()
    await nextTick()
    measureCreatorListOverflow()
    bindObserver()
    scheduleMeasure()
  },
)

onMounted(async () => {
  window.addEventListener('resize', scheduleMeasure)
  await nextTick()
  measureCreatorListOverflow()
  bindObserver()
  scheduleMeasure()
})

onBeforeUnmount(() => {
  dragScroll.cancelAll()
  window.removeEventListener('resize', scheduleMeasure)
  resizeObserver?.disconnect()
  resizeObserver = null
  if (rafId !== null) {
    cancelAnimationFrame(rafId)
    rafId = null
  }
})
</script>

<template>
  <!-- 图库态：直接替换主页内容并贴左侧显示，通栏纯暗度蒙版由壳层 L0.5 提供，内部保持透明 -->
  <section
    v-if="mode === 'expanded'"
    class="mm-library"
    :class="{ 'is-compact': isCompactViewport }"
    :style="libraryStyle"
    aria-label="插件与子文件夹列表"
  >
    <div v-if="sites.length === 0" class="mm-empty">
      <p class="mm-empty-title" data-tip="添加站点并扫描媒体库后，此处将显示插件列表与子文件夹。">暂无插件或子文件夹</p>
      <p class="mm-empty-sub info-detail-only">添加站点并扫描媒体库后，此处将显示插件列表与子文件夹。</p>
      <button type="button" class="mm-panel-add-btn" :disabled="localFolderBusy" @click="onAddLocalFolder">
        <span class="mm-add-ico" v-html="ICONS.plus" /><span>添加本地文件夹</span>
      </button>
    </div>

    <div v-else ref="stageEl" class="mm-stage">
      <svg v-if="activeCurvePath" class="mm-curves" aria-hidden="true">
        <path :d="activeCurvePath" class="mm-curve mm-curve--active" />
      </svg>

      <!-- 左列：插件列表 -->
      <div class="mm-sites-wrap">
        <div ref="sitesListEl" class="mm-col mm-col--sites" role="tablist" aria-label="插件列表" @scroll.passive="scheduleMeasure">
          <button
            v-for="site in sites"
            :key="site.source"
            :ref="(el) => setSiteEl(site.source, el)"
            type="button"
            role="tab"
            :aria-selected="site.source === activeSite?.source"
            :class="['mm-site-node', { 'is-active': site.source === activeSite?.source }]"
            @click="selectSource(site.source)"
          >
            <span
              v-if="resolvePluginBadgeSvg(site.badge)"
              class="mm-site-badge is-icon"
              v-html="resolvePluginBadgeSvg(site.badge)"
            />
            <span v-else class="mm-site-badge">{{ site.badge }}</span>
            <span class="mm-site-info">
              <span class="mm-site-label">{{ site.label }}</span>
              <span class="mm-site-stats">
                {{ formatNumber(site.creatorCount) }} · {{ formatNumber(site.workCount) }} 作品
              </span>
            </span>
            <span class="mm-site-arrow" v-html="ICONS.chevRight" />
          </button>
          <button type="button" class="mm-add-folder-btn" :disabled="localFolderBusy" title="添加本地文件夹到图库" @click="onAddLocalFolder">
            <span class="mm-add-ico" v-html="ICONS.plus" /><span>添加本地文件夹</span>
          </button>
        </div>
        <VerticalScrollRuler
          class="mm-sites-ruler"
          :scroll-el="sitesListEl"
          :compact="true"
          :show-labels="false"
          aria-label="插件列表垂直滚动标尺"
        />
      </div>

      <!-- 右列：当前插件的子文件夹列表 -->
      <div ref="panelEl" class="mm-col mm-col--panel" role="tabpanel" :aria-label="activeSite?.label || '子文件夹列表'">
        <div class="mm-panel-header">
          <div class="mm-panel-title-row">
            <span class="mm-panel-title">{{ activeSite?.label || '子文件夹' }}</span>
            <span class="mm-panel-count">{{ formatNumber(creators.length) }}</span>
            <button v-if="activeSite?.isLocalFolder" type="button" class="mm-panel-add-btn" :disabled="localFolderBusy" title="添加本地文件夹到图库" @click="onAddLocalFolder">
              <span class="mm-add-ico" v-html="ICONS.plus" /><span>添加本地文件夹</span>
            </button>
          </div>
        </div>

        <div class="mm-creator-list-wrap">
          <div
            ref="creatorListEl"
            class="mm-creator-list"
            :class="{ 'is-drag-scrollable': dragScroll.canDrag.value, 'is-dragging-scroll': dragScroll.isDragging.value }"
            @scroll.passive="onCreatorsScroll"
          >
          <div class="mm-creator-list-inner">
            <div v-if="creators.length === 0" class="mm-list-empty">暂无子文件夹</div>
            <div v-for="creator in visibleCreators" :key="creatorKey(creator)" class="mm-creator-item">
              <button
                type="button"
                :class="['mm-creator-row', { 'is-active': isCreatorActive(creator) }]"
                @click="onCreatorClick(creator, $event)"
                @contextmenu="openFolderContextMenu($event, { source: creator.source, creatorId: creator.id, displayName: creator.display_name || creator.handle, fullFolderPath: creator.full_folder_path || creator.folder_rel_path })"
              >
                <span class="mm-avatar">
                  <img
                    v-if="!failedAvatars.has(creatorKey(creator))"
                    :src="avatarUrl(creator.id, creator.source)"
                    :alt="creator.display_name || creator.handle"
                    loading="lazy"
                    draggable="false"
                    @error="onAvatarError(creator)"
                  />
                  <span v-else class="mm-avatar-fallback">{{ creatorInitial(creator) }}</span>
                </span>
                <span class="mm-creator-main">
                  <span class="mm-creator-name-line">
                    <span class="mm-creator-name">{{ creator.display_name || creator.handle }}</span>
                    <FolderRoleBadgeBar :folder-role="creator.folder_role" :folder-role-label="creator.folder_role_label" compact :show-link-button="false" />
                  </span>
                  <span v-if="creator.group_name || creator.favcat_name" class="mm-creator-sub">
                    {{ creator.group_name || creator.favcat_name }}
                  </span>
                </span>
                <span class="mm-creator-count">{{ formatNumber(creator.work_count) }}</span>
              </button>
              <button
                v-if="isLocalFolderSource(creator.source)"
                type="button"
                class="mm-remove-btn"
                :disabled="localFolderBusy"
                title="仅从图库列表移出，不会删除本地磁盘文件"
                @click.stop="onRemoveLocalFolder(creator)"
              >移出</button>
            </div>

            <button v-if="hasMoreCreators" type="button" class="mm-load-more" @click="onLoadMoreClick">
              加载更多（已显示 {{ visibleCreators.length }} / {{ creators.length }}）
            </button>
          </div>
          </div>

          <VerticalScrollRuler
            :scroll-el="creatorListEl"
            :markers="creatorRulerMarkers"
            aria-label="创作者列表垂直时间轴标尺"
            @scrub="onCreatorRulerScrub"
            @load-more="onCreatorRulerLoadMore"
          />
        </div>
      </div>
    </div>
  </section>

  <!-- 文件夹态：左侧收拢为仅留插件列表（背景纯暗度蒙版由壳层 L0.5 提供） -->
  <nav
    v-else
    class="mm-dock"
    :class="{ 'is-compact': dockedLayout.compact }"
    aria-label="插件列表"
  >
    <div ref="dockScrollEl" class="mm-dock-scroll">
    <div
      class="mm-dock-canvas"
      :style="{ width: `${dockedLayout.width}px`, height: `${dockedLayout.height}px` }"
    >
      <button
        v-for="site in sites"
        :key="site.source"
        type="button"
        :class="[
          'mm-dock-node mm-site-node',
          {
            'is-active': dockedSitePosMap.get(site.source)?.active,
            'is-creator-site': dockedSitePosMap.get(site.source)?.isCreatorSite,
          },
        ]"
        :style="{
          left: `${dockedSitePosMap.get(site.source)?.x ?? 0}px`,
          top: `${dockedSitePosMap.get(site.source)?.y ?? 0}px`,
          width: `${dockedSitePosMap.get(site.source)?.width ?? 196}px`,
          height: `${dockedSitePosMap.get(site.source)?.height ?? 50}px`,
        }"
        :title="`展开 ${site.label} 子文件夹`"
        :aria-label="site.label"
        :aria-pressed="dockedSitePosMap.get(site.source)?.active"
        @click="onDockedSiteClick(site.source)"
      >
        <span
          v-if="resolvePluginBadgeSvg(site.badge)"
          class="mm-site-badge is-icon"
          v-html="resolvePluginBadgeSvg(site.badge)"
        />
        <span v-else class="mm-site-badge">{{ site.badge }}</span>
        <span class="mm-site-info">
          <span class="mm-site-label">{{ site.label }}</span>
          <span class="mm-site-stats">
            {{ formatNumber(site.creatorCount) }} · {{ formatNumber(site.workCount) }} 作品
          </span>
        </span>
        <span class="mm-site-arrow" v-html="ICONS.chevRight" />
      </button>
    </div>
    </div>
    <VerticalScrollRuler
      :scroll-el="dockScrollEl"
      :compact="true"
      :show-labels="false"
      aria-label="站点列表垂直滚动标尺"
    />
  </nav>
</template>

<style scoped>
.mm-library {
  --mm-panel-height: 840px;
  position: relative; display: flex; align-items: center; justify-content: flex-start;
  width: 100%; height: 100%; min-width: 0; min-height: 0;
  padding: 12px 10px 12px 16px; overflow: hidden;
  background: var(--surface-transparent); border: none; box-shadow: none;
  pointer-events: none;
}
.mm-library.is-compact { padding: 10px 8px 10px 12px; }

.mm-stage {
  position: relative; display: flex; align-items: center; justify-content: flex-start;
  gap: 32px; width: min(594px, 100%); height: 100%; max-width: min(594px, 100%); min-width: 0; min-height: 0;
  background: var(--surface-transparent); border: none;
  pointer-events: auto;
}
.mm-library.is-compact .mm-stage { gap: 24px; width: min(534px, 100%); max-width: min(534px, 100%); }

.mm-curves {
  position: absolute; inset: 0; width: 100%; height: 100%;
  overflow: visible; pointer-events: none; z-index: 0;
}
.mm-curve { fill: none; stroke-linecap: round; transition: stroke 180ms ease, stroke-width 180ms ease; }
.mm-curve--active { stroke: var(--accent); stroke-width: 1.8; opacity: 0.72; }

.mm-col {
  display: flex; flex-direction: column; min-height: 0; z-index: 1;
  background: var(--surface-transparent); border: none;
}
.mm-sites-wrap {
  position: relative; display: flex; flex-direction: column;
  flex: 0 0 196px; max-height: 100%; min-height: 0; z-index: 1;
}
.mm-library.is-compact .mm-sites-wrap { flex-basis: 158px; }
.mm-sites-ruler { right: -24px; }
.mm-library.is-compact .mm-sites-ruler { right: -22px; }
.mm-col--sites {
  flex: 1 1 auto; gap: 6px; max-height: 100%;
  overflow-y: auto; overflow-x: hidden; padding: 4px 0;
  scrollbar-width: none;
}
.mm-col--sites::-webkit-scrollbar { display: none; }
.mm-library.is-compact .mm-col--sites { gap: 5px; }

.mm-site-node {
  display: flex; align-items: center; gap: 10px; width: 100%; min-height: 50px; padding: 8px 10px;
  border-radius: 12px; border: 1px solid var(--border-transparent);
  background: var(--surface-transparent); color: var(--text-primary);
  text-align: left; cursor: pointer; box-shadow: none;
  transition: background-color 150ms ease, color 150ms ease, transform 150ms ease;
}
.mm-site-node:hover { background: var(--bg-hover); transform: translateX(2px); }
.mm-site-node.is-active,
.mm-site-node.is-creator-site { background: var(--accent-soft); color: var(--accent); }
.mm-site-node.is-active .mm-site-arrow,
.mm-site-node.is-creator-site .mm-site-arrow { color: var(--accent); opacity: 1; }

.mm-site-badge {
  display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0;
  min-width: 28px; height: 24px; padding: 0 5px; border-radius: 7px;
  font-size: 11px; font-weight: 700; letter-spacing: 0.03em;
  color: var(--text-secondary); background: var(--bg-surface-subtle); border: none;
  transition: color 150ms ease, background-color 150ms ease;
}
.mm-site-badge.is-icon :deep(svg) { width: 14px; height: 14px; display: block; }
.mm-site-node.is-active .mm-site-badge,
.mm-site-node.is-creator-site .mm-site-badge { color: var(--accent); background: var(--accent-soft); }

.mm-site-info, .mm-creator-main { display: flex; flex-direction: column; min-width: 0; flex: 1; }
.mm-site-label, .mm-creator-name, .mm-creator-sub { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mm-site-label { font-size: 13.5px; font-weight: 600; color: var(--text-primary); }
.mm-site-node.is-active .mm-site-label,
.mm-site-node.is-creator-site .mm-site-label { color: var(--accent); }
.mm-site-stats { font-size: 11px; color: var(--text-secondary); }
.mm-site-arrow { display: inline-flex; color: var(--text-muted); opacity: 0.65; transform: scale(0.76); flex-shrink: 0; }

.mm-col--panel {
  flex: 1 1 0; min-width: 0; max-width: 366px; height: auto;
  max-height: min(var(--mm-panel-height, 840px), 100%);
  overflow: hidden; background: var(--surface-transparent); border: none; box-shadow: none;
}
.mm-panel-header { display: flex; flex-direction: column; flex-shrink: 0; padding: 6px 8px 8px; border-bottom: none; }
.mm-panel-title-row { display: flex; align-items: center; gap: 8px; }
.mm-panel-title { font-size: 13.5px; font-weight: 600; color: var(--text-primary); }
.mm-panel-count { font-size: 11px; color: var(--text-muted); background: var(--surface-transparent); border: none; }

.mm-creator-list-wrap {
  position: relative; display: flex; flex-direction: column;
  flex: 1 1 auto; min-height: 0; overflow: hidden;
}
.mm-creator-list {
  flex: 1 1 auto; min-height: 0; overflow-y: auto; overflow-x: hidden;
  padding: 4px 74px 4px 4px; display: flex; flex-direction: column;
  scrollbar-width: none;
}
.mm-creator-list::-webkit-scrollbar { display: none; }
.mm-creator-list.is-drag-scrollable { cursor: grab; }
.mm-creator-list.is-dragging-scroll,
.mm-creator-list.is-dragging-scroll * { cursor: grabbing !important; user-select: none !important; -webkit-user-select: none !important; }
.mm-creator-list.is-dragging-scroll .mm-creator-row,
.mm-creator-list.is-dragging-scroll .mm-load-more { pointer-events: none; }
.mm-creator-list-inner {
  display: flex; flex-direction: column; gap: 2px;
  margin-block: auto; width: 100%; flex-shrink: 0;
}
.mm-creator-item { display: flex; align-items: center; gap: 4px; width: 100%; }
.mm-creator-row {
  display: flex; align-items: center; gap: 10px; flex: 1; min-width: 0; padding: 7px 10px;
  border-radius: 10px; border: none; background: var(--surface-transparent);
  color: var(--text-primary); text-align: left; cursor: pointer;
  transition: background-color 120ms ease, color 120ms ease, transform 120ms ease;
}
.mm-add-folder-btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 6px; width: 100%; min-height: 36px; padding: 6px 10px;
  border-radius: 10px; border: 1px dashed var(--border-strong); background: var(--surface-transparent);
  color: var(--text-secondary); font-size: 12px; font-weight: 500; cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}
.mm-add-folder-btn:hover:not(:disabled) { background: var(--bg-hover); border-color: var(--accent-border); color: var(--accent); }
.mm-panel-add-btn {
  margin-left: auto; display: inline-flex; align-items: center; gap: 5px; height: 24px; padding: 0 9px;
  border-radius: 999px; border: 1px solid var(--accent-border); background: var(--accent-soft);
  color: var(--accent); font-size: 11.5px; font-weight: 500; cursor: pointer; flex-shrink: 0;
  transition: background-color 140ms ease, border-color 140ms ease;
}
.mm-panel-add-btn:hover:not(:disabled) { background: var(--accent-hover); }
.mm-add-ico { display: inline-flex; align-items: center; justify-content: center; }
.mm-remove-btn {
  flex-shrink: 0; height: 24px; padding: 0 8px; border-radius: 7px; border: 1px solid var(--border-transparent);
  background: var(--surface-transparent); color: var(--text-muted); font-size: 11px; cursor: pointer;
  opacity: 0.72; transition: opacity 120ms ease, background-color 120ms ease, border-color 120ms ease, color 120ms ease;
}
.mm-creator-item:hover .mm-remove-btn, .mm-remove-btn:focus-visible { opacity: 1; }
.mm-remove-btn:hover:not(:disabled) { background: var(--status-danger-bg); border-color: var(--status-danger-border); color: var(--status-danger); }
.mm-add-folder-btn:disabled, .mm-panel-add-btn:disabled, .mm-remove-btn:disabled { opacity: 0.5; cursor: default; }
.mm-creator-row:hover { background: var(--bg-hover); transform: translateX(2px); }
.mm-creator-row.is-active { background: var(--accent-soft); }
.mm-creator-row.is-active .mm-creator-name,
.mm-creator-row.is-active .mm-creator-count { color: var(--accent); font-weight: 600; }

.mm-avatar {
  width: 30px; height: 30px; border-radius: 50%; overflow: hidden; flex-shrink: 0;
  display: inline-flex; align-items: center; justify-content: center;
  background: var(--bg-surface-subtle); border: none;
}
.mm-avatar img { width: 100%; height: 100%; object-fit: cover; }
.mm-avatar-fallback { font-size: 12px; font-weight: 600; color: var(--text-secondary); }
.mm-creator-name-line { display: flex; align-items: center; gap: 5px; min-width: 0; }
.mm-creator-name { font-size: 12.5px; color: var(--text-primary); min-width: 0; }
.mm-creator-sub { font-size: 10.5px; color: var(--text-muted); }
.mm-creator-count { font-size: 11px; color: var(--text-muted); background: var(--surface-transparent); border: none; flex-shrink: 0; }

.mm-list-empty, .mm-load-more { padding: 12px 10px; text-align: center; font-size: 12px; color: var(--text-muted); }
.mm-load-more {
  border: none; border-radius: 10px; background: var(--surface-transparent);
  color: var(--text-secondary); cursor: pointer; margin-top: 4px;
  transition: background-color 120ms ease, color 120ms ease;
}
.mm-load-more:hover { background: var(--bg-hover); color: var(--text-primary); }

.mm-empty {
  display: flex; flex-direction: column; align-items: flex-start; gap: 6px;
  max-width: min(580px, 100%); padding: 16px 8px;
  background: var(--surface-transparent); border: none;
  pointer-events: auto;
}
.mm-library.is-compact .mm-empty { max-width: min(526px, 100%); }
.mm-empty-title { font-size: 14px; font-weight: 600; color: var(--text-primary); }
.mm-empty-sub { font-size: 12px; color: var(--text-secondary); }

/* 文件夹态：左侧收拢为仅留插件列表，内部透明并由壳层 L0.5 提供纯暗度蒙版 */
.mm-dock {
  position: absolute; left: 0; top: 0; bottom: 0; z-index: 20;
  overflow: hidden; display: flex; flex-direction: column;
  border: none; border-radius: 0; padding: 0;
  background: var(--surface-transparent); box-shadow: none;
  color: var(--text-secondary);
}
.mm-dock-scroll {
  height: 100%; overflow-y: auto; overflow-x: hidden;
  display: flex; align-items: center; scrollbar-width: none;
}
.mm-dock-scroll::-webkit-scrollbar { display: none; }
.mm-dock-canvas { position: relative; flex-shrink: 0; }
.mm-dock-node { position: absolute; z-index: 1; }
.mm-dock.is-compact .mm-site-node { padding: 6px 8px; gap: 7px; min-height: 44px; }
.mm-dock.is-compact .mm-site-badge { min-width: 24px; height: 21px; font-size: 10px; padding: 0 4px; }
.mm-dock.is-compact .mm-site-label { font-size: 12.5px; }
.mm-dock.is-compact .mm-site-stats { font-size: 10.5px; }

@media (prefers-reduced-motion: reduce) {
  .mm-curve, .mm-site-node, .mm-site-badge, .mm-creator-row, .mm-load-more { transition: none; }
}
</style>
