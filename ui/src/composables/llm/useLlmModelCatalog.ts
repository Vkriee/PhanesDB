// @role: 共享语言模型目录缓存、思考强度元数据与防竞态拉取 Composable
import { onBeforeUnmount, ref } from 'vue'
import { fetchLlmModels } from '../../api/llm'
import type {
  LlmModelItem,
  LlmModelsQueryParams,
  LlmReasoningEffort,
  LlmScope,
  PluginsGlobalConfig,
} from '../../types'

export interface LlmCatalogContext {
  scope: LlmScope
  api_base?: string
  api_key?: string
  use_system_proxy?: boolean | null
  proxy?: string | null
  /** 归一化后的实际生效接口地址（nl_search 留空时回退至 llm.api_base） */
  effective_api_base?: string
  /** 当前实际生效密钥是否非空（nl_search 更换 api_base 时绝不跨站复用 llm.api_key） */
  has_effective_key?: boolean
  /** 实际生效代理开关（仅用于共享缓存键对齐） */
  effective_use_system_proxy?: boolean
  /** 实际生效代理地址（仅用于共享缓存键对齐） */
  effective_proxy?: string
  /** 密钥指纹（非明文哈希，用于修改密钥时自动失效缓存） */
  key_fingerprint?: string
}

export interface LlmCatalogEntry {
  apiBase: string
  models: LlmModelItem[]
  reasoningEfforts: LlmReasoningEffort[]
  fetchedAt: number
}

export interface ReasoningEffortOption {
  value: LlmReasoningEffort
  label: string
  shortLabel: string
}

export const REASONING_EFFORT_OPTIONS: readonly ReasoningEffortOption[] = [
  { value: 'off', label: '关闭', shortLabel: '关' },
  { value: 'low', label: '低', shortLabel: '低' },
  { value: 'medium', label: '中', shortLabel: '中' },
  { value: 'high', label: '高', shortLabel: '高' },
  { value: 'max', label: '最高', shortLabel: '最高' },
]

export const DEFAULT_REASONING_EFFORTS: LlmReasoningEffort[] = REASONING_EFFORT_OPTIONS.map((o) => o.value)

const MAX_CACHE_ENTRIES = 12
const catalogCache = new Map<string, LlmCatalogEntry>()

const effortMetaMap = new Map<string, ReasoningEffortOption>(
  REASONING_EFFORT_OPTIONS.map((opt) => [opt.value, opt]),
)

/** 模块级最新自然语言搜图快切快照，供 useAiTagSearch 在未显式传参时读取 */
let activeNlSearchSelection: { model: string; reasoning_effort: string } = {
  model: '',
  reasoning_effort: '',
}

export function normalizeReasoningEffort(value?: string | null): LlmReasoningEffort {
  const key = String(value ?? '').trim()
  if (effortMetaMap.has(key)) return key as LlmReasoningEffort
  return 'low'
}

function normalizeOptionalReasoningEffort(value?: string | null): '' | LlmReasoningEffort {
  const key = String(value ?? '').trim()
  if (!key) return ''
  return normalizeReasoningEffort(key)
}

function sanitizeReasoningEfforts(list?: unknown): LlmReasoningEffort[] {
  if (!Array.isArray(list)) return [...DEFAULT_REASONING_EFFORTS]
  const filtered = list.filter(
    (v): v is LlmReasoningEffort => typeof v === 'string' && effortMetaMap.has(v),
  )
  return filtered.length > 0 ? filtered : [...DEFAULT_REASONING_EFFORTS]
}

export function syncActiveNlSearchSelection(model?: string | null, reasoningEffort?: string | null): void {
  activeNlSearchSelection = {
    model: String(model ?? '').trim(),
    reasoning_effort: normalizeOptionalReasoningEffort(reasoningEffort),
  }
}

export function getActiveNlSearchSelection(): { model: string; reasoning_effort: string } {
  return { ...activeNlSearchSelection }
}

export function getReasoningEffortLabel(value?: string | null): string {
  const key = String(value ?? '').trim()
  if (!key) return '跟随全局'
  return effortMetaMap.get(key)?.label || effortMetaMap.get('low')!.label
}

export function getReasoningEffortShortLabel(value?: string | null): string {
  const key = String(value ?? '').trim()
  if (!key) return ''
  return effortMetaMap.get(key)?.shortLabel || effortMetaMap.get('low')!.shortLabel
}

export function normalizeApiBase(raw?: string | null): string {
  return String(raw ?? '').trim().replace(/\/+$/, '')
}

export function isLoopbackApiBase(raw?: string | null): boolean {
  const base = normalizeApiBase(raw)
  if (!base) return false
  try {
    const parsed = new URL(base)
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false
    const host = parsed.hostname.toLowerCase()
    return host === '127.0.0.1' || host === 'localhost' || host === '::1' || host === '[::1]'
  } catch {
    return /^https?:\/\/(127\.0\.0\.1|localhost|\[?::1\]?)(:\d+)?(\/|$)/i.test(base)
  }
}

