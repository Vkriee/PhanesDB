<!-- @role: 沉浸空间设置弹窗「关于」面板（应用信息、版本更新与鸣谢名单） -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { formatNumber } from '../../api'
import { ABOUT_CREDITS, EASTER_EGG_LETTER, clickCreditMember, createCreditsEasterEggState, isCreditMemberLit,
  resetCreditsEasterEgg } from '../../composables/spatial/aboutEasterEgg'
import { ICONS } from '../../icons'
import type { SummaryCounts, UpdateStatus } from '../../types/system'

const props = defineProps<{
  summary?: SummaryCounts
  updateStatus?: UpdateStatus | null
  checkingUpdate?: boolean
  applyingUpdate?: boolean
}>()

const emit = defineEmits<{
  (e: 'checkUpdate'): void
  (e: 'applyUpdate'): void
}>()

const showCommits = ref(false)
const easterEggState = ref(createCreditsEasterEggState())
const celebrating = ref(false)
let celebrateTimer: ReturnType<typeof setTimeout> | null = null
const clearCelebrateTimer = () => { if (celebrateTimer !== null) { clearTimeout(celebrateTimer); celebrateTimer = null } }
const isCreditLit = (memberId: string) => isCreditMemberLit(easterEggState.value, memberId)
function handleCreditClick(memberId: string) {
  const step = clickCreditMember(easterEggState.value, memberId)
  easterEggState.value = step.state
  if (!step.justUnlocked) return
  clearCelebrateTimer(); celebrating.value = true
  celebrateTimer = setTimeout(() => { celebrating.value = false; celebrateTimer = null }, 960)
}
function handleCollapseLetter() { clearCelebrateTimer(); celebrating.value = false; easterEggState.value = resetCreditsEasterEgg() }
onBeforeUnmount(clearCelebrateTimer)

const isReleaseMode = computed(() => props.updateStatus?.update_mode === 'release')
const hasUpdateSource = computed(() => Boolean(props.updateStatus && (props.updateStatus.update_mode === 'release' || props.updateStatus.is_git_repo)))
const canApplyUpdate = computed(() => Boolean(props.updateStatus && (props.updateStatus.can_update ?? props.updateStatus.is_git_repo)))
const needsFullPackage = computed(() => Boolean(isReleaseMode.value && props.updateStatus?.has_update && props.updateStatus?.requires_full_package))

const versionText = computed(() => {
  const status = props.updateStatus
  if (!status) return '本地版本'
  if (status.update_mode === 'release') {
    return status.local_tag || (status.local_version ? `v${status.local_version}` : '正式版')
  }
  const shortCommit = status.local_commit ? status.local_commit.slice(0, 7) : ''
  if (status.branch && shortCommit) return `${status.branch} · ${shortCommit}`
  if (status.branch) return status.branch
  if (shortCommit) return shortCommit
  return '本地版本'
})

const statusBadge = computed<{ text: string; tone: 'info' | 'success' | 'warning' } | null>(() => {
  const status = props.updateStatus
  if (!status) return null
  if (status.has_update) {
    if (status.update_mode === 'release') {
      return { text: status.requires_full_package ? '需下载完整包' : `新版 ${status.remote_tag || status.remote_version || ''}`.trim(), tone: 'info' }
    }
    return { text: status.behind_count > 0 ? `有 ${status.behind_count} 项新更新` : '有更新', tone: 'info' }
  }
  if (status.dirty) return { text: '工作区有改动', tone: 'warning' }
  if (hasUpdateSource.value && !status.error && status.checked_at) {
    return { text: '已是最新', tone: 'success' }
  }
  return null
})

const versionSubtext = computed(() => {
  const status = props.updateStatus
  if (!status) return '点击检查更新以获取远端版本状态'
  if (!hasUpdateSource.value) return '当前文件夹未检测到可用更新源'
  if (status.error) return status.error
  if (status.has_update) {
    if (status.update_mode === 'release' && status.requires_full_package) {
      return `发现新版本 ${status.remote_tag || status.remote_version || ''}，本次升级需重新下载完整安装包`
    }
    if (status.latest_subject) return `最新更新：${status.latest_subject}`
    return status.behind_count > 0
      ? `发现 ${status.behind_count} 个新更新可安装`
      : '发现新版本可更新'
  }
  if (status.checked_at) {
    return status.local_subject
      ? `当前已是最新版本 · ${status.local_subject}`
      : '当前已是最新版本'
  }
  return status.local_subject || (status.update_mode === 'release' ? '当前为正式发布版' : '当前已是最新本地提交')
})

