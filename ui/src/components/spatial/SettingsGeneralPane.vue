<!-- @role: 沉浸空间设置弹窗「通用」面板 -->
<script setup lang="ts">
import { computed } from 'vue'
import LayoutModeCards from './LayoutModeCards.vue'
import {
  ALL_CONTENT_FILTER_RATINGS,
  normalizeContentFilterRatings,
  type ContentFilterRating,
} from '../../composables/useWorksStreamLoader'
import type { AppSettings } from '../../types/system'

const props = defineProps<{
  preferences: AppSettings['preferences']
}>()

const emit = defineEmits<{
  (e: 'updatePref', key: keyof AppSettings['preferences'], value: any): void
}>()

const INFO_VISIBILITY_OPTIONS: ReadonlyArray<{
  value: 'detailed' | 'compact'
  label: string
}> = [
  { value: 'detailed', label: '详细模式' },
  { value: 'compact', label: '精简模式' },
]

const currentInfoVisibility = computed<'detailed' | 'compact'>(() =>
  props.preferences.info_visibility === 'compact' ? 'compact' : 'detailed',
)

const RATING_OPTIONS: ReadonlyArray<{
  value: ContentFilterRating
  label: string
  tone: 'all-ages' | 'r15' | 'r18' | 'r18g' | 'unrated'
}> = [
  { value: 'all_ages', label: '全年龄', tone: 'all-ages' },
  { value: 'r15', label: 'R15', tone: 'r15' },
  { value: 'r18', label: 'R18', tone: 'r18' },
  { value: 'r18g', label: 'R18G', tone: 'r18g' },
  { value: 'unrated', label: '未分级', tone: 'unrated' },
]

const layoutMode = computed<'spatial' | 'classic'>(() =>
  props.preferences.ui_layout === 'classic' ? 'classic' : 'spatial',
)

const activeRatings = computed<ContentFilterRating[]>(() =>
  Boolean(props.preferences.teen_mode)
    ? ['all_ages']
    : normalizeContentFilterRatings(props.preferences.content_filter_ratings),
)

const activeRatingSet = computed<Set<ContentFilterRating>>(() => new Set(activeRatings.value))

function isLastActiveRating(rating: ContentFilterRating): boolean {
  return activeRatingSet.value.has(rating) && activeRatingSet.value.size === 1
}

function toggleRating(rating: ContentFilterRating) {
  const current = activeRatingSet.value
  if (current.has(rating) && current.size === 1) return
  const nextSet = new Set<ContentFilterRating>(current)
  if (nextSet.has(rating)) nextSet.delete(rating)
  else nextSet.add(rating)
  const next = ALL_CONTENT_FILTER_RATINGS.filter((r) => nextSet.has(r))
  emit('updatePref', 'content_filter_ratings', next)
}
</script>