export function isValidHttpApiBase(raw?: string | null): boolean {
  const base = normalizeApiBase(raw)
  if (!base) return false
  try {
    const parsed = new URL(base)
    return parsed.protocol === 'http:' || parsed.protocol === 'https:'
  } catch {
    return false
  }
}

function hashFingerprint(input: string): string {
  if (!input) return '0'
  let hash = 0x811c9dc5
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i)
    hash = Math.imul(hash, 0x01000193)
  }
  return (hash >>> 0).toString(16).padStart(8, '0')
}

export function resolveLlmFetchContext(
  pluginsGlobal: PluginsGlobalConfig | null | undefined,
  scope: LlmScope,
): LlmCatalogContext {
  const llm = pluginsGlobal?.llm
  const nl = pluginsGlobal?.nl_search
  const globalBase = normalizeApiBase(llm?.api_base)
  const globalKey = String(llm?.api_key ?? '').trim()
  const globalUseSysProxy = llm?.use_system_proxy ?? true
  const globalProxy = String(llm?.proxy ?? '').trim()

  if (scope === 'llm') {
    return {
      scope: 'llm',
      api_base: llm?.api_base ?? '',
      api_key: llm?.api_key ?? '',
      use_system_proxy: globalUseSysProxy,
      proxy: llm?.proxy ?? null,
      effective_api_base: globalBase,
      has_effective_key: Boolean(globalKey),
      effective_use_system_proxy: Boolean(globalUseSysProxy),
      effective_proxy: globalProxy,
      key_fingerprint: hashFingerprint(globalKey),
    }
  }

  const rawBase = normalizeApiBase(nl?.api_base)
  const effectiveBase = rawBase || globalBase
  const sameAsGlobal = !rawBase || rawBase === globalBase
  const rawKey = String(nl?.api_key ?? '').trim()
  const hasEffectiveKey = Boolean(rawKey || (sameAsGlobal && globalKey))
  const effectiveKeyForHash = rawKey || (sameAsGlobal ? globalKey : '')
  const useSysProxy = nl?.use_system_proxy !== null && nl?.use_system_proxy !== undefined
    ? Boolean(nl.use_system_proxy)
    : Boolean(globalUseSysProxy)
  const rawProxy = nl?.proxy === null || nl?.proxy === undefined ? null : String(nl.proxy).trim()
  const effectiveProxy = rawProxy === null ? globalProxy : rawProxy

  return {
    scope: 'nl_search',
    api_base: nl?.api_base ?? '',
    api_key: nl?.api_key ?? '',
    use_system_proxy: nl?.use_system_proxy ?? null,
    proxy: nl?.proxy ?? null,
    effective_api_base: effectiveBase,
    has_effective_key: hasEffectiveKey,
    effective_use_system_proxy: useSysProxy,
    effective_proxy: effectiveProxy,
    key_fingerprint: hashFingerprint(effectiveKeyForHash),
  }
}

export function resolveEffectiveNlSearch(pluginsGlobal: PluginsGlobalConfig | null | undefined) {
  const globalModel = String(pluginsGlobal?.llm?.model ?? '').trim()
  const rawModel = String(pluginsGlobal?.nl_search?.model ?? '').trim()
  const globalEffort = normalizeReasoningEffort(pluginsGlobal?.llm?.reasoning_effort)
  const rawEffort = normalizeOptionalReasoningEffort(pluginsGlobal?.nl_search?.reasoning_effort)
  return {
    globalModel,
    rawModel,
    effectiveModel: rawModel || globalModel,
    globalEffort,
    rawEffort,
    effectiveEffort: rawEffort || globalEffort,
  }
}

export function formatModelDockLabel(model: string, effort?: string | null): string {
  const cleanModel = String(model ?? '').trim()
  if (!cleanModel) return '配置模型'
  const shortEffort = getReasoningEffortShortLabel(effort)
  return shortEffort ? `${cleanModel} · ${shortEffort}` : cleanModel
}

export function buildCatalogCacheKey(ctx: LlmCatalogContext): string {
  const normBase = normalizeApiBase(ctx.effective_api_base ?? ctx.api_base)
  const sysProxy = ctx.effective_use_system_proxy !== undefined
    ? (ctx.effective_use_system_proxy ? '1' : '0')
    : (ctx.use_system_proxy === false ? '0' : ctx.use_system_proxy === true ? '1' : 'auto')
  const proxy = String(ctx.effective_proxy ?? ctx.proxy ?? '').trim()
  const keyFp = ctx.key_fingerprint ?? hashFingerprint(String(ctx.api_key ?? '').trim())
  return `${ctx.scope}|${normBase}|${sysProxy}|${proxy}|${keyFp}`
}

