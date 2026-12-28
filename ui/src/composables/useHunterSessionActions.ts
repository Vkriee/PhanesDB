import { computed, ref, watch, type ComputedRef } from 'vue'
import { api, hunterStagingUrl } from '../api'
import type {
  HuntCandidateItem,
  HuntChatDeltaEvent,
  HuntMessageItem,
  HuntSessionItem,
} from '../types'
import type { DropZoneType } from './useHunterDragReview'

export function getCandidateImageUrl(sessionId: string, c: HuntCandidateItem): string {
  if (c.staging_path || c.work_row_id) {
    return hunterStagingUrl(sessionId, c.id)
  }
  return c.preview_url || hunterStagingUrl(sessionId, c.id)
}

export function handleCandidateImgError(ev: Event, c: HuntCandidateItem) {
  const img = ev.target as HTMLImageElement | null
  if (!img) return
  if (c.preview_url && img.src !== c.preview_url && !img.dataset.fallbackTried) {
    img.dataset.fallbackTried = '1'
    img.src = c.preview_url
  }
}

interface UseHunterSessionActionsDeps {
  session: ComputedRef<HuntSessionItem>
  latestChatDelta: ComputedRef<HuntChatDeltaEvent | null>
  latestCandidate: ComputedRef<{ session_id: string; candidate: HuntCandidateItem } | null>
  onSessionUpdated: (session: HuntSessionItem) => void
  onNotify: (msg: string) => void
  onAfterSessionLoaded?: () => void
}