<template>
  <div class="sgp-root">
    <section class="sgp-section">
      <h3 class="sgp-section-title">界面布局</h3>
      <div class="sgp-card sgp-card-pad">
        <LayoutModeCards
          :model-value="layoutMode"
          @update:model-value="emit('updatePref', 'ui_layout', $event)"
        />
      </div>
    </section>

    <section class="sgp-section">
      <h3 class="sgp-section-title">浏览与交互</h3>
      <div class="sgp-card">
        <div class="sgp-row" data-tip="打开多页图集时默认采用纵向连续阅读模式">
          <div class="sgp-row-info">
            <span class="sgp-row-label">图集默认条漫阅读</span>
            <span class="sgp-row-desc info-detail-only">打开多页图集时默认采用纵向连续阅读模式</span>
          </div>
          <button
            type="button"
            class="fluent-switch"
            :class="{ on: Boolean(preferences.detail_strip_mode) }"
            role="switch"
            :aria-checked="Boolean(preferences.detail_strip_mode)"
            aria-label="图集默认条漫阅读"
            @click="emit('updatePref', 'detail_strip_mode', !preferences.detail_strip_mode)"
          ></button>
        </div>

        <div
          class="sgp-row"
          data-tip="控制界面中说明文字的显示程度：精简模式会隐藏大部分常驻介绍，让页面更清爽（鼠标悬停仍可查看提示）"
        >
          <div class="sgp-row-info">
            <span class="sgp-row-label">可见信息</span>
            <span class="sgp-row-desc info-detail-only">
              控制界面中说明文字的显示程度：精简模式会隐藏大部分常驻介绍，让页面更清爽（鼠标悬停仍可查看提示）
            </span>
          </div>
          <div class="sgp-segmented sgp-segmented-2" role="group" aria-label="可见信息">
            <button
              v-for="opt in INFO_VISIBILITY_OPTIONS"
              :key="opt.value"
              type="button"
              class="sgp-seg-btn"
              :class="{ 'is-active': currentInfoVisibility === opt.value }"
              :aria-pressed="currentInfoVisibility === opt.value"
              @click="emit('updatePref', 'info_visibility', opt.value)"
            >
              {{ opt.label }}
            </button>
          </div>
        </div>

        <div
          class="sgp-row"
          data-tip="鼠标移到作品上时显示轻盈上浮动画，稍作停留可预览文字内容和标签"
        >
          <div class="sgp-row-info">
            <span class="sgp-row-label">界面动效与作品悬停预览</span>
            <span class="sgp-row-desc info-detail-only">
              鼠标移到作品上时显示轻盈上浮动画，稍作停留可预览文字内容和标签
            </span>
          </div>
          <button
            type="button"
            class="fluent-switch"
            :class="{ on: Boolean(preferences.enable_animations_and_tooltips) }"
            role="switch"
            :aria-checked="Boolean(preferences.enable_animations_and_tooltips)"
            aria-label="界面动效与作品悬停预览"
            @click="
              emit(
                'updatePref',
                'enable_animations_and_tooltips',
                !preferences.enable_animations_and_tooltips,
              )
            "
          ></button>
        </div>

        <div class="sgp-row" data-tip="启动时恢复上次所在的视图与筛选条件">
          <div class="sgp-row-info">
            <span class="sgp-row-label">记住上次浏览状态</span>
            <span class="sgp-row-desc info-detail-only">启动时恢复上次所在的视图与筛选条件</span>
          </div>
          <button
            type="button"
            class="fluent-switch"
            :class="{ on: Boolean(preferences.restore_last_session) }"
            role="switch"
            :aria-checked="Boolean(preferences.restore_last_session)"
            aria-label="记住上次浏览状态"
            @click="emit('updatePref', 'restore_last_session', !preferences.restore_last_session)"
          ></button>
        </div>
      </div>
    </section>

    <section class="sgp-section">
      <h3 class="sgp-section-title">内容过滤</h3>
      <div class="sgp-card">
        <div
          class="sgp-row"
          data-tip="开启后自动仅勾选「全年龄」，屏蔽 R15 及以上与未分级作品"
        >
          <div class="sgp-row-info">
            <span class="sgp-row-label">青少年模式</span>
            <span class="sgp-row-desc info-detail-only"
              >开启后自动仅勾选「全年龄」，屏蔽 R15 及以上与未分级作品</span
            >
          </div>
          <button
            type="button"
            class="fluent-switch"
            :class="{ on: Boolean(preferences.teen_mode) }"
            role="switch"
            :aria-checked="Boolean(preferences.teen_mode)"
            aria-label="青少年模式"
            @click="emit('updatePref', 'teen_mode', !preferences.teen_mode)"
          ></button>
        </div>

        <div
          class="sgp-row sgp-row-wrap"
          data-tip="多选允许展示的分级（至少保留 1 项）；开启青少年模式时点击其他分级将自动关闭青少年模式"
        >
          <div class="sgp-row-info">
            <span class="sgp-row-label">允许展示的分级</span>
            <span class="sgp-row-desc info-detail-only"
              >多选允许展示的分级（至少保留 1 项）；开启青少年模式时点击其他分级将自动关闭青少年模式</span
            >
          </div>
          <div class="sgp-rating-pills" role="group" aria-label="允许展示的分级">
            <button
              v-for="opt in RATING_OPTIONS"
              :key="opt.value"
              type="button"
              class="sgp-rating-pill"
              :class="[
                `tone-${opt.tone}`,
                {
                  'is-active': activeRatingSet.has(opt.value),
                  'is-locked': isLastActiveRating(opt.value),
                },
              ]"
              :aria-pressed="activeRatingSet.has(opt.value)"
              :aria-disabled="isLastActiveRating(opt.value) || undefined"
              :title="isLastActiveRating(opt.value) ? '至少保留 1 项分级' : undefined"
              @click="toggleRating(opt.value)"
            >
              {{ opt.label }}
            </button>
          </div>
        </div>
      </div>
    </section>

    <section class="sgp-section">
      <h3 class="sgp-section-title">应用与启动</h3>
      <div class="sgp-card">
        <div class="sgp-row" data-tip="登录系统后自动启动媒体库工作台">
          <div class="sgp-row-info">
            <span class="sgp-row-label">开机自启动</span>
            <span class="sgp-row-desc info-detail-only">登录系统后自动启动媒体库工作台</span>
          </div>
          <button
            type="button"
            class="fluent-switch"
            :class="{ on: Boolean(preferences.auto_start) }"
            role="switch"
            :aria-checked="Boolean(preferences.auto_start)"
            aria-label="开机自启动"
            @click="emit('updatePref', 'auto_start', !preferences.auto_start)"
          ></button>
        </div>

        <div class="sgp-row" data-tip="启动时默认最小化到托盘后台运行">
          <div class="sgp-row-info">
            <span class="sgp-row-label">静默启动</span>
            <span class="sgp-row-desc info-detail-only">启动时默认最小化到托盘后台运行</span>
          </div>
          <button
            type="button"
            class="fluent-switch"
            :class="{ on: Boolean(preferences.silent_start) }"
            role="switch"
            :aria-checked="Boolean(preferences.silent_start)"
            aria-label="静默启动"
            @click="emit('updatePref', 'silent_start', !preferences.silent_start)"
          ></button>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.sgp-root {
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.sgp-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.sgp-section-title {
  font-size: calc(12px * var(--font-scale));
  font-weight: 600;
  color: var(--text-muted);
  letter-spacing: 0.02em;
  padding: 0 2px;
}

.sgp-card {
  border-radius: 10px;
  border: 1px solid var(--dialog-border);
  background: var(--dialog-card-bg);
  overflow: hidden;
}

.sgp-card-pad {
  padding: 12px;
}

.sgp-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 13px 16px;
  border-bottom: 1px solid var(--dialog-divider);
}

