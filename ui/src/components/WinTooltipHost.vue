<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref } from 'vue'

/**
 * 全局 Windows 10 原生风格悬停提示宿主 (1:1 对标 windows悬停提示.png)
 * - 自动接管全应用所有带 `data-tip` 或 `title` 属性的控件，彻底屏蔽浏览器原生白框 title 提示
 * - 深炭灰圆角矩形 (#2c2c2c, 1px 微亮边, 5px 圆角, 柔和阴影)
 */
const visible = ref(false)
const tipText = ref('')
const tipPos = ref({ left: 0, top: 0 })
const tipEl = ref<HTMLElement | null>(null)

let activeTarget: HTMLElement | null = null
let showTimer: ReturnType<typeof setTimeout> | null = null
let ncTipTimer: ReturnType<typeof setTimeout> | null = null
let lastAnchorRect: DOMRect | null = null
let lastMouseX = 0
let lastMouseY = 0
const NATIVE_CAPTION_W = 142
const NATIVE_CAPTION_H = 48

function extractTipElement(node: EventTarget | null): { el: HTMLElement; text: string } | null {
  let cur = node as HTMLElement | null
  while (cur && cur !== document.body && cur !== document.documentElement) {
    if (cur.nodeType === 1) {
      const rawTitle = cur.getAttribute('title')
      if (rawTitle !== null) {
        if (rawTitle.trim()) {
          cur.setAttribute('data-tip', rawTitle.trim())
        }
        cur.removeAttribute('title')
      }
      const dt = cur.getAttribute('data-tip')
      if (dt && dt.trim()) {
        return { el: cur, text: dt.trim() }
      }
    }
    cur = cur.parentElement
  }
  return null
}

function hideTip() {
  if (showTimer) {
    clearTimeout(showTimer)
    showTimer = null
  }
  if (ncTipTimer) {
    clearTimeout(ncTipTimer)
    ncTipTimer = null
  }
  visible.value = false
  activeTarget = null
}

async function showNativeCaptionTip(kind: 'min' | 'max' | 'restore' | 'close') {
  hideTip()
  const cfg: Record<string, { text: string; slotFromRight: number }> = {
    min: { text: '最小化', slotFromRight: 2.5 },
    max: { text: '最大化', slotFromRight: 1.5 },
    restore: { text: '向下还原', slotFromRight: 1.5 },
    close: { text: '隐藏到系统托盘', slotFromRight: 0.5 },
  }
  const info = cfg[kind]
  if (!info) return
  ncTipTimer = setTimeout(async () => {
    tipText.value = info.text
    visible.value = true
    await nextTick()
    const tw = tipEl.value?.getBoundingClientRect().width || 64
    const centerX = window.innerWidth - info.slotFromRight * 46
    const left = Math.min(window.innerWidth - tw - 8, Math.max(8, centerX - tw / 2))
    // 严格置于顶栏按钮下方未裁剪区域内，绝不被原生标题栏按钮遮挡
    tipPos.value = { left: Math.round(left), top: 52 }
  }, 360)
}

function onHostMessage(ev: MessageEvent) {
  const msg = String(ev.data || '')
  if (msg === 'nc_hover:min') showNativeCaptionTip('min')
  else if (msg === 'nc_hover:max') showNativeCaptionTip('max')
  else if (msg === 'nc_hover:restore') showNativeCaptionTip('restore')
  else if (msg === 'nc_hover:close') showNativeCaptionTip('close')
  else if (msg === 'nc_hover:none') hideTip()
}

