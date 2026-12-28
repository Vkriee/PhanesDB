// @role: 轻量级增量入库事件总线：承载 WS `library_delta` 低延迟直派，避免阻塞在全库 overview 防抖链路。
export interface LibraryDeltaPayload {
  source: string
  creator_ids: number[]
  work_ids: number[]
  file_saved_work_ids: number[]
  ts?: number
}

export type LibraryDeltaHandler = (payload: LibraryDeltaPayload) => void

const handlers = new Set<LibraryDeltaHandler>()

export function emitLibraryDelta(payload: LibraryDeltaPayload): void {
  if (!payload || typeof payload.source !== 'string' || !payload.source.trim()) return
  const normalized: LibraryDeltaPayload = {
    source: payload.source.trim().toLowerCase(),
    creator_ids: Array.isArray(payload.creator_ids) ? payload.creator_ids : [],
    work_ids: Array.isArray(payload.work_ids) ? payload.work_ids : [],
    file_saved_work_ids: Array.isArray(payload.file_saved_work_ids) ? payload.file_saved_work_ids : [],
    ts: typeof payload.ts === 'number' ? payload.ts : undefined,
  }
  for (const handler of Array.from(handlers)) {
    try {
      handler(normalized)
    } catch {
      // 单个订阅者异常不得阻断其他视图的增量刷新
    }
  }
}

export function subscribeLibraryDelta(handler: LibraryDeltaHandler): () => void {
  handlers.add(handler)
  return () => {
    handlers.delete(handler)
  }
}
