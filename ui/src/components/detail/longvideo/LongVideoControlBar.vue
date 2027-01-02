<!-- @role: 长视频底部渐变无边界控制栏（进度预览、分P、弹幕、字幕、倍速、音量、循环、画中画与全屏） -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { formatVideoClock, type BufferedRangePct } from '../../../composables/detail/longVideoFormat'
import type { SubtitleTrackMeta } from '../../../composables/detail/useSubtitleTrack'
import { ICONS } from '../../../icons'
import type { LongVideoPreferences } from '../../../types'
import DanmakuSettingsPopover from './DanmakuSettingsPopover.vue'

export type ControlPopoverKind = 'none' | 'danmaku' | 'subtitle' | 'rate'
export type { BufferedRangePct }

const RATE_OPTIONS = [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2] as const

const props = defineProps<{
  visible: boolean
  paused: boolean
  widthPx?: number
  currentSec: number
  durationSec: number
  bufferedRanges: BufferedRangePct[]
  mediaPageIdx: number
  totalParts: number
  prefs: LongVideoPreferences
  danmakuCount: number
  subtitleTracks: SubtitleTrackMeta[]
  activeSubtitleLan: string
  isFullscreen: boolean
  pipSupported: boolean
  isPipActive: boolean
  openPopover: ControlPopoverKind
}>()

const emit = defineEmits<{
  (e: 'togglePlay'): void
  (e: 'seekToRatio', ratio: number): void
  (e: 'scrubStateChange', active: boolean): void
  (e: 'selectPart', index: number): void
  (e: 'toggleMute'): void
  (e: 'setVolume', vol: number): void
  (e: 'toggleLoop'): void
  (e: 'setPlaybackRate', rate: number): void
  (e: 'toggleDanmaku'): void
  (e: 'selectSubtitleLan', lan: string): void
  (e: 'updateLongVideoPref', patch: Partial<LongVideoPreferences>): void
  (e: 'togglePip'): void
  (e: 'toggleFullscreen'): void
  (e: 'update:openPopover', next: ControlPopoverKind): void
  (e: 'userInteract'): void
}>()

const rootEl = ref<HTMLElement | null>(null)
const trackEl = ref<HTMLElement | null>(null)
const scrubbing = ref(false)
const hoverRatio = ref<number | null>(null)

const playedPct = computed(() => {
  if (!Number.isFinite(props.durationSec) || props.durationSec <= 0) return 0
  return Math.min(100, Math.max(0, (props.currentSec / props.durationSec) * 100))
})

const hoverPreviewText = computed(() => {
  if (hoverRatio.value === null || props.durationSec <= 0) return ''
  return formatVideoClock(hoverRatio.value * props.durationSec, props.durationSec >= 3600)
})

const hoverPillStyle = computed(() => {
  const pct = hoverRatio.value === null ? 0 : hoverRatio.value * 100
  return { left: `clamp(28px, ${pct.toFixed(2)}%, calc(100% - 28px))` }
})

const volumeIcon = computed(() => {
  if (props.prefs.muted || props.prefs.volume <= 0.001) return ICONS.volMute
  return props.prefs.volume < 0.5 ? ICONS.volLow : ICONS.volHigh
})

const effectiveVolume = computed(() => (props.prefs.muted ? 0 : Math.min(1, Math.max(0, props.prefs.volume))))
const forceHours = computed(() => props.durationSec >= 3600)
const rateLabel = computed(() => `${Number((props.prefs.playback_rate ?? 1).toFixed(2))}x`)

function ratioFromClientX(clientX: number): number | null {
  const el = trackEl.value
  if (!el) return null
  const rect = el.getBoundingClientRect()
  if (rect.width <= 0) return null
  return Math.min(1, Math.max(0, (clientX - rect.left) / rect.width))
}

function onScrubDown(ev: PointerEvent) {
  if (ev.button !== 0) return
  emit('userInteract')
  scrubbing.value = true
  emit('scrubStateChange', true)
  const el = ev.currentTarget as HTMLElement | null
  el?.setPointerCapture?.(ev.pointerId)
  const r = ratioFromClientX(ev.clientX)
  if (r !== null) {
    hoverRatio.value = r
    emit('seekToRatio', r)
  }
}

function onScrubMove(ev: PointerEvent) {
  const r = ratioFromClientX(ev.clientX)
  hoverRatio.value = r
  if (!scrubbing.value || r === null) return
  emit('userInteract')
  emit('seekToRatio', r)
}

function onScrubUp(ev: PointerEvent) {
  if (!scrubbing.value) return
  scrubbing.value = false
  emit('scrubStateChange', false)
  const el = ev.currentTarget as HTMLElement | null
  if (el?.hasPointerCapture?.(ev.pointerId)) el.releasePointerCapture(ev.pointerId)
}

