<script setup lang="ts">
import { computed, ref } from 'vue'
import { ICONS } from '../icons'
import type { ActiveViewType, CreatorItem, HuntSessionItem, PluginItem } from '../types'
import SidebarArtistsTree from './sidebar/SidebarArtistsTree.vue'
import SidebarCatsTree from './sidebar/SidebarCatsTree.vue'

const props = defineProps<{
  activeView: ActiveViewType
  activePluginId: string
  activeCreatorId: number | null
  activeCreatorSource?: string
  activeHunterSessionId?: string | null
  collapsed: boolean
  width: number
  catsExpanded: boolean
  hunterExpanded?: boolean
  artistsExpanded: boolean
  expandedSources: string[]
  creatorCount: number
  favoriteCount: number
  trashCount?: number
  plugins: PluginItem[]
  hiddenPlugins?: string[]
  hunterSessions?: HuntSessionItem[]
  creatorsTree: Record<string, CreatorItem[]>
}>()

const emit = defineEmits<{
  (e: 'toggleCollapse'): void
  (e: 'update:width', w: number): void
  (e: 'selectGallery'): void
  (e: 'selectFavorites'): void
  (e: 'selectTrash'): void
  (e: 'selectCatsGlobal'): void
  (e: 'toggleCats'): void
  (e: 'toggleHunter'): void
  (e: 'selectHunterSession', sessionId: string): void
  (e: 'createHunterSession'): void
  (e: 'deleteHunterSession', sessionId: string): void
  (e: 'selectPlugin', pluginId: string): void
  (e: 'reorderPlugins', order: string[]): void
  (e: 'toggleArtists'): void
  (e: 'toggleSource', source: string): void
  (e: 'selectCreator', creatorId: number, source: string): void
}>()

const resizing = ref(false)

const anyHunterRunning = computed(() =>
  (props.hunterSessions || []).some(
    (s) => Boolean(s.running) || s.runtime_state === 'running' || s.runtime_state === 'paused',
  ),
)

const anyPluginRunning = computed(
  () =>
    anyHunterRunning.value ||
    props.plugins.some(
      (p) => p.id !== 'hunter' && p.status.state === 'running',
    ),
)

const visibleCatsPlugins = computed(() => {
  const hidden = new Set(props.hiddenPlugins || [])
  if (hidden.size === 0) return props.plugins
  return props.plugins.filter((p) => !hidden.has(p.id))
})

function onCatsHeaderClick() {
  emit('selectCatsGlobal')
}

function onArtistsHeaderClick() {
  if (props.collapsed) {
    emit('toggleCollapse')
    if (!props.artistsExpanded) emit('toggleArtists')
    return
  }
  emit('toggleArtists')
}

function startResize(ev: MouseEvent) {
  if (props.collapsed) return
  ev.preventDefault()
  resizing.value = true
  const startX = ev.clientX
  const startW = props.width

  function onMove(me: MouseEvent) {
    const next = Math.min(390, Math.max(204, startW + (me.clientX - startX)))
    emit('update:width', next)
  }
  function onUp() {
    resizing.value = false
    window.removeEventListener('mousemove', onMove)
    window.removeEventListener('mouseup', onUp)
  }
  window.addEventListener('mousemove', onMove)
  window.addEventListener('mouseup', onUp)
}
</script>

