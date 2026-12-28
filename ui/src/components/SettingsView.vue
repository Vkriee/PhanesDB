<script setup lang="ts">
import { computed, ref } from 'vue'
import type { ThemeAppearanceApi } from '../composables/useThemeAppearance'
import {
  ALL_CONTENT_FILTER_RATINGS,
  normalizeContentFilterRatings,
  type ContentFilterRating,
} from '../composables/useWorksStreamLoader'
import { ICONS } from '../icons'
import type {
  AppSettings,
  CacheStats,
  PluginItem,
  SummaryCounts,
  UpdateStatus,
} from '../types'
import FluentConfirmModal from './FluentConfirmModal.vue'
import AppearanceSettingsCard from './settings/AppearanceSettingsCard.vue'
import AiTaggingSettingsCard from './settings/AiTaggingSettingsCard.vue'
import StorageAndUpdateCard from './settings/StorageAndUpdateCard.vue'
import LayoutModeCards from './spatial/LayoutModeCards.vue'

const props = defineProps<{
  settings: AppSettings
  themeApi: ThemeAppearanceApi
  summary: SummaryCounts
  cacheStats: CacheStats
  plugins: PluginItem[]
  scanning: boolean
  updateStatus?: UpdateStatus | null
  checkingUpdate?: boolean
  applyingUpdate?: boolean
}>()

const emit = defineEmits<{
  (e: 'updatePref', key: keyof AppSettings['preferences'], value: any): void
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'openFailedWorksFolder'): void
  (e: 'triggerScan'): void
  (e: 'checkUpdate'): void
  (e: 'applyUpdate'): void
  (e: 'resetSettings'): void
  (e: 'notify', msg: string): void
}>()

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

const INFO_VISIBILITY_OPTIONS: ReadonlyArray<{
  value: 'detailed' | 'compact'
  label: string
}> = [
  { value: 'detailed', label: '详细模式' },
  { value: 'compact', label: '精简模式' },
]

const currentInfoVisibility = computed<'detailed' | 'compact'>(() =>
  props.settings.preferences.info_visibility === 'compact' ? 'compact' : 'detailed',
)

