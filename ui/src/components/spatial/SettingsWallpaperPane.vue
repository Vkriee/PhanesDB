<!-- @role: 沉浸空间设置弹窗「动态壁纸」面板 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { pickWallpaperFile } from '../../api/wallpaper'
import { HOME_FAVORITES_OPACITY_LIMITS, homeFavoritesOpacityToTransparency,
  homeFavoritesTransparencyToOpacity } from '../../composables/spatial/wallpaperPrefs'
import type { HomeFavoritesEdge, WallpaperMode, WallpaperPreferences } from '../../types/system'
import SpatialFavoritesLayoutPicker from './SpatialFavoritesLayoutPicker.vue'

const props = defineProps<{
  wallpaper: WallpaperPreferences
  isLightTheme?: boolean
}>()

const emit = defineEmits<{
  (e: 'updateWallpaper', patch: Partial<WallpaperPreferences>): void
  (e: 'notify', msg: string): void
}>()

const picking = ref(false)
let pickAbort: AbortController | null = null

const MODE_OPTIONS: ReadonlyArray<{ value: WallpaperMode; label: string }> = [{ value: 'aurora', label: '内置极光' },
  { value: 'media', label: '本地媒体' }, { value: 'none', label: '关闭' }]

const hasMediaPath = computed(() => (props.wallpaper.media_path || '').trim().length > 0)

const fileBasename = computed(() => {
  const raw = (props.wallpaper.media_path || '').trim()
  if (!raw) return '未选择本地文件'
  const parts = raw.split(/[\\/]+/).filter(Boolean)
  return parts[parts.length - 1] || raw
})

const mediaKindLabel = computed(() => props.wallpaper.media_kind === 'video' ? '视频' : '图片')

const isVideoMedia = computed(() => props.wallpaper.mode === 'media' && props.wallpaper.media_kind === 'video')
const isDimDisabled = computed(() => Boolean(props.isLightTheme))
const dimTipText = computed(() => isDimDisabled.value ? '仅在深色模式下生效，当前浅色模式不叠加暗化遮罩' : '仅在深色模式下对壁纸叠加暗化遮罩，切换浅色模式后自动关闭')

const dimPercent = computed(() => Math.round((props.wallpaper.dim_opacity ?? 0) * 100))
const blurPxRounded = computed(() => Math.round(props.wallpaper.blur_px ?? 0))
const homeFavoritesTransparency = computed(() => homeFavoritesOpacityToTransparency(props.wallpaper.home_favorites_opacity))
const homeFavoritesTransparencyPercent = computed(() => Math.round(homeFavoritesTransparency.value * 100))
const playbackRateText = computed(() => `${Number(props.wallpaper.playback_rate ?? 1).toFixed(2)}x`)

function selectMode(mode: WallpaperMode): void {
  if (mode === 'none') {
    emit('updateWallpaper', { mode: 'none' })
  } else {
    emit('updateWallpaper', { enabled: true, mode })
  }
}

function onSliderInput(field: 'dim_opacity' | 'blur_px' | 'home_favorites_opacity' | 'playback_rate', event: Event): void {
  if (field === 'dim_opacity' && isDimDisabled.value) return
  const raw = Number((event.target as HTMLInputElement).value)
  if (!Number.isNaN(raw)) {
    const value = field === 'home_favorites_opacity' ? homeFavoritesTransparencyToOpacity(raw) : raw
    emit('updateWallpaper', { [field]: value })
  }
}

function onUpdateEdges(edges: HomeFavoritesEdge[]): void {
  emit('updateWallpaper', { home_favorites_edges: edges })
}

function onUpdateEdgeSpan(span: number): void {
  emit('updateWallpaper', { home_favorites_edge_span: span })
}

function clearMedia(): void {
  emit('updateWallpaper', { media_path: '', mode: 'aurora' })
}

async function onPickFile(): Promise<void> {
  if (picking.value) return
  pickAbort?.abort()
  const ac = new AbortController()
  pickAbort = ac
  picking.value = true
  try {
    const res = await pickWallpaperFile({ title: '选择动态壁纸文件' }, ac.signal)
    if (!res.cancelled && res.path) {
      emit('updateWallpaper', { enabled: true, mode: 'media', media_path: res.path, media_kind: res.media_kind })
    }
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') return
    if (err instanceof Error && err.name === 'AbortError') return
    const msg = err instanceof Error ? err.message : '选择壁纸文件失败'
    emit('notify', msg)
  } finally {
    if (pickAbort === ac) {
      pickAbort = null
      picking.value = false
    }
  }
}

