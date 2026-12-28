import { onUnmounted, ref, shallowRef, watch, type Ref } from 'vue'
import { api } from '../api'
import type { TrashActionType, TrashItem } from '../types'

function areTrashListsEquivalent(prev: TrashItem[], next: TrashItem[]): boolean {
  if (prev.length !== next.length) return false
  for (let i = 0; i < prev.length; i++) {
    const a = prev[i]
    const b = next[i]
    if (
      a.trash_id !== b.trash_id ||
      a.id !== b.id ||
      a.source !== b.source ||
      a.work_id !== b.work_id ||
      a.action_type !== b.action_type ||
      a.group_key !== b.group_key ||
      a.title !== b.title ||
      a.cover_rel_path !== b.cover_rel_path ||
      a.cover_type !== b.cover_type ||
      a.media_count !== b.media_count ||
      Boolean(a.is_favorite) !== Boolean(b.is_favorite) ||
      (a.rating_level || '') !== (b.rating_level || '') ||
      a.trashed_at !== b.trashed_at ||
      a.expires_at !== b.expires_at ||
      a.remaining_days !== b.remaining_days ||
      (a.last_error || '') !== (b.last_error || '') ||
      a.linked_count !== b.linked_count ||
      (a.photo_count ?? 0) !== (b.photo_count ?? 0) ||
      (a.video_count ?? 0) !== (b.video_count ?? 0) ||
      (a.total_bytes ?? 0) !== (b.total_bytes ?? 0)
    ) {
      return false
    }
  }
  return true
}

export function useTrashLoader(opts: {
  actionFilter: Ref<'all' | TrashActionType>
  refreshTick: Ref<number>
}) {
  const items = shallowRef<TrashItem[]>([])
  const total = ref(0)
  const loading = ref(false)
  const loadError = ref('')

  let abortCtrl: AbortController | null = null
  let reqSeq = 0

  async function load(silent = false) {
    if (abortCtrl) abortCtrl.abort()
    abortCtrl = new AbortController()
    const seq = ++reqSeq
    const keepLoading = loading.value
    const isSilent = silent && !keepLoading
    if (!isSilent) {
      loading.value = true
      loadError.value = ''
    }
    try {
      const res = await api.getTrash(
        {
          action_type: opts.actionFilter.value,
          offset: 0,
          limit: 1000,
        },
        abortCtrl.signal,
      )
      if (seq !== reqSeq) return
      const nextItems = res.items || []
      const nextTotal = res.total || 0
      loadError.value = ''
      if (!silent || !areTrashListsEquivalent(items.value, nextItems)) {
        items.value = nextItems
      }
      if (!silent || total.value !== nextTotal) {
        total.value = nextTotal
      }
    } catch (e: any) {
      if (e?.name === 'AbortError' || seq !== reqSeq) return
      if (!isSilent || items.value.length === 0) {
        loadError.value = e?.message || '加载回收站失败'
      }
    } finally {
      if (seq === reqSeq && !isSilent) loading.value = false
    }
  }

  watch(opts.actionFilter, () => {
    void load(false)
  }, { immediate: true })

  watch(opts.refreshTick, () => {
    void load(true)
  })

  onUnmounted(() => {
    if (abortCtrl) abortCtrl.abort()
  })

  return {
    items,
    total,
    loading,
    loadError,
    reload: () => load(false),
  }
}
