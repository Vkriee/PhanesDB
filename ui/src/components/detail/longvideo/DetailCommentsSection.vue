<!-- @role: 长视频离线热评自动展开区块（默认展开、分页、子回复展开与切作品竞态中止） -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { formatDateTime, formatNumber } from '../../../api'
import { fetchWorkComments, type CommentNode } from '../../../api/videoSidecars'
import { createLatestRequestGuard } from '../../../composables/detail/danmakuScheduler'
import type { WorkDetail } from '../../../types'

const PAGE_LIMIT = 20

const props = defineProps<{
  detail: WorkDetail
}>()

const commentsMeta = computed(() => {
  const extra = props.detail.extra_metadata
  if (!extra || typeof extra !== 'object' || Array.isArray(extra)) return null
  const raw = (extra as Record<string, unknown>).comments
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const rec = raw as Record<string, unknown>
  const relPath = typeof rec.rel_path === 'string' ? rec.rel_path.trim() : ''
  if (!relPath) return null
  const totalCount = typeof rec.total_count === 'number' && Number.isFinite(rec.total_count) && rec.total_count >= 0
    ? Math.trunc(rec.total_count)
    : null
  return { relPath, totalCount }
})

const reqGuard = createLatestRequestGuard()
const expanded = ref(true)
const loaded = ref(false)
const loading = ref(false)
const loadingMore = ref(false)
const errorText = ref('')
const pinned = ref<CommentNode | null>(null)
const items = ref<CommentNode[]>([])
const offset = ref(0)
const hasMore = ref(false)
const serverTotalCount = ref<number | null>(null)
const archivedCount = ref(0)
const expandedReplyIds = ref<Set<string>>(new Set())
const failedAvatars = ref<Set<string>>(new Set())

const displayTotalCount = computed(() => serverTotalCount.value ?? commentsMeta.value?.totalCount ?? null)
const toggleLabel = computed(() => (
  displayTotalCount.value !== null ? `评论 (${formatNumber(displayTotalCount.value)})` : '评论'
))
const regularItems = computed(() => {
  const pinnedId = pinned.value?.rpid
  return pinnedId ? items.value.filter((it) => it.rpid !== pinnedId) : items.value
})

function safeAvatarUrl(raw: string | undefined): string {
  const u = (raw || '').trim()
  return /^https?:\/\//i.test(u) || u.startsWith('/') ? u : ''
}

function avatarInitial(name: string | undefined): string {
  const s = (name || '').trim()
  return s ? s.slice(0, 1).toUpperCase() : '?'
}

function onAvatarError(url: string) {
  if (!url || failedAvatars.value.has(url)) return
  const next = new Set(failedAvatars.value)
  next.add(url)
  failedAvatars.value = next
}

function toggleReplies(rpid: string) {
  const next = new Set(expandedReplyIds.value)
  if (next.has(rpid)) next.delete(rpid)
  else next.add(rpid)
  expandedReplyIds.value = next
}

function resetState() {
  reqGuard.abort()
  expanded.value = true
  loaded.value = false
  loading.value = false
  loadingMore.value = false
  errorText.value = ''
  pinned.value = null
  items.value = []
  offset.value = 0
  hasMore.value = false
  serverTotalCount.value = null
  archivedCount.value = 0
  expandedReplyIds.value = new Set()
  failedAvatars.value = new Set()
}

async function loadPage(nextOffset: number) {
  const targetId = props.detail.id
  const targetSource = props.detail.source
  if (!targetId || !targetSource) return
  const isFirst = nextOffset === 0
  const req = reqGuard.next()
  if (isFirst) loading.value = true
  else loadingMore.value = true
  errorText.value = ''
  try {
    const res = await fetchWorkComments(targetId, targetSource, nextOffset, PAGE_LIMIT, req.signal)
    if (!req.isCurrent() || props.detail.id !== targetId || props.detail.source !== targetSource) return
    if (!res) {
      if (isFirst) {
        loaded.value = true
        items.value = []
        pinned.value = null
        hasMore.value = false
        errorText.value = '评论归档暂不可用'
      } else {
        hasMore.value = false
      }
      return
    }
    serverTotalCount.value = typeof res.total_count === 'number' ? res.total_count : serverTotalCount.value
    archivedCount.value = typeof res.archived_count === 'number' ? res.archived_count : archivedCount.value
    hasMore.value = Boolean(res.has_more)
    if (isFirst) {
      pinned.value = res.pinned || null
      items.value = Array.isArray(res.items) ? res.items : []
      offset.value = items.value.length
    } else {
      const incoming = Array.isArray(res.items) ? res.items : []
      const seen = new Set(items.value.map((x) => x.rpid))
      items.value = [...items.value, ...incoming.filter((x) => !seen.has(x.rpid))]
      offset.value = nextOffset + incoming.length
    }
    loaded.value = true
  } catch (err) {
    if ((err as { name?: string })?.name === 'AbortError' || !req.isCurrent()) return
    errorText.value = '评论加载失败，请重试'
  } finally {
    if (req.isCurrent()) {
      loading.value = false
      loadingMore.value = false
    }
  }
}

