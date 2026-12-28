import { computed, ref, type Ref } from 'vue'
import { api } from '../api'
import type {
  ActiveViewType,
  AppSettings,
  HuntCandidateItem,
  HuntChatDeltaEvent,
  HuntSessionItem,
} from '../types'

interface UseHunterSessionsDeps {
  settings: Ref<AppSettings>
  navigateTo: (view: ActiveViewType) => void
  showToast: (msg: string) => void
}

export function useHunterSessions(deps: UseHunterSessionsDeps) {
  const { settings, navigateTo, showToast } = deps

  const hunterSessions = ref<HuntSessionItem[]>([])
  const latestHuntChatDelta = ref<HuntChatDeltaEvent | null>(null)
  const latestHuntCandidate = ref<{ session_id: string; candidate: HuntCandidateItem } | null>(null)
  const autoFocusHunterSessionId = ref<string | null>(null)

  const activeHunterSession = computed<HuntSessionItem | null>(
    () =>
      hunterSessions.value.find((s) => s.id === settings.value.ui_state.active_hunter_session_id) ||
      hunterSessions.value[0] ||
      null,
  )

  async function loadHunterSessions() {
    try {
      const res = await api.hunterSessions()
      hunterSessions.value = res.sessions || []
      if (
        settings.value.ui_state.active_view === 'hunter_session' &&
        !hunterSessions.value.some((s) => s.id === settings.value.ui_state.active_hunter_session_id)
      ) {
        settings.value.ui_state.active_hunter_session_id = hunterSessions.value[0]?.id || null
      }
    } catch {}
  }

  function onSelectHunterSession(sessionId: string) {
    if (autoFocusHunterSessionId.value !== sessionId) {
      autoFocusHunterSessionId.value = null
    }
    settings.value.ui_state.active_plugin_id = 'hunter'
    settings.value.ui_state.active_hunter_session_id = sessionId
    navigateTo('hunter_session')
  }

  async function onCreateHunterSession() {
    try {
      const res = await api.createHunterSession({})
      const sess = res.session
      hunterSessions.value = [sess, ...hunterSessions.value.filter((x) => x.id !== sess.id)]
      settings.value.ui_state.hunter_expanded = true
      autoFocusHunterSessionId.value = sess.id
      onSelectHunterSession(sess.id)
    } catch (err: any) {
      showToast(`创建捕猎会话失败: ${err?.message || err}`)
    }
  }

  function onHuntSessionUpdated(session: HuntSessionItem, deletedSessionId?: string) {
    if (deletedSessionId) {
      hunterSessions.value = hunterSessions.value.filter((s) => s.id !== deletedSessionId)
      if (settings.value.ui_state.active_hunter_session_id === deletedSessionId) {
        const next = hunterSessions.value[0]?.id || null
        settings.value.ui_state.active_hunter_session_id = next
        if (!next && settings.value.ui_state.active_view === 'hunter_session') {
          navigateTo('cat')
        }
      }
      return
    }
    if (!session) return
    const idx = hunterSessions.value.findIndex((s) => s.id === session.id)
    if (idx >= 0) {
      hunterSessions.value[idx] = session
    } else {
      hunterSessions.value.unshift(session)
    }
  }

  function onHuntMascotState(sessionId: string, state: string) {
    const s = hunterSessions.value.find((x) => x.id === sessionId)
    if (s) {
      s.stats = { ...s.stats, mascot_state: state }
      if (state === 'hunting' || state === 'starting' || state === 'chewing_gum' || state === 'caught') {
        s.running = true
        s.runtime_state = 'running'
      } else if (state === 'paused') {
        s.running = true
        s.runtime_state = 'paused'
      } else if (state === 'finished' || state === 'aborted' || state === 'waiting') {
        s.running = false
        s.runtime_state = 'stopped'
      }
    }
  }

  function onHuntChatDelta(payload: HuntChatDeltaEvent) {
    latestHuntChatDelta.value = { ...payload }
  }

  function onHuntCandidateAdded(sessionId: string, candidate: HuntCandidateItem) {
    latestHuntCandidate.value = { session_id: sessionId, candidate }
  }

  async function onDeleteHunterSession(sessionId: string) {
    try {
      await api.deleteHunterSession(sessionId)
      onHuntSessionUpdated(null as any, sessionId)
      showToast('已删除捕猎会话')
    } catch (err: any) {
      showToast(`删除会话失败: ${err?.message || err}`)
    }
  }

  return {
    hunterSessions,
    latestHuntChatDelta,
    latestHuntCandidate,
    autoFocusHunterSessionId,
    activeHunterSession,
    loadHunterSessions,
    onSelectHunterSession,
    onCreateHunterSession,
    onHuntSessionUpdated,
    onHuntMascotState,
    onHuntChatDelta,
    onHuntCandidateAdded,
    onDeleteHunterSession,
  }
}
