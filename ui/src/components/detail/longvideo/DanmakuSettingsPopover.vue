<!-- @role: 长视频弹幕设置毛玻璃浮层（透明度、字号、区域、速度与屏蔽规则） -->
<script setup lang="ts">
import type { LongVideoPreferences } from '../../../types'

const AREA_OPTIONS = [
  { value: 0.25, label: '25%' },
  { value: 0.5, label: '50%' },
  { value: 0.75, label: '75%' },
  { value: 1, label: '100%' },
] as const

const props = defineProps<{
  open: boolean
  prefs: LongVideoPreferences
  danmakuCount: number
}>()

const emit = defineEmits<{
  (e: 'updatePref', patch: Partial<LongVideoPreferences>): void
  (e: 'close'): void
}>()

function onOpacityInput(ev: Event) {
  const pct = Number((ev.target as HTMLInputElement).value)
  if (!Number.isFinite(pct)) return
  emit('updatePref', { danmaku_opacity: Math.min(1, Math.max(0.2, Math.round(pct) / 100)) })
}

function onFontSizeInput(ev: Event) {
  const size = Number((ev.target as HTMLInputElement).value)
  if (!Number.isFinite(size)) return
  emit('updatePref', { danmaku_font_size: Math.min(32, Math.max(14, Math.round(size))) })
}

function onSpeedInput(ev: Event) {
  const speed = Number((ev.target as HTMLInputElement).value)
  if (!Number.isFinite(speed)) return
  emit('updatePref', { danmaku_speed: Math.min(1.5, Math.max(0.75, Number(speed.toFixed(2)))) })
}

function isAreaActive(val: number): boolean {
  return Math.abs((props.prefs.danmaku_area ?? 0.5) - val) < 0.01
}
</script>

<template>
  <Transition name="lv-pop-fade">
    <div v-if="open" class="long-video-popover dm-popover" role="dialog" aria-label="弹幕设置"
      @click.stop @dblclick.stop @mousedown.stop @pointerdown.stop @wheel.stop @keydown.esc.stop="emit('close')">
      <div class="dm-pop-head">
        <span class="dm-pop-title">弹幕设置</span>
        <span class="dm-pop-count">{{ danmakuCount }} 条</span>
        <button type="button" class="dm-switch" :class="{ on: prefs.danmaku_enabled }" role="switch"
          :aria-checked="prefs.danmaku_enabled"
          @click="emit('updatePref', { danmaku_enabled: !prefs.danmaku_enabled })">
          <span class="dm-switch-thumb"></span>
        </button>
      </div>

      <label class="dm-row">
        <span class="dm-label">透明度</span>
        <input type="range" class="dm-slider" min="20" max="100" step="5"
          :value="Math.round((prefs.danmaku_opacity ?? 0.85) * 100)" @input="onOpacityInput" />
        <span class="dm-val">{{ Math.round((prefs.danmaku_opacity ?? 0.85) * 100) }}%</span>
      </label>

      <label class="dm-row">
        <span class="dm-label">字号</span>
        <input type="range" class="dm-slider" min="14" max="32" step="1"
          :value="Math.round(prefs.danmaku_font_size ?? 22)" @input="onFontSizeInput" />
        <span class="dm-val">{{ Math.round(prefs.danmaku_font_size ?? 22) }}px</span>
      </label>

      <div class="dm-row">
        <span class="dm-label">显示区域</span>
        <div class="dm-seg-group">
          <button v-for="opt in AREA_OPTIONS" :key="opt.value" type="button" class="dm-seg-btn"
            :class="{ active: isAreaActive(opt.value) }" @click="emit('updatePref', { danmaku_area: opt.value })">
            {{ opt.label }}
          </button>
        </div>
      </div>

      <label class="dm-row">
        <span class="dm-label">速度</span>
        <input type="range" class="dm-slider" min="0.75" max="1.5" step="0.05"
          :value="prefs.danmaku_speed ?? 1" @input="onSpeedInput" />
        <span class="dm-val">{{ (prefs.danmaku_speed ?? 1).toFixed(2).replace(/\.00$/, '') }}x</span>
      </label>

      <div class="dm-block-section">
        <span class="dm-label">屏蔽类型</span>
        <div class="dm-chip-group">
          <button type="button" class="dm-chip" :class="{ active: prefs.danmaku_block_top }"
            @click="emit('updatePref', { danmaku_block_top: !prefs.danmaku_block_top })">顶部</button>
          <button type="button" class="dm-chip" :class="{ active: prefs.danmaku_block_bottom }"
            @click="emit('updatePref', { danmaku_block_bottom: !prefs.danmaku_block_bottom })">底部</button>
          <button type="button" class="dm-chip" :class="{ active: prefs.danmaku_block_scroll }"
            @click="emit('updatePref', { danmaku_block_scroll: !prefs.danmaku_block_scroll })">滚动</button>
          <button type="button" class="dm-chip" :class="{ active: prefs.danmaku_block_color }"
            @click="emit('updatePref', { danmaku_block_color: !prefs.danmaku_block_color })">彩色</button>
        </div>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