function onScrubLeave() {
  if (!scrubbing.value) hoverRatio.value = null
}

function togglePopover(kind: Exclude<ControlPopoverKind, 'none'>) {
  emit('userInteract')
  emit('update:openPopover', props.openPopover === kind ? 'none' : kind)
}

function onVolumeInput(ev: Event) {
  const val = Number((ev.target as HTMLInputElement).value)
  if (!Number.isFinite(val)) return
  emit('userInteract')
  emit('setVolume', Math.min(1, Math.max(0, Number(val.toFixed(2)))))
}

function pickRate(rate: number) {
  emit('setPlaybackRate', rate)
  emit('update:openPopover', 'none')
}

function pickSubtitle(lan: string) {
  emit('selectSubtitleLan', lan)
  emit('update:openPopover', 'none')
}

function onDocPointerDown(ev: PointerEvent) {
  if (props.openPopover === 'none') return
  const target = ev.target as Element | null
  if (!target) return
  if (target.closest('.long-video-popover') || target.closest('[data-lv-pop-trigger]')) return
  emit('update:openPopover', 'none')
}

onMounted(() => document.addEventListener('pointerdown', onDocPointerDown))
onBeforeUnmount(() => document.removeEventListener('pointerdown', onDocPointerDown))
</script>

<template>
  <div ref="rootEl" class="long-video-controls" :class="{ visible, narrow: widthPx !== undefined && widthPx <= 520 }"
    :style="widthPx !== undefined ? { width: `${widthPx}px` } : undefined"
    @pointermove="emit('userInteract')" @click.stop @dblclick.stop @mousedown.stop>
    <div class="lv-scrub-hit" :class="{ scrubbing }"
      @pointerdown.stop.prevent="onScrubDown" @pointermove.stop="onScrubMove"
      @pointerup.stop="onScrubUp" @pointercancel.stop="onScrubUp" @pointerleave="onScrubLeave">
      <div v-if="hoverPreviewText" class="lv-hover-pill" :style="hoverPillStyle">{{ hoverPreviewText }}</div>
      <div ref="trackEl" class="lv-scrub-track">
        <div v-for="(seg, idx) in bufferedRanges" :key="idx" class="lv-scrub-buf"
          :style="{ left: `${seg.startPct}%`, width: `${seg.widthPct}%` }"></div>
        <div class="lv-scrub-fill" :style="{ width: `${playedPct}%` }"></div>
        <div class="lv-scrub-thumb" :style="{ left: `${playedPct}%` }"></div>
      </div>
    </div>

    <div class="lv-bar-row">
      <div class="lv-group lv-left">
        <button type="button" class="lv-icon-btn" :data-tip="paused ? '播放 (Space)' : '暂停 (Space)'"
          @click="emit('togglePlay')" v-html="paused ? ICONS.vidPlay : ICONS.vidPause"></button>

        <template v-if="totalParts > 1">
          <button type="button" class="lv-icon-btn" :disabled="mediaPageIdx <= 0" data-tip="上一分P"
            @click="emit('selectPart', mediaPageIdx - 1)">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
              <rect x="5" y="5" width="2.4" height="14" rx="1" />
              <path d="M18.5 5.6L9.5 12l9 6.4V5.6z" />
            </svg>
          </button>
          <button type="button" class="lv-icon-btn" :disabled="mediaPageIdx >= totalParts - 1" data-tip="下一分P"
            @click="emit('selectPart', mediaPageIdx + 1)">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
              <rect x="16.6" y="5" width="2.4" height="14" rx="1" />
              <path d="M5.5 5.6l9 6.4-9 6.4V5.6z" />
            </svg>
          </button>
        </template>

        <span class="lv-time">{{ formatVideoClock(currentSec, forceHours) }} / {{ formatVideoClock(durationSec, forceHours) }}</span>
      </div>

      <div class="lv-group lv-right">
        <div class="lv-anchor">
          <div class="lv-dm-pair">
            <button type="button" class="lv-icon-btn" :class="{ active: prefs.danmaku_enabled }"
              :data-tip="prefs.danmaku_enabled ? '关闭弹幕 (D)' : '开启弹幕 (D)'"
              @click="emit('toggleDanmaku')" v-html="prefs.danmaku_enabled ? ICONS.danmakuOn : ICONS.danmakuOff"></button>
            <button type="button" class="lv-icon-btn lv-gear-btn" data-lv-pop-trigger
              :class="{ active: openPopover === 'danmaku' }" data-tip="弹幕设置"
              @click="togglePopover('danmaku')" v-html="ICONS.gear"></button>
          </div>
          <DanmakuSettingsPopover :open="openPopover === 'danmaku'" :prefs="prefs" :danmaku-count="danmakuCount"
            @update-pref="emit('updateLongVideoPref', $event)" @close="emit('update:openPopover', 'none')" />
        </div>

        <div class="lv-anchor">
          <button type="button" class="lv-icon-btn" data-lv-pop-trigger
            :class="{ active: prefs.subtitle_enabled && Boolean(activeSubtitleLan) }" data-tip="字幕 (C)"
            @click="togglePopover('subtitle')" v-html="ICONS.subtitleCc"></button>
          <Transition name="lv-pop-fade">
            <div v-if="openPopover === 'subtitle'" class="long-video-popover lv-menu-popover" role="menu" aria-label="字幕语言"
              @click.stop @dblclick.stop @mousedown.stop @pointerdown.stop @wheel.stop>
              <button type="button" class="lv-menu-item" :class="{ active: !prefs.subtitle_enabled || !activeSubtitleLan }"
                @click="pickSubtitle('')">关闭字幕</button>
              <div v-if="subtitleTracks.length === 0" class="lv-menu-empty">暂无外挂字幕</div>
              <button v-for="tr in subtitleTracks" :key="tr.lan" type="button" class="lv-menu-item"
                :class="{ active: prefs.subtitle_enabled && activeSubtitleLan === tr.lan }"
                @click="pickSubtitle(tr.lan)">
                <span>{{ tr.lan_doc || tr.lan }}</span>
                <span v-if="tr.is_ai" class="lv-ai-tag">AI</span>
              </button>
            </div>
          </Transition>
        </div>

        <div class="lv-anchor">
          <button type="button" class="lv-text-btn" data-lv-pop-trigger
            :class="{ active: openPopover === 'rate' || Math.abs((prefs.playback_rate ?? 1) - 1) > 0.01 }"
            data-tip="播放倍速" @click="togglePopover('rate')">{{ rateLabel }}</button>
          <Transition name="lv-pop-fade">
            <div v-if="openPopover === 'rate'" class="long-video-popover lv-menu-popover lv-rate-popover" role="menu" aria-label="播放倍速"
              @click.stop @dblclick.stop @mousedown.stop @pointerdown.stop @wheel.stop>
              <button v-for="r in RATE_OPTIONS" :key="r" type="button" class="lv-menu-item"
                :class="{ active: Math.abs((prefs.playback_rate ?? 1) - r) < 0.01 }" @click="pickRate(r)">
                {{ r }}x
              </button>
            </div>
          </Transition>
        </div>

        <div class="lv-volume-wrap">
          <button type="button" class="lv-icon-btn" :data-tip="prefs.muted ? '取消静音 (M)' : '静音 (M)'"
            @click="emit('toggleMute')" v-html="volumeIcon"></button>
          <input type="range" class="lv-vol-slider" min="0" max="1" step="0.01" aria-label="音量"
            :value="effectiveVolume" @input="onVolumeInput" />
        </div>

        <button type="button" class="lv-icon-btn" :class="{ active: prefs.loop }"
          :data-tip="prefs.loop ? '关闭循环播放' : '开启循环播放'" @click="emit('toggleLoop')">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"
            stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <polyline points="17 2 21 6 17 10" />
            <path d="M3 11V9a3 3 0 0 1 3-3h15" />
            <polyline points="7 22 3 18 7 14" />
            <path d="M21 13v2a3 3 0 0 1-3 3H3" />
          </svg>
        </button>

        <button v-if="pipSupported" type="button" class="lv-icon-btn" :class="{ active: isPipActive }"
          :data-tip="isPipActive ? '退出画中画' : '画中画'" @click="emit('togglePip')" v-html="ICONS.pip"></button>

        <button type="button" class="lv-icon-btn" :data-tip="isFullscreen ? '退出全屏 (F)' : '全屏 (F)'"
          @click="emit('toggleFullscreen')" v-html="isFullscreen ? ICONS.fullscreenExit : ICONS.fullscreenEnter"></button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.long-video-controls { position: absolute; left: 50%; bottom: 0; width: 100%; max-width: 100%; padding: 28px 14px 10px; display: flex; flex-direction: column; gap: 6px;
  background: linear-gradient(to top, color-mix(in srgb, var(--media-scrim-strong) 82%, transparent) 0%, color-mix(in srgb, var(--media-scrim-strong) 34%, transparent) 58%, transparent 100%);
  color: var(--media-fg); opacity: 0; transform: translate(-50%, 6px); pointer-events: none; z-index: 34; container-type: inline-size;
  transition: opacity 0.2s ease, transform 0.2s ease, width 0.1s ease-out; }
