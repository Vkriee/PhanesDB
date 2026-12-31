<!-- @role: 顶栏右上动态壁纸模式与遮罩快切气泡 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { pickWallpaperFile } from '../../api/wallpaper'
import { HOME_FAVORITES_OPACITY_LIMITS, homeFavoritesOpacityToTransparency,
  homeFavoritesTransparencyToOpacity } from '../../composables/spatial/wallpaperPrefs'
import { ESCAPE_PRIORITY, useEscapeHandler } from '../../composables/useEscapeStack'
import { ICONS } from '../../icons'
import type { HomeFavoritesEdge, WallpaperMode, WallpaperPreferences } from '../../types'
import SpatialFavoritesLayoutPicker from './SpatialFavoritesLayoutPicker.vue'

const props = defineProps<{
  open: boolean
  wallpaper: WallpaperPreferences
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'updateWallpaper', patch: Partial<WallpaperPreferences>): void
  (e: 'openWallpaperSettings'): void
  (e: 'notify', msg: string): void
}>()

const popoverRef = ref<HTMLElement | null>(null)
const picking = ref(false)
let pickAbort: AbortController | null = null

const modeOptions: Array<{ value: Exclude<WallpaperMode, 'none'>; label: string }> = [{ value: 'aurora', label: '极光' },
  { value: 'media', label: '本地媒体' }]

const fileBasename = computed(() => {
  const raw = (props.wallpaper.media_path || '').trim()
  if (!raw) return '未选择本地文件'
  const parts = raw.split(/[\\/]+/).filter(Boolean)
  return parts[parts.length - 1] || raw
})

const isVideoMedia = computed(() => props.wallpaper.mode === 'media' && props.wallpaper.media_kind === 'video')
const homeFavoritesTransparency = computed(() => homeFavoritesOpacityToTransparency(props.wallpaper.home_favorites_opacity))
const homeFavoritesTransparencyPercent = computed(() => Math.round(homeFavoritesTransparency.value * 100))

function onHomeFavoritesTransparencyInput(event: Event): void {
  const raw = Number((event.target as HTMLInputElement).value)
  if (!Number.isNaN(raw)) {
    emit('updateWallpaper', { home_favorites_opacity: homeFavoritesTransparencyToOpacity(raw) })
  }
}

function onUpdateEdges(edges: HomeFavoritesEdge[]): void {
  emit('updateWallpaper', { home_favorites_edges: edges })
}

function onUpdateEdgeSpan(span: number): void {
  emit('updateWallpaper', { home_favorites_edge_span: span })
}

function selectMode(mode: Exclude<WallpaperMode, 'none'>): void {
  emit('updateWallpaper', { enabled: true, mode })
}

function toggleEnabled(): void {
  const nextEnabled = !props.wallpaper.enabled
  if (nextEnabled && props.wallpaper.mode === 'none') {
    emit('updateWallpaper', { enabled: true, mode: 'aurora' })
    return
  }
  emit('updateWallpaper', { enabled: nextEnabled })
}

function toggleMuted(): void {
  emit('updateWallpaper', { muted: !props.wallpaper.muted })
}