<template>
  <aside
    class="sidebar"
    :class="{ collapsed, resizing }"
    :style="{ width: collapsed ? '52px' : `${width}px` }"
  >
    <!-- 顶部 ☰ 导航菜单展开/收起按钮 -->
    <button
      class="hamburger"
      :data-tip="collapsed ? '展开导航栏' : '收起导航栏'"
      @click="emit('toggleCollapse')"
      v-html="ICONS.menu"
    ></button>

    <!-- 1. 图库 -->
    <div
      class="nav-item"
      :class="{ active: activeView === 'gallery' }"
      data-tip="图库"
      @click="emit('selectGallery')"
    >
      <span class="nav-ico" v-html="ICONS.gallery"></span>
      <template v-if="!collapsed">
        <span class="nav-label">图库</span>
        <span class="nav-badge">{{ creatorCount }}</span>
      </template>
    </div>

    <!-- 2. 收藏夹 -->
    <div
      class="nav-item"
      :class="{ active: activeView === 'favorites' }"
      data-tip="收藏夹"
      @click="emit('selectFavorites')"
    >
      <span class="nav-ico" v-html="ICONS.heart"></span>
      <template v-if="!collapsed">
        <span class="nav-label">收藏夹</span>
        <span class="nav-badge">{{ favoriteCount }}</span>
      </template>
    </div>

    <!-- 2.5 回收站（位于收藏夹下方） -->
    <div
      class="nav-item"
      :class="{ active: activeView === 'trash' }"
      data-tip="回收站"
      @click="emit('selectTrash')"
    >
      <span class="nav-ico" v-html="ICONS.trash"></span>
      <template v-if="!collapsed">
        <span class="nav-label">回收站</span>
        <span v-if="(trashCount || 0) > 0" class="nav-badge">{{ trashCount }}</span>
      </template>
    </div>

    <div class="nav-divider"></div>

    <!-- 3. Cats (插件全局配置入口；仅点击右侧展开按钮才展开/收起插件列表) -->
    <div
      class="nav-item"
      :class="{ active: activeView === 'cats_global' || (collapsed && activeView === 'cat') }"
      data-tip="Cats"
      @click="onCatsHeaderClick"
    >
      <span class="nav-ico" v-html="ICONS.cat"></span>
      <template v-if="!collapsed">
        <span class="nav-label">Cats</span>
        <div class="nav-item-actions">
          <span v-if="anyPluginRunning" class="status-dot run"></span>
          <button
            type="button"
            class="nav-chev-btn"
            :data-tip="catsExpanded ? '收起插件列表' : '展开插件列表'"
            :aria-expanded="catsExpanded"
            @click.stop="emit('toggleCats')"
          >
            <span
              class="nav-chevron"
              :class="{ open: catsExpanded }"
              v-html="ICONS.chevDown"
            ></span>
          </button>
        </div>
      </template>
    </div>

    <SidebarCatsTree
      v-if="!collapsed && catsExpanded"
      :active-view="activeView"
      :active-plugin-id="activePluginId"
      :active-hunter-session-id="activeHunterSessionId"
      :hunter-expanded="hunterExpanded"
      :plugins="visibleCatsPlugins"
      :hunter-sessions="hunterSessions"
      :any-hunter-running="anyHunterRunning"
      @toggle-hunter="emit('toggleHunter')"
      @select-hunter-session="(id) => emit('selectHunterSession', id)"
      @create-hunter-session="emit('createHunterSession')"
      @delete-hunter-session="(id) => emit('deleteHunterSession', id)"
      @select-plugin="(id) => emit('selectPlugin', id)"
      @reorder-plugins="(order) => emit('reorderPlugins', order)"
    />

    <!-- 4. 所有画师 (按来源爬虫分类二级下拉树) -->
    <div
      class="nav-item"
      :class="{ active: collapsed && (activeView === 'artist' || activeView === 'work_folder') }"
      data-tip="所有画师"
      @click="onArtistsHeaderClick"
    >
      <span class="nav-ico" v-html="ICONS.users"></span>
      <template v-if="!collapsed">
        <span class="nav-label">所有画师</span>
        <span
          class="nav-chevron"
          :class="{ open: artistsExpanded }"
          v-html="ICONS.chevDown"
        ></span>
      </template>
    </div>

    <SidebarArtistsTree
      v-if="!collapsed && artistsExpanded"
      :active-view="activeView"
      :active-creator-id="activeCreatorId"
      :active-creator-source="activeCreatorSource"
      :expanded-sources="expandedSources"
      :plugins="plugins"
      :creators-tree="creatorsTree"
      @toggle-source="(src) => emit('toggleSource', src)"
      @select-creator="(id, src) => emit('selectCreator', id, src)"
    />

    <!-- 右侧宽度拖拽调节条 -->
    <div
      v-if="!collapsed"
      class="sidebar-resizer"
      data-tip="拖拽调节侧栏宽度"
      @mousedown="startResize"
    >
      <span class="resizer-grip">||</span>
    </div>
  </aside>
