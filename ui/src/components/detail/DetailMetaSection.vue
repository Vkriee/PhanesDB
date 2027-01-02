<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { api, formatBytes, formatDateTime, formatDuration, formatNumber } from '../../api'
import { refreshWorkMetrics } from '../../api/workMetrics'
import { useAiRealtimeSignals } from '../../composables/useAiTagging'
import { useWorkActionBus } from '../../composables/workActionBus'
import { ICONS } from '../../icons'
import type { MediaFileItem, TagItem, WorkDetail, WorkRatingLevel } from '../../types'
import { getPluginManifest, getPluginWorkNoun } from '../../utils/pluginRegistry'
import { isDouyinFavoritesHandle, resolveWorkWebUrl } from '../../utils/workUrls'
import { resolveDetailMetaText } from '../../utils/detailMetaText'
import DetailAiTagsPanel from './DetailAiTagsPanel.vue'
import DetailCollapsibleDesc from './longvideo/DetailCollapsibleDesc.vue'

const props = defineProps<{
  detail: WorkDetail
  currentMedia?: MediaFileItem | null
  directAuthorJump?: boolean
}>()

const emit = defineEmits<{
  (e: 'searchTag', tag: string): void
  (e: 'selectAuthor', payload: { handle: string; label: string; source: string; creatorId?: number | null }): void
}>()

const workActions = useWorkActionBus()
const { lastWorkAiPatch } = useAiRealtimeSignals()
const heartBouncing = ref(false)
const ratingMenuOpen = ref(false)
const ratingSaving = ref(false)

const RATING_OPTIONS: Array<{ value: WorkRatingLevel; label: string }> = [{ value: 'all_ages', label: '全年龄' },
  { value: 'r15', label: 'R15' }, { value: 'r18', label: 'R18' }, { value: 'r18g', label: 'R18G' },
  { value: 'unrated', label: '未分级' }]

const currentRatingLevel = computed<WorkRatingLevel>(() => {
  const raw = props.detail.rating_level
  if (raw === 'all_ages' || raw === 'r15' || raw === 'r18' || raw === 'r18g' || raw === 'unrated') {
    return raw
  }
  return 'unrated'
})

const currentRatingLabel = computed(
  () => RATING_OPTIONS.find((o) => o.value === currentRatingLevel.value)?.label || '未分级')

const ratingToneClass = computed(() => {
  const lv = currentRatingLevel.value
  if (lv === 'r18' || lv === 'r18g') return 'tone-danger'
  if (lv === 'r15') return 'tone-warn'
  if (lv === 'all_ages') return 'tone-safe'
  return 'tone-muted'
})

function onRatingMenuOutside() {
  ratingMenuOpen.value = false
}

function toggleRatingMenu() {
  ratingMenuOpen.value = !ratingMenuOpen.value
  if (ratingMenuOpen.value) {
    window.setTimeout(() => window.addEventListener('click', onRatingMenuOutside, { once: true }), 0)
  }
}

async function selectRating(level: WorkRatingLevel) {
  ratingMenuOpen.value = false
  if (ratingSaving.value) return
  const target = props.detail
  ratingSaving.value = true
  try {
    const res = await api.aiTagSetRating({ source: target.source, work_id: target.id, rating_level: level,
      locked: true })
    target.rating_level = res.rating_level
    target.rating_locked = res.rating_locked
    workActions.notify(`分级已设为「${RATING_OPTIONS.find((o) => o.value === level)?.label || level}」并锁定`)
  } catch (e: any) {
    workActions.notify(`修改分级失败：${e?.message || e}`)
  } finally {
    ratingSaving.value = false
  }
}

watch(lastWorkAiPatch, async (patch) => {
  if (!patch || !props.detail) return
  const cur = props.detail
  if (patch.source && patch.source !== cur.source) return
  if (patch.action === 'rating_updated' && patch.workId === cur.id) {
    if (patch.ratingLevel !== undefined) cur.rating_level = patch.ratingLevel
    if (patch.ratingLocked !== undefined) cur.rating_locked = patch.ratingLocked
    return
  }
  const hit = patch.workIds.includes(cur.id)
  if (!hit) return
  try {
    const fresh = await api.workDetail(cur.id, cur.source)
    if (props.detail.id === cur.id && props.detail.source === cur.source) {
      props.detail.tags = fresh.tags
      props.detail.rating_level = fresh.rating_level
      props.detail.rating_locked = fresh.rating_locked
    }
  } catch {
    // 后台刷新失败静默
  }
})

