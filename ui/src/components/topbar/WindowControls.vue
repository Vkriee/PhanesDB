<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { postHostMessage } from '../../api'
import { ICONS } from '../../icons'

const isMaximized = ref(false)

function onWinBtn(action: 'minimize' | 'toggle_maximize' | 'close') {
  if (!postHostMessage(action)) {
    if (action === 'close') window.close()
  }
}

function onHostMessage(ev: MessageEvent) {
  if (ev.data === 'window_state:maximized') {
    isMaximized.value = true
  } else if (ev.data === 'window_state:normal') {
    isMaximized.value = false
  }
}

onMounted(() => {
  ;(window as any).chrome?.webview?.addEventListener?.('message', onHostMessage)
  postHostMessage('query_window_state')
})

onBeforeUnmount(() => {
  ;(window as any).chrome?.webview?.removeEventListener?.('message', onHostMessage)
})
</script>

<template>
  <div class="win-btns">
    <button
      type="button"
      class="win-btn"
      data-tip="最小化"
      @click="onWinBtn('minimize')"
      v-html="ICONS.winMin"
    ></button>
    <button
      type="button"
      class="win-btn"
      :data-tip="isMaximized ? '向下还原' : '最大化'"
      @click="onWinBtn('toggle_maximize')"
      v-html="isMaximized ? ICONS.winRestore : ICONS.winMax"
    ></button>
    <button
      type="button"
      class="win-btn close"
      data-tip="关闭"
      @click="onWinBtn('close')"
      v-html="ICONS.winClose"
    ></button>
  </div>
</template>

<style scoped>
.win-btns {
  display: flex;
  height: 100%;
  align-items: stretch;
  margin-left: 4px;
}
.win-btn {
  width: 46px;
  height: 100%;
  background: transparent;
  border: none;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--text-primary);
  opacity: 0.88;
  cursor: pointer;
  transition: background 0.12s ease, color 0.12s ease, opacity 0.12s ease;
}
.win-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
  opacity: 1;
}
.win-btn.close:hover {
  background: var(--win-close-hover-bg);
  color: var(--media-fg);
  opacity: 1;
}
</style>