const pendingCommits = computed(() => {
  const list = props.updateStatus?.commits
  return Array.isArray(list) ? list.slice(0, 8) : []
})

const checkedAtText = computed(() => {
  const ts = props.updateStatus?.checked_at
  if (!ts) return ''
  const ms = ts > 1e12 ? ts : ts * 1000
  const d = new Date(ms)
  if (Number.isNaN(d.getTime())) return ''
  const hh = String(d.getHours()).padStart(2, '0')
  const mm = String(d.getMinutes()).padStart(2, '0')
  const ss = String(d.getSeconds()).padStart(2, '0')
  return `上次检查 ${hh}:${mm}:${ss}`
})
</script>

<template>
  <div class="sap-root">
    <!-- 应用身份 -->
    <section class="sap-hero" data-tip="去容器化深色无边界沉浸式画廊与多站点媒体库工作台">
      <img :src="'/api/app-icon'" alt="PhanesDB" class="sap-hero-icon" />
      <div class="sap-hero-meta">
        <div class="sap-hero-title-row">
          <h3 class="sap-hero-title">PhanesDB</h3>
          <span class="sap-version-chip">{{ versionText }}</span>
          <span v-if="statusBadge" class="sap-status-pill" :data-tone="statusBadge.tone">
            {{ statusBadge.text }}
          </span>
        </div>
        <p class="sap-hero-desc info-detail-only">去容器化深色无边界沉浸式画廊与多站点媒体库工作台</p>
        <p v-if="summary" class="sap-hero-stats">
          {{ formatNumber(summary.work_count) }} 作品 ·
          {{ formatNumber(summary.media_count) }} 媒体 ·
          {{ formatNumber(summary.creator_count) }} 创作者
        </p>
      </div>
    </section>

    <!-- 版本与更新 -->
    <section class="sap-section">
      <h3 class="sap-section-title">版本与更新</h3>
      <div class="sap-card">
        <div class="sap-row sap-row-wrap">
          <div class="sap-row-ico" v-html="ICONS.bolt"></div>
          <div class="sap-row-info">
            <div class="sap-row-head">
              <span class="sap-row-label">检查更新</span>
              <span v-if="checkedAtText" class="sap-checked-at">{{ checkedAtText }}</span>
            </div>
            <span class="sap-row-desc" :class="{ 'is-error': Boolean(updateStatus?.error) }">
              {{ versionSubtext }}
            </span>
          </div>
          <div class="sap-actions">
            <button v-if="updateStatus?.has_update && pendingCommits.length > 0" type="button" class="sap-btn"
              @click="showCommits = !showCommits">
              {{ showCommits ? '收起详情' : '查看详情' }}
            </button>
            <button type="button" class="sap-btn" :disabled="Boolean(checkingUpdate || applyingUpdate)"
              @click="emit('checkUpdate')">
              {{ checkingUpdate ? '检查中…' : '检查更新' }}
            </button>
            <button v-if="hasUpdateSource && (canApplyUpdate || needsFullPackage)" type="button" class="sap-btn"
              :class="{ 'sap-btn-accent': Boolean(updateStatus?.has_update) }"
              :disabled="Boolean(applyingUpdate || checkingUpdate)" @click="emit('applyUpdate')">
              {{ needsFullPackage ? '下载完整包' : (applyingUpdate ? '更新中…' : '一键更新') }}
            </button>
          </div>
        </div>

        <div v-if="showCommits && updateStatus?.has_update && pendingCommits.length > 0" class="sap-commits">
          <div v-for="(c, idx) in pendingCommits" :key="`${c.hash}-${idx}`" class="sap-commit-row">
            <span v-if="!isReleaseMode" class="sap-commit-hash">{{ c.hash.slice(0, 7) }}</span>
            <span class="sap-commit-subj">{{ c.subject }}</span>
          </div>
        </div>
      </div>
    </section>

    <!-- 鸣谢名单 -->
    <section class="sap-section">
      <div class="sap-section-head">
        <h3 class="sap-section-title" data-tip="感谢陪伴与共创">鸣谢名单</h3>
        <span class="sap-section-hint info-detail-only">感谢陪伴与共创</span>
      </div>
      <div class="sap-card sap-credits-card">
        <div class="sap-credits-grid">
          <button v-for="entry in ABOUT_CREDITS" :key="entry.name" type="button" class="sap-credit-tile"
            :class="{ 'is-lit': isCreditLit(entry.name), 'is-celebrating': celebrating }" :data-tone="entry.tone"
            :aria-pressed="isCreditLit(entry.name)" @click="handleCreditClick(entry.name)">
            <span class="sap-credit-badge" aria-hidden="true">{{ entry.initial }}</span>
            <span class="sap-credit-name">{{ entry.name }}</span>
            <span class="sap-credit-spark" aria-hidden="true" v-html="ICONS.sparkle"></span>
          </button>
        </div>
      </div>

      <Transition name="sap-letter">
        <article v-if="easterEggState.unlocked" class="sap-letter-card" aria-live="polite" :aria-label="EASTER_EGG_LETTER.badge">
          <div class="sap-letter-head">
            <span class="sap-letter-badge">{{ EASTER_EGG_LETTER.badge }}</span>
            <button type="button" class="sap-letter-close" @click="handleCollapseLetter">收起</button>
          </div>
          <p class="sap-letter-body selectable-text">{{ EASTER_EGG_LETTER.body }}</p>
          <p class="sap-letter-sign selectable-text">{{ EASTER_EGG_LETTER.signature }}</p>
        </article>
      </Transition>
    </section>
  </div>
