// @role: 作品在线状态（如取消收藏）跨窗口 WS 实时同步信号
import { ref } from 'vue'

export interface WorkOnlinePatchEvent {
  id: number
  source: string
  workId: string
  extraMetadata: Record<string, unknown>
  seq: number
}

const lastWorkOnlinePatch = ref<WorkOnlinePatchEvent | null>(null)
let workOnlinePatchSeq = 0

export function handleWorkOnlineUpdatedEvent(data: Record<string, any> | undefined): void {
  if (!data) return
  const id = Number(data.id)
  if (!Number.isInteger(id) || id <= 0) return
  const extra = data.extra_metadata
  if (typeof extra !== 'object' || extra === null || Array.isArray(extra)) return
  const source = typeof data.source === 'string' ? data.source : ''
  const workId = typeof data.work_id === 'string' || typeof data.work_id === 'number' ? String(data.work_id) : ''
  workOnlinePatchSeq += 1
  lastWorkOnlinePatch.value = {
    id,
    source,
    workId,
    extraMetadata: { ...extra },
    seq: workOnlinePatchSeq,
  }
}

export function useWorkOnlineSync() {
  return { lastWorkOnlinePatch }
}
