<!-- @role: 长视频弹幕 Canvas 渲染叠加层（pointer-events 穿透） -->
<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'

const emit = defineEmits<{
  (e: 'canvasReady', el: HTMLCanvasElement | null): void
}>()

const canvasEl = ref<HTMLCanvasElement | null>(null)

onMounted(() => {
  emit('canvasReady', canvasEl.value)
})

onBeforeUnmount(() => {
  emit('canvasReady', null)
})
</script>

<template>
  <canvas ref="canvasEl" class="long-video-danmaku-canvas" aria-hidden="true"></canvas>
</template>

<style scoped>
.long-video-danmaku-canvas {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
  z-index: 12;
}
</style>
