<!-- @role: 沉浸空间搜索结果匹配作者无框画廊舞台 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { api, avatarUrl, formatNumber, thumbUrl } from '../../api'
import { formatPluginBadgeText, ICONS } from '../../icons'
import type { CreatorItem, PluginBadgeTone, PluginItem } from '../../types'
import { getPluginBadgeLabel, getPluginBadgeTone } from '../../utils/pluginRegistry'

const VALID_TONES = new Set<PluginBadgeTone>(['accent', 'info', 'warning', 'danger', 'purple'])

const props = withDefaults(
  defineProps<{
    query: string
    sourceFilter?: string
    plugins?: PluginItem[]
    active?: boolean
  }>(),
  {
    sourceFilter: '',
    plugins: () => [],
    active: true,
  },
)

const emit = defineEmits<{
  (e: 'selectCreator', creatorId: number, source: string): void
  (e: 'countChange', total: number, loading: boolean): void
}>()

const creators = ref<CreatorItem[]>([])
const total = ref(0)
const loading = ref(false)
const errorMessage = ref('')
const failedAvatars = ref<Set<string>>(new Set())
const failedThumbs = ref<Set<string>>(new Set())

let activeAbort: AbortController | null = null
let reqGen = 0

function sanitizeQuery(raw: string): string {
  return String(raw || '').trim().replace(/^@+/, '').trim()
}

const cleanQuery = computed(() => sanitizeQuery(props.query))
const normalizedSource = computed(() => (props.sourceFilter || '').trim().toLowerCase())

const pluginBySource = computed(() => {
  const map = new Map<string, PluginItem>()
  for (const p of props.plugins || []) {
    const srcKey = String(p?.source || p?.manifest?.source || p?.id || '').trim().toLowerCase()
    if (srcKey) map.set(srcKey, p)
  }
  return map
})

function resolveBadgeLabel(source: string): string {
  const key = String(source || '').trim().toLowerCase()
  const p = pluginBySource.value.get(key)
  if (p?.manifest) {
    const badge = formatPluginBadgeText(p.manifest.badge)
    const shortName = (p.manifest.short_name || p.manifest.name || '').trim()
    if (badge && shortName && badge.toLowerCase() !== shortName.toLowerCase()) {
      return `${badge} ${shortName}`
    }
    return shortName || badge || source
  }
  return getPluginBadgeLabel(source)
}

function resolveBadgeTone(source: string): PluginBadgeTone {
  const key = String(source || '').trim().toLowerCase()
  const raw = String(pluginBySource.value.get(key)?.manifest?.badge_tone || '').trim().toLowerCase() as PluginBadgeTone
  if (VALID_TONES.has(raw)) return raw
  return getPluginBadgeTone(source)
}

function creatorKey(c: CreatorItem): string {
  return `${c.source}:${c.id}`
}

function creatorInitial(c: CreatorItem): string {
  const text = (c.display_name || c.handle || '?').trim()
  return text ? text.charAt(0).toUpperCase() : '?'
}

function creatorSubtitle(c: CreatorItem): string {
  const handle = (c.handle || '').trim()
  const display = (c.display_name || '').trim()
  if (!handle || handle === display) return ''
  return handle.startsWith('@') ? handle : `@${handle}`
}

function creatorCountsText(c: CreatorItem): string {
  const parts: string[] = [`${formatNumber(c.work_count)} 作品`]
  if (c.photo_count > 0 && c.video_count > 0) {
    parts.push(`${formatNumber(c.photo_count)} 图 / ${formatNumber(c.video_count)} 视频`)
  } else if (c.photo_count > 0) {
    parts.push(`${formatNumber(c.photo_count)} 图`)
  } else if (c.video_count > 0) {
    parts.push(`${formatNumber(c.video_count)} 视频`)
  }
  return parts.join(' · ')
}

function onAvatarError(c: CreatorItem): void {
  const key = creatorKey(c)
  if (!failedAvatars.value.has(key)) {
    const next = new Set(failedAvatars.value)
    next.add(key)
    failedAvatars.value = next
  }
}

function onThumbError(source: string, workId: number): void {
  const key = `${source}:${workId}`
  if (!failedThumbs.value.has(key)) {
    const next = new Set(failedThumbs.value)
    next.add(key)
    failedThumbs.value = next
  }
}

function cancelPending(): void {
  reqGen++
  if (activeAbort) {
    activeAbort.abort()
    activeAbort = null
  }
}