</template>

<style scoped>
.sap-root { display: flex; flex-direction: column; gap: 18px; }

.sap-hero { display: flex; align-items: center; gap: 16px; padding: 18px 20px; border-radius: 12px; border: 1px solid var(--dialog-border);
  background: var(--dialog-card-bg); }

.sap-hero-icon { width: 52px; height: 52px; border-radius: 12px; object-fit: cover; flex-shrink: 0;
  border: 1px solid var(--border-subtle); }

.sap-hero-meta { display: flex; flex-direction: column; gap: 4px; min-width: 0; flex: 1; }

.sap-hero-title-row { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }

.sap-hero-title { font-size: calc(17px * var(--font-scale)); font-weight: 700; color: var(--text-primary); line-height: 1.2; }

.sap-version-chip { padding: 2px 8px; border-radius: 999px; background: var(--bg-surface-subtle); border: 1px solid var(--border-subtle);
  color: var(--text-secondary); font-size: calc(11px * var(--font-scale)); font-variant-numeric: tabular-nums; }

.sap-status-pill { padding: 2px 8px; border-radius: 999px; font-size: calc(10.5px * var(--font-scale)); font-weight: 600;
  border: 1px solid var(--status-info-border); background: var(--status-info-bg); color: var(--status-info); }

.sap-status-pill[data-tone='success'] { border-color: var(--status-success-border); background: var(--status-success-bg);
  color: var(--status-success); }

.sap-status-pill[data-tone='warning'] { border-color: var(--status-warning-border); background: var(--status-warning-bg);
  color: var(--status-warning); }

.sap-hero-desc { font-size: calc(12.5px * var(--font-scale)); color: var(--text-secondary); line-height: 1.4; }

.sap-hero-stats { font-size: calc(11.5px * var(--font-scale)); color: var(--text-muted); font-variant-numeric: tabular-nums; }

.sap-section { display: flex; flex-direction: column; gap: 8px; }

.sap-section-head { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; padding: 0 2px; }

.sap-section-title { font-size: calc(12px * var(--font-scale)); font-weight: 600; color: var(--text-muted); letter-spacing: 0.02em;
  padding: 0 2px; }

.sap-section-head .sap-section-title { padding: 0; }

.sap-section-hint { font-size: calc(11.5px * var(--font-scale)); color: var(--text-muted); }

.sap-card { border-radius: 10px; border: 1px solid var(--dialog-border); background: var(--dialog-card-bg); overflow: hidden; }

.sap-row { display: flex; align-items: center; justify-content: space-between; gap: 14px; padding: 14px 16px; }

.sap-row-wrap { flex-wrap: wrap; }

.sap-row-ico { width: 22px; display: flex; align-items: center; justify-content: center; color: var(--text-secondary); flex-shrink: 0; }

.sap-row-info { display: flex; flex-direction: column; gap: 3px; min-width: 0; flex: 1; }

.sap-row-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

.sap-row-label { font-size: calc(13px * var(--font-scale)); font-weight: 500; color: var(--text-primary); }

.sap-checked-at { font-size: calc(11px * var(--font-scale)); color: var(--text-muted); font-variant-numeric: tabular-nums; }

.sap-row-desc { font-size: calc(11.5px * var(--font-scale)); color: var(--text-muted); line-height: 1.45; }