async function placeTip() {
  if (!activeTarget || !document.body.contains(activeTarget)) {
    hideTip()
    return
  }
  const latestText = activeTarget.getAttribute('data-tip')?.trim() || tipText.value
  if (!latestText) {
    hideTip()
    return
  }
  tipText.value = latestText
  lastAnchorRect = activeTarget.getBoundingClientRect()
  visible.value = true
  await nextTick()

  const box = tipEl.value?.getBoundingClientRect()
  const tw = box?.width || 96
  const th = box?.height || 28
  const anchor = lastAnchorRect

  // 默认贴近控件上方；若贴近顶栏则显示在控件下方，并避开右上角原生标题栏按钮裁剪禁区防止被遮挡
  let left = anchor.width > 220 ? lastMouseX + 10 : anchor.left + (anchor.width - tw) / 2
  let top = anchor.top - th - 7
  if (top < 8) {
    top = anchor.bottom + 7
  }
  left = Math.min(window.innerWidth - tw - 8, Math.max(8, left))
  if (top < NATIVE_CAPTION_H + 2 && left + tw > window.innerWidth - NATIVE_CAPTION_W) {
    top = Math.max(NATIVE_CAPTION_H + 4, anchor.bottom + 7)
  }
  if (top + th > window.innerHeight - 8) {
    top = Math.max(8, lastMouseY - th - 10)
  }

  tipPos.value = {
    left: Math.round(left),
    top: Math.round(top),
  }
}

function onMouseOver(ev: MouseEvent) {
  lastMouseX = ev.clientX
  lastMouseY = ev.clientY
  const found = extractTipElement(ev.target)
  if (!found) {
    if (activeTarget) hideTip()
    return
  }
  if (found.el === activeTarget) {
    if (visible.value && found.text !== tipText.value) {
      tipText.value = found.text
    }
    return
  }

  hideTip()
  activeTarget = found.el
  tipText.value = found.text
  showTimer = setTimeout(() => {
    placeTip()
  }, 340)
}

function onMouseMove(ev: MouseEvent) {
  lastMouseX = ev.clientX
  lastMouseY = ev.clientY
  if (activeTarget && !document.body.contains(activeTarget)) {
    hideTip()
  }
}

function onDismiss() {
  if (visible.value || showTimer) {
    hideTip()
  }
}

onMounted(() => {
  document.addEventListener('mouseover', onMouseOver, true)
  document.addEventListener('mousemove', onMouseMove, { passive: true })
  document.addEventListener('mousedown', onDismiss, true)
  document.addEventListener('wheel', onDismiss, { passive: true, capture: true })
  document.addEventListener('keydown', onDismiss, true)
  document.addEventListener('scroll', onDismiss, { passive: true, capture: true })
  window.addEventListener('blur', onDismiss)
  ;(window as any).chrome?.webview?.addEventListener?.('message', onHostMessage)
})

onBeforeUnmount(() => {
  hideTip()
  document.removeEventListener('mouseover', onMouseOver, true)
  document.removeEventListener('mousemove', onMouseMove)
  document.removeEventListener('mousedown', onDismiss, true)
  document.removeEventListener('wheel', onDismiss, true)
  document.removeEventListener('keydown', onDismiss, true)
  document.removeEventListener('scroll', onDismiss, true)
  window.removeEventListener('blur', onDismiss)
  ;(window as any).chrome?.webview?.removeEventListener?.('message', onHostMessage)
})
</script>

<template>
  <Teleport to="body">
    <Transition name="win-tip-fade">
      <div
        v-if="visible && tipText"
        ref="tipEl"
        class="win10-tooltip"
        :style="{ left: `${tipPos.left}px`, top: `${tipPos.top}px` }"
      >
        {{ tipText }}
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.win10-tooltip {
  position: fixed;
  z-index: 9999;
  max-width: 340px;
  background: var(--bg-menu);
  backdrop-filter: blur(22px) saturate(145%);
  border: 1px solid var(--border-menu);
  border-radius: 6px;
  padding: 5px 10px;
  color: var(--text-primary);
  font-size: 12px;
  line-height: 1.38;
  letter-spacing: 0.1px;
  box-shadow: var(--shadow-menu);
  pointer-events: none;
  white-space: pre-wrap;
  word-break: break-word;
}

.win-tip-fade-enter-active {
  transition: opacity 0.11s ease;
}
.win-tip-fade-leave-active {
  transition: opacity 0.07s ease;
}
.win-tip-fade-enter-from,
.win-tip-fade-leave-to {
  opacity: 0;
}
</style>