</template>

<style scoped>
.sidebar {
  background: var(--surface-transparent);
  border: none;
  padding: 4px 8px 12px 8px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  position: relative;
  flex-shrink: 0;
  overflow: hidden;
  transition: width 0.2s cubic-bezier(0.16, 1, 0.3, 1);
}
.sidebar.resizing {
  transition: none;
}
.sidebar.collapsed {
  align-items: center;
  padding: 4px 6px 12px 6px;
}

.hamburger {
  width: 38px;
  height: 34px;
  border-radius: 5px;
  background: transparent;
  border: none;
  display: flex;
  align-items: center;
  justify-content: center;
  margin-bottom: 4px;
  color: var(--text-primary);
  cursor: pointer;
  flex-shrink: 0;
  transition: background 0.14s ease;
}
.hamburger:hover {
  background: var(--bg-hover);
}

.nav-item {
  height: 38px;
  border-radius: 5px;
  display: flex;
  align-items: center;
  padding: 0 11px;
  gap: 12px;
  font-size: 13.5px;
  color: var(--text-primary);
  position: relative;
  cursor: pointer;
  flex-shrink: 0;
  transition: background 0.14s ease, color 0.14s ease;
}
.nav-item:hover {
  background: var(--bg-hover);
}
.sidebar.collapsed .nav-item {
  width: 40px;
  justify-content: center;
  padding: 0;
}
.nav-ico {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  color: var(--text-secondary);
}
.nav-label {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.nav-item.active {
  background: var(--bg-active);
  color: var(--text-primary);
  font-weight: 500;
}
.nav-item.active::before {
  content: "";
  position: absolute;
  left: 3px;
  top: 10px;
  width: 3px;
  height: 18px;
  border-radius: 2px;
  background: var(--accent);
}

.nav-divider {
  height: 1px;
  background: var(--border-subtle);
  margin: 6px 8px;
  width: calc(100% - 16px);
  flex-shrink: 0;
}

.nav-badge {
  margin-left: auto;
  font-size: 11px;
  color: var(--text-muted);
  background: var(--bg-hover);
  padding: 1px 7px;
  border-radius: 10px;
}

.nav-item-actions {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}

.nav-chev-btn {
  width: 24px;
  height: 24px;
  padding: 0;
  border: none;
  border-radius: 5px;
  background: transparent;
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease;
}
.nav-chev-btn:hover {
  background: var(--bg-active);
  color: var(--text-primary);
}
.nav-chev-btn .nav-chevron {
  margin-left: 0;
}

.nav-chevron {
  margin-left: auto;
  color: var(--text-muted);
  display: flex;
  align-items: center;
  transition: transform 0.18s ease;
}
.nav-chevron.open {
  transform: rotate(180deg);
}

.status-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  margin-left: auto;
  flex-shrink: 0;
}
.status-dot.run {
  background: var(--status-success);
  box-shadow: 0 0 8px color-mix(in srgb, var(--status-success) 80%, transparent);
}

.sidebar-resizer {
  position: absolute;
  right: 0;
  top: 0;
  bottom: 0;
  width: 6px;
  cursor: col-resize;
  display: flex;
  align-items: center;
  justify-content: center;
}
.resizer-grip {
  color: var(--border-strong);
  font-size: 10px;
  letter-spacing: -1px;
  pointer-events: none;
}
.sidebar-resizer:hover .resizer-grip {
  color: var(--text-muted);
}
</style>
