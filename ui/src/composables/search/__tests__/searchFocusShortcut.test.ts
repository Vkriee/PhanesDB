// @role: 搜索框聚焦快捷键纯函数（Ctrl/Meta+K、裸 Enter、守卫边界）单测（node --test）

import assert from 'node:assert/strict'
import test from 'node:test'
import {
  BLOCKING_OVERLAY_SELECTOR,
  hasVisibleBlockingOverlay,
  isEditableOrInteractiveTarget,
  shouldFocusSearchOnKeydown,
  type SearchShortcutTargetLike,
} from '../useSearchFocusShortcut.ts'

function makeEl(partial: Partial<SearchShortcutTargetLike> & { role?: string; href?: string | null; hasTabindex?: boolean } = {}): SearchShortcutTargetLike {
  const { role, href, hasTabindex, ...rest } = partial
  return {
    tagName: 'DIV',
    tabIndex: -1,
    isContentEditable: false,
    getAttribute(name: string) {
      if (name === 'role') return role ?? null
      if (name === 'href') return href ?? null
      if (name === 'tabindex') return hasTabindex ? '0' : null
      return null
    },
    hasAttribute(name: string) {
      if (name === 'href') return href !== undefined && href !== null
      if (name === 'tabindex') return Boolean(hasTabindex)
      return false
    },
    closest() {
      return null
    },
    ...rest,
  }
}

test('Ctrl+K and Meta+K focus search regardless of case, input focus, or overlay state', () => {
  assert.equal(shouldFocusSearchOnKeydown({ key: 'k', ctrlKey: true }), true)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'K', metaKey: true }), true)
  assert.equal(
    shouldFocusSearchOnKeydown(
      { key: 'k', ctrlKey: true, target: makeEl({ tagName: 'INPUT' }) },
      { hasBlockingOverlay: true, activeElement: makeEl({ tagName: 'TEXTAREA' }) },
    ),
    true,
  )
})

test('Ctrl+K / Meta+K respect shortcutDisabled, extra modifiers, defaultPrevented, and IME', () => {
  assert.equal(shouldFocusSearchOnKeydown({ key: 'k', ctrlKey: true }, { shortcutDisabled: true }), false)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'k', ctrlKey: true, altKey: true }), false)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'k', metaKey: true, shiftKey: true }), false)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'k', ctrlKey: true, defaultPrevented: true }), false)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'k', ctrlKey: true, isComposing: true }), false)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'k', ctrlKey: true, keyCode: 229 }), false)
})

test('bare Enter focuses search on neutral body/root/div when no overlay is open', () => {
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', target: makeEl({ tagName: 'BODY' }) }), true)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', target: makeEl({ tagName: 'HTML' }) }), true)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', target: makeEl({ tagName: 'DIV', id: 'app', tabIndex: 0 }) }), true)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', target: makeEl({ tagName: 'DIV', tabIndex: -1 }) }), true)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', target: makeEl({ tagName: 'A', href: null, tabIndex: -1 }) }), true)
})

test('bare Enter is rejected with modifiers, repeat, defaultPrevented, IME, or shortcutDisabled', () => {
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', ctrlKey: true }), false)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', metaKey: true }), false)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', altKey: true }), false)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', shiftKey: true }), false)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', repeat: true }), false)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', defaultPrevented: true }), false)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', isComposing: true }), false)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', keyCode: 229 }), false)
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter' }, { shortcutDisabled: true }), false)
})

test('bare Enter is rejected when a blocking overlay is open', () => {
  assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter' }, { hasBlockingOverlay: true }), false)
})

test('bare Enter is rejected on editable elements, native controls, ARIA roles, tabindex>=0, or nested interactive ancestors', () => {
  const blockedTargets: SearchShortcutTargetLike[] = [
    makeEl({ tagName: 'INPUT' }),
    makeEl({ tagName: 'TEXTAREA' }),
    makeEl({ tagName: 'SELECT' }),
    makeEl({ tagName: 'DIV', isContentEditable: true }),
    makeEl({ tagName: 'BUTTON' }),
    makeEl({ tagName: 'A', href: 'https://example.com' }),
    makeEl({ tagName: 'SUMMARY' }),
    makeEl({ tagName: 'DIV', role: 'button' }),
    makeEl({ tagName: 'DIV', role: 'switch' }),
    makeEl({ tagName: 'DIV', role: 'tab' }),
    makeEl({ tagName: 'DIV', role: 'menuitem' }),
    makeEl({ tagName: 'DIV', role: 'option' }),
    makeEl({ tagName: 'DIV', role: 'checkbox' }),
    makeEl({ tagName: 'DIV', role: 'radio' }),
    makeEl({ tagName: 'DIV', role: 'slider' }),
    makeEl({ tagName: 'DIV', role: 'combobox' }),
    makeEl({ tagName: 'DIV', tabIndex: 0, hasTabindex: true }),
    makeEl({ tagName: 'SPAN', closest: () => ({}) }),
  ]

  for (const el of blockedTargets) {
    assert.equal(isEditableOrInteractiveTarget(el), true, `expected blocked target: ${JSON.stringify({ tag: el.tagName, role: el.getAttribute?.('role'), tabIndex: el.tabIndex })}`)
    assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter', target: el }), false)
    assert.equal(shouldFocusSearchOnKeydown({ key: 'Enter' }, { activeElement: el }), false)
  }
})

test('non-matching keys never focus search', () => {
  for (const key of ['a', 'k', '/', 'Escape', ' ', 'Tab']) {
    assert.equal(shouldFocusSearchOnKeydown({ key }), false)
  }
})

test('hasVisibleBlockingOverlay checks real project selectors and ignores display:none elements', () => {
  for (const sel of ['.modal-backdrop', '[role="dialog"]', '[aria-modal="true"]', '.work-ctx-menu', '.fselect-menu', '.ssm-backdrop', '.spatial-detail-backdrop', '.detail-pane-root', '.ssd-source-menu', '.search-suggest-pop']) {
    assert.ok(BLOCKING_OVERLAY_SELECTOR.includes(sel), `missing overlay selector: ${sel}`)
  }

  assert.equal(hasVisibleBlockingOverlay({ querySelectorAll: () => [] }), false)
  assert.equal(hasVisibleBlockingOverlay({ querySelectorAll: () => [{ getClientRects: () => ({ length: 0 }) }] }), false)
  assert.equal(hasVisibleBlockingOverlay({ querySelectorAll: () => [{ getClientRects: () => ({ length: 1 }) }] }), true)
  assert.equal(hasVisibleBlockingOverlay({ querySelectorAll: () => [{}] }), true)
})
