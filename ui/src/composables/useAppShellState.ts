import { computed, ref, type Ref } from 'vue'
import { api } from '../api'
import { DEFAULT_ACCENT_HEX } from '../theme'
import { ALL_CONTENT_FILTER_RATINGS, normalizeContentFilterRatings,
  type ContentFilterRating } from './useWorksStreamLoader'
import { buildSearchScrollKey, type SearchResultTab } from './search/searchResultTabs'
import { normalizeClusterGallerySortBy, type SpatialGalleryPrefsPatch } from './spatial/folderClusterGalleryHelpers'
import { DEFAULT_HOME_FAVORITES_EDGE_SPAN, DEFAULT_HOME_FAVORITES_OPACITY } from './spatial/wallpaperPrefs'
import type {
  ActiveViewType,
  AppSettings,
  CacheStats,
  LongVideoPreferences,
  PluginItem,
  SummaryCounts,
  WallpaperPreferences,
} from '../types'

export const DEFAULT_LONG_VIDEO_PREFS: LongVideoPreferences = {
  volume: 0.85,
  muted: false,
  playback_rate: 1.0,
  loop: false,
  danmaku_enabled: true,
  danmaku_opacity: 0.85,
  danmaku_font_size: 22,
  danmaku_area: 0.5,
  danmaku_speed: 1.0,
  danmaku_block_top: false,
  danmaku_block_bottom: false,
  danmaku_block_scroll: false,
  danmaku_block_color: false,
  subtitle_enabled: true,
  subtitle_preferred_lan: 'zh-CN',
  edge_nav_enabled: false,
}

const DEFAULT_WALLPAPER_PREFS: WallpaperPreferences = { enabled: true, mode: 'aurora', media_path: '',
  media_kind: 'image', dim_opacity: 0.45, blur_px: 0, playback_rate: 1.0, muted: true, pause_when_hidden: true,
  home_favorites_opacity: DEFAULT_HOME_FAVORITES_OPACITY, home_favorites_edges: [],
  home_favorites_edge_span: DEFAULT_HOME_FAVORITES_EDGE_SPAN }

const CONTINUOUS_WALLPAPER_KEYS = new Set(['dim_opacity', 'blur_px', 'playback_rate', 'home_favorites_opacity',
  'home_favorites_edge_span'])

export function sortPluginsBySavedOrder(list: PluginItem[], savedOrder?: string[]): PluginItem[] {
  if (!Array.isArray(savedOrder) || savedOrder.length === 0) return list
  const byId = new Map<string, PluginItem>()
  for (const p of list) byId.set(p.id, p)
  const sorted: PluginItem[] = []
  const seen = new Set<string>()
  for (const pid of savedOrder) {
    const item = byId.get(pid)
    if (item && !seen.has(pid)) {
      sorted.push(item)
      seen.add(pid)
    }
  }
  for (const p of list) {
    if (!seen.has(p.id)) sorted.push(p)
  }
  return sorted
}

export function createDefaultSummary(): SummaryCounts {
  return { creator_count: 0, work_count: 0, media_count: 0, photo_count: 0, video_count: 0, total_bytes: 0,
    favorite_count: 0, trash_count: 0, tag_count: 0, db_path: '', db_size_bytes: 0, db_size_mb: 0, databases: [] }
}

export function createDefaultCacheStats(): CacheStats {
  return { thumbs_dir: '', avatars_dir: '', file_count: 0, size_bytes: 0, size_mb: 0 }
}

