// @role: AI 自然语言搜图前端状态、布尔查询构造、请求取消防竞态与单组剔除本地重查 Composable
import { onBeforeUnmount, ref, type Ref } from 'vue'
import { api } from '../api'
import { getActiveNlSearchSelection } from './llm/useLlmModelCatalog'
import type { NlTagGroup } from '../types'
import type { ToastAction } from './useAppShellState'

export interface AiSearchMeta {
  model: string
  rounds: number
  elapsedMs: number
  vocabMs?: number
  totalMs?: number
  droppedCount: number
}

/** 将单个标签编码为后端 `search_expr.py` 精确可解析的 `#tag` / `#"..."` 词元 */
export function quoteAiTagToken(tag: string): string {
  const clean = String(tag || '').trim()
  if (!clean) return ''
  const needsQuote = /[\s()\\"]/.test(clean) || clean.startsWith('-')
  if (!needsQuote) return `#${clean}`
  const escaped = clean.replace(/\\/g, '\\\\').replace(/"/g, '\\"')
  return `#\"${escaped}\"`
}

/** 将多个 OR 条件组编码为 `(A OR B) C (D OR E)` 布尔查询串（不请求 LLM） */
export function buildAiBooleanQuery(groups: NlTagGroup[]): string {
  const clauses: string[] = []
  for (const grp of groups || []) {
    const encoded = (grp.tags || []).map(quoteAiTagToken).filter(Boolean)
    if (encoded.length === 0) continue
    if (encoded.length === 1) {
      clauses.push(encoded[0])
    } else {
      clauses.push(`(${encoded.join(' OR ')})`)
    }
  }
  return clauses.join(' ')
}

export interface UseAiTagSearchOptions {
  searchInput: Ref<string>
  committedSearch: Ref<string>
  committedSearchAuthor: Ref<string>
  onStartAiSearch?: (rawQuery: string) => void
  onApplyAiBooleanSearch: (booleanQuery: string, rawQuery: string, replaceSnapshot?: boolean) => void
  isSearchViewActive?: () => boolean
  onClearAllSearch: () => void
  onOpenNlSearchConfig: () => void
  showToast: (msg: string, action?: ToastAction) => void
}

export function useAiTagSearch(opts: UseAiTagSearchOptions) {
  const aiMode = ref(false)
  const aiLoading = ref(false)
  const aiGroups = ref<NlTagGroup[]>([])
  const aiRawQuery = ref('')
  const aiPendingQuery = ref('')
  const aiError = ref('')
  const aiMeta = ref<AiSearchMeta | null>(null)

  let activeAbort: AbortController | null = null
  let reqSeq = 0

  function cancelAiRequest() {
    reqSeq++
    if (activeAbort) {
      activeAbort.abort()
      activeAbort = null
    }
    aiLoading.value = false
    aiPendingQuery.value = ''
  }

  function clearAiState() {
    cancelAiRequest()
    aiGroups.value = []
    aiRawQuery.value = ''
    aiMeta.value = null
    aiError.value = ''
  }

  function restoreAiState(groups?: NlTagGroup[], rawQuery?: string, meta?: AiSearchMeta | null) {
    cancelAiRequest()
    aiGroups.value = Array.isArray(groups) ? groups.map((g) => ({ ...g, tags: [...g.tags], display_tags: [...(g.display_tags || [])] })) : []
    aiRawQuery.value = rawQuery || ''
    aiMeta.value = meta ? { ...meta } : null
    aiError.value = ''
  }

  function toggleAiMode() {
    const next = !aiMode.value
    aiMode.value = next
    if (!next && aiLoading.value) {
      cancelAiRequest()
    }
  }

  async function runAiSearch(
    rawInput: string,
    source?: string,
    override?: { model?: string; reasoning_effort?: string },
  ): Promise<boolean> {
    const clean = String(rawInput || '').trim()
    if (!clean) {
      opts.onClearAllSearch()
      return false
    }

    cancelAiRequest()
    const seq = ++reqSeq
    const ac = new AbortController()
    activeAbort = ac
    aiGroups.value = []
    aiRawQuery.value = ''
    aiMeta.value = null
    aiError.value = ''
    aiPendingQuery.value = clean
    aiLoading.value = true
    opts.onStartAiSearch?.(clean)

    try {
      const sel = getActiveNlSearchSelection()
      const effModel = (override?.model ?? sel.model).trim()
      const effEffort = (override?.reasoning_effort ?? sel.reasoning_effort).trim()
      const res = await api.nlTagSearch(clean, {
        ...(source?.trim() ? { source: source.trim() } : {}),
        ...(effModel ? { model: effModel } : {}),
        ...(effEffort ? { reasoning_effort: effEffort } : {}),
        signal: ac.signal,
      })
      if (seq !== reqSeq || ac.signal.aborted) return false
      if (opts.isSearchViewActive && !opts.isSearchViewActive()) return false

      if (!res.ok || !Array.isArray(res.groups) || res.groups.length === 0) {
        const msg = res.error || '未在本地图库中匹配到符合描述的标签'
        aiError.value = msg
        const needCfg =
          res.error_code === 'llm_unconfigured' ||
          res.error_code === 'llm_unreachable' ||
          res.error_code === 'llm_auth_error'
        if (needCfg) {
          opts.showToast(msg, {
            label: '去配置',
            onClick: () => opts.onOpenNlSearchConfig(),
          })
        } else {
          opts.showToast(msg)
        }
        return false
      }

      const groups = res.groups
      const boolQuery = (res.boolean_query || '').trim() || buildAiBooleanQuery(groups)
      if (!boolQuery) {
        const msg = '未匹配到有效库内标签'
        aiError.value = msg
        opts.showToast(msg)
        return false
      }

      aiError.value = ''
      aiPendingQuery.value = ''
      aiGroups.value = groups
      aiRawQuery.value = res.raw_query || clean
      aiMeta.value = {
        model: res.model || '',
        rounds: res.rounds || 0,
        elapsedMs: res.elapsed_ms || 0,
        vocabMs: res.vocab_ms,
        totalMs: res.total_ms,
        droppedCount: (res.dropped_tags || []).length,
      }
      opts.searchInput.value = aiRawQuery.value
      opts.onApplyAiBooleanSearch(boolQuery, aiRawQuery.value, true)
      return true
    } catch (err: any) {
      if (err?.name === 'AbortError' || seq !== reqSeq) return false
      if (opts.isSearchViewActive && !opts.isSearchViewActive()) return false
      const msg =
        err?.name === 'TimeoutError'
          ? 'AI 搜图请求超时，请稍后重试或检查大模型响应速度'
          : `AI 搜图请求失败：${err?.message || err}`
      aiError.value = msg
      opts.showToast(msg)
      return false
    } finally {
      if (seq === reqSeq) {
        aiLoading.value = false
        if (activeAbort === ac) activeAbort = null
      }
    }
  }

  /** 剔除单个 OR 条件组后直接重算本地 SQLite 布尔查询，绝不重复请求 LLM */
  function removeAiGroup(index: number) {
    if (index < 0 || index >= aiGroups.value.length) return
    const nextGroups = aiGroups.value.filter((_, i) => i !== index)
    if (nextGroups.length === 0) {
      clearAiState()
      opts.onClearAllSearch()
      return
    }
    aiGroups.value = nextGroups
    const nextBoolQuery = buildAiBooleanQuery(nextGroups)
    if (!nextBoolQuery) {
      clearAiState()
      opts.onClearAllSearch()
      return
    }
    opts.onApplyAiBooleanSearch(nextBoolQuery, aiRawQuery.value, true)
  }

  onBeforeUnmount(() => {
    cancelAiRequest()
  })

  return {
    aiMode,
    aiLoading,
    aiGroups,
    aiRawQuery,
    aiPendingQuery,
    aiError,
    aiMeta,
    toggleAiMode,
    runAiSearch,
    removeAiGroup,
    cancelAiRequest,
    clearAiState,
    restoreAiState,
  }
}