.sap-row-desc.is-error { color: var(--status-danger); }

.sap-actions { display: flex; align-items: center; gap: 8px; flex-shrink: 0; }

.sap-btn { height: 30px; padding: 0 13px; border-radius: 7px; border: 1px solid var(--border-strong); background: var(--bg-elevated);
  color: var(--text-primary); font-size: calc(12px * var(--font-scale)); font-weight: 500; cursor: pointer; white-space: nowrap;
  transition: background-color 0.14s ease, border-color 0.14s ease, opacity 0.14s ease; }

.sap-btn:hover:not(:disabled) { background: var(--bg-hover); border-color: var(--accent-border); }

.sap-btn:disabled { opacity: 0.55; cursor: default; }

.sap-btn-accent { background: var(--accent); border-color: var(--accent); color: var(--text-on-accent); }

.sap-btn-accent:hover:not(:disabled) { background: color-mix(in srgb, var(--accent) 88%, var(--pal-ink)); border-color: var(--accent); }

.sap-commits { border-top: 1px solid var(--dialog-divider); padding: 10px 16px; display: flex; flex-direction: column; gap: 6px;
  background: var(--bg-surface-subtle); }

.sap-commit-row { display: flex; align-items: baseline; gap: 10px; font-size: calc(11.5px * var(--font-scale)); line-height: 1.4; }

.sap-commit-hash { font-family: 'Cascadia Mono', 'Consolas', monospace; color: var(--accent); font-variant-numeric: tabular-nums;
  flex-shrink: 0; }

.sap-commit-subj { color: var(--text-secondary); min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.sap-credits-card { padding: 14px; }

.sap-credits-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }

.sap-credit-tile { --credit-fg: var(--accent); --credit-bg: var(--accent-soft); --credit-border: var(--accent-border); appearance: none;
  width: 100%; text-align: left; font: inherit; color: inherit; cursor: pointer; display: flex; align-items: center; gap: 12px;
  padding: 12px 14px; border-radius: 9px; border: 1px solid var(--border-subtle); background: var(--bg-surface-subtle);
  transition: background-color 0.2s ease, border-color 0.2s ease, box-shadow 0.24s ease, transform 0.14s ease; }
.sap-credit-tile:hover { background: var(--bg-hover); border-color: var(--credit-border); }
.sap-credit-tile:active { transform: scale(0.985); }
.sap-credit-tile:focus-visible { outline: 2px solid var(--credit-border); outline-offset: 2px; }
.sap-credit-tile.is-lit { border-color: var(--credit-border);
  background: color-mix(in srgb, var(--credit-bg) 52%, var(--bg-surface-subtle));
  box-shadow: 0 0 0 1px color-mix(in srgb, var(--credit-fg) 18%, transparent), 0 4px 16px color-mix(in srgb, var(--credit-fg) 14%, transparent), var(--shadow-inset-highlight); }
.sap-credit-tile.is-celebrating { animation: sap-star-pulse 0.78s cubic-bezier(0.22, 1, 0.36, 1) both; }
.sap-credit-tile.is-celebrating:nth-child(2) { animation-delay: 55ms; }
.sap-credit-tile.is-celebrating:nth-child(3) { animation-delay: 110ms; }
.sap-credit-tile.is-celebrating:nth-child(4) { animation-delay: 165ms; }
.sap-credit-tile[data-tone='info'] { --credit-fg: var(--status-info); --credit-bg: var(--status-info-bg); --credit-border: var(--status-info-border); }
.sap-credit-tile[data-tone='purple'] { --credit-fg: var(--status-purple); --credit-bg: var(--status-purple-bg); --credit-border: var(--status-purple-border); }
.sap-credit-tile[data-tone='success'] { --credit-fg: var(--status-success); --credit-bg: var(--status-success-bg); --credit-border: var(--status-success-border); }
.sap-credit-badge { display: inline-flex; align-items: center; justify-content: center; width: 32px; height: 32px; border-radius: 8px;
  background: var(--credit-bg); border: 1px solid var(--credit-border); color: var(--credit-fg); font-size: calc(12px * var(--font-scale));
  font-weight: 700; letter-spacing: 0.02em; flex-shrink: 0; transition: box-shadow 0.24s ease, border-color 0.2s ease; }