export function createDefaultSettings(): AppSettings {
  return {
    preferences: { theme: 'dark', ui_layout: 'spatial', mind_map_scrim_opacity: 0.72, folder_cluster_zoom: 1.0,
      folder_cluster_wide_canvas: false,
      wallpaper: { ...DEFAULT_WALLPAPER_PREFS }, long_video: { ...DEFAULT_LONG_VIDEO_PREFS },
      bg_opacity: 1.0, transparency_mode: 'clear',
      accent_color: DEFAULT_ACCENT_HEX, enable_animations_and_tooltips: true, restore_last_session: true,
      detail_strip_mode: false, hide_search_dock_model_switcher: false, teen_mode: false,
      content_filter_ratings: [...ALL_CONTENT_FILTER_RATINGS], justified_target_row_height: 247, auto_start: false,
      silent_start: false, font_scale: 1.0, info_visibility: 'detailed', cats_plugin_order: [] },
    plugins_global: {
      hidden_plugins: [],
      paths: { library_root: '' },
      chrome: { chrome_debug_addr: '127.0.0.1:9222', chrome_profile: '', stub_browser_images: true,
        block_browser_videos: true },
      network: { concurrency_per_host: 6, connect_timeout: 10.0, read_timeout: 30.0, retry_times: 3,
        use_system_proxy: true, proxy: null },
      llm: { api_base: 'https://api.openai.com/v1', api_key: '', model: 'gpt-4o-mini', timeout_sec: 45,
        reasoning_effort: 'low', use_system_proxy: true, proxy: null },
      nl_search: { api_base: '', api_key: '', model: '', timeout_sec: null, reasoning_effort: '',
        use_system_proxy: null, proxy: null, extra_body: '' },
    },
    storage: { db_path: '', thumbs_dir: '', avatars_dir: '' },
    ui_state: { active_view: 'gallery', active_plugin_id: 'twitter', active_creator_id: null,
      active_creator_source: 'twitter', active_work_id: null, active_work_source: '', work_folder_sort_by: 'page_asc',
      active_hunter_session_id: null, sidebar_collapsed: false, sidebar_width: 256, cats_expanded: true,
      hunter_expanded: true, artists_expanded: true, expanded_artist_sources: ['twitter'], expanded_artist_groups: [],
      gallery_source: '', gallery_sort_by: 'works_desc', favorites_sort_by: 'published_desc',
      favorites_media_type: 'all', artist_sort_by: 'published_desc', artist_media_type: 'all',
      search_sort_by: 'published_desc', search_media_type: 'all', sort_by: 'published_desc', filter_media_type: 'all',
      window: { x: null, y: null, width: 1520, height: 960, maximized: false } },
  }
}

interface UseAppShellStateDeps {
  settings: Ref<AppSettings>
  isSecondaryWindow: boolean
  previousNonSettingsView: Ref<ActiveViewType>
  committedSearch: Ref<string>
  committedSearchAuthor: Ref<string>
  onBeforeEnableTeenMode?: () => void
  onEnableTeenModeFailed?: () => void
}

export interface ToastAction {
  label: string
  onClick: () => void
}