async function loadCreators(): Promise<void> {
  cancelPending()
  if (!props.active) return

  const q = cleanQuery.value
  if (!q) {
    creators.value = []
    total.value = 0
    errorMessage.value = ''
    loading.value = false
    emit('countChange', 0, false)
    return
  }

  const gen = reqGen
  const ac = new AbortController()
  activeAbort = ac
  loading.value = true
  errorMessage.value = ''
  emit('countChange', 0, true)

  try {
    const res = await api.gallery(
      {
        search: q,
        ...(normalizedSource.value ? { source: normalizedSource.value } : {}),
        sort_by: 'works_desc',
        offset: 0,
        limit: 80,
        preview_limit: 4,
      },
      ac.signal,
    )
    if (gen !== reqGen || ac.signal.aborted) return
    const list = Array.isArray(res?.items) ? res.items : []
    creators.value = list
    total.value = typeof res?.total === 'number' ? res.total : list.length
    emit('countChange', total.value, false)
  } catch (err: unknown) {
    if (gen !== reqGen || ac.signal.aborted || (err as { name?: string })?.name === 'AbortError') return
    creators.value = []
    total.value = 0
    errorMessage.value = err instanceof Error ? err.message : String(err)
    emit('countChange', 0, false)
  } finally {
    if (gen === reqGen) {
      loading.value = false
      if (activeAbort === ac) activeAbort = null
    }
  }
}

watch([cleanQuery, normalizedSource, () => props.active], () => {
  void loadCreators()
}, { immediate: true })

onBeforeUnmount(() => {
  cancelPending()
})

function onSelectCreator(c: CreatorItem): void {
  const selectedText = window.getSelection()?.toString().trim()
  if (selectedText) return
  emit('selectCreator', c.id, c.source)
}
</script>

<template>
  <section class="ssc-root" aria-label="匹配作者列表">
    <div v-if="loading" class="ssc-overlay" role="status" aria-live="polite">
      <div class="ssc-status-line">
        <span class="ssc-spinner"></span>
        <span>正在检索作者...</span>
      </div>
    </div>

    <div v-else-if="errorMessage" class="ssc-overlay" role="alert">
      <div class="ssc-error-line">
        <span class="ssc-error-icon" v-html="ICONS.clear"></span>
        <span>作者检索失败：{{ errorMessage }}</span>
        <button type="button" class="ssc-retry-btn" @click="loadCreators">重试</button>
      </div>
    </div>

    <div v-else-if="creators.length === 0" class="ssc-overlay">
      <div class="ssc-empty-line">
        <span class="ssc-empty-icon" v-html="ICONS.search"></span>
        <span>{{ cleanQuery ? '未找到匹配的作者' : '请输入关键词检索作者' }}</span>
      </div>
    </div>

    <div v-else class="ssc-scroll">
      <div class="ssc-grid">
        <article
          v-for="c in creators"
          :key="creatorKey(c)"
          class="ssc-item"
          role="button"
          tabindex="0"
          @click="onSelectCreator(c)"
          @keydown.enter.prevent="onSelectCreator(c)"
          @keydown.space.prevent="onSelectCreator(c)"
        >
          <div class="ssc-head">
            <div class="ssc-avatar-wrap">
              <img
                v-if="!failedAvatars.has(creatorKey(c))"
                class="ssc-avatar"
                :src="avatarUrl(c.id, c.source)"
                :alt="c.display_name || c.handle"
                loading="lazy"
                decoding="async"
                @error="onAvatarError(c)"
              />
              <span v-else class="ssc-avatar-fallback">{{ creatorInitial(c) }}</span>
            </div>

            <div class="ssc-meta">
              <div class="ssc-name-row">
                <span class="ssc-name">{{ c.display_name || c.handle }}</span>
                <span class="ssc-site-pill" :class="`tone-${resolveBadgeTone(c.source)}`">
                  {{ resolveBadgeLabel(c.source) }}
                </span>
              </div>
              <div class="ssc-sub-row">
                <span v-if="creatorSubtitle(c)" class="ssc-handle">{{ creatorSubtitle(c) }}</span>
                <span class="ssc-counts">{{ creatorCountsText(c) }}</span>
              </div>
            </div>
          </div>

          <div v-if="(c.preview_works || []).length > 0" class="ssc-previews">
            <div
              v-for="w in (c.preview_works || []).slice(0, 4)"
              :key="`${w.source}:${w.id}`"
              class="ssc-thumb-slot"
            >
              <img
                v-if="!failedThumbs.has(`${w.source}:${w.id}`)"
                class="ssc-thumb"
                :src="thumbUrl(w.id, 0, 360, w.source)"
                :alt="w.title || w.work_id"
                loading="lazy"
                decoding="async"
                @error="onThumbError(w.source, w.id)"
              />
            </div>
          </div>
        </article>
      </div>
    </div>
  </section>