let metricsAbort: AbortController | null = null
let metricsGen = 0

watch(
  [() => props.detail?.id, () => props.detail?.source],
  () => {
    metricsGen++
    if (metricsAbort) {
      metricsAbort.abort()
      metricsAbort = null
    }
    const cur = props.detail
    if (!cur || !cur.id || !cur.source) return
    const manifest = getPluginManifest(cur.source)
    if (!manifest?.supports_work_metrics_refresh) return
    const extra = (cur.extra_metadata || {}) as Record<string, unknown>
    if (extra.metrics_synced_at) return
    const gen = metricsGen
    const ac = new AbortController()
    metricsAbort = ac
    const targetId = cur.id
    const targetSource = cur.source
    void refreshWorkMetrics(targetId, targetSource, ac.signal)
      .then((res) => {
        if (gen !== metricsGen || ac.signal.aborted) return
        if (props.detail?.id !== targetId || props.detail?.source !== targetSource) return
        if (!res?.ok) return
        const m = res.metrics
        if (m) {
          if (typeof m.like_count === 'number') props.detail.like_count = m.like_count
          if (typeof m.view_count === 'number') props.detail.view_count = m.view_count
          if (typeof m.bookmark_count === 'number') props.detail.bookmark_count = m.bookmark_count
          if (typeof m.reply_count === 'number') props.detail.reply_count = m.reply_count
          if (typeof m.retweet_count === 'number') props.detail.retweet_count = m.retweet_count
        }
        if (res.metrics_synced_at || res.stats_extra) {
          const prevExtra = props.detail.extra_metadata && typeof props.detail.extra_metadata === 'object' && !Array.isArray(props.detail.extra_metadata)
            ? props.detail.extra_metadata
            : {}
          const prevStats = prevExtra.stats_extra && typeof prevExtra.stats_extra === 'object' && !Array.isArray(prevExtra.stats_extra)
            ? (prevExtra.stats_extra as Record<string, unknown>)
            : {}
          props.detail.extra_metadata = {
            ...prevExtra,
            ...(res.metrics_synced_at ? { metrics_synced_at: res.metrics_synced_at } : {}),
            ...(res.stats_extra ? { stats_extra: { ...prevStats, ...res.stats_extra } } : {}),
          }
        }
      })
      .catch(() => {
        // 后台补全失败静默降级，不阻塞图片浏览
      })
      .finally(() => {
        if (metricsAbort === ac) metricsAbort = null
      })
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  window.removeEventListener('click', onRatingMenuOutside)
  metricsGen++
  if (metricsAbort) {
    metricsAbort.abort()
    metricsAbort = null
  }
})

const EH_NAMESPACE_ORDER = ['reclass', 'language', 'parody', 'character', 'group', 'artist', 'cosplayer', 'female',
  'male', 'mixed', 'other', 'misc', 'temp']

const isEhTagTable = computed(() => props.detail.source === 'ehentai' && (props.detail.tags?.length || 0) > 0)

const groupedEhTags = computed(() => {
  const tags = props.detail.tags || []
  const map = new Map<string, TagItem[]>()
  for (const tg of tags) {
    const ns = (tg.namespace || 'misc').trim().toLowerCase() || 'misc'
    let arr = map.get(ns)
    if (!arr) {
      arr = []
      map.set(ns, arr)
    }
    arr.push(tg)
  }

  const orderIdx = new Map<string, number>()
  EH_NAMESPACE_ORDER.forEach((ns, idx) => orderIdx.set(ns, idx))

  const groups = Array.from(map.entries()).map(([namespace, items]) => ({ namespace,
    tags: [...items].sort((a, b) => a.name.localeCompare(b.name)) }))

  groups.sort((a, b) => {
    const ia = orderIdx.get(a.namespace)
    const ib = orderIdx.get(b.namespace)
    if (ia !== undefined && ib !== undefined) return ia - ib
    if (ia !== undefined) return -1
    if (ib !== undefined) return 1
    return a.namespace.localeCompare(b.namespace)
  })
  return groups
})

const resolvedMeta = computed(() => resolveDetailMetaText(props.detail))

