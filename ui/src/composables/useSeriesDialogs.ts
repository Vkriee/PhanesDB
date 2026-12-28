// @role: 多话系列手动管理对话框状态（合并 / 加入已有 / 重命名 / 解散），由 SeriesActionDialogs 统一渲染
import { ref } from 'vue'

export type SeriesDialogRequest =
  | { kind: 'merge'; source: string; creatorId: number; workIds: number[] }
  | { kind: 'add'; source: string; creatorId: number; workIds: number[] }
  | { kind: 'rename'; source: string; creatorId: number; seriesId: number; title: string }
  | { kind: 'dissolve'; source: string; creatorId: number; seriesId: number; title: string }

export const seriesDialogRequest = ref<SeriesDialogRequest | null>(null)

export function openSeriesDialog(req: SeriesDialogRequest) {
  seriesDialogRequest.value = req
}

export function closeSeriesDialog() {
  seriesDialogRequest.value = null
}
