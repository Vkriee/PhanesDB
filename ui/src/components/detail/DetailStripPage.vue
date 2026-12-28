<!-- @role: 条漫单页：图片/GIF/视频渲染与重试 -->
<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { mediaUrl, thumbUrl } from '../../api'
import { ICONS } from '../../icons'
import type { MediaFileItem } from '../../types'

const props = defineProps<{
  workRowId: number
  source: string
  media: MediaFileItem | null
  width: number
  height: number
  /** 已获得加载槽位（离开窗口且未完成时会被撤销，从而取消请求） */
  granted: boolean
  /** 已进入落地窗口，视频可升级为 preload=auto */
  landed: boolean
  /** 允许播放（视口内且并发未超限，非飞行态） */
  playing: boolean
}>()

const emit = defineEmits<{
  (e: 'loaded', w: number, h: number): void
  (e: 'failed'): void
  (e: 'retry'): void
}>()

const loaded = ref(false)
const failed = ref(false)
const userPaused = ref(false)
const videoEl = ref<HTMLVideoElement | null>(null)
const gifImgEl = ref<HTMLImageElement | null>(null)
const freezeCanvas = ref<HTMLCanvasElement | null>(null)
let loadToken = 0

const type = computed(() => props.media?.media_type || 'image')
const isVideo = computed(() => type.value === 'video')
const isGif = computed(() => type.value === 'gif')
const isDynamic = computed(() => isVideo.value || isGif.value)
const mediaIndex = computed(() => props.media?.media_index ?? 0)
const fullSrc = computed(() => mediaUrl(props.workRowId, mediaIndex.value, props.source))
const thumbSrc = computed(() => thumbUrl(props.workRowId, mediaIndex.value, 420, props.source))
const shouldPlay = computed(() => props.playing && !userPaused.value)
const frozen = computed(() => isGif.value && loaded.value && !shouldPlay.value)

function onImgLoad(ev: Event) {
  if (!props.granted) return
  const img = ev.target as HTMLImageElement
  const token = loadToken
  const commit = () => {
    if (token !== loadToken || !props.granted || !img.isConnected) return
    if (!(img.naturalWidth > 0 && img.naturalHeight > 0)) {
      onFail()
      return
    }
    loaded.value = true
    emit('loaded', img.naturalWidth, img.naturalHeight)
  }
  const onDecodeError = () => {
    if (token !== loadToken || !props.granted || !img.isConnected) return
    // 部分浏览器对特殊格式/动图 decode() 可能 reject；若已有有效像素则回退展示，否则转入可重试失败态
    if (img.complete && img.naturalWidth > 0 && img.naturalHeight > 0) {
      loaded.value = true
      emit('loaded', img.naturalWidth, img.naturalHeight)
    } else {
      onFail()
    }
  }
  if (typeof img.decode === 'function') img.decode().then(commit, onDecodeError)
  else commit()
}

function onFail() {
  if (!props.granted) return
  failed.value = true
  emit('failed')
}

function onRetry() {
  loadToken++
  failed.value = false
  loaded.value = false
  emit('retry')
}

function onVideoMeta() {
  if (!props.granted) return
  const v = videoEl.value
  if (!v) return
  loaded.value = true
  emit('loaded', v.videoWidth, v.videoHeight)
  syncVideoPlayback()
}

function syncVideoPlayback() {
  const v = videoEl.value
  if (!v || !loaded.value) return
  if (shouldPlay.value) {
    void v.play().catch(() => {})
  } else {
    v.pause()
  }
}

function onDynamicClick() {
  if (!isDynamic.value || failed.value || !loaded.value) return
  userPaused.value = !userPaused.value
}

// GIF 暂停/出视口：把当前帧绘制到覆盖 canvas（Chromium 可取到当前帧）；失败则退化为隐藏动图显示缩略图
watch(frozen, async (isFrozen) => {
  if (!isFrozen) return
  await nextTick()
  const img = gifImgEl.value
  const cv = freezeCanvas.value
  if (!img || !cv || !img.naturalWidth) return
  cv.width = img.naturalWidth
  cv.height = img.naturalHeight
  cv.getContext('2d')?.drawImage(img, 0, 0)
})

