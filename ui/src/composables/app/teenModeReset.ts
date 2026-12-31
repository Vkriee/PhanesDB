// @role: 青少年模式开启时的原地无缝重置与内存缓存清空（保留设置弹窗）
import type { Ref } from 'vue'
import { api } from '../../api'
import type { ActiveViewType, AppSettings, GalleryViewCache } from '../../types'
import { resetFolderClusterGallerySession } from '../spatial/useFolderClusterGallery'
import { getSharedSpatialThumbPool } from '../spatial/spatialThumbTransport'
import { clearArtistFolderCache } from '../useArtistBatchedLoader'
import { clearWorkFolderCache, invalidateSeriesCache } from '../useWorkFolderLoader'
import { clearWorksStreamCache } from '../useWorksStreamLoader'
import { runWithMediaClearGuard } from './mediaClearSignal'

export interface TeenModeResetContext {
  settings: Ref<AppSettings>
  galleryCache: Ref<GalleryViewCache | null>
  refreshTick: Ref<number>
  isSecondaryWindow: boolean
  isDisposed: () => boolean
  setResetting: (active: boolean) => void
  forceReturnHomeForTeenMode?: (homeView: ActiveViewType) => void
  refreshOverview: (bumpTick?: boolean, forceBump?: boolean) => Promise<void>
  onRegisterTimer?: (timer: ReturnType<typeof setTimeout> | null) => void
}

export function clearAllClientMediaCaches(galleryCache: Ref<GalleryViewCache | null>): void {
  runWithMediaClearGuard(() => {
    clearWorksStreamCache()
    clearArtistFolderCache()
    clearWorkFolderCache()
    invalidateSeriesCache()
    resetFolderClusterGallerySession()
    galleryCache.value = null
    getSharedSpatialThumbPool().clear()
  })
}

export async function runTeenModeHomeReset(ctx: TeenModeResetContext): Promise<void> {
  const {
    settings,
    galleryCache,
    refreshTick,
    isSecondaryWindow,
    isDisposed,
    setResetting,
    forceReturnHomeForTeenMode,
    refreshOverview,
    onRegisterTimer,
  } = ctx
  setResetting(true)
  try {
    clearAllClientMediaCaches(galleryCache)
    const homeView: ActiveViewType =
      settings.value.preferences.ui_layout === 'spatial' ? 'favorites' : 'gallery'
    const ui = settings.value.ui_state
    const homeUiState = { ...ui, active_view: homeView, active_creator_id: null, active_creator_source: '',
      active_work_id: null, active_work_source: '', active_hunter_session_id: null }
    Object.assign(ui, { active_creator_id: null, active_creator_source: '', active_work_id: null,
      active_work_source: '', active_hunter_session_id: null })
    forceReturnHomeForTeenMode?.(homeView)
    if (!isSecondaryWindow) {
      // 异步持久化首页视图状态，不阻塞主页立即重新随机拉取全年龄内容
      void api.saveSettings({ ui_state: homeUiState }).catch(() => {})
    }
    if (isDisposed()) return
    refreshTick.value += 1
    await refreshOverview(false, false)
  } finally {
    onRegisterTimer?.(null)
    setResetting(false)
  }
}