onBeforeUnmount(() => {
  pickAbort?.abort()
  pickAbort = null
})
</script>

<template>
  <div class="swlp-root">
    <section class="swlp-section">
      <h3 class="swlp-section-title">壁纸模式</h3>
      <div class="swlp-card">
        <div class="swlp-row" data-tip="在沉浸空间画布底层渲染极光或本地媒体">
          <div class="swlp-row-info">
            <span class="swlp-row-label">启用动态壁纸</span>
            <span class="swlp-row-desc info-detail-only">在沉浸空间画布底层渲染极光或本地媒体</span>
          </div>
          <button type="button" class="fluent-switch" :class="{ on: wallpaper.enabled }" role="switch" :aria-checked="wallpaper.enabled" aria-label="启用动态壁纸" @click="emit('updateWallpaper', { enabled: !wallpaper.enabled })"></button>
        </div>
        <div class="swlp-row swlp-row-wrap" data-tip="切换内置极光着色背景或自定义本地文件">
          <div class="swlp-row-info">
            <span class="swlp-row-label">壁纸来源</span>
            <span class="swlp-row-desc info-detail-only">切换内置极光着色背景或自定义本地文件</span>
          </div>
          <div class="swlp-segmented" role="group" aria-label="壁纸来源">
            <button v-for="opt in MODE_OPTIONS" :key="opt.value" type="button" class="swlp-seg-btn"
              :class="{ 'is-active': wallpaper.mode === opt.value }" :aria-pressed="wallpaper.mode === opt.value"
              @click="selectMode(opt.value)">{{ opt.label }}</button>
          </div>
        </div>
      </div>
    </section>

    <section class="swlp-section">
      <h3 class="swlp-section-title">本地媒体文件</h3>
      <div class="swlp-card">
        <div class="swlp-row swlp-row-wrap">
          <div class="swlp-file-meta">
            <div class="swlp-file-head">
              <span class="swlp-file-name" :class="{ 'is-empty': !hasMediaPath }" :title="wallpaper.media_path || undefined">{{ fileBasename }}</span>
              <span v-if="hasMediaPath" class="swlp-kind-pill">{{ mediaKindLabel }}</span>
            </div>
            <span v-if="hasMediaPath" class="swlp-row-desc swlp-file-path" :title="wallpaper.media_path">{{ wallpaper.media_path }}</span>
          </div>
          <div class="swlp-file-actions">
            <button type="button" class="swlp-btn" :disabled="picking" @click="onPickFile">{{ picking ? '选择中…' : '选择文件' }}</button>
            <button v-if="hasMediaPath" type="button" class="swlp-btn swlp-btn-ghost" @click="clearMedia">清除</button>
          </div>
        </div>
      </div>
    </section>

    <section class="swlp-section">
      <h3 class="swlp-section-title">视觉调节</h3>
      <div class="swlp-card">
        <div class="swlp-slider-row" :class="{ 'is-disabled': isDimDisabled }" :data-tip="dimTipText">
          <div class="swlp-slider-head">
            <div class="swlp-slider-label-wrap">
              <span class="swlp-row-label">暗化遮罩</span>
              <span class="swlp-scope-pill">仅深色模式</span>
            </div>
            <span class="swlp-slider-value">{{ isDimDisabled ? `未生效 · ${dimPercent}%` : `${dimPercent}%` }}</span>
          </div>
          <span class="swlp-row-desc info-detail-only">{{ isDimDisabled ? '仅在深色模式下生效，当前浅色模式不叠加遮罩（已保留深色设定值）' : '仅在深色模式下对壁纸叠加暗化遮罩，浅色模式自动关闭' }}</span>
          <input class="swlp-range" type="range" min="0" max="0.9" step="0.02" :value="wallpaper.dim_opacity" :disabled="isDimDisabled" aria-label="暗化遮罩（仅深色模式生效）" @input="onSliderInput('dim_opacity', $event)" />
        </div>
        <div class="swlp-slider-row">
          <div class="swlp-slider-head">
            <span class="swlp-row-label">背景模糊</span>
            <span class="swlp-slider-value">{{ blurPxRounded }}px</span>
          </div>
          <input class="swlp-range" type="range" min="0" max="30" step="1" :value="wallpaper.blur_px" aria-label="背景模糊" @input="onSliderInput('blur_px', $event)" />
        </div>
        <div class="swlp-slider-row" data-tip="调节主页收藏夹展示视图中所有组件的透明度（0% 为完全不透明，100% 为完全透明），悬停时恢复完全不透明">
          <div class="swlp-slider-head">
            <span class="swlp-row-label">主页收藏夹透明度</span>
            <span class="swlp-slider-value">{{ homeFavoritesTransparencyPercent }}%</span>
          </div>
          <span class="swlp-row-desc info-detail-only">调节主页收藏夹展示视图中所有组件的透明度（0% 为完全不透明，100% 为完全透明），悬停时恢复完全不透明</span>
          <input class="swlp-range" type="range" :min="HOME_FAVORITES_OPACITY_LIMITS.min"
            :max="HOME_FAVORITES_OPACITY_LIMITS.max" :step="HOME_FAVORITES_OPACITY_LIMITS.step"
            :value="homeFavoritesTransparency" aria-label="主页收藏夹透明度"
            @input="onSliderInput('home_favorites_opacity', $event)" />
        </div>
        <div class="swlp-layout-row">
          <SpatialFavoritesLayoutPicker :edges="wallpaper.home_favorites_edges"
            :edge-span="wallpaper.home_favorites_edge_span" @update-edges="onUpdateEdges"
            @update-edge-span="onUpdateEdgeSpan" />
        </div>
        <div class="swlp-slider-row" :class="{ 'is-disabled': !isVideoMedia }">
          <div class="swlp-slider-head">
            <span class="swlp-row-label">播放倍速</span>
            <span class="swlp-slider-value">{{ playbackRateText }}</span>
          </div>
          <input class="swlp-range" type="range" min="0.25" max="2.0" step="0.05" :value="wallpaper.playback_rate" :disabled="!isVideoMedia" aria-label="播放倍速" @input="onSliderInput('playback_rate', $event)" />
        </div>
      </div>
    </section>

    <section class="swlp-section">
      <h3 class="swlp-section-title">省电与音频</h3>
      <div class="swlp-card">
        <div class="swlp-row" data-tip="播放本地视频壁纸时默认关闭音轨">
          <div class="swlp-row-info">
            <span class="swlp-row-label">静音播放</span>
            <span class="swlp-row-desc info-detail-only">播放本地视频壁纸时默认关闭音轨</span>
          </div>
          <button type="button" class="fluent-switch" :class="{ on: wallpaper.muted }" role="switch" :aria-checked="wallpaper.muted" aria-label="静音播放" @click="emit('updateWallpaper', { muted: !wallpaper.muted })"></button>
        </div>
        <div class="swlp-row" data-tip="窗口不可见时暂停解码以降低 GPU 与功耗占用">
          <div class="swlp-row-info">
            <span class="swlp-row-label">隐藏或切后台自动暂停</span>
            <span class="swlp-row-desc info-detail-only">窗口不可见时暂停解码以降低 GPU 与功耗占用</span>
          </div>
          <button type="button" class="fluent-switch" :class="{ on: wallpaper.pause_when_hidden }" role="switch" :aria-checked="wallpaper.pause_when_hidden" aria-label="隐藏或切后台自动暂停" @click="emit('updateWallpaper', { pause_when_hidden: !wallpaper.pause_when_hidden })"></button>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.swlp-root { display: flex; flex-direction: column; gap: 18px; }