</template>

<style scoped>
.ssc-root {
  position: relative;
  flex: 1;
  min-width: 0;
  min-height: 0;
  width: 100%;
  display: flex;
  flex-direction: column;
  background: transparent;
}

.ssc-overlay {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
}

.ssc-status-line,
.ssc-empty-line,
.ssc-error-line {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  font-size: 13px;
  color: var(--text-secondary);
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
}

.ssc-empty-line { color: var(--text-muted); }
.ssc-error-line { color: var(--text-primary); flex-wrap: wrap; justify-content: center; }
.ssc-error-icon { display: inline-flex; align-items: center; color: var(--status-danger); }
.ssc-empty-icon { display: inline-flex; align-items: center; color: var(--text-muted); }
.ssc-error-icon :deep(svg),
.ssc-empty-icon :deep(svg) { width: 14px; height: 14px; }

.ssc-retry-btn {
  padding: 4px 12px;
  border-radius: 999px;
  border: 1px solid var(--accent-border);
  background: var(--accent-soft);
  color: var(--text-primary);
  font-size: 12px;
  font-family: inherit;
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease;
}
.ssc-retry-btn:hover { background: var(--accent-hover); border-color: var(--accent); }

@keyframes sscSpin { to { transform: rotate(360deg); } }
.ssc-spinner {
  width: 15px;
  height: 15px;
  border-radius: 50%;
  border: 2px solid var(--border-strong);
  border-top-color: var(--accent);
  animation: sscSpin 0.8s linear infinite;
  flex-shrink: 0;
}

.ssc-scroll {
  flex: 1;
  min-height: 0;
  width: 100%;
  overflow-y: auto;
  overflow-x: hidden;
  padding: 10px clamp(20px, 4vw, 52px) 28px;
}

.ssc-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 26px 28px;
  max-width: 1560px;
  margin: 0 auto;
}

.ssc-item {
  display: flex;
  flex-direction: column;
  gap: 11px;
  padding: 4px 0;
  background: transparent;
  border: none;
  box-shadow: none;
  cursor: pointer;
  outline: none;
  transition: opacity 150ms ease, transform 180ms cubic-bezier(0.22, 1, 0.36, 1);
}
.ssc-item:hover { transform: translateY(-2px); }
.ssc-item:hover .ssc-name { color: var(--accent); }
.ssc-item:focus-visible .ssc-name { color: var(--accent); text-decoration: underline; }

.ssc-head {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.ssc-avatar-wrap {
  width: 44px;
  height: 44px;
  border-radius: 50%;
  overflow: hidden;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--bg-elevated);
}

.ssc-avatar { width: 100%; height: 100%; object-fit: cover; display: block; }
.ssc-avatar-fallback { font-size: 16px; font-weight: 600; color: var(--text-secondary); }

.ssc-meta {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  flex: 1;
}

.ssc-name-row {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.ssc-name {
  font-size: 14.5px;
  font-weight: 600;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
  transition: color 140ms ease;
}

.ssc-site-pill {
  flex-shrink: 0;
  font-size: 10px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--accent-soft);
  color: var(--accent);
}
.ssc-site-pill.tone-info { background: var(--status-info-bg); color: var(--status-info); }
.ssc-site-pill.tone-warning { background: var(--status-warning-bg); color: var(--status-warning); }
.ssc-site-pill.tone-danger { background: var(--status-danger-bg); color: var(--status-danger); }
.ssc-site-pill.tone-purple { background: var(--status-purple-bg); color: var(--status-purple); }

.ssc-sub-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  font-size: 12px;
  color: var(--text-secondary);
  text-shadow: 0 1px 6px var(--spatial-legibility-halo), 0 0 2px var(--spatial-legibility-halo);
}

.ssc-handle {
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 140px;
}

.ssc-counts {
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.ssc-previews {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 6px;
}

.ssc-thumb-slot {
  aspect-ratio: 1 / 1;
  border-radius: 8px;
  overflow: hidden;
  background: var(--skeleton-base);
}

.ssc-thumb {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
  transition: transform 220ms cubic-bezier(0.22, 1, 0.36, 1);
}
.ssc-item:hover .ssc-thumb { transform: scale(1.04); }

:global(:root[data-theme-mode='light']) .ssc-name,
:global(.theme-light) .ssc-name { color: var(--text-primary); }
:global(:root[data-theme-mode='light']) .ssc-sub-row,
:global(.theme-light) .ssc-sub-row { color: var(--text-secondary); }
</style>
