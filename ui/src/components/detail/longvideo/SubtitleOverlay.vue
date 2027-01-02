<!-- @role: 长视频外挂字幕叠加层（随控制栏显隐平滑上移避让） -->
<script setup lang="ts">
defineProps<{
  text: string
  controlsVisible: boolean
}>()
</script>

<template>
  <div class="long-video-subtitle-layer" :class="{ 'controls-visible': controlsVisible }" aria-live="polite">
    <Transition name="lv-sub-fade">
      <div v-if="text" class="long-video-subtitle-cue">{{ text }}</div>
    </Transition>
  </div>
</template>

<style scoped>
.long-video-subtitle-layer {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 20px;
  display: flex;
  justify-content: center;
  padding: 0 24px;
  pointer-events: none;
  z-index: 16;
  transition: transform 0.22s ease;
}

.long-video-subtitle-layer.controls-visible {
  transform: translateY(-56px);
}

.long-video-subtitle-cue {
  max-width: min(84%, 920px);
  padding: 4px 12px;
  border-radius: 6px;
  background: color-mix(in srgb, var(--media-scrim-strong) 74%, transparent);
  color: var(--media-fg);
  font-size: clamp(14px, 1.8vw, 22px);
  line-height: 1.42;
  text-align: center;
  white-space: pre-line;
  word-break: break-word;
  text-shadow: var(--shadow-media);
}

.lv-sub-fade-enter-active,
.lv-sub-fade-leave-active {
  transition: opacity 0.14s ease;
}

.lv-sub-fade-enter-from,
.lv-sub-fade-leave-to {
  opacity: 0;
}
</style>