.swlp-section { display: flex; flex-direction: column; gap: 8px; }
.swlp-section-title { font-size: calc(12px * var(--font-scale)); font-weight: 600; color: var(--text-muted); letter-spacing: 0.02em;
  padding: 0 2px; }
.swlp-card { border-radius: 10px; border: 1px solid var(--dialog-border); background: var(--dialog-card-bg); overflow: hidden; }
.swlp-row { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 13px 16px;
  border-bottom: 1px solid var(--dialog-divider); }
.swlp-row:last-child { border-bottom: none; }
.swlp-row-wrap { flex-wrap: wrap; }
.swlp-row-info { display: flex; flex-direction: column; gap: 3px; min-width: 0; flex: 1; }
.swlp-row-label { font-size: calc(13px * var(--font-scale)); font-weight: 500; color: var(--text-primary); }
.swlp-row-desc { font-size: calc(11.5px * var(--font-scale)); color: var(--text-muted); line-height: 1.4; }
.swlp-segmented { display: inline-grid; grid-template-columns: repeat(3, minmax(64px, auto)); gap: 3px; padding: 3px; border-radius: 8px;
  background: var(--dialog-seg-track-bg); border: 1px solid var(--dialog-border); flex-shrink: 0; }
.swlp-seg-btn { height: 26px; padding: 0 11px; border-radius: 6px; border: 1px solid transparent; background: transparent;
  color: var(--text-secondary); font-size: calc(12px * var(--font-scale)); font-weight: 500; white-space: nowrap; cursor: pointer;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease; }
