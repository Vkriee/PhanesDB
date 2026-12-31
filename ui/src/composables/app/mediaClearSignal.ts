// @role: 媒体缓存与缩略图视图即时清空协调信号（无业务依赖叶子模块，防止循环导入）
import { ref } from 'vue'

export const mediaClearSeq = ref(0)

const clearListeners = new Set<() => void>()
let clearGuardDepth = 0

export function isMediaClearInProgress(): boolean {
  return clearGuardDepth > 0
}

export function onMediaClear(listener: () => void): () => void {
  clearListeners.add(listener)
  return () => {
    clearListeners.delete(listener)
  }
}

export function runWithMediaClearGuard(cleanup: () => void): void {
  clearGuardDepth += 1
  try {
    mediaClearSeq.value += 1
    for (const listener of Array.from(clearListeners)) {
      try {
        listener()
      } catch {
        // 隔离单个视图监听器的清理异常，确保后续缓存清理继续执行
      }
    }
    cleanup()
  } finally {
    clearGuardDepth = Math.max(0, clearGuardDepth - 1)
  }
}
