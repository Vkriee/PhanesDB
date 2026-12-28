import { inject, provide, type InjectionKey } from 'vue'
import type { WorkItem } from '../types'

/**
 * 文件夹级作品能力提示（用于右键菜单首帧无闪烁加速；最终权威来源仍以 WorkDetail 后端返回为准）
 */
export interface FolderCapabilities {
  isLikesFolder: boolean
  canMoveFavorite?: boolean
  supportsOnlineUnfavorite: boolean
  supportsMoveFavorite: boolean
}

/**
 * 高频跨视图作品动作总线（由 App.vue 统一 provide，供菜单/网格/头部/视图直接消费）
 */
export interface WorkActionBus {
  toggleFavorite: (item: WorkItem) => Promise<void>
  deleteWorks: (
    targetsOrIds: number[] | Array<{ id: number; source: string; series_id?: number }>,
    defaultSource?: string,
  ) => void
  deleteSingleWork: (item: WorkItem) => void
  blacklistWorks: (ids: number[], source: string, seriesIds?: number[]) => void
  blacklistSingleWork: (item: WorkItem) => void
  batchOnlineUnfavorite: (ids: number[], source: string, seriesIds?: number[]) => void
  onlineUnfavoriteSingle: (item: WorkItem) => void
  restoreTrashItems: (items: Array<{ id: number; source: string }>) => Promise<boolean>
  moveFavoriteWorks: (
    ids: number[],
    source: string,
    currentCreatorId?: number | null,
    seriesIds?: number[],
  ) => Promise<void>
  moveFavoriteSingle: (item: WorkItem, currentCreatorId?: number | null) => void
  notify: (message: string) => void
}

export const WORK_ACTION_BUS_KEY: InjectionKey<WorkActionBus> = Symbol('PhanesDBWorkActionBus')

const NOOP_WORK_ACTION_BUS: WorkActionBus = {
  toggleFavorite: async () => {
    console.warn('[WorkActionBus] toggleFavorite called without provider')
  },
  deleteWorks: () => {
    console.warn('[WorkActionBus] deleteWorks called without provider')
  },
  deleteSingleWork: () => {
    console.warn('[WorkActionBus] deleteSingleWork called without provider')
  },
  blacklistWorks: () => {
    console.warn('[WorkActionBus] blacklistWorks called without provider')
  },
  blacklistSingleWork: () => {
    console.warn('[WorkActionBus] blacklistSingleWork called without provider')
  },
  batchOnlineUnfavorite: () => {
    console.warn('[WorkActionBus] batchOnlineUnfavorite called without provider')
  },
  onlineUnfavoriteSingle: () => {
    console.warn('[WorkActionBus] onlineUnfavoriteSingle called without provider')
  },
  restoreTrashItems: async () => {
    console.warn('[WorkActionBus] restoreTrashItems called without provider')
    return false
  },
  moveFavoriteWorks: async () => {
    console.warn('[WorkActionBus] moveFavoriteWorks called without provider')
  },
  moveFavoriteSingle: () => {
    console.warn('[WorkActionBus] moveFavoriteSingle called without provider')
  },
  notify: () => {
    console.warn('[WorkActionBus] notify called without provider')
  },
}

export function provideWorkActionBus(bus: WorkActionBus): void {
  provide(WORK_ACTION_BUS_KEY, bus)
}

export function useWorkActionBus(): WorkActionBus {
  return inject(WORK_ACTION_BUS_KEY, NOOP_WORK_ACTION_BUS)
}