.dm-popover {
  position: absolute;
  right: 0;
  bottom: calc(100% + 10px);
  width: 276px;
  padding: 12px 14px;
  border-radius: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  background: color-mix(in srgb, var(--dialog-panel-bg) 90%, transparent);
  backdrop-filter: blur(18px);
  border: 1px solid var(--dialog-border);
  box-shadow: var(--shadow-menu);
  color: var(--text-primary);
  z-index: 36;
  user-select: none;
}

.dm-pop-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.dm-pop-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.dm-pop-count {
  font-size: 11px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
  margin-right: auto;
}

.dm-switch {
  position: relative;
  width: 34px;
  height: 18px;
  border-radius: 999px;
  border: 1px solid var(--dialog-border);
  background: var(--switch-track-bg);
  cursor: pointer;
  padding: 0;
  transition: background 0.16s ease, border-color 0.16s ease;
}

.dm-switch.on {
  background: var(--accent);
  border-color: var(--accent);
}

.dm-switch-thumb {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 12px;
  height: 12px;
  border-radius: 50%;
  background: var(--switch-thumb-bg);
  transition: transform 0.16s ease;
}

.dm-switch.on .dm-switch-thumb {
  transform: translateX(16px);
}

.dm-row {
  display: grid;
  grid-template-columns: 56px 1fr 40px;
  align-items: center;
  gap: 8px;
}

.dm-label {
  font-size: 12px;
  color: var(--text-secondary);
  white-space: nowrap;
}

.dm-val {
  font-size: 11px;
  color: var(--text-secondary);
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.dm-slider {
  width: 100%;
  height: 4px;
  accent-color: var(--accent);
  cursor: pointer;
}

.dm-seg-group {
  grid-column: span 2;
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 4px;
}

.dm-seg-btn {
  height: 24px;
  border-radius: 6px;
  border: 1px solid var(--dialog-border);
  background: var(--surface-transparent);
  color: var(--text-secondary);
  font-size: 11px;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}

.dm-seg-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.dm-seg-btn.active {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--text-on-accent);
  font-weight: 600;
}

.dm-block-section {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.dm-chip-group {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 5px;
}

.dm-chip {
  height: 26px;
  border-radius: 6px;
  border: 1px solid var(--dialog-border);
  background: var(--surface-transparent);
  color: var(--text-secondary);
  font-size: 12px;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}

.dm-chip:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.dm-chip.active {
  background: var(--bg-hover);
  border-color: var(--accent);
  color: var(--accent);
  font-weight: 600;
}

.lv-pop-fade-enter-active,
.lv-pop-fade-leave-active {
  transition: opacity 0.15s ease, transform 0.15s ease;
}

.lv-pop-fade-enter-from,
.lv-pop-fade-leave-to {
  opacity: 0;
  transform: translateY(6px);
}
</style>
