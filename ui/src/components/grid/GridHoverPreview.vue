<script lang="ts">
import type { WorkItem } from '../../types'
import { isFavoritesHandle } from '../../utils/workUrls'

export interface HoverAnchorRect {
  left: number
  top: number
  right: number
  bottom: number
  width: number
  height: number
}

function normCompact(raw: string): string {
  return raw.replace(/\s+/g, ' ').trim()
}

export function resolveHoverAuthorLabel(item: WorkItem | null | undefined): string {
  if (!item) return ''
  const candidates = [item.author_name, item.creator_name, item.author_handle, item.creator_handle]
  for (const raw of candidates) {
    const clean = String(raw || '').trim().replace(/^@+/, '')
    if (!clean || isFavoritesHandle(clean)) continue
    return `@${clean}`
  }
  return ''
}

export function hasHoverPreviewContent(item: WorkItem | null | undefined): boolean {
  if (!item) return false
  if (String(item.ai_error_message || '').trim()) return true
  if (String(item.title || '').trim()) return true
  if (String(item.content_text || '').trim()) return true
  if (item.tags && item.tags.length > 0) return true
  if (resolveHoverAuthorLabel(item)) return true
  if (item.published_at > 0) return true
  return false
}
</script>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { formatDateTime } from '../../api'

const props = defineProps<{
  item: WorkItem | null
  anchorRect: HoverAnchorRect | null
}>()

const preview = computed(() => {
  const it = props.item
  if (!it) return { author: '', title: '', text: '', errorMessage: '', errorCount: 0, tags: [] as WorkItem['tags'], hasDate: false }
  const rawTitle = String(it.title || '').trim()
  const rawText = String(it.content_text || '').trim()
  const normTitle = normCompact(rawTitle)
  const normText = normCompact(rawText)
  const dupTitle = Boolean(normTitle && normText && (normText === normTitle || normText.startsWith(normTitle)))
  const rawError = String(it.ai_error_message || '').trim()
  const rawErrorCount = Math.max(0, Number(it.ai_failed_media_count || 0))
  return {
    author: resolveHoverAuthorLabel(it),
    title: dupTitle ? '' : rawTitle,
    text: rawText,
    errorMessage: rawError,
    errorCount: rawErrorCount,
    tags: it.tags && it.tags.length ? it.tags.slice(0, 6) : [],
    hasDate: it.published_at > 0,
  }
})

const tooltipEl = ref<HTMLElement | null>(null)
const pos = ref({ x: 0, y: 0 })
const positioned = ref(false)
let layoutSeq = 0

const EDGE_MARGIN = 10
const ANCHOR_GAP = 7
const NATIVE_CAPTION_H = 44
const NATIVE_CAPTION_W = 150

async function updatePosition() {
  const seq = ++layoutSeq
  const anchor = props.anchorRect
  if (!props.item || !anchor) {
    positioned.value = false
    return
  }

  positioned.value = false
  await nextTick()
  if (seq !== layoutSeq || !props.item || !tooltipEl.value) return

  const box = tooltipEl.value.getBoundingClientRect()
  const bw = Math.max(1, box.width)
  const bh = Math.max(1, box.height)
  const vw = document.documentElement.clientWidth || window.innerWidth
  const vh = document.documentElement.clientHeight || window.innerHeight

  const maxX = Math.max(EDGE_MARGIN, vw - bw - EDGE_MARGIN)
  let x = Math.min(maxX, Math.max(EDGE_MARGIN, anchor.left))

  let y = anchor.bottom + ANCHOR_GAP
  if (y + bh > vh - EDGE_MARGIN) {
    const aboveY = anchor.top - bh - ANCHOR_GAP
    if (aboveY >= EDGE_MARGIN) {
      y = aboveY
    } else {
      const maxY = Math.max(EDGE_MARGIN, vh - bh - EDGE_MARGIN)
      y = Math.min(maxY, Math.max(EDGE_MARGIN, anchor.bottom + ANCHOR_GAP))
    }
  }

  // 避开右上角窗口控制三键区域
  if (y < NATIVE_CAPTION_H && x + bw > vw - NATIVE_CAPTION_W) {
    const pushedY = Math.max(NATIVE_CAPTION_H, anchor.bottom + ANCHOR_GAP)
    const maxY = Math.max(EDGE_MARGIN, vh - bh - EDGE_MARGIN)
    y = Math.min(maxY, pushedY)
    if (y < NATIVE_CAPTION_H) {
      x = Math.max(EDGE_MARGIN, Math.min(x, vw - NATIVE_CAPTION_W - bw - EDGE_MARGIN))
    }
  }

  pos.value = { x: Math.round(x), y: Math.round(y) }
  positioned.value = true
}

watch(
  [() => props.item, () => props.anchorRect],
  () => {
    updatePosition()
  },
  { immediate: true },
)
</script>

<template>
  <Teleport to="body">
    <div
      v-if="item"
      ref="tooltipEl"
      class="acrylic-tooltip"
      :style="{
        left: `${pos.x}px`,
        top: `${pos.y}px`,
        visibility: positioned ? 'visible' : 'hidden',
      }"
    >
      <div v-if="preview.author || preview.hasDate" class="at-author">
        <span v-if="preview.author">{{ preview.author }}</span>
        <span v-if="preview.hasDate">{{ formatDateTime(item.published_at) }}</span>
      </div>
      <div v-if="preview.title" class="at-title">{{ preview.title }}</div>
      <div v-if="preview.errorMessage" class="at-error-box">
        <div class="at-error-head">
          <span class="at-error-label">失败原因</span>
          <span v-if="preview.errorCount > 1" class="at-error-count">×{{ preview.errorCount }} 个媒体</span>
        </div>
        <div class="at-error-msg">{{ preview.errorMessage }}</div>
      </div>
      <div v-if="preview.text" class="at-text">{{ preview.text }}</div>
      <div v-if="preview.tags.length" class="at-tags">
        <span v-for="tg in preview.tags" :key="tg.name" class="at-tag">#{{ tg.name }}</span>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.at-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
  line-height: 1.38;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  word-break: break-word;
}
.at-title + .at-text {
  margin-top: 2px;
}
.at-error-box {
  margin-top: 4px;
  padding: 6px 8px;
  border-radius: 6px;
  border: 1px solid var(--status-danger-border);
  background: var(--status-danger-bg);
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.at-error-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  font-size: 10.5px;
  font-weight: 600;
}
.at-error-label {
  color: var(--status-danger);
}
.at-error-count {
  color: var(--text-secondary);
  font-weight: 500;
}
.at-error-msg {
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--status-danger);
  word-break: break-word;
}
.at-error-box + .at-text {
  margin-top: 4px;
}
</style>