function toggleExpanded() {
  expanded.value = !expanded.value
  if (expanded.value && !loaded.value && !loading.value) {
    void loadPage(0)
  }
}

watch(
  [() => props.detail.id, () => props.detail.source, () => commentsMeta.value?.relPath ?? ''],
  ([nextId, nextSource, nextRelPath], prev) => {
    const prevId = prev?.[0]
    const prevSource = prev?.[1]
    if (prev === undefined || nextId !== prevId || nextSource !== prevSource) {
      resetState()
      if (nextRelPath) void loadPage(0)
      return
    }
    if (nextRelPath && expanded.value && !loaded.value && !loading.value) {
      void loadPage(0)
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  reqGuard.abort()
})
</script>

<template>
  <section v-if="commentsMeta" class="comments-section" aria-label="热门评论">
    <button type="button" class="comments-toggle" :aria-expanded="expanded" @click="toggleExpanded">
      <span class="comments-toggle-title">{{ toggleLabel }}</span>
      <span v-if="expanded && archivedCount > 0 && displayTotalCount !== null && displayTotalCount > archivedCount"
        class="comments-toggle-sub">已归档 {{ formatNumber(archivedCount) }} 条</span>
      <span class="comments-toggle-arrow">{{ expanded ? '收起 ▴' : '展开 ▾' }}</span>
    </button>

    <div v-if="expanded" class="comments-body">
      <div v-if="loading" class="comments-status">正在读取归档评论…</div>

      <div v-else-if="errorText && !pinned && regularItems.length === 0" class="comments-status">
        <span>{{ errorText }}</span>
        <button type="button" class="comment-inline-btn" @click="loadPage(0)">重试</button>
      </div>

      <template v-else>
        <div v-if="!pinned && regularItems.length === 0" class="comments-status">暂无归档评论</div>

        <article v-for="(node, idx) in (pinned ? [pinned, ...regularItems] : regularItems)"
          :key="`${node.rpid}:${pinned && idx === 0 ? 'pin' : 'reg'}`" class="comment-item"
          :class="{ 'is-pinned': Boolean(pinned && idx === 0) }">
          <div class="comment-avatar-wrap" aria-hidden="true">
            <img v-if="safeAvatarUrl(node.member?.avatar) && !failedAvatars.has(safeAvatarUrl(node.member?.avatar))"
              class="comment-avatar" :src="safeAvatarUrl(node.member?.avatar)" loading="lazy" decoding="async"
              referrerpolicy="no-referrer" alt="" @error="onAvatarError(safeAvatarUrl(node.member?.avatar))" />
            <span v-else class="comment-avatar-fallback">{{ avatarInitial(node.member?.uname) }}</span>
          </div>

          <div class="comment-main">
            <div class="comment-head">
              <span class="comment-author">{{ node.member?.uname || '匿名用户' }}</span>
              <span v-if="node.member?.level > 0" class="comment-level">Lv.{{ node.member.level }}</span>
              <span v-if="node.is_up_top || (pinned && idx === 0)" class="comment-badge accent">置顶</span>
              <span v-if="node.up_liked" class="comment-badge">作者赞过</span>
              <span v-if="node.up_replied" class="comment-badge">作者回复</span>
            </div>

            <div class="comment-text selectable-text">{{ node.message }}</div>

            <div class="comment-foot">
              <span v-if="node.ctime > 0">{{ formatDateTime(node.ctime) }}</span>
              <span>♥ {{ formatNumber(node.like) }}</span>
              <button v-if="node.sub_replies && node.sub_replies.length > 0" type="button" class="comment-inline-btn"
                @click="toggleReplies(node.rpid)">
                {{ expandedReplyIds.has(node.rpid) ? '收起回复' : `展开 ${node.sub_replies.length} 条回复` }}
              </button>
            </div>

            <div v-if="node.sub_replies && node.sub_replies.length > 0 && expandedReplyIds.has(node.rpid)"
              class="sub-replies">
              <div v-for="sub in node.sub_replies" :key="sub.rpid" class="sub-reply-item">
                <div class="comment-head">
                  <span class="comment-author sub">{{ sub.member?.uname || '匿名用户' }}</span>
                  <span v-if="sub.up_liked" class="comment-badge">作者赞过</span>
                  <span v-if="sub.ctime > 0" class="sub-time">{{ formatDateTime(sub.ctime) }}</span>
                  <span v-if="sub.like > 0" class="sub-time">♥ {{ formatNumber(sub.like) }}</span>
                </div>
                <div class="comment-text sub selectable-text">{{ sub.message }}</div>
              </div>
            </div>
          </div>
        </article>

        <div v-if="errorText" class="comments-status">
          <span>{{ errorText }}</span>
          <button type="button" class="comment-inline-btn" @click="loadPage(offset)">重试</button>
        </div>

        <button v-if="hasMore" type="button" class="comments-more-btn" :disabled="loadingMore"
          @click="loadPage(offset)">
          {{ loadingMore ? '加载中…' : '加载更多' }}
        </button>
      </template>
    </div>
  </section>
</template>

<style scoped>
.comments-section { border-top: 1px solid var(--border-subtle); padding-top: 10px; background: var(--surface-transparent); }
.comments-toggle { width: 100%; padding: 8px 6px; border: none; border-radius: 6px;
  background: var(--surface-transparent); color: var(--text-primary); display: flex; align-items: center; gap: 10px;
  cursor: pointer; text-align: left; transition: background 0.14s ease; }
.comments-toggle:hover { background: var(--bg-hover); }
.comments-toggle-title { font-size: 14.5px; font-weight: 600; color: var(--text-primary); }
.comments-toggle-sub { font-size: 12.5px; color: var(--text-muted); }
.comments-toggle-arrow { margin-left: auto; font-size: 12.5px; color: var(--text-secondary); }
.comments-body { display: flex; flex-direction: column; padding-top: 6px; }
.comments-status { display: flex; align-items: center; gap: 10px; padding: 12px 2px; font-size: 13.5px; color: var(--text-muted); }
.comment-item { display: flex; align-items: flex-start; gap: 12px; padding: 13px 2px; border-bottom: 1px solid var(--border-subtle);
  background: var(--surface-transparent); }
.comment-avatar-wrap { flex-shrink: 0; width: 34px; height: 34px; }
.comment-avatar { width: 34px; height: 34px; border-radius: 50%; object-fit: cover; display: block; }
.comment-avatar-fallback { width: 34px; height: 34px; border-radius: 50%; background: var(--accent-soft); color: var(--accent);
  display: inline-flex; align-items: center; justify-content: center; font-size: 13px; font-weight: 600; }
.comment-main { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 5px; }
.comment-head { display: flex; align-items: center; flex-wrap: wrap; gap: 7px; }
.comment-author { font-size: 13.5px; font-weight: 600; color: var(--text-secondary); }
.comment-author.sub { font-size: 13px; }
.comment-level { font-size: 11px; color: var(--text-muted); }
.comment-badge { padding: 1px 6px; border-radius: 4px; border: 1px solid var(--border-subtle); font-size: 11px; color: var(--text-secondary); }
.comment-badge.accent { background: var(--accent-soft); border-color: var(--accent-border); color: var(--accent); }
.comment-text { font-size: 14.5px; line-height: 1.55; color: var(--text-primary); white-space: pre-wrap; word-break: break-word; }
.comment-text.sub { font-size: 13.5px; }
.comment-foot { display: flex; align-items: center; flex-wrap: wrap; gap: 14px; font-size: 12.5px; color: var(--text-muted); }
.comment-inline-btn { padding: 2px 7px; border: none; border-radius: 4px; background: var(--surface-transparent);
  color: var(--text-link); font-size: 12.5px; cursor: pointer; }
.comment-inline-btn:hover { background: var(--bg-hover); }
.sub-replies { margin-top: 6px; padding-left: 12px; border-left: 1px solid var(--border-subtle); display: flex;
  flex-direction: column; gap: 9px; }
.sub-reply-item { display: flex; flex-direction: column; gap: 3px; }
.sub-time { font-size: 12px; color: var(--text-muted); }
.comments-more-btn { align-self: flex-start; margin-top: 12px; padding: 6px 14px; border-radius: 6px;
  border: 1px solid var(--border-subtle); background: var(--surface-transparent); color: var(--text-secondary);
  font-size: 13px; cursor: pointer; transition: background 0.14s ease, color 0.14s ease; }
.comments-more-btn:hover:not(:disabled) { background: var(--bg-hover); color: var(--text-primary); }
.comments-more-btn:disabled { opacity: 0.6; cursor: default; }
</style>