const formattedPublishTime = computed(() => {
  const pub = props.detail.published_at
  if (!pub || pub <= 0) return ''
  return formatDateTime(pub)
})

const sourceManifest = computed(() => getPluginManifest(props.detail.source))
const authorPrefix = computed(() => sourceManifest.value?.urls?.author_prefix || '')
const metricsUi = computed(() => sourceManifest.value?.metrics_ui)
const viewLabel = computed(() => metricsUi.value?.view_label || (props.detail.source === 'douyin' ? '播放' : '浏览'))
const retweetLabel = computed(() => metricsUi.value?.retweet_label || (props.detail.source === 'douyin' ? '分享' : '转发'))
const replyLabel = computed(() => metricsUi.value?.reply_label || (props.detail.source === 'douyin' ? '评论' : '回复'))
const bookmarkLabel = computed(() => metricsUi.value?.bookmark_label || (props.detail.source === 'douyin' ? '收藏' : '书签'))
const extraMetricItems = computed(() => {
  const defs = metricsUi.value?.extra_metrics
  const raw = (props.detail.extra_metadata as Record<string, unknown> | undefined)?.stats_extra
  if (!defs?.length || !raw || typeof raw !== 'object' || Array.isArray(raw)) return []
  const map = raw as Record<string, unknown>
  return defs.flatMap((d) => {
    const v = Number(map[d.key] ?? 0)
    return Number.isFinite(v) && v > 0 ? [{ key: d.key, label: d.label, value: v }] : []
  })
})
const isLikesFolder = computed(() => Boolean(props.detail.is_likes_folder))
const supportsOnlineUnfav = computed(
  () => Boolean(props.detail.supports_online_unfavorite ?? sourceManifest.value?.supports_online_unfavorite))
const showBookmarkedBtn = computed(() => Boolean(isLikesFolder.value && supportsOnlineUnfav.value))
const showMoveFavoriteBtn = computed(() =>
  Boolean(
    (props.detail.can_move_favorite ?? isLikesFolder.value) &&
      (props.detail.supports_move_favorite ?? sourceManifest.value?.supports_move_favorite),
  ),
)
const isUnfavoritedInTrash = computed(
  () => Boolean(Number(props.detail.trashed_at || 0) > 0 && props.detail.trash_info?.action_type === 'unfavorite'))
const onlineUnfavTip = computed(() =>
  isUnfavoritedInTrash.value
    ? '已取消收藏（回收站中）· 点击还原'
    : sourceManifest.value?.online_unfav_ui?.button_tip || '已收藏 · 点击取消收藏',
)
const openOriginalTip = computed(() => `打开原${getPluginWorkNoun(props.detail.source)}`)
const dualAuthorHandle = computed(() => {
  const author = (props.detail.author_handle || '').trim()
  return author && !isDouyinFavoritesHandle(author) ? author : (props.detail.creator_handle || '').trim()
})
const dualAuthorLabel = computed(() => {
  const author = (props.detail.author_handle || '').trim()
  const aName = !author || !isDouyinFavoritesHandle(author) ? (props.detail.author_name || '').trim() : ''
  const cName = !isDouyinFavoritesHandle(props.detail.creator_handle) ? (props.detail.creator_display_name || '').trim() : ''
  return aName || cName || dualAuthorHandle.value
})

function emitTagSearch(tagName: string) {
  const clean = (tagName || '').trim()
  if (!clean) return
  emit('searchTag', /\s/.test(clean) ? `"#${clean}"` : `#${clean}`)
}

function onDualAuthorClick() {
  const handle = dualAuthorHandle.value
  if (!handle) return
  if (props.directAuthorJump) {
    emit('selectAuthor', {
      handle,
      label: dualAuthorLabel.value || handle,
      source: props.detail.source,
      creatorId: props.detail.author_creator_id ?? null,
    })
    return
  }
  emit('searchTag', `@${handle}`)
}

function openOriginalWeb() {
  const url = resolveWorkWebUrl(props.detail, props.detail)
  if (url) api.systemOpen('url', url)
}

function locateLocalFile() {
  if (props.currentMedia?.full_path) {
    api.systemOpen('select_file', props.currentMedia.full_path)
  }
}

function openUrl(u: string) {
  api.systemOpen('url', u)
}