export function useAppShellState(deps: UseAppShellStateDeps) {
  const {
    settings,
    isSecondaryWindow,
    previousNonSettingsView,
    committedSearch,
    committedSearchAuthor,
    onBeforeEnableTeenMode,
    onEnableTeenModeFailed,
  } = deps

  const toastMessage = ref('')
  const toastAction = ref<ToastAction | null>(null)
  const scrollPositions = ref<Record<string, number>>({})

  let toastTimer: ReturnType<typeof setTimeout> | null = null
  let saveStateTimer: ReturnType<typeof setTimeout> | null = null
  let savePrefTimer: ReturnType<typeof setTimeout> | null = null
  let pendingPrefPatch: Partial<AppSettings['preferences']> = {}

  const ui = computed(() => settings.value.ui_state)
  const prefs = computed(() => settings.value.preferences)
  const pluginsGlobal = computed(() => {
    if (!settings.value.plugins_global) {
      settings.value.plugins_global = createDefaultSettings().plugins_global
    }
    return settings.value.plugins_global
  })

  function artistScrollKey(): string {
    return `artist:${ui.value.active_creator_source || ''}:${ui.value.active_creator_id || 0}`
  }

  function workFolderScrollKey(seriesId?: number | null): string {
    const base = `work_folder:${ui.value.active_work_source || ''}:${ui.value.active_work_id || 0}`
    return seriesId && seriesId > 0 ? `${base}:s${seriesId}` : base
  }

  function streamScrollKey(searchTab?: SearchResultTab): string {
    if (ui.value.active_view === 'favorites') return 'favorites'
    return buildSearchScrollKey(searchTab, committedSearchAuthor.value || committedSearch.value)
  }

  function saveScrollPos(key: string, top: number) {
    scrollPositions.value[key] = top
  }

  function showToast(msg: string, action?: ToastAction) {
    toastMessage.value = msg
    toastAction.value = action ?? null
    if (toastTimer) clearTimeout(toastTimer)
    toastTimer = setTimeout(() => {
      toastMessage.value = ''
      toastAction.value = null
    }, action ? 4800 : 2800)
  }

  function clearToast() {
    toastMessage.value = ''
    toastAction.value = null
    if (toastTimer) {
      clearTimeout(toastTimer)
      toastTimer = null
    }
  }

  function schedulePersistUiState() {
    if (isSecondaryWindow) return
    if (saveStateTimer) clearTimeout(saveStateTimer)
    saveStateTimer = setTimeout(() => {
      const toSave = { ...settings.value.ui_state }
      if (toSave.active_view === 'search' || toSave.active_view === 'ai_failed' || toSave.active_view === 'favorites_folder') {
        toSave.active_view = previousNonSettingsView.value || 'gallery'
      }
      api.saveSettings({ ui_state: toSave }).catch(() => {})
    }, 240)
  }

  // 当前活跃流页面（搜索 vs 收藏夹/其他流视图）各自独立保存排序与媒体筛选
  const currentStreamSortBy = computed(() => {
    if (ui.value.active_view !== 'search') {
      return ui.value.favorites_sort_by || 'published_desc'
    }
    return ui.value.search_sort_by || 'published_desc'
  })

  const currentStreamMediaType = computed<'all' | 'image' | 'video'>(() =>
    ui.value.active_view !== 'search'
      ? ui.value.favorites_media_type || 'all'
      : ui.value.search_media_type || 'all',
  )

  function onUpdateStreamSortBy(val: string) {
    if (ui.value.active_view !== 'search') {
      ui.value.favorites_sort_by = val
      schedulePersistUiState()
    } else {
      ui.value.search_sort_by = val
      schedulePersistUiState()
    }
  }

  function onUpdateStreamMediaType(val: 'all' | 'image' | 'video') {
    if (ui.value.active_view !== 'search') {
      ui.value.favorites_media_type = val
    } else {
      ui.value.search_media_type = val
    }
    schedulePersistUiState()
  }

  function onUpdateGalleryPrefs(patch: SpatialGalleryPrefsPatch) {
    let changed = false
    if (patch.source !== undefined) {
      const nextSource = String(patch.source || '').trim().toLowerCase()
      if ((ui.value.gallery_source || '') !== nextSource) {
        ui.value.gallery_source = nextSource
        changed = true
      }
    }
    if (patch.sortBy !== undefined) {
      const nextSort = normalizeClusterGallerySortBy(patch.sortBy)
      if (ui.value.gallery_sort_by !== nextSort) {
        ui.value.gallery_sort_by = nextSort
        changed = true
      }
    }
    if (changed) schedulePersistUiState()
  }

  function onToggleSidebarCollapse() {
    settings.value.ui_state.sidebar_collapsed = !settings.value.ui_state.sidebar_collapsed
    schedulePersistUiState()
  }

  function onUpdateSidebarWidth(w: number) {
    settings.value.ui_state.sidebar_width = w
    schedulePersistUiState()
  }

  function onToggleCats() {
    settings.value.ui_state.cats_expanded = !settings.value.ui_state.cats_expanded
    schedulePersistUiState()
  }

  function onToggleHunter() {
    settings.value.ui_state.hunter_expanded = settings.value.ui_state.hunter_expanded === false
    schedulePersistUiState()
  }

  function onToggleArtists() {
    settings.value.ui_state.artists_expanded = !settings.value.ui_state.artists_expanded
    schedulePersistUiState()
  }

  function onToggleSource(src: string) {
    const arr = settings.value.ui_state.expanded_artist_sources
    const idx = arr.indexOf(src)
    if (idx >= 0) arr.splice(idx, 1)
    else arr.push(src)
    schedulePersistUiState()
  }

  async function onUpdatePref(key: keyof AppSettings['preferences'], value: any) {
    if (key === 'teen_mode' || key === 'content_filter_ratings') {
      const currentPrefs = settings.value.preferences
      const currentTeen = Boolean(currentPrefs.teen_mode)
      const currentRatings = normalizeContentFilterRatings(currentPrefs.content_filter_ratings)
      const isOnlyAllAges = (list: ContentFilterRating[]) =>
        list.length === 1 && list[0] === 'all_ages'

      let nextPrefsPatch: Partial<AppSettings['preferences']>

      const isEnablingTeenMode = key === 'teen_mode' && Boolean(value) && !currentTeen
      if (key === 'teen_mode') {
        const enable = Boolean(value)
        if (enable) {
          if (isEnablingTeenMode) onBeforeEnableTeenMode?.()
          nextPrefsPatch = { ...currentPrefs, ...pendingPrefPatch, teen_mode: true,
            content_filter_ratings: ['all_ages'] }
        } else {
          // 关闭青少年模式时保持当前允许展示分级不变；仅在当前数组为空或非法时兜底为 ['all_ages']
          const kept: ContentFilterRating[] =
            Array.isArray(currentPrefs.content_filter_ratings) && currentRatings.length > 0
              ? [...currentRatings]
              : ['all_ages']
          nextPrefsPatch = { ...currentPrefs, ...pendingPrefPatch, teen_mode: false, content_filter_ratings: kept }
        }
      } else {
        const nextRatings = normalizeContentFilterRatings(value)
        if (nextRatings.length === 0) return
        if (currentTeen && !isOnlyAllAges(nextRatings)) {
          nextPrefsPatch = { ...currentPrefs, ...pendingPrefPatch, teen_mode: false,
            content_filter_ratings: nextRatings }
        } else {
          nextPrefsPatch = { ...currentPrefs, ...pendingPrefPatch, content_filter_ratings: nextRatings }
        }
      }

      if (savePrefTimer) {
        clearTimeout(savePrefTimer)
        savePrefTimer = null
        pendingPrefPatch = {}
      }

      try {
        const updated = await api.saveSettings({ preferences: nextPrefsPatch })
        if (updated?.preferences) {
          settings.value.preferences = { ...settings.value.preferences, ...updated.preferences }
        }
      } catch (err: any) {
        if (isEnablingTeenMode) onEnableTeenModeFailed?.()
        showToast(key === 'teen_mode' ? `切换青少年模式失败: ${err?.message || err}` : `更新内容过滤设置失败: ${err?.message || err}`)
      }
      return
    }

    const prevValue = (settings.value.preferences as any)[key]
    ;(settings.value.preferences as any)[key] = value
    if (key === 'bg_opacity' || key === 'accent_color' || key === 'mind_map_scrim_opacity' || key === 'folder_cluster_zoom') {
      pendingPrefPatch = { ...pendingPrefPatch, [key]: value }
      if (savePrefTimer) clearTimeout(savePrefTimer)
      savePrefTimer = setTimeout(() => {
        const patch = { ...pendingPrefPatch }
        pendingPrefPatch = {}
        savePrefTimer = null
        api.saveSettings({ preferences: patch }).catch(() => {})
      }, 180)
      return
    }
    try {
      const updated = await api.saveSettings({ preferences: { [key]: value } })
      if (updated?.preferences) {
        Object.assign(settings.value.preferences, updated.preferences)
      }
      if (key === 'auto_start' && Boolean(settings.value.preferences.auto_start) !== Boolean(value)) {
        showToast(value ? '开启开机自启动失败：无法写入或启用 Windows 启动项，请检查安全软件或系统启动项权限' : '关闭开机自启动失败：无法移除 Windows 启动项')
      }
    } catch (err: any) {
      ;(settings.value.preferences as any)[key] = prevValue
      if (key === 'auto_start') {
        showToast(`同步开机自启动设置失败: ${err?.message || err}`)
      }
    }
  }

  async function onUpdateWallpaper(patch: Partial<WallpaperPreferences>) {
    const prevWallpaper: WallpaperPreferences = settings.value.preferences.wallpaper
      ? { ...settings.value.preferences.wallpaper }
      : { ...DEFAULT_WALLPAPER_PREFS }
    const nextWallpaper: WallpaperPreferences = { ...DEFAULT_WALLPAPER_PREFS, ...prevWallpaper, ...patch }
    settings.value.preferences.wallpaper = nextWallpaper
    const patchKeys = Object.keys(patch)
    if (patchKeys.length === 0) return
    const isContinuous = patchKeys.every((k) => CONTINUOUS_WALLPAPER_KEYS.has(k))
    if (isContinuous) {
      pendingPrefPatch = { ...pendingPrefPatch, wallpaper: nextWallpaper }
      if (savePrefTimer) clearTimeout(savePrefTimer)
      savePrefTimer = setTimeout(() => {
        const p = { ...pendingPrefPatch }
        pendingPrefPatch = {}
        savePrefTimer = null
        api.saveSettings({ preferences: p }).catch(() => {})
      }, 180)
      return
    }
    let payload: Partial<AppSettings['preferences']> = { wallpaper: nextWallpaper }
    if (savePrefTimer) {
      clearTimeout(savePrefTimer)
      savePrefTimer = null
      payload = { ...pendingPrefPatch, wallpaper: nextWallpaper }
      pendingPrefPatch = {}
    }
    try {
      const updated = await api.saveSettings({ preferences: payload })
      if (updated?.preferences) {
        Object.assign(settings.value.preferences, updated.preferences)
      }
    } catch (err: any) {
      settings.value.preferences.wallpaper = prevWallpaper
      showToast(`保存壁纸设置失败: ${err?.message || err}`)
    }
  }

  function onUpdateLongVideoPref(patch: Partial<LongVideoPreferences>) {
    const prev: LongVideoPreferences = settings.value.preferences.long_video
      ? { ...DEFAULT_LONG_VIDEO_PREFS, ...settings.value.preferences.long_video }
      : { ...DEFAULT_LONG_VIDEO_PREFS }
    const next: LongVideoPreferences = { ...prev, ...patch }
    settings.value.preferences.long_video = next
    if (Object.keys(patch).length === 0) return
    pendingPrefPatch = { ...pendingPrefPatch, long_video: next }
    if (savePrefTimer) clearTimeout(savePrefTimer)
    savePrefTimer = setTimeout(() => {
      const p = { ...pendingPrefPatch }
      pendingPrefPatch = {}
      savePrefTimer = null
      api.saveSettings({ preferences: p }).catch(() => {})
    }, 180)
  }

  async function onResetSettings() {
    try {
      const res = await api.resetSettings()
      if (res?.settings) {
        const next = res.settings
        // Spatial 重置后回到 favorites 主舞台，Classic 重置后保持停留在设置页
        next.ui_state.active_view =
          next.preferences.ui_layout === 'spatial' ? 'favorites' : 'settings'
        settings.value = next
      }
      showToast('已将所有界面配置项恢复为默认值')
    } catch (err: any) {
      showToast(`重置配置失败: ${err?.message || err}`)
    }
  }

  async function onUpdateRowHeight(h: number) {
    settings.value.preferences.justified_target_row_height = h
    await api.saveSettings({ preferences: { justified_target_row_height: h } })
  }

  async function onUpdatePluginsGlobal(patch: Record<string, any>) {
    const updated = await api.saveSettings({ plugins_global: patch })
    if (updated?.plugins_global) {
      settings.value.plugins_global = updated.plugins_global
    }
  }

  function onReorderCatsPlugins(order: string[]) {
    const cleanVisible = Array.from(new Set(order.map((id) => id.trim()).filter(Boolean)))
    const prevOrder = settings.value.preferences.cats_plugin_order || []
    const hidden = new Set(pluginsGlobal.value.hidden_plugins || [])
    const preservedHidden = prevOrder.filter((id) => hidden.has(id) && !cleanVisible.includes(id))
    const merged = [...cleanVisible, ...preservedHidden]
    void onUpdatePref('cats_plugin_order', merged)
  }

  function cleanupShellTimers() {
    if (toastTimer) clearTimeout(toastTimer)
    if (saveStateTimer) clearTimeout(saveStateTimer)
    if (savePrefTimer) clearTimeout(savePrefTimer)
  }

  return { ui, prefs, pluginsGlobal, toastMessage, toastAction, clearToast, scrollPositions, artistScrollKey,
    workFolderScrollKey, streamScrollKey, saveScrollPos, showToast, schedulePersistUiState, currentStreamSortBy,
    currentStreamMediaType, onUpdateStreamSortBy, onUpdateStreamMediaType, onUpdateGalleryPrefs,
    onToggleSidebarCollapse, onUpdateSidebarWidth, onToggleCats, onToggleHunter, onToggleArtists, onToggleSource,
    onUpdatePref, onUpdateWallpaper, onUpdateLongVideoPref, onUpdatePluginsGlobal, onResetSettings, onUpdateRowHeight, onReorderCatsPlugins,
    cleanupShellTimers }
}
