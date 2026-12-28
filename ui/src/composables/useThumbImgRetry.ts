// @role: 缩略图加载失败有上限退避重试辅助
import { onBeforeUnmount, shallowRef } from 'vue'

export interface UseThumbImgRetryOptions {
  delaysMs?: readonly number[]
}

const DEFAULT_RETRY_DELAYS_MS = [1500, 4000] as const

export function useThumbImgRetry(options: UseThumbImgRetryOptions = {}) {
  const delaysMs = options.delaysMs ?? DEFAULT_RETRY_DELAYS_MS
  const failedKeys = shallowRef<Set<string>>(new Set())
  const retryCounts = shallowRef<Record<string, number>>({})
  const retryTimers = new Map<string, ReturnType<typeof setTimeout>>()

  function removeFailed(key: string): void {
    if (!failedKeys.value.has(key)) return
    const next = new Set(failedKeys.value)
    next.delete(key)
    failedKeys.value = next
  }

  function clearTimer(key: string): void {
    const timer = retryTimers.get(key)
    if (timer !== undefined) {
      clearTimeout(timer)
      retryTimers.delete(key)
    }
  }

  function isFailed(key: string): boolean {
    return failedKeys.value.has(key)
  }

  function appendRetryParam(url: string, key: string): string {
    const retry = retryCounts.value[key] ?? 0
    return retry > 0 ? `${url}&_r=${retry}` : url
  }

  function onLoad(key: string): void {
    clearTimer(key)
    removeFailed(key)
  }

  function onError(key: string): void {
    if (!failedKeys.value.has(key)) {
      const next = new Set(failedKeys.value)
      next.add(key)
      failedKeys.value = next
    }
    const attempt = retryCounts.value[key] ?? 0
    if (attempt >= delaysMs.length || retryTimers.has(key)) return
    retryTimers.set(
      key,
      setTimeout(() => {
        retryTimers.delete(key)
        retryCounts.value = { ...retryCounts.value, [key]: attempt + 1 }
        removeFailed(key)
      }, delaysMs[attempt]),
    )
  }

  function clearAll(): void {
    for (const timer of retryTimers.values()) clearTimeout(timer)
    retryTimers.clear()
  }

  onBeforeUnmount(clearAll)

  return {
    failedKeys,
    retryCounts,
    isFailed,
    appendRetryParam,
    onLoad,
    onError,
    clearAll,
  }
}