function onOpenSettings(): void {
  emit('openWallpaperSettings')
  emit('close')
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

function onDocumentPointerDown(e: PointerEvent): void {
  if (!props.open) return
  const target = e.target as Element | null
  if (!target) return
  if (popoverRef.value?.contains(target)) return
  if (target.closest('[aria-label="动态壁纸"]')) return
  emit('close')
}

useEscapeHandler({
  priority: ESCAPE_PRIORITY.OVERLAY,
  enabled: () => props.open,
  onEscape: () => {
    emit('close')
  },
})

function bindListeners(active: boolean): void {
  if (active) {
    document.addEventListener('pointerdown', onDocumentPointerDown)
  } else {
    document.removeEventListener('pointerdown', onDocumentPointerDown)
  }
}

watch(() => props.open, (isOpen) => bindListeners(isOpen), { immediate: true })

onBeforeUnmount(() => {
  bindListeners(false)
  pickAbort?.abort()
  pickAbort = null
})
</script>

<template>
  <Transition name="spatial-pop-fade">
    <div v-if="open" ref="popoverRef" class="swp-popover" role="dialog" aria-label="动态壁纸设置" @wheel.stop>
      <div class="swp-header">
        <div class="swp-title-wrap">
          <span class="swp-ico" aria-hidden="true" v-html="ICONS.palette"></span>
          <span class="swp-title">动态壁纸</span>
        </div>

        <div class="swp-header-actions">
          <button type="button" class="swp-switch" :class="{ 'is-on': wallpaper.enabled }" role="switch"
            :aria-checked="wallpaper.enabled" aria-label="启用动态壁纸" @click="toggleEnabled">
            <span class="swp-switch-thumb"></span>
          </button>

          <button type="button" class="swp-link-btn" @click="onOpenSettings">
            设置
          </button>
        </div>
      </div>

      <div class="swp-segmented" role="group" aria-label="壁纸模式">
        <button v-for="opt in modeOptions" :key="opt.value" type="button" class="swp-seg-btn"
          :class="{ 'is-active': wallpaper.mode === opt.value }" :aria-pressed="wallpaper.mode === opt.value"
          @click="selectMode(opt.value)">
          {{ opt.label }}
        </button>
      </div>

      <div class="swp-file-row">
        <span class="swp-file-name" :title="wallpaper.media_path || undefined">
          {{ fileBasename }}
        </span>
        <button type="button" class="swp-file-btn" :disabled="picking" @click="onPickFile">
          {{ picking ? '选择中…' : '选择文件' }}
        </button>
      </div>

      <div class="swp-slider-row" data-tip="调节主页收藏夹展示视图中所有组件的透明度（0% 为完全不透明，100% 为完全透明），悬停时恢复完全不透明">
        <div class="swp-slider-head">
          <span class="swp-label">主页收藏夹透明度</span>
          <span class="swp-slider-value">{{ homeFavoritesTransparencyPercent }}%</span>
        </div>
        <input class="swp-range" type="range" :min="HOME_FAVORITES_OPACITY_LIMITS.min"
          :max="HOME_FAVORITES_OPACITY_LIMITS.max" :step="HOME_FAVORITES_OPACITY_LIMITS.step"
          :value="homeFavoritesTransparency" aria-label="主页收藏夹透明度" @input="onHomeFavoritesTransparencyInput" />
      </div>

      <div class="swp-layout-row">
        <SpatialFavoritesLayoutPicker compact :edges="wallpaper.home_favorites_edges"
          :edge-span="wallpaper.home_favorites_edge_span" @update-edges="onUpdateEdges"
          @update-edge-span="onUpdateEdgeSpan" />
      </div>

      <div v-if="isVideoMedia" class="swp-mute-row">
        <span class="swp-label">视频静音</span>
        <button type="button" class="swp-switch" :class="{ 'is-on': wallpaper.muted }" role="switch"
          :aria-checked="wallpaper.muted" aria-label="视频静音" @click="toggleMuted">
          <span class="swp-switch-thumb"></span>
        </button>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
.swp-popover { position: fixed; top: 52px; right: 108px; width: 320px; max-height: calc(100vh - 72px); overflow-y: auto; z-index: 110; pointer-events: auto; display: flex;
  flex-direction: column; gap: 12px; padding: 14px; border-radius: 14px; background: var(--dialog-card-bg);
  border: 1px solid var(--dialog-border); box-shadow: var(--shadow-menu); }

.swp-header { display: flex; align-items: center; justify-content: space-between; gap: 10px; }

.swp-title-wrap { display: flex; align-items: center; gap: 7px; min-width: 0; }

.swp-ico { display: inline-flex; align-items: center; justify-content: center; color: var(--accent); line-height: 0; }

.swp-ico :deep(svg) { width: 16px; height: 16px; display: block; }

.swp-title { font-size: calc(13.5px * var(--font-scale)); font-weight: 600; color: var(--text-primary); }

.swp-header-actions { display: flex; align-items: center; gap: 8px; flex-shrink: 0; }

.swp-link-btn { border: none; background: transparent; padding: 3px 6px; border-radius: 6px; color: var(--text-link);
  font-size: calc(12px * var(--font-scale)); font-weight: 500; cursor: pointer; transition: background-color 0.14s ease, color 0.14s ease; }

.swp-link-btn:hover { background: var(--bg-hover); color: var(--text-primary); }

.swp-switch { position: relative; width: 34px; height: 18px; padding: 0; border-radius: 999px; border: 1px solid var(--border-control);
  background: var(--switch-track-bg); cursor: pointer; flex-shrink: 0; transition: background-color 0.16s ease, border-color 0.16s ease; }

.swp-switch.is-on { background: var(--accent); border-color: var(--accent); }

.swp-switch-thumb { position: absolute; top: 2px; left: 2px; width: 12px; height: 12px; border-radius: 50%;
  background: var(--switch-thumb-bg); transition: transform 0.16s cubic-bezier(0.22, 1, 0.36, 1); }

.swp-switch.is-on .swp-switch-thumb { transform: translateX(16px); }

.swp-segmented { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 4px; padding: 3px; border-radius: 10px;
  background: color-mix(in srgb, var(--bg-input) 80%, transparent); border: 1px solid var(--border-subtle); }

.swp-seg-btn { height: 28px; border: 1px solid transparent; border-radius: 7px; background: transparent; color: var(--text-secondary);
  font-size: calc(12px * var(--font-scale)); font-weight: 500; cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease, border-color 0.15s ease; }

.swp-seg-btn:hover { color: var(--text-primary); background: var(--bg-hover); }

.swp-seg-btn.is-active { background: var(--accent-soft); border-color: var(--accent-border); color: var(--text-primary); }

.swp-file-row { display: flex; align-items: center; gap: 8px; padding: 7px 8px 7px 10px; border-radius: 10px;
  border: 1px solid var(--border-subtle); background: color-mix(in srgb, var(--spatial-surface-float) 65%, transparent); }

.swp-file-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  font-size: calc(12px * var(--font-scale)); color: var(--text-secondary); }