.long-video-controls.narrow { padding: 24px 8px 8px; }
.long-video-controls.visible { opacity: 1; transform: translate(-50%, 0); pointer-events: auto; }
.lv-scrub-hit { position: relative; height: 16px; display: flex; align-items: center; cursor: pointer; touch-action: none; }
.lv-hover-pill { position: absolute; bottom: 20px; transform: translateX(-50%); padding: 2px 7px; border-radius: 5px;
  background: color-mix(in srgb, var(--media-scrim-strong) 88%, transparent); color: var(--media-fg); font-size: 11px;
  font-variant-numeric: tabular-nums; pointer-events: none; white-space: nowrap; }
.lv-scrub-track { position: relative; width: 100%; height: 3px; border-radius: 999px; background: var(--media-track); transition: height 0.14s ease; }
.lv-scrub-hit:hover .lv-scrub-track, .lv-scrub-hit.scrubbing .lv-scrub-track { height: 5px; }
.lv-scrub-buf { position: absolute; top: 0; bottom: 0; border-radius: 999px; background: color-mix(in srgb, var(--media-fg) 34%, transparent); pointer-events: none; }
.lv-scrub-fill { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 999px; background: var(--accent); pointer-events: none; }
.lv-scrub-thumb { position: absolute; top: 50%; width: 11px; height: 11px; border-radius: 50%; background: var(--media-fg); box-shadow: var(--shadow-media);
  transform: translate(-50%, -50%) scale(0.5); opacity: 0; pointer-events: none; transition: opacity 0.14s ease, transform 0.14s ease; }