function onHeartClick() {
  heartBouncing.value = true
  setTimeout(() => {
    heartBouncing.value = false
  }, 340)
  void workActions.toggleFavorite(props.detail)
}

async function onBookmarkClick() {
  if (isUnfavoritedInTrash.value) {
    const target = props.detail
    const ok = await workActions.restoreTrashItems([{ id: target.id, source: target.source }])
    if (ok) {
      target.trashed_at = 0
      target.trash_info = null
    }
    return
  }
  workActions.onlineUnfavoriteSingle(props.detail)
}
</script>

<template>
  <div class="meta-action-row">
    <button type="button" class="meta-icon-act" :class="{ liked: detail.is_favorite, bouncing: heartBouncing }"
      :data-tip="detail.is_favorite ? '已收藏该作品' : '收藏该作品'" @click="onHeartClick"
      v-html="detail.is_favorite ? ICONS.heartFill : ICONS.heart"></button>

    <button v-if="showBookmarkedBtn" type="button" class="meta-icon-act" :class="{ bookmarked: !isUnfavoritedInTrash }"
      :data-tip="onlineUnfavTip" @click="onBookmarkClick"
      v-html="isUnfavoritedInTrash ? ICONS.bookmark : ICONS.bookmarkFilled"></button>

    <button v-if="showMoveFavoriteBtn" type="button" class="meta-icon-act" data-tip="移动到收藏夹"
      @click="workActions.moveFavoriteSingle(detail, detail.creator_id)" v-html="ICONS.folderMove"></button>

    <button type="button" class="meta-icon-act" :data-tip="openOriginalTip" @click="openOriginalWeb"
      v-html="ICONS.share"></button>

    <button type="button" class="meta-icon-act" data-tip="定位本地文件" @click="locateLocalFile" v-html="ICONS.folder"></button>

    <button type="button" class="meta-icon-act danger" data-tip="删除" @click="workActions.deleteSingleWork(detail)"
      v-html="ICONS.trash"></button>
  </div>

  <div v-if="resolvedMeta.title" class="meta-title selectable-text">
    {{ resolvedMeta.title }}
  </div>

  <DetailCollapsibleDesc v-if="resolvedMeta.contentText" :text="resolvedMeta.contentText">
    <template v-for="(seg, sIdx) in resolvedMeta.contentSegments" :key="sIdx">
      <a v-if="seg.isUrl" href="#" class="meta-link" @click.prevent="openUrl(seg.text)">{{ seg.text }}</a>
      <span v-else>{{ seg.text }}</span>
    </template>
  </DetailCollapsibleDesc>

  <div v-if="detail.expanded_urls && detail.expanded_urls.length > 0" class="url-pills">
    <button v-for="u in detail.expanded_urls" :key="u.expanded_url" type="button" class="url-chip"
      @click="openUrl(u.expanded_url)">
      {{ u.expanded_url }}
    </button>
  </div>

  <div v-if="currentMedia?.alt_text" class="alt-box selectable-text">
    <strong>图片说明：</strong>{{ currentMedia.alt_text }}
  </div>

  <div v-if="isEhTagTable" class="eh-tag-table">
    <div v-for="grp in groupedEhTags" :key="grp.namespace" class="eh-tag-row">
      <span class="eh-tag-ns">{{ grp.namespace }}:</span>
      <div class="eh-tag-list">
        <button v-for="tg in grp.tags" :key="`${grp.namespace}:${tg.name}`" type="button" class="eh-tag-pill"
          @click="emitTagSearch(tg.name)">
          <span>{{ tg.name }}</span>
          <span v-if="tg.translated_name" class="eh-tag-trans">{{ tg.translated_name }}</span>
        </button>
      </div>
    </div>
  </div>

  <div v-else-if="detail.tags && detail.tags.length > 0" class="tag-row">
    <button v-for="tg in detail.tags" :key="`${tg.namespace || ''}:${tg.name}`" type="button" class="t-item"
      @click="emitTagSearch(tg.name)">
      <span>
        <template v-if="tg.namespace && tg.namespace !== 'hashtag' && tg.namespace !== 'general'">{{ tg.namespace }}:</template>#{{ tg.name }}
      </span>
      <span v-if="tg.translated_name" class="t-trans">{{ tg.translated_name }}</span>
    </button>
  </div>

  <DetailAiTagsPanel :detail="detail" :current-media="currentMedia" @search-tag="emit('searchTag', $event)" />

  <div class="metrics-row selectable-text">
    <div class="rating-wrap" @click.stop>
      <button type="button" class="rating-badge" :class="[ratingToneClass, { locked: Boolean(detail.rating_locked) }]"
        :disabled="ratingSaving"
        :data-tip="
          detail.rating_locked
            ? '分级已手动锁定，点击修改'
            : '点击手动切换分级并锁定（后续自动标注不覆盖）'
        "
        @click="toggleRatingMenu">
        <span>{{ currentRatingLabel }}</span>
        <span v-if="detail.rating_locked" class="rating-lock-dot" aria-hidden="true">·锁</span>
      </button>
      <Transition name="spatial-menu-pop">
      <div v-if="ratingMenuOpen" class="rating-menu">
        <button v-for="opt in RATING_OPTIONS" :key="opt.value" type="button" class="rating-menu-item"
          :class="{ active: currentRatingLevel === opt.value }" @click="selectRating(opt.value)">
          <span>{{ opt.label }}</span>
          <span v-if="currentRatingLevel === opt.value" class="rating-check">✓</span>
        </button>
      </div>
      </Transition>
    </div>

    <span v-if="detail.retweet_count > 0">⇄ {{ formatNumber(detail.retweet_count) }} {{ retweetLabel }}</span>
    <span v-if="detail.like_count > 0">♥ {{ formatNumber(detail.like_count) }} 点赞</span>
    <span v-if="detail.view_count > 0">{{ formatNumber(detail.view_count) }} {{ viewLabel }}</span>
    <span v-if="detail.reply_count > 0">{{ formatNumber(detail.reply_count) }} {{ replyLabel }}</span>
    <span v-if="detail.bookmark_count > 0">{{ formatNumber(detail.bookmark_count) }} {{ bookmarkLabel }}</span>
    <span v-for="em in extraMetricItems" :key="em.key">{{ formatNumber(em.value) }} {{ em.label }}</span>
    <span v-if="currentMedia">
      <template v-if="currentMedia.width > 0 && currentMedia.height > 0">
        {{ currentMedia.width }} × {{ currentMedia.height }} ·
      </template>
      <template v-if="currentMedia.media_type === 'video' && currentMedia.duration_ms > 0">
        {{ formatDuration(currentMedia.duration_ms) }} ·
      </template>
      {{ formatBytes(currentMedia.file_size) }} ·
      {{
        detail.source === 'twitter'
          ? 'Twitter'
          : detail.source === 'pixiv'
            ? 'Pixiv'
            : detail.source === 'ehentai'
              ? 'EHentai'
              : detail.source === 'douyin'
                ? 'Douyin'
                : detail.source
      }}
    </span>
    <span v-if="dualAuthorHandle && !isDouyinFavoritesHandle(dualAuthorHandle) && dualAuthorLabel" class="dual-attr"
      @click="onDualAuthorClick">
      <template v-if="authorPrefix">{{ authorPrefix }}{{ dualAuthorLabel }}</template>
      <template v-else-if="detail.source === 'douyin'">原作者: {{ dualAuthorLabel }}</template>
      <span v-else :data-tip="`@${dualAuthorHandle}`">@{{ dualAuthorLabel }}</span>
    </span>
    <span v-if="formattedPublishTime" class="date-line">{{ formattedPublishTime }}</span>
  </div>