export function canAutoFetchLlmModels(ctx: LlmCatalogContext): boolean {
  const effBase = normalizeApiBase(ctx.effective_api_base ?? ctx.api_base)
  if (!isValidHttpApiBase(effBase)) return false
  if (isLoopbackApiBase(effBase)) return true
  if (ctx.has_effective_key !== undefined) return ctx.has_effective_key
  return Boolean(String(ctx.api_key ?? '').trim())
}

function getCachedEntry(key: string): LlmCatalogEntry | undefined {
  const entry = catalogCache.get(key)
  if (!entry) return undefined
  catalogCache.delete(key)
  catalogCache.set(key, entry)
  return entry
}

function setCachedEntry(key: string, entry: LlmCatalogEntry): void {
  if (catalogCache.has(key)) catalogCache.delete(key)
  catalogCache.set(key, entry)
  while (catalogCache.size > MAX_CACHE_ENTRIES) {
    const oldest = catalogCache.keys().next().value
    if (oldest === undefined) break
    catalogCache.delete(oldest)
  }
}

export function useLlmModelCatalog() {
  const models = ref<LlmModelItem[]>([])
  const reasoningEfforts = ref<LlmReasoningEffort[]>([...DEFAULT_REASONING_EFFORTS])
  const loading = ref(false)
  const error = ref('')
  const errorCode = ref('')
  const lastFetchedAt = ref(0)
  const activeCacheKey = ref('')

  let abortCtrl: AbortController | null = null
  let reqSeq = 0

  function cancel(): void {
    reqSeq += 1
    if (abortCtrl) {
      abortCtrl.abort()
      abortCtrl = null
    }
    loading.value = false
  }

  function applyCached(entry: LlmCatalogEntry, key: string): void {
    activeCacheKey.value = key
    models.value = entry.models
    reasoningEfforts.value = sanitizeReasoningEfforts(entry.reasoningEfforts)
    lastFetchedAt.value = entry.fetchedAt
    error.value = ''
    errorCode.value = ''
  }

  function readCache(ctx: LlmCatalogContext): boolean {
    const key = buildCatalogCacheKey(ctx)
    const entry = getCachedEntry(key)
    if (!entry) return false
    applyCached(entry, key)
    return true
  }

  function clearError(): void {
    error.value = ''
    errorCode.value = ''
  }

  async function fetchModels(
    ctx: LlmCatalogContext,
    opts?: { force?: boolean },
  ): Promise<boolean> {
    const key = buildCatalogCacheKey(ctx)
    if (!opts?.force) {
      const hit = getCachedEntry(key)
      if (hit) {
        applyCached(hit, key)
        return true
      }
    }

    cancel()
    const seq = ++reqSeq
    const ac = new AbortController()
    abortCtrl = ac
    activeCacheKey.value = key
    loading.value = true
    error.value = ''
    errorCode.value = ''

    const payload: LlmModelsQueryParams = {
      scope: ctx.scope,
      ...(ctx.api_base !== undefined ? { api_base: ctx.api_base } : {}),
      ...(ctx.api_key !== undefined ? { api_key: ctx.api_key } : {}),
      ...(ctx.use_system_proxy !== undefined ? { use_system_proxy: ctx.use_system_proxy } : {}),
      ...(ctx.proxy !== undefined ? { proxy: ctx.proxy } : {}),
    }

    try {
      const res = await fetchLlmModels(payload, ac.signal)
      if (seq !== reqSeq || ac.signal.aborted) return false

      if (Array.isArray(res.reasoning_efforts) && res.reasoning_efforts.length > 0) {
        reasoningEfforts.value = sanitizeReasoningEfforts(res.reasoning_efforts)
      }
      if (!res.ok) {
        models.value = []
        error.value = res.error || '获取模型列表失败，仍可手动输入模型名'
        errorCode.value = res.error_code || 'fetch_failed'
        return false
      }

      const list = Array.isArray(res.models) ? res.models.filter((m) => m && m.id) : []
      const entry: LlmCatalogEntry = {
        apiBase: res.api_base || normalizeApiBase(ctx.effective_api_base ?? ctx.api_base),
        models: list,
        reasoningEfforts: sanitizeReasoningEfforts(res.reasoning_efforts),
        fetchedAt: Date.now(),
      }
      setCachedEntry(key, entry)
      applyCached(entry, key)
      return true
    } catch (err: any) {
      if (err?.name === 'AbortError' || seq !== reqSeq) return false
      models.value = []
      error.value = err?.message ? `拉取模型失败：${err.message}` : '拉取模型失败，请检查接口地址与网络'
      errorCode.value = 'network_error'
      return false
    } finally {
      if (seq === reqSeq) {
        loading.value = false
        if (abortCtrl === ac) abortCtrl = null
      }
    }
  }

  onBeforeUnmount(() => {
    cancel()
  })

  return {
    models,
    reasoningEfforts,
    loading,
    error,
    errorCode,
    lastFetchedAt,
    activeCacheKey,
    readCache,
    fetchModels,
    clearError,
    cancel,
  }
}
