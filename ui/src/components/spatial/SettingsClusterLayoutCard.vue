<!-- @role: 沉浸空间设置弹窗「图库聚簇」宽屏画布边距配置卡片 -->
<script setup lang="ts">
defineProps<{
  wideCanvas: boolean
}>()

const emit = defineEmits<{
  (e: 'updateWideCanvas', next: boolean): void
}>()
</script>

<template>
  <div class="sclc-card">
    <div class="sclc-row" data-tip="开启后取消图库居中宽度上限，更充分地利用宽屏左右空间；关闭时保持默认居中边距">
      <div class="sclc-row-info">
        <span class="sclc-row-label">宽屏铺开图库画布</span>
        <span class="sclc-row-desc info-detail-only">
          开启后取消图库居中宽度上限，更充分地利用宽屏左右空间；关闭时保持默认居中边距
        </span>
      </div>
      <button type="button" class="fluent-switch" :class="{ on: wideCanvas }" role="switch"
        :aria-checked="wideCanvas" aria-label="宽屏铺开图库画布"
        @click="emit('updateWideCanvas', !wideCanvas)"></button>
    </div>
  </div>
</template>

<style scoped>
.sclc-card { border-radius: 10px; border: 1px solid var(--dialog-border); background: var(--dialog-card-bg);
  overflow: hidden; }

.sclc-row { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 13px 16px; }

.sclc-row-info { display: flex; flex-direction: column; gap: 3px; min-width: 0; flex: 1; }

.sclc-row-label { font-size: calc(13px * var(--font-scale)); font-weight: 500; color: var(--text-primary); }

.sclc-row-desc { font-size: calc(11.5px * var(--font-scale)); color: var(--text-muted); line-height: 1.4; }
</style>
