// @role: 搜索框全局快捷键（Ctrl/Meta+K 与安全守卫后的裸 Enter）判定与绑定 composable

import { onBeforeUnmount, onMounted, toValue, type MaybeRefOrGetter } from 'vue'

export interface SearchShortcutTargetLike {
  tagName?: string
  id?: string
  isContentEditable?: boolean
  tabIndex?: number
  getAttribute?: (name: string) => string | null
  hasAttribute?: (name: string) => boolean
  closest?: (selector: string) => unknown
}

export interface SearchShortcutKeyEventLike {
  key: string
  ctrlKey?: boolean
  metaKey?: boolean
  altKey?: boolean
  shiftKey?: boolean
  repeat?: boolean
  defaultPrevented?: boolean
  isComposing?: boolean
  keyCode?: number
  target?: unknown
}

export interface SearchShortcutCheckOptions {
  shortcutDisabled?: boolean
  hasBlockingOverlay?: boolean
  activeElement?: SearchShortcutTargetLike | null
}

export interface OverlayElementLike {
  getClientRects?: () => { length: number }
}

export interface OverlayDocumentLike {
  querySelectorAll?: (selector: string) => ArrayLike<OverlayElementLike>
}

export interface UseSearchFocusShortcutOptions {
  shortcutDisabled?: MaybeRefOrGetter<boolean>
  onFocus: (ev: KeyboardEvent) => void
}

/** 拦截裸 Enter 聚焦搜索框的可交互元素选择器（覆盖原生与 ARIA 控件） */
export const INTERACTIVE_ELEMENT_SELECTOR = [
  'input',
  'textarea',
  'select',
  '[contenteditable="true"]',
  '[contenteditable=""]',
  'button',
  'a[href]',
  'summary',
  '[role="button"]',
  '[role="switch"]',
  '[role="tab"]',
  '[role="menuitem"]',
  '[role="option"]',
  '[role="checkbox"]',
  '[role="radio"]',
  '[role="slider"]',
  '[role="combobox"]',
].join(', ')

/** 当前页面内会拦截裸 Enter 的真实覆盖层/模态/菜单/详情页选择器 */
export const BLOCKING_OVERLAY_SELECTOR = [
  '.modal-backdrop',
  '[role="dialog"]',
  '[aria-modal="true"]',
  '[role="menu"]',
  '[role="listbox"]',
  '.sof-backdrop',
  '.ssm-backdrop',
  '.spatial-ctrl-backdrop',
  '.spatial-detail-backdrop',
  '.detail-pane-root',
  '.work-ctx-menu',
  '.fselect-menu',
  '.swb-ch-menu',
  '.wf-ch-menu',
  '.series-menu',
  '.sft-menu',
  '.rating-menu',
  '.ai-tag-popover',
  '.ssd-source-menu',
  '.smp-popover',
  '.swp-popover',
  '.search-suggest-pop',
].join(', ')

const EDITABLE_TAGS = new Set(['INPUT', 'TEXTAREA', 'SELECT'])
const INTERACTIVE_TAGS = new Set(['BUTTON', 'SUMMARY'])
const INTERACTIVE_ROLES = new Set([
  'button',
  'switch',
  'tab',
  'menuitem',
  'option',
  'checkbox',
  'radio',
  'slider',
  'combobox',
])

function isTargetLike(value: unknown): value is SearchShortcutTargetLike {
  if (!value || typeof value !== 'object') return false
  const rec = value as Record<string, unknown>
  return typeof rec.tagName === 'string' || typeof rec.closest === 'function' || rec.isContentEditable === true
}

function hasHrefAttribute(el: SearchShortcutTargetLike): boolean {
  if (typeof el.hasAttribute === 'function') return el.hasAttribute('href')
  if (typeof el.getAttribute === 'function') return el.getAttribute('href') !== null
  return false
}