const activeRatings = computed<ContentFilterRating[]>(() =>
  Boolean(props.settings.preferences.teen_mode)
    ? ['all_ages']
    : normalizeContentFilterRatings(props.settings.preferences.content_filter_ratings),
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

const showResetConfirm = ref(false)

function confirmResetAll() {
  showResetConfirm.value = false
  emit('resetSettings')
}
</script>

<template>
  <div class="pane-padded settings-outer">
    <div class="pane-header" style="margin-bottom: 18px">
      <div class="pane-title-row" data-tip="单击图片看大图；滚轮上下翻动，按住 Ctrl 滚轮缩放，双击放大；鼠标侧键可前进/后退">
        <span v-html="ICONS.gear"></span>
        <span class="pane-title">设置</span>
      </div>
    </div>

    <div class="settings-scroll">
      <div>
        <div class="s-group-title">界面布局</div>
        <LayoutModeCards
          :model-value="settings.preferences.ui_layout === 'classic' ? 'classic' : 'spatial'"
          @update:model-value="emit('updatePref', 'ui_layout', $event)"
        />
      </div>

      <AppearanceSettingsCard
        :preferences="settings.preferences"
        :theme-api="themeApi"
        @update-pref="(k, v) => emit('updatePref', k, v)"
        @notify="emit('notify', $event)"
      />

      <!-- 浏览与交互 -->
      <div>
        <div class="s-group-title">浏览与交互</div>
        <div class="s-list">
          <div
            class="s-card"
            data-tip="控制界面中说明文字的显示程度：精简模式会隐藏大部分常驻介绍，让页面更清爽（鼠标悬停仍可查看提示）"
          >
            <div class="s-left">
              <div class="s-ico" v-html="ICONS.eye"></div>
              <div class="s-info">
                <div class="s-name">可见信息</div>
                <div class="s-desc info-detail-only">
                  控制界面中说明文字的显示程度：精简模式会隐藏大部分常驻介绍，让页面更清爽（鼠标悬停仍可查看提示）
                </div>
              </div>
            </div>
            <div class="s-ctrl">
              <div class="s-seg-pills" role="group" aria-label="可见信息">
                <button
                  v-for="opt in INFO_VISIBILITY_OPTIONS"
                  :key="opt.value"
                  type="button"
                  class="s-seg-pill"
                  :class="{ active: currentInfoVisibility === opt.value }"
                  :aria-pressed="currentInfoVisibility === opt.value"
                  @click="emit('updatePref', 'info_visibility', opt.value)"
                >
                  {{ opt.label }}
                </button>
              </div>
            </div>
          </div>

          <div
            class="s-card"
            data-tip="鼠标移到作品上时显示轻盈上浮动画，稍作停留可预览文字内容和标签"
          >
            <div class="s-left">
              <div class="s-ico" v-html="ICONS.sparkle"></div>
              <div class="s-info">
                <div class="s-name">界面动效与作品悬停预览</div>
                <div class="s-desc info-detail-only">
                  鼠标移到作品上时显示轻盈上浮动画，稍作停留可预览文字内容和标签
                </div>
              </div>
            </div>
            <div class="s-ctrl">
              <span>{{ settings.preferences.enable_animations_and_tooltips ? '开' : '关' }}</span>
              <button
                type="button"
                class="fluent-switch"
                :class="{ on: Boolean(settings.preferences.enable_animations_and_tooltips) }"
                role="switch"
                :aria-checked="Boolean(settings.preferences.enable_animations_and_tooltips)"
                aria-label="界面动效与作品悬停预览"
                @click="
                  emit(
                    'updatePref',
                    'enable_animations_and_tooltips',
                    !settings.preferences.enable_animations_and_tooltips,
                  )
                "
              ></button>
            </div>
          </div>

          <div
            class="s-card"
            data-tip="下次打开软件时，自动回到上次关闭前的页面、侧栏展开状态、排序方式和窗口大小位置"
          >
            <div class="s-left">
              <div class="s-ico" v-html="ICONS.compass"></div>
              <div class="s-info">
                <div class="s-name">记住上次浏览状态</div>
                <div class="s-desc info-detail-only">
                  启动时恢复上次所在的视图与筛选条件
                </div>
              </div>
            </div>
            <div class="s-ctrl">
              <span>{{ settings.preferences.restore_last_session ? '开' : '关' }}</span>
              <button
                type="button"
                class="fluent-switch"
                :class="{ on: Boolean(settings.preferences.restore_last_session) }"
                role="switch"
                :aria-checked="Boolean(settings.preferences.restore_last_session)"
                aria-label="记住上次浏览状态"
                @click="
                  emit('updatePref', 'restore_last_session', !settings.preferences.restore_last_session)
                "
              ></button>
            </div>
          </div>
        </div>
      </div>

      <!-- 内容过滤 -->
      <div>
        <div class="s-group-title">内容过滤</div>
        <div class="s-list">
          <div
            class="s-card"
            data-tip="开启后自动仅勾选「全年龄」，屏蔽 R15 及以上与未分级作品"
          >
            <div class="s-left">
              <div class="s-ico" v-html="ICONS.shield"></div>
              <div class="s-info">
                <div class="s-name">青少年模式</div>
                <div class="s-desc">开启后自动仅勾选「全年龄」，屏蔽 R15 及以上与未分级作品</div>
              </div>
            </div>
            <div class="s-ctrl">
              <span>{{ settings.preferences.teen_mode ? '开' : '关' }}</span>
              <button
                type="button"
                class="fluent-switch"
                :class="{ on: Boolean(settings.preferences.teen_mode) }"
                role="switch"
                :aria-checked="Boolean(settings.preferences.teen_mode)"
                aria-label="青少年模式"
                @click="emit('updatePref', 'teen_mode', !settings.preferences.teen_mode)"
              ></button>
            </div>
          </div>

          <div
            class="s-card s-card-rating"
            data-tip="多选允许展示的分级（至少保留 1 项）；开启青少年模式时点击其他分级将自动关闭青少年模式"
          >
            <div class="s-left">
              <div class="s-ico" v-html="ICONS.shield"></div>
              <div class="s-info">
                <div class="s-name">允许展示的分级</div>
                <div class="s-desc">多选允许展示的分级（至少保留 1 项）；开启青少年模式时点击其他分级将自动关闭青少年模式</div>
              </div>
            </div>
            <div class="s-rating-pills" role="group" aria-label="允许展示的分级">
              <button
                v-for="opt in RATING_OPTIONS"
                :key="opt.value"
                type="button"
                class="s-rating-pill"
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
      </div>

      <!-- 2. 启动与后台准备 -->
      <div>
        <div class="s-group-title">启动与后台准备</div>
        <div class="s-list">
          <div class="s-card" data-tip="开机登录 Windows 后自动在后台启动，提前准备好列表和缩略图，打开即可流畅浏览">
            <div class="s-left">
              <div class="s-ico" v-html="ICONS.bolt"></div>
              <div class="s-name">开机自启动</div>
            </div>
            <div class="s-ctrl">
              <span>{{ settings.preferences.auto_start ? '开' : '关' }}</span>
              <div
                class="fluent-switch"
                :class="{ on: Boolean(settings.preferences.auto_start) }"
                @click="emit('updatePref', 'auto_start', !settings.preferences.auto_start)"
              ></div>
            </div>
          </div>

          <div class="s-card" data-tip="仅在开机自启动时生效：不弹出主窗口，静静在右下角托盘运行；手动打开时仍会直接显示窗口">
            <div class="s-left">
              <div class="s-ico" v-html="ICONS.shield"></div>
              <div class="s-name">静默启动</div>
            </div>
            <div class="s-ctrl">
              <span>{{ settings.preferences.silent_start ? '开' : '关' }}</span>
              <div
                class="fluent-switch"
                :class="{ on: Boolean(settings.preferences.silent_start) }"
                @click="emit('updatePref', 'silent_start', !settings.preferences.silent_start)"
              ></div>
            </div>
          </div>
        </div>
      </div>

      <AiTaggingSettingsCard
        @open-failed-works-folder="emit('openFailedWorksFolder')"
        @notify="emit('notify', $event)"
      />

      <StorageAndUpdateCard
        :summary="summary"
        :cache-stats="cacheStats"
        :plugins="plugins"
        :scanning="scanning"
        :update-status="updateStatus"
        :checking-update="checkingUpdate"
        :applying-update="applyingUpdate"
        @trigger-scan="emit('triggerScan')"
        @check-update="emit('checkUpdate')"
        @apply-update="emit('applyUpdate')"
        @request-reset="showResetConfirm = true"
      />
    </div>

    <FluentConfirmModal
      :open="showResetConfirm"
      title="确认重置所有配置项？"
      confirm-text="确认重置"
      tone="danger"
      @cancel="showResetConfirm = false"
      @confirm="confirmResetAll"
    >
      将恢复所有界面设置、主题配色、透明度、开机自启、侧栏宽度与排序筛选为默认状态。<br />
      已下载的作品文件、本地记录与登录凭证 <strong>不会被删除</strong>。
    </FluentConfirmModal>
  </div>
</template>

<style scoped>
.settings-outer {
  overflow-y: auto;
}
.settings-scroll {
  display: flex;
  flex-direction: column;
  gap: 20px;
  max-width: 980px;
  padding-bottom: 24px;
}
.s-group-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
  margin-bottom: 8px;
}
.s-list {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.s-card {
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  border-radius: 6px;
  min-height: 52px;
  padding: 11px 18px;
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
.s-info {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}
.s-desc {
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.4;
}
.s-ctrl {
  display: flex;
  align-items: center;
  gap: 11px;
  font-size: 13px;
  color: var(--text-secondary);
  flex-shrink: 0;
}
.s-seg-pills {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 3px;
  border-radius: 8px;
  background: var(--dialog-seg-track-bg);
  border: 1px solid var(--dialog-border);
}
.s-seg-pill {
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
.s-seg-pill:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.s-seg-pill.active {
  background: var(--dialog-seg-active-bg);
  border-color: var(--dialog-border);
  color: var(--text-primary);
  font-weight: 600;
}
.s-card-rating {
  flex-wrap: wrap;
}
.s-rating-pills {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.s-rating-pill {
  height: 28px;
  padding: 0 12px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: transparent;
  color: var(--text-muted);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.s-rating-pill:hover:not(.is-active) {
  background: var(--bg-hover);
  border-color: var(--border-strong);
  color: var(--text-secondary);
}
.s-rating-pill.is-locked {
  cursor: not-allowed;
}
.s-rating-pill.is-active.tone-all-ages {
  background: var(--status-success-bg);
  border-color: var(--status-success-border);
  color: var(--status-success);
}
.s-rating-pill.is-active.tone-r15 {
  background: var(--status-warning-bg);
  border-color: var(--status-warning-border);
  color: var(--status-warning);
}
.s-rating-pill.is-active.tone-r18 {
  background: var(--status-danger-bg);
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}
.s-rating-pill.is-active.tone-r18g {
  background: var(--status-danger-hover);
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}
.s-rating-pill.is-active.tone-unrated {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--text-primary);
}
</style>