</template>

<style scoped>
.meta-action-row { display: flex; align-items: center; justify-content: flex-end; gap: 11px; padding-bottom: 2px; }
.meta-icon-act { width: 38px; height: 36px; background: var(--bg-elevated); border: 1px solid var(--border-subtle); border-radius: 6px;
  color: var(--text-primary); display: inline-flex; align-items: center; justify-content: center; cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease; }
.meta-icon-act:hover { background: var(--bg-hover); border-color: var(--border-strong); color: var(--text-primary); }
.meta-icon-act.liked { color: var(--status-favorite); background: color-mix(in srgb, var(--status-favorite) 14%, transparent);
  border-color: color-mix(in srgb, var(--status-favorite) 40%, transparent); }
.meta-icon-act.bouncing { animation: heartPop 0.32s cubic-bezier(0.22, 1.3, 0.36, 1); }
.meta-icon-act.danger:hover { color: var(--status-danger); background: var(--status-danger-bg); border-color: var(--status-danger-border); }

.meta-title { font-size: 23px; font-weight: 700; color: var(--text-primary); }
.meta-link { color: var(--text-link); text-decoration: none; }
.meta-link:hover { text-decoration: underline; }

.url-pills { display: flex; flex-wrap: wrap; gap: 9px; }
.url-chip { background: var(--accent-soft); border: 1px solid var(--accent-border); color: var(--text-link); border-radius: 5px;
  padding: 4px 11px; font-size: 15px; cursor: pointer; }