.sgp-row:last-child {
  border-bottom: none;
}

.sgp-row-info {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  flex: 1;
}

.sgp-row-label {
  font-size: calc(13px * var(--font-scale));
  font-weight: 500;
  color: var(--text-primary);
}

.sgp-row-desc {
  font-size: calc(11.5px * var(--font-scale));
  color: var(--text-muted);
  line-height: 1.4;
}

.sgp-segmented {
  display: inline-grid;
  grid-template-columns: repeat(3, minmax(56px, auto));
  gap: 3px;
  padding: 3px;
  border-radius: 8px;
  background: var(--dialog-seg-track-bg);
  border: 1px solid var(--dialog-border);
  flex-shrink: 0;
}

.sgp-segmented-2 {
  grid-template-columns: repeat(2, minmax(56px, auto));
}

.sgp-seg-btn {
  height: 26px;
  padding: 0 11px;
  border-radius: 6px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-secondary);
  font-size: calc(12px * var(--font-scale));
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}

.sgp-seg-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.sgp-seg-btn.is-active {
  background: var(--dialog-seg-active-bg);
  border-color: var(--dialog-border);
  color: var(--text-primary);
}

.sgp-row-wrap {
  flex-wrap: wrap;
}

.sgp-rating-pills {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.sgp-rating-pill {
  height: 28px;
  padding: 0 12px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: transparent;
  color: var(--text-muted);
  font-size: calc(12px * var(--font-scale));
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}

.sgp-rating-pill:hover:not(.is-active) {
  background: var(--bg-hover);
  border-color: var(--border-strong);
  color: var(--text-secondary);
}

.sgp-rating-pill.is-locked {
  cursor: not-allowed;
}

.sgp-rating-pill.is-active.tone-all-ages {
  background: var(--status-success-bg);
  border-color: var(--status-success-border);
  color: var(--status-success);
}

.sgp-rating-pill.is-active.tone-r15 {
  background: var(--status-warning-bg);
  border-color: var(--status-warning-border);
  color: var(--status-warning);
}

.sgp-rating-pill.is-active.tone-r18 {
  background: var(--status-danger-bg);
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}

.sgp-rating-pill.is-active.tone-r18g {
  background: var(--status-danger-hover);
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}

.sgp-rating-pill.is-active.tone-unrated {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--text-primary);
}
</style>
