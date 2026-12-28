<script setup lang="ts">
import { computed, ref } from 'vue'
import { addLocalFolder, pickLocalFolder, removeLocalFolder } from '../../api/localFolders'
import { useWorkActionBus } from '../../composables/workActionBus'
import { openFolderContextMenu } from '../../composables/useFolderDelete'
import { ICONS } from '../../icons'
import type { ActiveViewType, CreatorItem, PluginItem } from '../../types'
import {
  getAllSourceMeta,
  getSourceMeta,
  getSourceSortOrder,
  isLocalFolderSource,
} from '../../utils/pluginRegistry'
import FolderRoleBadgeBar from '../artist/FolderRoleBadgeBar.vue'

const props = defineProps<{
  activeView: ActiveViewType
  activeCreatorId: number | null
  activeCreatorSource?: string
  expandedSources: string[]
  plugins: PluginItem[]
  creatorsTree: Record<string, CreatorItem[]>
}>()

const emit = defineEmits<{
  (e: 'toggleSource', source: string): void
  (e: 'selectCreator', creatorId: number, source: string): void
}>()

const workActions = useWorkActionBus()
const sourceFilters = ref<Record<string, string>>({})
const localFolderBusy = ref(false)

interface SidebarSourceGroup {
  sourceKey: string
  label: string
  creators: CreatorItem[]
  isLocalFolder: boolean
}

const sourceDisplayNames = computed(() => {
  const map: Record<string, string> = {}
  for (const p of props.plugins) {
    map[p.source] = p.manifest.library_tree_label || p.manifest.short_name || p.manifest.name
  }
  return map
})

const pluginSourceSet = computed(() => {
  const set = new Set<string>()
  for (const p of props.plugins) {
    const src = String(p.source || '').trim().toLowerCase()
    if (src) set.add(src)
  }
  return set
})

const workAsFolderSources = computed(() => {
  const set = new Set<string>()
  for (const p of props.plugins) {
    if (p.manifest?.work_as_folder) {
      set.add(p.source)
    }
  }
  return set
})

const sourceGroups = computed<SidebarSourceGroup[]>(() => {
  const allMeta = getAllSourceMeta()
  const pluginGroups: SidebarSourceGroup[] = []
  const extraEntries: Array<{ group: SidebarSourceGroup; sortOrder: number; idx: number }> = []
  const seen = new Set<string>()

  const pushGroup = (sourceKey: string, creators: CreatorItem[]) => {
    const norm = sourceKey.trim().toLowerCase()
    if (!norm || seen.has(norm)) return
    seen.add(norm)
    const group: SidebarSourceGroup = {
      sourceKey,
      label: getSourceMeta(sourceKey)?.label || sourceDisplayNames.value[sourceKey] || sourceKey,
      creators,
      isLocalFolder: isLocalFolderSource(sourceKey),
    }
    if (pluginSourceSet.value.has(norm)) {
      pluginGroups.push(group)
    } else {
      extraEntries.push({
        group,
        sortOrder: getSourceSortOrder(sourceKey),
        idx: extraEntries.length,
      })
    }
  }

  for (const [sourceKey, list] of Object.entries(props.creatorsTree || {})) {
    pushGroup(sourceKey, Array.isArray(list) ? list : [])
  }
  for (const [metaKey, meta] of Object.entries(allMeta)) {
    if (meta?.is_local_folder === true) {
      pushGroup(metaKey, [])
    }
  }

  extraEntries.sort((a, b) => a.sortOrder - b.sortOrder || a.idx - b.idx)
  return [...pluginGroups, ...extraEntries.map((e) => e.group)]
})

function isWorkAsFolderSource(sourceKey: string): boolean {
  return workAsFolderSources.value.has(sourceKey)
}

function filteredCreators(sourceKey: string, list: CreatorItem[]): CreatorItem[] {
  const q = (sourceFilters.value[sourceKey] || '').trim().toLowerCase()
  if (!q) return list
  return list.filter(
    (c) =>
      c.display_name.toLowerCase().includes(q) ||
      c.handle.toLowerCase().includes(q) ||
      (c.favcat_name || '').toLowerCase().includes(q),
  )
}