watch(
  () => [props.granted, fullSrc.value, props.media] as const,
  ([isGranted, src, media], prev) => {
    const prevGranted = prev?.[0] ?? false
    const prevSrc = prev?.[1]
    if (!isGranted || src !== prevSrc || (isGranted && !prevGranted)) {
      loadToken++
      loaded.value = false
      failed.value = false
    }
    if (isGranted && !media) {
      emit('failed')
    }
  },
  { immediate: true },
)

watch(shouldPlay, syncVideoPlayback)
</script>

<template>
  <div
    class="strip-page"
    :class="{ 'is-dynamic': isDynamic, 'is-paused': isDynamic && loaded && userPaused }"
    :style="{ width: `${width}px`, height: `${height}px` }"
    @click="onDynamicClick"
  >
    <template v-if="granted && media && !failed">
      <img
        v-if="!loaded && !isVideo"
        class="strip-layer strip-thumb"
        :src="thumbSrc"
        decoding="async"
        draggable="false"
        alt=""
      />

      <video
        v-if="isVideo"
        ref="videoEl"
        class="strip-layer strip-media"
        :src="fullSrc"
        :poster="thumbSrc"
        :preload="landed ? 'auto' : 'metadata'"
        muted
        loop
        playsinline
        disablepictureinpicture
        disableremoteplayback
        controlslist="nodownload nofullscreen noremoteplayback"
        @contextmenu.prevent
        @loadedmetadata="onVideoMeta"
        @error="onFail"
      ></video>

      <template v-else>
        <img
          ref="gifImgEl"
          class="strip-layer strip-media"
          :class="{ 'is-loaded': loaded }"
          :src="fullSrc"
          decoding="async"
          draggable="false"
          alt=""
          @load="onImgLoad"
          @error="onFail"
        />
        <canvas v-show="frozen" ref="freezeCanvas" class="strip-layer strip-freeze"></canvas>
      </template>
    </template>

    <div v-if="failed" class="strip-fail">
      <span>{{ isVideo ? '无法播放' : '加载失败' }}</span>
      <button type="button" @click.stop="onRetry">重试</button>
    </div>
    <div v-else-if="granted && !media" class="strip-fail"><span>页面缺失</span></div>

    <div v-if="isDynamic && loaded && userPaused" class="strip-pause-badge" aria-hidden="true">
      <span v-html="ICONS.vidPlay"></span>
    </div>
  </div>
</template>

<style scoped>
.strip-page {
  position: relative;
  display: block;
  flex-shrink: 0;
  overflow: hidden;
  background: var(--detail-viewport-bg);
  user-select: none;
}
.strip-page.is-dynamic { cursor: pointer; }
.strip-layer {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: fill;
  display: block;
  pointer-events: none;
}
.strip-thumb { filter: blur(0.5px); }
.strip-media { opacity: 0; transition: opacity 0.12s ease-out; }
.strip-media.is-loaded { opacity: 1; }
video.strip-media { opacity: 1; }
.strip-fail {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  color: var(--text-secondary);
  font-size: 13px;
}
.strip-fail button {
  padding: 4px 14px;
  border-radius: 6px;
  border: 1px solid var(--border-strong);
  background: var(--detail-float-bg);
  color: var(--text-primary);
  cursor: pointer;
}
.strip-pause-badge {
  position: absolute;
  left: 50%;
  top: 50%;
  width: 56px;
  height: 56px;
  margin: -28px 0 0 -28px;
  border-radius: 50%;
  background: var(--media-scrim);
  color: var(--media-fg);
  display: flex;
  align-items: center;
  justify-content: center;
  pointer-events: none;
}
.strip-pause-badge :deep(svg) { width: 26px; height: 26px; }
</style>