export function useHunterSessionActions(deps: UseHunterSessionActionsDeps) {
  const { session, latestChatDelta, latestCandidate, onSessionUpdated, onNotify, onAfterSessionLoaded } = deps

  const messages = ref<HuntMessageItem[]>([])
  const candidates = ref<HuntCandidateItem[]>([])
  const streamingText = ref('')
  const sending = ref(false)
  const actionBusy = ref(false)
  const batchBusy = ref(false)
  const loadingSession = ref(false)
  const decisionFilter = ref<'pending' | 'all' | 'accepted'>('pending')
  const activeIndex = ref(0)
  const busyCandidateIds = ref<Set<number>>(new Set())

  const pendingCandidates = computed(() => candidates.value.filter((c) => c.decision === 'pending'))
  const pendingCount = computed(() => pendingCandidates.value.length)
  const acceptedCount = computed(() => candidates.value.filter((c) => c.decision === 'accepted').length)

  const filteredCandidates = computed(() => {
    if (decisionFilter.value === 'pending') {
      return candidates.value.filter((c) => c.decision === 'pending')
    }
    if (decisionFilter.value === 'accepted') {
      return candidates.value.filter((c) => c.decision === 'accepted')
    }
    return candidates.value.filter((c) => c.decision !== 'rejected' && c.decision !== 'disliked')
  })

  const safeActiveIndex = computed(() => {
    const len = filteredCandidates.value.length
    if (len === 0) return 0
    return Math.min(Math.max(0, activeIndex.value), len - 1)
  })

  const activeCandidate = computed<HuntCandidateItem | null>(() => {
    if (filteredCandidates.value.length === 0) return null
    return filteredCandidates.value[safeActiveIndex.value] || null
  })

  async function loadSessionData() {
    streamingText.value = ''
    decisionFilter.value = 'pending'
    activeIndex.value = 0
    loadingSession.value = true
    try {
      const [msgRes, candRes] = await Promise.all([
        api.hunterMessages(session.value.id),
        api.hunterResults(session.value.id),
      ])
      messages.value = msgRes.messages || []
      candidates.value = candRes.items || []
    } catch (err: any) {
      onNotify(`加载会话数据失败: ${err?.message || err}`)
    } finally {
      loadingSession.value = false
      onAfterSessionLoaded?.()
    }
  }

  async function refreshSessionMeta() {
    try {
      const res = await api.getHunterSession(session.value.id)
      if (res.session) onSessionUpdated(res.session)
    } catch {}
  }

  // 乐观更新：发送后用户消息立即出现在右侧对话框
  async function onSendChat(text: string): Promise<boolean> {
    const clean = text.trim()
    if (!clean || sending.value) return false
    sending.value = true
    streamingText.value = ''

    const tempId = -Date.now()
    messages.value.push({
      id: tempId,
      session_id: session.value.id,
      role: 'user',
      content: clean,
      policy_diff: null,
      created_at: Math.floor(Date.now() / 1000),
    })

    try {
      const res = await api.hunterChat(session.value.id, clean)
      streamingText.value = ''
      const idx = messages.value.findIndex((m) => m.id === tempId)
      if (idx >= 0) {
        messages.value.splice(idx, 1, res.user_message, res.assistant_message)
      } else {
        messages.value.push(res.user_message, res.assistant_message)
      }
      onSessionUpdated(res.session)
      return true
    } catch (err: any) {
      streamingText.value = ''
      messages.value.push({
        id: tempId - 1,
        session_id: session.value.id,
        role: 'assistant',
        content: `发送失败：${err?.message || err}`,
        policy_diff: null,
        created_at: Math.floor(Date.now() / 1000),
      })
      onNotify(`对话失败: ${err?.message || err}`)
      return false
    } finally {
      sending.value = false
    }
  }

  async function onStartHunt() {
    if (actionBusy.value) return
    actionBusy.value = true
    try {
      await api.startHunterSession(session.value.id)
      await refreshSessionMeta()
      onNotify('哈基米已出发！')
    } catch (err: any) {
      onNotify(`启动捕猎失败: ${err?.message || err}`)
    } finally {
      actionBusy.value = false
    }
  }

  async function onPauseHunt() {
    if (actionBusy.value) return
    actionBusy.value = true
    try {
      const res = await api.pauseHunterSession(session.value.id)
      await refreshSessionMeta()
      onNotify(res.paused ? '已暂停捕猎' : '已恢复捕猎')
    } catch (err: any) {
      onNotify(`操作失败: ${err?.message || err}`)
    } finally {
      actionBusy.value = false
    }
  }

  async function onStopHunt() {
    if (actionBusy.value) return
    actionBusy.value = true
    try {
      await api.stopHunterSession(session.value.id)
      await refreshSessionMeta()
      onNotify('已发送停止捕猎指令')
    } catch (err: any) {
      onNotify(`停止失败: ${err?.message || err}`)
    } finally {
      actionBusy.value = false
    }
  }

  async function onAcceptCandidate(c: HuntCandidateItem, alsoFavorite = false) {
    if (busyCandidateIds.value.has(c.id) || c.decision !== 'pending') return
    const prevDecision = c.decision
    const idx0 = candidates.value.findIndex((x) => x.id === c.id)
    if (idx0 >= 0) candidates.value[idx0] = { ...candidates.value[idx0], decision: 'accepted' }
    busyCandidateIds.value = new Set(busyCandidateIds.value).add(c.id)
    try {
      const res = await api.acceptHunterCandidate(session.value.id, c.id, alsoFavorite)
      const idx = candidates.value.findIndex((x) => x.id === c.id)
      if (idx >= 0 && res.candidate) candidates.value[idx] = res.candidate
      if (res.session) onSessionUpdated(res.session)
      onNotify(alsoFavorite ? '已入库并收藏（原图已保存）' : '已入库（原图已保存）')
    } catch (err: any) {
      const idx = candidates.value.findIndex((x) => x.id === c.id)
      if (idx >= 0) candidates.value[idx] = { ...candidates.value[idx], decision: prevDecision }
      onNotify(`入库失败: ${err?.message || err}`)
    } finally {
      const next = new Set(busyCandidateIds.value)
      next.delete(c.id)
      busyCandidateIds.value = next
    }
  }

  async function onRejectCandidate(c: HuntCandidateItem) {
    if (busyCandidateIds.value.has(c.id)) return
    const prevDecision = c.decision
    const idx0 = candidates.value.findIndex((x) => x.id === c.id)
    if (idx0 >= 0) candidates.value[idx0] = { ...candidates.value[idx0], decision: 'rejected' }
    busyCandidateIds.value = new Set(busyCandidateIds.value).add(c.id)
    try {
      const res = await api.rejectHunterCandidate(session.value.id, c.id)
      const idx = candidates.value.findIndex((x) => x.id === c.id)
      if (idx >= 0 && res.candidate) candidates.value[idx] = res.candidate
      if (res.session) onSessionUpdated(res.session)
      onNotify('已丢弃（不会影响后续推荐偏好）')
    } catch (err: any) {
      const idx = candidates.value.findIndex((x) => x.id === c.id)
      if (idx >= 0) candidates.value[idx] = { ...candidates.value[idx], decision: prevDecision }
      onNotify(`丢弃失败: ${err?.message || err}`)
    } finally {
      const next = new Set(busyCandidateIds.value)
      next.delete(c.id)
      busyCandidateIds.value = next
    }
  }

  function executeZoneAction(zone: DropZoneType, cand?: HuntCandidateItem | null) {
    const target = cand || activeCandidate.value
    if (!target) return
    if (zone === 'favorite') onAcceptCandidate(target, true)
    else if (zone === 'accept') onAcceptCandidate(target, false)
    else if (zone === 'reject') onRejectCandidate(target)
  }

  function selectById(id: number) {
    const idx = filteredCandidates.value.findIndex((c) => c.id === id)
    if (idx >= 0) activeIndex.value = idx
  }

  function stepCandidate(delta: number) {
    const len = filteredCandidates.value.length
    if (len <= 1) return
    activeIndex.value = (safeActiveIndex.value + delta + len) % len
  }

  async function onBatchAcceptAll() {
    const list = [...pendingCandidates.value]
    if (list.length === 0 || batchBusy.value) return
    batchBusy.value = true
    let okCount = 0
    try {
      for (const c of list) {
        try {
          const res = await api.acceptHunterCandidate(session.value.id, c.id, false)
          const idx = candidates.value.findIndex((x) => x.id === c.id)
          if (idx >= 0 && res.candidate) candidates.value[idx] = res.candidate
          if (res.session) onSessionUpdated(res.session)
          okCount += 1
        } catch {}
      }
      onNotify(`已批量入库 ${okCount} 张候选作品`)
    } finally {
      batchBusy.value = false
    }
  }

  async function executeBatchRejectAll() {
    const list = [...pendingCandidates.value]
    if (list.length === 0 || batchBusy.value) return
    batchBusy.value = true
    let okCount = 0
    try {
      for (const c of list) {
        try {
          const res = await api.rejectHunterCandidate(session.value.id, c.id)
          const idx = candidates.value.findIndex((x) => x.id === c.id)
          if (idx >= 0 && res.candidate) candidates.value[idx] = res.candidate
          if (res.session) onSessionUpdated(res.session)
          okCount += 1
        } catch {}
      }
      onNotify(`已批量丢弃 ${okCount} 张待审候选`)
    } finally {
      batchBusy.value = false
    }
  }

  watch(latestChatDelta, (ev) => {
    if (!ev || ev.session_id !== session.value.id) return
    streamingText.value += ev.delta || ''
  })

  watch(latestCandidate, (ev) => {
    if (!ev || ev.session_id !== session.value.id || !ev.candidate) return
    if (!candidates.value.some((x) => x.id === ev.candidate.id)) {
      candidates.value.push(ev.candidate)
    }
  })

  return {
    messages,
    candidates,
    streamingText,
    sending,
    actionBusy,
    batchBusy,
    loadingSession,
    decisionFilter,
    busyCandidateIds,
    pendingCount,
    acceptedCount,
    filteredCandidates,
    safeActiveIndex,
    activeCandidate,
    loadSessionData,
    onSendChat,
    onStartHunt,
    onPauseHunt,
    onStopHunt,
    executeZoneAction,
    selectById,
    stepCandidate,
    onBatchAcceptAll,
    executeBatchRejectAll,
  }
}