.lv-scrub-hit:hover .lv-scrub-thumb, .lv-scrub-hit.scrubbing .lv-scrub-thumb { opacity: 1; transform: translate(-50%, -50%) scale(1); }
.lv-bar-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.lv-group { display: flex; align-items: center; gap: 4px; min-width: 0; }
.lv-time { margin-left: 6px; font-size: 12px; color: var(--media-fg); font-variant-numeric: tabular-nums; white-space: nowrap; text-shadow: var(--shadow-media); }
.lv-anchor, .lv-dm-pair { position: relative; display: inline-flex; align-items: center; }
.lv-icon-btn, .lv-text-btn { height: 28px; min-width: 28px; padding: 0 6px; border: none; border-radius: 6px; background: var(--surface-transparent);
  color: var(--media-fg); display: inline-flex; align-items: center; justify-content: center; cursor: pointer; transition: background 0.14s ease, color 0.14s ease; }
.lv-gear-btn { min-width: 24px; padding: 0 4px; }
.lv-text-btn { font-size: 12px; font-variant-numeric: tabular-nums; }
.lv-icon-btn:hover:not(:disabled), .lv-text-btn:hover { background: color-mix(in srgb, var(--media-fg) 16%, transparent); }
.lv-icon-btn.active, .lv-text-btn.active { color: var(--accent); }
.lv-icon-btn:disabled { opacity: 0.36; cursor: not-allowed; }
.lv-volume-wrap { display: inline-flex; align-items: center; gap: 2px; }
.lv-vol-slider { width: 64px; height: 4px; accent-color: var(--accent); cursor: pointer; }
.lv-menu-popover { position: absolute; right: 0; bottom: calc(100% + 10px); min-width: 128px; padding: 5px; border-radius: 10px;
  display: flex; flex-direction: column; gap: 2px; background: color-mix(in srgb, var(--dialog-panel-bg) 90%, transparent);
  backdrop-filter: blur(18px); border: 1px solid var(--dialog-border); box-shadow: var(--shadow-menu); z-index: 36; }
.lv-rate-popover { min-width: 78px; }
.lv-menu-item { height: 28px; padding: 0 10px; border: none; border-radius: 6px; background: var(--surface-transparent); color: var(--text-primary);
  font-size: 12px; display: flex; align-items: center; justify-content: space-between; gap: 8px; cursor: pointer; white-space: nowrap;
  transition: background 0.14s ease, color 0.14s ease; }
.lv-menu-item:hover { background: var(--bg-hover); }
.lv-menu-item.active { color: var(--accent); font-weight: 600; }
.lv-ai-tag { font-size: 10px; padding: 1px 4px; border-radius: 4px; background: var(--bg-hover); color: var(--text-secondary); }
.lv-menu-empty { padding: 6px 10px; font-size: 12px; color: var(--text-secondary); white-space: nowrap; }
.lv-pop-fade-enter-active, .lv-pop-fade-leave-active { transition: opacity 0.15s ease, transform 0.15s ease; }
.lv-pop-fade-enter-from, .lv-pop-fade-leave-to { opacity: 0; transform: translateY(6px); }
@container (max-width: 520px) {
  .lv-bar-row { gap: 4px; }
  .lv-group { gap: 2px; }
  .lv-time { margin-left: 3px; font-size: 11px; }
  .lv-icon-btn, .lv-text-btn { min-width: 24px; padding: 0 4px; }
  .lv-vol-slider { display: none; }
}
@container (max-width: 390px) {
  .lv-bar-row { flex-wrap: wrap; row-gap: 4px; }
}
</style>