export function isEditableOrInteractiveTarget(el: SearchShortcutTargetLike | null | undefined): boolean {
  if (!el) return false
  if (el.isContentEditable) return true
  const tag = typeof el.tagName === 'string' ? el.tagName.toUpperCase() : ''
  if (EDITABLE_TAGS.has(tag) || INTERACTIVE_TAGS.has(tag)) return true
  if (tag === 'A' && hasHrefAttribute(el)) return true

  const role = typeof el.getAttribute === 'function' ? (el.getAttribute('role') || '').toLowerCase() : ''
  if (role && INTERACTIVE_ROLES.has(role)) return true

  if (typeof el.closest === 'function' && el.closest(INTERACTIVE_ELEMENT_SELECTOR)) {
    return true
  }

  if (typeof el.tabIndex === 'number' && el.tabIndex >= 0 && tag !== 'BODY' && tag !== 'HTML') {
    const isUnmarkedAppRoot = el.id === 'app' && !(typeof el.hasAttribute === 'function' && el.hasAttribute('tabindex'))
    if (!isUnmarkedAppRoot) return true
  }

  return false
}

export function hasVisibleBlockingOverlay(doc: OverlayDocumentLike | null | undefined): boolean {
  if (!doc || typeof doc.querySelectorAll !== 'function') return false
  const nodes = doc.querySelectorAll(BLOCKING_OVERLAY_SELECTOR)
  for (let i = 0; i < nodes.length; i += 1) {
    const node = nodes[i]
    if (!node) continue
    if (typeof node.getClientRects === 'function') {
      if (node.getClientRects().length > 0) return true
    } else {
      return true
    }
  }
  return false
}

/**
 * 纯函数判定：当前全局键盘事件是否应将焦点切换到搜索框。
 * - 保留 Ctrl+K / Meta+K（受 shortcutDisabled、defaultPrevented、IME 约束）
 * - 新增裸 Enter（额外受 repeat、覆盖层开启态、焦点可编辑/交互控件严格守卫）
 */
export function shouldFocusSearchOnKeydown(
  ev: SearchShortcutKeyEventLike,
  options: SearchShortcutCheckOptions = {},
): boolean {
  if (options.shortcutDisabled) return false
  if (ev.defaultPrevented) return false
  if (ev.isComposing || ev.keyCode === 229) return false

  const isCtrlOrMetaK =
    Boolean(ev.ctrlKey || ev.metaKey) &&
    !ev.altKey &&
    !ev.shiftKey &&
    ev.key.toLowerCase() === 'k'
  if (isCtrlOrMetaK) return true

  const isBareEnter =
    ev.key === 'Enter' &&
    !ev.ctrlKey &&
    !ev.metaKey &&
    !ev.altKey &&
    !ev.shiftKey &&
    !ev.repeat
  if (!isBareEnter) return false

  if (options.hasBlockingOverlay) return false
  if (isEditableOrInteractiveTarget(options.activeElement)) return false
  if (isTargetLike(ev.target) && isEditableOrInteractiveTarget(ev.target)) return false

  return true
}

export function useSearchFocusShortcut(options: UseSearchFocusShortcutOptions): void {
  function onGlobalKeyDown(ev: KeyboardEvent): void {
    const shouldFocus = shouldFocusSearchOnKeydown(ev, {
      shortcutDisabled: Boolean(toValue(options.shortcutDisabled)),
      hasBlockingOverlay: typeof document !== 'undefined' ? hasVisibleBlockingOverlay(document) : false,
      activeElement: typeof document !== 'undefined' ? (document.activeElement as SearchShortcutTargetLike | null) : null,
    })
    if (!shouldFocus) return
    ev.preventDefault()
    options.onFocus(ev)
  }

  onMounted(() => {
    window.addEventListener('keydown', onGlobalKeyDown)
  })
  onBeforeUnmount(() => {
    window.removeEventListener('keydown', onGlobalKeyDown)
  })
}
