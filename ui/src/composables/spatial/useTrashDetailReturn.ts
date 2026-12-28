// @role: 沉浸空间回收站暂存/恢复 DetailContext 纯状态机及跨库失效广播总线
import type { DetailContext, WorkItem } from '../../types'

export interface TrashDetailInvalidationItem {
  id: number
  source: string
}

export type TrashDetailInvalidationEvent =
  | { kind: 'works'; items: TrashDetailInvalidationItem[] }
  | { kind: 'creator'; creatorId: number; source: string }

interface SuspendedSnapshot {
  context: DetailContext
  preferSavedStripProgress: boolean
}

function normalizeSource(raw: unknown): string {
  return String(raw || '').trim().toLowerCase()
}

function makeWorkKey(source: string, id: number): string {
  return `${source}:${id}`
}

function cloneContext(ctx: DetailContext, preferSavedStripProgress: boolean): DetailContext {
  const { preferSavedStripProgress: _prev, ...rest } = ctx
  const cloned: DetailContext = {
    ...rest,
    items: ctx.items.slice(),
  }
  if (preferSavedStripProgress) {
    cloned.preferSavedStripProgress = true
  }
  return cloned
}

export function createTrashDetailReturnController() {
  let suspended: SuspendedSnapshot | null = null
  let reopenTrashAfterDetail = false
  let suspendedDroppedByInvalidation = false

  function pruneItems(shouldDrop: (item: WorkItem) => boolean): void {
    if (!suspended) return
    const items = suspended.context.items
    const prevIdx = Math.max(0, Math.min(suspended.context.currentIndex, Math.max(0, items.length - 1)))
    const nextItems: WorkItem[] = []
    let removedBefore = 0
    let removedCurrent = false

    for (let i = 0; i < items.length; i++) {
      const it = items[i]
      if (shouldDrop(it)) {
        if (i < prevIdx) removedBefore += 1
        else if (i === prevIdx) removedCurrent = true
        continue
      }
      nextItems.push(it)
    }

    if (nextItems.length === items.length) return
    if (removedCurrent || nextItems.length === 0) {
      suspended = null
      suspendedDroppedByInvalidation = true
      return
    }
    const nextIdx = Math.max(0, Math.min(prevIdx - removedBefore, nextItems.length - 1))
    suspended = {
      ...suspended,
      context: {
        ...suspended.context,
        items: nextItems,
        currentIndex: nextIdx,
        initialMediaIndex: suspended.context.initialMediaIndex,
      },
    }
  }

  return {
    hasSuspended: (): boolean => suspended !== null,
    wasSuspendedInvalidated: (): boolean => suspendedDroppedByInvalidation,
    isReopenTrashAfterDetail: (): boolean => reopenTrashAfterDetail,
    setReopenTrashAfterDetail: (next: boolean): void => {
      reopenTrashAfterDetail = Boolean(next)
    },
    suspendForTrash: (ctx: DetailContext, isStripActive: boolean): void => {
      suspendedDroppedByInvalidation = false
      if (!ctx || !Array.isArray(ctx.items) || ctx.items.length === 0) {
        suspended = null
        return
      }
      const keepStrip = Boolean(isStripActive)
      suspended = {
        context: cloneContext(ctx, keepStrip),
        preferSavedStripProgress: keepStrip,
      }
    },
    recordInvalidatedWorks: (items: ReadonlyArray<TrashDetailInvalidationItem>): void => {
      if (!suspended || !Array.isArray(items) || items.length === 0) return
      const keys = new Set<string>()
      for (const entry of items) {
        const id = Number(entry?.id || 0)
        const src = normalizeSource(entry?.source)
        if (id > 0 && src) keys.add(makeWorkKey(src, id))
      }
      if (keys.size === 0) return
      pruneItems((it) => {
        const src = normalizeSource(it.source)
        return Boolean(src) && keys.has(makeWorkKey(src, it.id))
      })
    },
    recordInvalidatedCreator: (creatorId: number, source: string): void => {
      const cid = Number(creatorId || 0)
      const src = normalizeSource(source)
      if (!suspended || cid <= 0 || !src) return
      pruneItems((it) => normalizeSource(it.source) === src && it.creator_id === cid)
    },
    consumeRestorableDetail: (): DetailContext | null => {
      suspendedDroppedByInvalidation = false
      if (!suspended) return null
      const saved = suspended
      suspended = null
      if (saved.context.items.length === 0) return null
      const clampedIdx = Math.max(0, Math.min(saved.context.currentIndex, saved.context.items.length - 1))
      const next = cloneContext(saved.context, saved.preferSavedStripProgress)
      next.currentIndex = clampedIdx
      return next
    },
    clearSuspended: (): boolean => {
      const hadState = suspended !== null || suspendedDroppedByInvalidation
      suspended = null
      suspendedDroppedByInvalidation = false
      return hadState
    },
  }
}

type InvalidationHandler = (ev: TrashDetailInvalidationEvent) => void

const invalidationHandlers = new Set<InvalidationHandler>()

export function onTrashDetailInvalidation(handler: InvalidationHandler): () => void {
  invalidationHandlers.add(handler)
  return () => {
    invalidationHandlers.delete(handler)
  }
}

export function emitTrashDetailInvalidation(ev: TrashDetailInvalidationEvent): void {
  for (const handler of Array.from(invalidationHandlers)) {
    try {
      handler(ev)
    } catch {
      // 单个订阅者异常不得阻断其他回收站状态同步
    }
  }
}

export function dispatchRealtimeTrashDetailInvalidation(
  msgType: string,
  data: Record<string, unknown> | null | undefined,
): void {
  if (!data) return
  if (msgType === 'work_deleted') {
    const id = Number(data.id || 0)
    const source = normalizeSource(data.source)
    if (id > 0 && source) {
      emitTrashDetailInvalidation({ kind: 'works', items: [{ id, source }] })
    }
    return
  }
  if (msgType !== 'trash_updated') return
  const action = String(data.action || '')
  if (action === 'purged') {
    const rawItems = Array.isArray(data.purged_items) ? data.purged_items : []
    const items: TrashDetailInvalidationItem[] = []
    for (const entry of rawItems) {
      if (!entry || typeof entry !== 'object') continue
      const rec = entry as Record<string, unknown>
      const id = Number(rec.id || 0)
      const source = normalizeSource(rec.source)
      if (id > 0 && source) items.push({ id, source })
    }
    if (items.length > 0) emitTrashDetailInvalidation({ kind: 'works', items })
    return
  }
  if (action === 'folder_trashed' || action === 'folder_purged') {
    const folder = data.folder && typeof data.folder === 'object'
      ? (data.folder as Record<string, unknown>)
      : null
    const creatorId = Number(folder?.creator_id ?? data.creator_id ?? 0)
    const source = normalizeSource(folder?.source ?? data.source)
    if (creatorId > 0 && source) {
      emitTrashDetailInvalidation({ kind: 'creator', creatorId, source })
    }
    return
  }
  if (action === 'purged_folders') {
    const list = Array.isArray(data.purged_folders) ? data.purged_folders : []
    for (const entry of list) {
      if (!entry || typeof entry !== 'object') continue
      const rec = entry as Record<string, unknown>
      const creatorId = Number(rec.creator_id || 0)
      const source = normalizeSource(rec.source)
      if (creatorId > 0 && source) {
        emitTrashDetailInvalidation({ kind: 'creator', creatorId, source })
      }
    }
  }
}
