<!-- @role: 设置页外观与主题配置卡片（预设、种子色、明暗模式、透明度、导入/导出/重置与高级覆写） -->
<script setup lang="ts">
import { computed, ref } from 'vue'
import type { ThemeAppearanceApi } from '../../composables/useThemeAppearance'
import { ICONS } from '../../icons'
import {
  ACCENT_SEED_SWATCHES,
  NEUTRAL_SEED_SWATCHES,
  THEME_PRESETS,
} from '../../theme'
import type { AppSettings } from '../../types'
import ThemeAdvancedPanel from './ThemeAdvancedPanel.vue'

const props = defineProps<{
  preferences: AppSettings['preferences']
  themeApi: ThemeAppearanceApi
}>()

const emit = defineEmits<{
  (e: 'updatePref', key: keyof AppSettings['preferences'], value: any): void
  (e: 'notify', msg: string): void
}>()

const fileInputRef = ref<HTMLInputElement | null>(null)

const presetOptions = THEME_PRESETS.map((p) => ({
  label: p.label,
  value: p.id,
}))

const fontScaleOptions = [
  { label: '标准 (100%)', value: 1.0 },
  { label: '较大 (112%)', value: 1.12 },
  { label: '大 (125%)', value: 1.25 },
  { label: '特大 (140%)', value: 1.4 },
]

const themeConfig = computed(() => props.themeApi.themeConfig.value)
const computedTheme = computed(() => props.themeApi.computedTheme.value)

const currentAccentColor = computed(() => themeConfig.value.seed.accent.toLowerCase())
const currentNeutralColor = computed(() => themeConfig.value.seed.neutral.toLowerCase())

const lowContrastWarning = computed(() => {
  const c = computedTheme.value.contrast
  const minText = Math.min(c.textOnApp, c.textOnCard)
  if (minText < 4.5) {
    return `当前文字与背景颜色过于接近（对比度 ${minText.toFixed(1)}:1，建议 ≥ 4.5:1），可切换深浅模式或调整背景底色。`
  }
  return ''
})

function onPresetChange(val: string | number) {
  props.themeApi.selectPreset(String(val))
}

function onAccentColorPick(ev: Event) {
  const val = (ev.target as HTMLInputElement).value
  if (/^#[0-9a-fA-F]{6}$/.test(val)) {
    props.themeApi.updateSeed({ accent: val.toLowerCase() })
  }
}

function onNeutralColorPick(ev: Event) {
  const val = (ev.target as HTMLInputElement).value
  if (/^#[0-9a-fA-F]{6}$/.test(val)) {
    props.themeApi.updateSeed({ neutral: val.toLowerCase() })
  }
}

async function onResetTheme() {
  await props.themeApi.resetTheme()
  emit('notify', '已将主题外观恢复为默认预设')
}