const filteredCreatorsBySource = computed<Record<string, CreatorItem[]>>(() => {
  const out: Record<string, CreatorItem[]> = {}
  const expanded = new Set(props.expandedSources)
  for (const group of sourceGroups.value) {
    if (!expanded.has(group.sourceKey)) continue
    out[group.sourceKey] = filteredCreators(group.sourceKey, group.creators)
  }
  return out
})

function creatorTooltip(creator: CreatorItem): string {
  const name = creator.display_name || creator.handle
  if (isWorkAsFolderSource(creator.source)) {
    return `${name} (${creator.work_count} 本图集 · ${creator.media_count} 页)`
  }
  return `${name} (${creator.media_count} 媒体)`
}

function isCreatorActive(c: CreatorItem): boolean {
  return (
    (props.activeView === 'artist' || props.activeView === 'work_folder') &&
    props.activeCreatorId === c.id &&
    (!props.activeCreatorSource || props.activeCreatorSource === c.source)
  )
}

async function onAddLocalFolder(): Promise<void> {
  if (localFolderBusy.value) return
  localFolderBusy.value = true
  try {
    const picked = await pickLocalFolder(undefined, '选择要添加到图库的本地文件夹')
    if (picked.cancelled || !picked.path) return
    await addLocalFolder(picked.path)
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
</script>

<template>
  <div class="artists-tree-scroll">
    <div
      v-for="group in sourceGroups"
      :key="group.sourceKey"
      class="tree-group"
    >
      <div
        class="tree-l1"
        @click="emit('toggleSource', group.sourceKey)"
      >
        <span class="nav-ico" v-html="ICONS.folder"></span>
        <span class="tree-text">
          {{ group.label }} ({{ group.creators.length }})
        </span>
        <button
          v-if="group.isLocalFolder"
          type="button"
          class="tree-add-btn"
          :disabled="localFolderBusy"
          data-tip="添加本地文件夹到图库"
          title="添加本地文件夹到图库"
          @click.stop="onAddLocalFolder"
          v-html="ICONS.plus"
        ></button>
        <span
          class="nav-chevron"
          :class="{ open: expandedSources.includes(group.sourceKey) }"
          v-html="ICONS.chevDown"
        ></span>
      </div>

      <template v-if="expandedSources.includes(group.sourceKey)">
        <div v-if="group.creators.length > 8" class="tree-filter-wrap">
          <input
            v-model="sourceFilters[group.sourceKey]"
            type="text"
            class="tree-filter-input"
            :placeholder="isWorkAsFolderSource(group.sourceKey) ? '筛选收藏夹...' : '快速筛选画师文件夹...'"
            @click.stop
          />
        </div>

        <button
          v-if="group.isLocalFolder && group.creators.length === 0"
          type="button"
          class="tree-empty-add"
          :disabled="localFolderBusy"
          @click="onAddLocalFolder"
        >
          <span class="tree-empty-add-ico" v-html="ICONS.plus"></span>
          <span>添加本地文件夹</span>
        </button>

        <div
          v-for="creator in filteredCreatorsBySource[group.sourceKey] || []"
          :key="`${creator.source}:${creator.id}`"
          class="tree-l2"
          :class="{ active: isCreatorActive(creator) }"
          :data-tip="creatorTooltip(creator)"
          @click="emit('selectCreator', creator.id, creator.source)"
          @contextmenu="openFolderContextMenu($event, { source: creator.source, creatorId: creator.id, displayName: creator.display_name || creator.handle, fullFolderPath: creator.full_folder_path || creator.folder_rel_path })"
        >
          <span class="nav-ico folder-sub" v-html="ICONS.folder"></span>
          <span class="tree-text">{{ creator.display_name || creator.handle }}</span>
          <FolderRoleBadgeBar
            :folder-role="creator.folder_role"
            :folder-role-label="creator.folder_role_label"
            compact
            :show-link-button="false"
          />
          <button
            v-if="isLocalFolderSource(creator.source)"
            type="button"
            class="tree-remove-btn"
            :disabled="localFolderBusy"
            title="仅从图库列表移出，不会删除本地磁盘文件"
            data-tip="仅从图库列表移出，不会删除本地磁盘文件"
            @click.stop="onRemoveLocalFolder(creator)"
          >
            移出
          </button>
          <span class="folder-cnt">{{ creator.work_count }}</span>
        </div>
      </template>
    </div>
  </div>
</template>

<style scoped>
.artists-tree-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  padding-right: 2px;
}

.tree-group {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.nav-ico {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  color: var(--text-secondary);
}
.folder-sub {
  color: var(--text-muted);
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

.tree-l1 {
  height: 34px;
  border-radius: 5px;
  display: flex;
  align-items: center;
  padding: 0 10px 0 24px;
  gap: 9px;
  font-size: 13px;
  color: var(--text-primary);
  position: relative;
  cursor: pointer;
  flex-shrink: 0;
  transition: background 0.14s ease;
}
.tree-l1:hover,
.tree-l2:hover {
  background: var(--bg-hover);
}
.tree-l1.active,
.tree-l2.active {
  background: var(--bg-active);
  color: var(--text-primary);
  font-weight: 500;
}
.tree-l1.active::before,
.tree-l2.active::before {
  content: "";
  position: absolute;
  left: 6px;
  top: 7px;
  width: 3px;
  height: 16px;
  border-radius: 2px;
  background: var(--accent);
}

.tree-add-btn {
  width: 22px;
  height: 22px;
  border-radius: 4px;
  border: 1px solid var(--border-transparent);
  background: var(--surface-transparent);
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  flex-shrink: 0;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.tree-add-btn:hover:not(:disabled) {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}
.tree-add-btn:disabled {
  opacity: 0.5;
  cursor: default;
}

.tree-empty-add {
  height: 29px;
  margin: 2px 8px 4px 36px;
  padding: 0 10px;
  border-radius: 5px;
  border: 1px dashed var(--border-strong);
  background: var(--surface-transparent);
  color: var(--text-muted);
  font-size: 11.5px;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  transition: background-color 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}
.tree-empty-add:hover:not(:disabled) {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}
.tree-empty-add:disabled {
  opacity: 0.5;
  cursor: default;
}
.tree-empty-add-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.tree-filter-wrap {
  padding: 2px 8px 4px 36px;
}
.tree-filter-input {
  width: 100%;
  height: 26px;
  border-radius: 4px;
  background: var(--bg-input);
  border: 1px solid var(--border-subtle);
  padding: 0 8px;
  color: var(--text-primary);
  font-size: 11.5px;
  outline: none;
}
.tree-filter-input:focus {
  border-color: var(--accent);
}

.tree-l2 {
  height: 31px;
  border-radius: 5px;
  display: flex;
  align-items: center;
  padding: 0 8px 0 38px;
  gap: 8px;
  font-size: 12.5px;
  color: var(--text-secondary);
  position: relative;
  cursor: pointer;
  flex-shrink: 0;
  content-visibility: auto;
  contain-intrinsic-size: auto 31px;
  transition: background 0.12s ease;
}

.tree-remove-btn {
  height: 20px;
  padding: 0 6px;
  border-radius: 4px;
  border: 1px solid var(--border-transparent);
  background: var(--surface-transparent);
  color: var(--text-muted);
  font-size: 10.5px;
  cursor: pointer;
  flex-shrink: 0;
  opacity: 0;
  transition: opacity 0.12s ease, background-color 0.12s ease, border-color 0.12s ease, color 0.12s ease;
}
.tree-l2:hover .tree-remove-btn,
.tree-l2:focus-within .tree-remove-btn {
  opacity: 1;
}
.tree-remove-btn:hover:not(:disabled) {
  background: var(--status-danger-bg);
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}
.tree-remove-btn:disabled {
  opacity: 0.45;
  cursor: default;
}

.tree-text {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
  flex: 1;
}
.folder-cnt {
  font-size: 10.5px;
  color: var(--text-muted);
  flex-shrink: 0;
}
</style>
