<!-- @role: 沉浸空间设置弹窗「详情页」面板（长视频两侧区域点击切换开关） -->
<script setup lang="ts">
import { computed } from 'vue'
import { DEFAULT_LONG_VIDEO_PREFS } from '../../composables/useAppShellState'
import type { LongVideoPreferences } from '../../types/longVideo'

const props = defineProps<{
  longVideoPrefs?: LongVideoPreferences
}>()

const emit = defineEmits<{
  (e: 'updateLongVideoPref', patch: Partial<LongVideoPreferences>): void
}>()

const edgeNavEnabled = computed(() =>
  Boolean((props.longVideoPrefs ?? DEFAULT_LONG_VIDEO_PREFS).edge_nav_enabled),
)
</script>

<template>
  <div class="sdp-root">
    <section class="sdp-section">
      <h3 class="sdp-section-title">长视频</h3>
      <div class="sdp-card">
        <div class="sdp-row" data-tip="开启后，点击长视频播放页左右两侧区域可切换上一个或下一个作品；关闭时仅可通过两侧箭头按钮切换">
          <div class="sdp-row-info">
            <span class="sdp-row-label">两侧区域点击切换</span>
            <span class="sdp-row-desc info-detail-only">
              开启后，点击长视频播放页左右两侧区域可切换上一个或下一个作品；关闭时仅可通过两侧箭头按钮切换
            </span>
          </div>
          <button type="button" class="fluent-switch" :class="{ on: edgeNavEnabled }" role="switch"
            :aria-checked="edgeNavEnabled" aria-label="两侧区域点击切换"
            @click="emit('updateLongVideoPref', { edge_nav_enabled: !edgeNavEnabled })"></button>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.sdp-root { display: flex; flex-direction: column; gap: 18px; }
.sdp-section { display: flex; flex-direction: column; gap: 8px; }
.sdp-section-title { font-size: calc(12px * var(--font-scale)); font-weight: 600; color: var(--text-muted);
  letter-spacing: 0.02em; padding: 0 2px; }
.sdp-card { border-radius: 10px; border: 1px solid var(--dialog-border); background: var(--dialog-card-bg);
  overflow: hidden; }
.sdp-row { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 13px 16px;
  border-bottom: 1px solid var(--dialog-divider); }
.sdp-row:last-child { border-bottom: none; }
.sdp-row-info { display: flex; flex-direction: column; gap: 3px; min-width: 0; flex: 1; }
.sdp-row-label { font-size: calc(13px * var(--font-scale)); font-weight: 500; color: var(--text-primary); }
.sdp-row-desc { font-size: calc(11.5px * var(--font-scale)); color: var(--text-muted); line-height: 1.4; }
</style>