.sap-credit-tile.is-lit .sap-credit-badge { border-color: color-mix(in srgb, var(--credit-fg) 52%, transparent); box-shadow: 0 0 10px color-mix(in srgb, var(--credit-fg) 22%, transparent); }
.sap-credit-name { flex: 1; min-width: 0; font-size: calc(13px * var(--font-scale)); font-weight: 600; color: var(--text-primary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.sap-credit-spark { display: inline-flex; align-items: center; justify-content: center; color: var(--credit-fg); opacity: 0.7;
  flex-shrink: 0; transition: opacity 0.24s ease, transform 0.28s cubic-bezier(0.22, 1, 0.36, 1), filter 0.24s ease; }
.sap-credit-tile.is-lit .sap-credit-spark { opacity: 1; transform: scale(1.12); filter: drop-shadow(0 0 6px color-mix(in srgb, var(--credit-fg) 56%, transparent)); }
.sap-credit-spark :deep(svg) { width: 14px; height: 14px; }
.sap-credit-tile.is-lit .sap-credit-spark :deep(svg path) { fill: currentColor; }
.sap-letter-card { position: relative; margin-top: 4px; padding: 16px 18px; border-radius: 10px;
  border: 1px solid color-mix(in srgb, var(--accent) 26%, var(--dialog-border));
  background: radial-gradient(120% 100% at 0% 0%, color-mix(in srgb, var(--accent) 10%, transparent), transparent 58%), radial-gradient(100% 100% at 100% 100%, color-mix(in srgb, var(--status-purple) 9%, transparent), transparent 56%), color-mix(in srgb, var(--dialog-card-bg) 82%, transparent);
  backdrop-filter: blur(14px);
  box-shadow: var(--shadow-inset-highlight), 0 10px 28px color-mix(in srgb, var(--pal-canvas) 22%, transparent); display: flex;
  flex-direction: column; gap: 10px; }
.sap-letter-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.sap-letter-badge { font-size: calc(11.5px * var(--font-scale)); font-weight: 600; color: var(--accent); letter-spacing: 0.02em; }
.sap-letter-close { appearance: none; height: 24px; padding: 0 10px; border-radius: 6px; border: 1px solid var(--border-subtle);
  background: color-mix(in srgb, var(--bg-elevated) 72%, transparent); color: var(--text-secondary); font-family: inherit;
  font-size: calc(11px * var(--font-scale)); font-weight: 500; cursor: pointer; flex-shrink: 0;
  transition: background-color 0.14s ease, border-color 0.14s ease, color 0.14s ease; }
.sap-letter-close:hover { background: var(--bg-hover); border-color: var(--border-strong); color: var(--text-primary); }
.sap-letter-close:focus-visible { outline: 2px solid var(--accent-border); outline-offset: 2px; }
.sap-letter-body { font-size: calc(12.5px * var(--font-scale)); line-height: 1.72; color: var(--text-primary); opacity: 0.92; }
.sap-letter-sign { align-self: flex-end; font-size: calc(11.5px * var(--font-scale)); color: var(--text-secondary); letter-spacing: 0.01em; }
.sap-letter-enter-active { transition: opacity 0.34s cubic-bezier(0.22, 1, 0.36, 1), transform 0.36s cubic-bezier(0.22, 1, 0.36, 1); }
.sap-letter-leave-active { transition: opacity 0.2s ease, transform 0.2s ease; }
.sap-letter-enter-from, .sap-letter-leave-to { opacity: 0; transform: translateY(-6px) scale(0.985); }
@keyframes sap-star-pulse {
  0%, 100% { transform: scale(1); box-shadow: 0 0 0 1px color-mix(in srgb, var(--credit-fg) 18%, transparent), 0 4px 16px color-mix(in srgb, var(--credit-fg) 14%, transparent), var(--shadow-inset-highlight); }
  42% { transform: scale(1.018); box-shadow: 0 0 0 2px color-mix(in srgb, var(--credit-fg) 42%, transparent), 0 0 22px color-mix(in srgb, var(--credit-fg) 32%, transparent), var(--shadow-inset-highlight); }
}
@media (prefers-reduced-motion: reduce) {
  .sap-credit-tile, .sap-credit-badge, .sap-credit-spark, .sap-letter-close, .sap-letter-enter-active, .sap-letter-leave-active { transition: none; }
  .sap-credit-tile:active, .sap-credit-tile.is-lit .sap-credit-spark, .sap-letter-enter-from, .sap-letter-leave-to { transform: none; }
  .sap-credit-tile.is-celebrating { animation: none; }
}

@media (max-width: 560px) {
  .sap-credits-grid { grid-template-columns: 1fr; }
}
</style>