.swp-file-btn { height: 26px; padding: 0 10px; border-radius: 7px; border: 1px solid var(--border-strong); background: var(--bg-elevated);
  color: var(--text-primary); font-size: calc(11.5px * var(--font-scale)); font-weight: 500; white-space: nowrap; flex-shrink: 0;
  cursor: pointer; transition: background-color 0.14s ease, border-color 0.14s ease, opacity 0.14s ease; }

.swp-file-btn:hover:not(:disabled) { background: var(--bg-hover); border-color: var(--accent-border); }

.swp-file-btn:disabled { opacity: 0.55; cursor: default; }

.swp-label { font-size: calc(12px * var(--font-scale)); color: var(--text-secondary); }

.swp-slider-row { display: flex; flex-direction: column; gap: 7px; padding-top: 10px;
  border-top: 1px solid var(--border-subtle); }

.swp-layout-row { padding-top: 10px; border-top: 1px solid var(--border-subtle); }

.swp-slider-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; }

.swp-slider-value { font-size: calc(12px * var(--font-scale)); font-weight: 500; color: var(--text-secondary);
  font-variant-numeric: tabular-nums; }

.swp-range { width: 100%; height: 4px; border-radius: 999px; background: var(--border-strong); accent-color: var(--accent);
  cursor: pointer; }

.swp-mute-row { display: flex; align-items: center; justify-content: space-between; padding-top: 8px;
  border-top: 1px solid var(--border-subtle); }

.spatial-pop-fade-enter-active,
.spatial-pop-fade-leave-active { transition: opacity 0.16s ease, transform 0.18s cubic-bezier(0.22, 1, 0.36, 1); }

.spatial-pop-fade-enter-from,
.spatial-pop-fade-leave-to { opacity: 0; transform: translateY(-6px) scale(0.98); }
</style>