.url-chip:hover { background: var(--accent-hover); }

.alt-box { font-size: 15px; color: var(--text-secondary); background: var(--bg-surface-subtle); border-left: 2px solid var(--accent);
  padding: 7px 12px; border-radius: 4px; }

.eh-tag-table { display: grid; grid-template-columns: max-content 1fr; column-gap: 10px; row-gap: 7px; align-items: start; }
.eh-tag-row { display: contents; }
.eh-tag-ns { text-align: right; font-size: 14px; font-weight: 500; color: var(--text-secondary); line-height: 26px; white-space: nowrap;
  user-select: none; padding-right: 2px; }
.eh-tag-list { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.eh-tag-pill { display: inline-flex; align-items: center; gap: 6px; min-height: 26px; padding: 2px 9px; border-radius: 5px;
  background: var(--bg-surface-subtle); border: 1px solid var(--border-strong); color: var(--text-primary); font-size: 13.5px;
  font-weight: 600; line-height: 1.3; cursor: pointer; transition: background 0.12s ease, border-color 0.12s ease, color 0.12s ease; }
.eh-tag-pill:hover { background: var(--accent-soft); border-color: var(--accent-border); color: var(--text-primary); }
.eh-tag-trans { font-weight: 400; font-size: 12.5px; color: var(--text-muted); }

.tag-row { display: flex; flex-wrap: wrap; gap: 9px 14px; }
.t-item { background: transparent; border: none; color: var(--text-link); font-size: 16px; cursor: pointer; padding: 0; }
.t-item:hover { text-decoration: underline; }
.t-trans { color: var(--text-muted); margin-left: 5px; font-size: 14.5px; }

.metrics-row { display: flex; align-items: center; flex-wrap: wrap; gap: 18px; font-size: 15px; color: var(--text-secondary); }
.dual-attr { color: var(--text-link); cursor: pointer; }
.dual-attr:hover { text-decoration: underline; }
.date-line { margin-left: auto; font-size: 14px; color: var(--text-muted); }

.rating-wrap { position: relative; display: inline-flex; align-items: center; }
.rating-badge { display: inline-flex; align-items: center; gap: 3px; padding: 2px 9px; border-radius: 999px; font-size: 12.5px;
  font-weight: 600; line-height: 1.4; border: 1px solid var(--border-subtle); background: var(--bg-surface-subtle);
  color: var(--text-secondary); cursor: pointer; transition: background 0.14s ease, border-color 0.14s ease; }
.rating-badge:hover { background: var(--bg-hover); }
.rating-badge.tone-safe { color: var(--status-success); background: var(--status-success-bg); border-color: var(--status-success-border); }
.rating-badge.tone-warn { color: var(--status-warning); background: var(--status-warning-bg); border-color: var(--status-warning-border); }
.rating-badge.tone-danger { color: var(--status-danger); background: var(--status-danger-bg); border-color: var(--status-danger-border); }
.rating-badge.tone-muted { color: var(--text-muted); background: var(--bg-surface-subtle); border-color: var(--border-subtle); }
.rating-lock-dot { font-size: 11px; opacity: 0.88; }
.rating-menu { position: absolute; bottom: calc(100% + 6px); left: 0; z-index: 30; min-width: 116px; padding: 4px; border-radius: 8px;
  border: 1px solid var(--border-menu); background: var(--bg-elevated); box-shadow: var(--shadow-menu); display: flex;
  flex-direction: column; gap: 2px; }
.rating-menu-item { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 6px 10px; border: none;
  border-radius: 5px; background: transparent; color: var(--text-primary); font-size: 12.5px; cursor: pointer; text-align: left; }
.rating-menu-item:hover { background: var(--bg-hover); }
.rating-menu-item.active { color: var(--accent); background: var(--accent-soft); }
.rating-check { font-size: 12px; }
</style>