function onExportTheme() {
  const jsonText = props.themeApi.exportThemeJson()
  const blob = new Blob([jsonText], { type: 'application/json;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `phanesdb-theme-${themeConfig.value.preset}.json`
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(url)
  emit('notify', '已导出当前主题配置文件')
}

function onTriggerImport() {
  fileInputRef.value?.click()
}

async function onImportFileChange(ev: Event) {
  const input = ev.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  try {
    const text = await file.text()
    const res = props.themeApi.importThemeJson(text)
    if (!res.ok) {
      emit('notify', `导入主题失败：${res.error}`)
    } else {
      emit('notify', `已导入并应用主题（预设：${res.config.preset}）`)
    }
  } catch (err: any) {
    emit('notify', `读取主题文件失败：${err?.message || err}`)
  }
}
</script>

<template>
  <!-- 1. 外观与个性化（由四层主题 Token 引擎驱动） -->
  <div>
    <div class="s-group-header">
      <div class="s-group-title">外观与主题颜色</div>
      <div class="theme-tools">
        <input
          ref="fileInputRef"
          type="file"
          accept=".json,application/json"
          class="hidden-file-input"
          @change="onImportFileChange"
        />
        <button type="button" class="tool-btn" @click="onTriggerImport">导入配色</button>
        <button type="button" class="tool-btn" @click="onExportTheme">导出配色</button>
        <button type="button" class="tool-btn" @click="onResetTheme">重置默认主题</button>
      </div>
    </div>

    <div class="s-list">
      <div v-if="lowContrastWarning" class="contrast-warn">
        {{ lowContrastWarning }}
      </div>

      <div class="s-card" data-tip="切换界面外观预设：深色、浅色或跟随系统">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.palette"></div>
          <div>
            <div class="s-name">外观主题</div>
            <div class="s-hint info-detail-only">仅保留深色、浅色与跟随系统三种外观，切换后自动生效</div>
          </div>
        </div>
        <div class="s-ctrl">
          <div class="font-scale-pills" role="group" aria-label="外观主题">
            <button
              v-for="opt in presetOptions"
              :key="opt.value"
              type="button"
              class="fs-pill"
              :class="{ active: themeConfig.preset === opt.value }"
              :aria-pressed="themeConfig.preset === opt.value"
              @click="onPresetChange(opt.value)"
            >
              {{ opt.label }}
            </button>
          </div>
        </div>
      </div>

      <div class="s-card" data-tip="设置界面的主打亮色，按钮、选中高亮与链接颜色会自动跟着变化">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.palette"></div>
          <div>
            <div class="s-name">主题亮色</div>
            <div class="s-hint info-detail-only">更改后按钮、选中高亮、边框和链接颜色会自动同步调整</div>
          </div>
        </div>
        <div class="s-ctrl color-ctrl">
          <div class="color-swatches">
            <button
              v-for="preset in ACCENT_SEED_SWATCHES"
              :key="preset.value"
              type="button"
              class="color-swatch"
              :class="{ active: currentAccentColor === preset.value }"
              :style="{ background: preset.value }"
              :data-tip="preset.label"
              @click="themeApi.updateSeed({ accent: preset.value })"
            ></button>
          </div>
          <label class="color-picker-pill" data-tip="自定义主强调色">
            <span class="cp-dot" :style="{ background: currentAccentColor }"></span>
            <span class="cp-hex">{{ currentAccentColor.toUpperCase() }}</span>
            <input
              type="color"
              class="cp-input"
              :value="currentAccentColor"
              @input="onAccentColorPick"
            />
          </label>
        </div>
      </div>

      <div class="s-card" data-tip="设置界面的基础底色，窗口、侧栏和卡片的颜色会自动跟着变化">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.palette"></div>
          <div>
            <div class="s-name">背景底色</div>
            <div class="s-hint info-detail-only">控制窗口、侧栏、卡片和弹窗的整体背景色调</div>
          </div>
        </div>
        <div class="s-ctrl color-ctrl">
          <div class="color-swatches">
            <button
              v-for="preset in NEUTRAL_SEED_SWATCHES"
              :key="preset.value"
              type="button"
              class="color-swatch"
              :class="{ active: currentNeutralColor === preset.value }"
              :style="{ background: preset.value }"
              :data-tip="preset.label"
              @click="themeApi.updateSeed({ neutral: preset.value })"
            ></button>
          </div>
          <label class="color-picker-pill" data-tip="自定义中性底色">
            <span class="cp-dot" :style="{ background: currentNeutralColor }"></span>
            <span class="cp-hex">{{ currentNeutralColor.toUpperCase() }}</span>
            <input
              type="color"
              class="cp-input"
              :value="currentNeutralColor"
              @input="onNeutralColorPick"
            />
          </label>
        </div>
      </div>

      <ThemeAdvancedPanel :theme-api="themeApi" />

      <div class="s-card" data-tip="一键放大或恢复整个界面的文字大小（不影响看图和图片排版）">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.sparkle"></div>
          <div class="s-name">字体大小</div>
        </div>
        <div class="s-ctrl">
          <div class="font-scale-pills">
            <button
              v-for="opt in fontScaleOptions"
              :key="opt.value"
              type="button"
              class="fs-pill"
              :class="{
                active:
                  Math.abs(Number(preferences.font_scale || 1) - opt.value) < 0.02,
              }"
              @click="emit('updatePref', 'font_scale', opt.value)"
            >
              {{ opt.label }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.s-group-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 8px;
}
.s-group-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
}
.theme-tools {
  display: flex;
  align-items: center;
  gap: 6px;
}
.hidden-file-input {
  display: none;
}
.tool-btn {
  height: 27px;
  padding: 0 10px;
  border-radius: 5px;
  border: 1px solid var(--border-strong);
  background: var(--bg-input);
  color: var(--text-secondary);
  font-size: 12px;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.tool-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
  border-color: var(--accent);
}
.contrast-warn {
  padding: 9px 14px;
  border-radius: 6px;
  background: var(--status-warning-bg);
  border: 1px solid var(--status-warning-border);
  color: var(--status-warning);
  font-size: 12.5px;
  line-height: 1.45;
}
.s-list {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.s-card {
  background: var(--dialog-card-bg);
  border: 1px solid var(--dialog-border);
  border-radius: 10px;
  min-height: 52px;
  padding: 12px 16px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
}
.s-left {
  display: flex;
  align-items: center;
  gap: 16px;
  min-width: 0;
}
.s-ico {
  width: 22px;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--text-secondary);
  flex-shrink: 0;
}
.s-name {
  font-size: 14px;
  color: var(--text-primary);
}
.s-hint {
  font-size: 12px;
  color: var(--text-muted);
  margin-top: 3px;
  line-height: 1.45;
}
.s-ctrl {
  display: flex;
  align-items: center;
  gap: 11px;
  font-size: 13px;
  color: var(--text-secondary);
  flex-shrink: 0;
}
.color-ctrl {
  gap: 12px;
}
.color-swatches {
  display: flex;
  align-items: center;
  gap: 7px;
}
.color-swatch {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  border: 1.5px solid var(--border-strong);
  cursor: pointer;
  transition: transform 0.14s ease, border-color 0.14s ease, box-shadow 0.14s ease;
}
.color-swatch:hover {
  transform: scale(1.12);
  border-color: var(--text-primary);
}
.color-swatch.active {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--accent-soft);
  transform: scale(1.08);
}
.color-picker-pill {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 7px;
  height: 30px;
  padding: 0 10px;
  border-radius: 6px;
  background: var(--bg-input);
  border: 1px solid var(--border-strong);
  color: var(--text-primary);
  font-size: 12px;
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease;
}
.color-picker-pill:hover {
  background: var(--bg-hover);
  border-color: var(--accent);
}
.cp-dot {
  width: 14px;
  height: 14px;
  border-radius: 3px;
  border: 1px solid var(--border-strong);
  flex-shrink: 0;
}
.cp-hex {
  font-family: 'Cascadia Mono', 'Consolas', monospace;
  font-size: 11.5px;
  letter-spacing: 0.3px;
}
.cp-input {
  position: absolute;
  inset: 0;
  opacity: 0;
  cursor: pointer;
  width: 100%;
  height: 100%;
}
.font-scale-pills {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 3px;
  border-radius: 8px;
  background: var(--dialog-seg-track-bg);
  border: 1px solid var(--dialog-border);
}
.fs-pill {
  height: 26px;
  padding: 0 11px;
  border-radius: 6px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.fs-pill:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.fs-pill.active {
  background: var(--dialog-seg-active-bg);
  border-color: var(--dialog-border);
  color: var(--text-primary);
  font-weight: 600;
}
</style>
