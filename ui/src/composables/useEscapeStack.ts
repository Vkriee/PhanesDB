// @role: 全局 Escape 键按优先级 LIFO 分发栈
import { getCurrentInstance, getCurrentScope, onBeforeUnmount, onScopeDispose } from 'vue'

export const ESCAPE_PRIORITY = {
  CONFIRM: 300,
  LIGHTBOX_ZOOM: 250,
  OVERLAY: 200,
  MINDMAP: 150,
} as const

export interface EscapeHandlerOptions {
  priority: number
  enabled: () => boolean
  onEscape: () => boolean | void
}

interface StackEntry extends EscapeHandlerOptions {
  seq: number
}

const entries: StackEntry[] = []
let nextSeq = 0
let listening = false

function dispatchEscape(ev: KeyboardEvent): void {
  if (ev.key !== 'Escape') return
  const ordered = entries
    .slice()
    .sort((a, b) => (b.priority !== a.priority ? b.priority - a.priority : b.seq - a.seq))
  for (const entry of ordered) {
    if (!entry.enabled()) continue
    if (entry.onEscape() === false) continue
    ev.preventDefault()
    ev.stopImmediatePropagation()
    return
  }
}

function syncListener(): void {
  if (typeof window === 'undefined') return
  if (entries.length > 0 && !listening) {
    window.addEventListener('keydown', dispatchEscape, true)
    listening = true
  } else if (entries.length === 0 && listening) {
    window.removeEventListener('keydown', dispatchEscape, true)
    listening = false
  }
}

export function registerEscapeHandler(options: EscapeHandlerOptions): () => void {
  const entry: StackEntry = { ...options, seq: ++nextSeq }
  entries.push(entry)
  syncListener()
  let removed = false
  return () => {
    if (removed) return
    removed = true
    const idx = entries.indexOf(entry)
    if (idx >= 0) entries.splice(idx, 1)
    syncListener()
  }
}

export function useEscapeHandler(options: EscapeHandlerOptions): void {
  const unregister = registerEscapeHandler(options)
  if (getCurrentInstance()) {
    onBeforeUnmount(unregister)
  } else if (getCurrentScope()) {
    onScopeDispose(unregister)
  }
}