.swlp-seg-btn:hover { background: var(--bg-hover); color: var(--text-primary); }
.swlp-seg-btn.is-active { background: var(--dialog-seg-active-bg); border-color: var(--dialog-border); color: var(--text-primary); }
.swlp-file-meta { display: flex; flex-direction: column; gap: 3px; min-width: 0; flex: 1; }
.swlp-file-head { display: flex; align-items: center; gap: 8px; min-width: 0; }
.swlp-file-name { font-size: calc(13px * var(--font-scale)); font-weight: 500; color: var(--text-primary); overflow: hidden;
  text-overflow: ellipsis; white-space: nowrap; }
.swlp-file-name.is-empty { color: var(--text-muted); font-weight: 400; }
.swlp-kind-pill { flex-shrink: 0; padding: 1px 7px; border-radius: 999px; background: var(--accent-soft);
  border: 1px solid var(--accent-border); color: var(--text-link); font-size: calc(10.5px * var(--font-scale)); font-weight: 600; }
.swlp-file-path { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.swlp-file-actions { display: flex; align-items: center; gap: 8px; flex-shrink: 0; }
.swlp-btn { height: 30px; padding: 0 13px; border-radius: 7px; border: 1px solid var(--border-strong); background: var(--bg-elevated);
  color: var(--text-primary); font-size: calc(12px * var(--font-scale)); font-weight: 500; white-space: nowrap; cursor: pointer;
  transition: background-color 0.14s ease, border-color 0.14s ease, opacity 0.14s ease; }
.swlp-btn:hover:not(:disabled) { background: var(--bg-hover); border-color: var(--accent-border); }
.swlp-btn:disabled { opacity: 0.55; cursor: default; }
.swlp-btn-ghost { background: transparent; border-color: var(--border-subtle); color: var(--text-secondary); }
.swlp-btn-ghost:hover:not(:disabled) { color: var(--status-danger); border-color: var(--status-danger-border); background: var(--status-danger-bg); }
.swlp-slider-row { display: flex; flex-direction: column; gap: 8px; padding: 13px 16px; border-bottom: 1px solid var(--dialog-divider);
  transition: opacity 0.14s ease; }
.swlp-slider-row:last-child { border-bottom: none; }
.swlp-layout-row { padding: 13px 16px; border-bottom: 1px solid var(--dialog-divider); }
.swlp-slider-row.is-disabled { opacity: 0.5; }
.swlp-slider-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.swlp-slider-label-wrap { display: flex; align-items: center; gap: 8px; min-width: 0; }
.swlp-scope-pill { flex-shrink: 0; padding: 1px 7px; border-radius: 999px; background: var(--bg-elevated);
  border: 1px solid var(--border-subtle); color: var(--text-muted); font-size: calc(10.5px * var(--font-scale)); font-weight: 500;
  line-height: 1.4; }
.swlp-slider-value { font-size: calc(12px * var(--font-scale)); font-weight: 500; color: var(--text-secondary); font-variant-numeric: tabular-nums; }
.swlp-range { width: 100%; height: 4px; border-radius: 999px; background: var(--border-strong); accent-color: var(--accent); cursor: pointer; }
.swlp-range:disabled { cursor: default; }
</style>
