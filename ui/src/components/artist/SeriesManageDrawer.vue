<!-- @role: 多话系列管理抽屉（调序/移出单话/单话动作/解散） -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api, formatNumber, thumbUrl } from '../../api'
import { useWorkActionBus } from '../../composables/workActionBus'
import type { SeriesMemberItem, WorkItem, WorkSeriesDetail } from '../../types'
import { getPluginManifest } from '../../utils/pluginRegistry'

const props = defineProps<{
  open: boolean
  series: WorkSeriesDetail | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'changed'): void
  (e: 'dissolved'): void
}>()

const workActions = useWorkActionBus()

const order = ref<SeriesMemberItem[]>([])
const busy = ref(false)
const confirmDissolve = ref(false)
const dragFrom = ref(-1)
const dragOver = ref(-1)

watch(
  () => [props.open, props.series] as const,
  () => {
    order.value = [...(props.series?.members || [])]
    confirmDissolve.value = false
  },
  { immediate: true },
)

const source = computed(() => props.series?.source || '')
const supportsMove = computed(() => Boolean(getPluginManifest(source.value)?.supports_move_favorite))

function asWorkItem(m: SeriesMemberItem): WorkItem {
  return {
    id: m.work_row_id,
    source: source.value,
    work_id: m.work_id || '',
    title: m.title || '',
    creator_id: props.series?.creator_id || 0,
  } as unknown as WorkItem
}

async function run(fn: () => Promise<unknown>, okMsg?: string) {
  if (busy.value || !props.series) return
  busy.value = true
  try {
    await fn()
    if (okMsg) workActions.notify(okMsg)
    emit('changed')
  } catch (err: any) {
    workActions.notify(`操作失败: ${err?.message || err}`)
  } finally {
    busy.value = false
  }
}

async function commitOrder() {
  const s = props.series
  if (!s) return
  const ids = order.value.map((m) => m.work_row_id)
  await run(() => api.patchSeries(s.id, s.source, { ordered_work_ids: ids }), '已调整话序')
}

function move(idx: number, delta: -1 | 1) {
  const to = idx + delta
  if (to < 0 || to >= order.value.length) return
  const list = [...order.value]
  const [it] = list.splice(idx, 1)
  list.splice(to, 0, it)
  order.value = list
  void commitOrder()
}

function onDragStart(idx: number, ev: DragEvent) {
  dragFrom.value = idx
  if (ev.dataTransfer) {
    ev.dataTransfer.effectAllowed = 'move'
    ev.dataTransfer.setData('text/plain', String(idx))
  }
}

function onDrop(idx: number) {
  const from = dragFrom.value
  dragFrom.value = -1
  dragOver.value = -1
  if (from < 0 || from === idx) return
  const list = [...order.value]
  const [it] = list.splice(from, 1)
  list.splice(idx, 0, it)
  order.value = list
  void commitOrder()
}

async function removeMember(m: SeriesMemberItem) {
  const s = props.series
  if (!s) return
  if (busy.value) return
  busy.value = true
  try {
    const res = await api.patchSeries(s.id, s.source, { remove_work_id: m.work_row_id })
    workActions.notify(res.dissolved ? '已移出，剩余成员不足 2 本，系列已自动解散' : '已移出系列')
    if (res.dissolved) emit('dissolved')
    else emit('changed')
  } catch (err: any) {
    workActions.notify(`操作失败: ${err?.message || err}`)
  } finally {
    busy.value = false
  }
}

async function dissolveAll() {
  const s = props.series
  if (!s) return
  if (!confirmDissolve.value) {
    confirmDissolve.value = true
    return
  }
  busy.value = true
  try {
    await api.dissolveSeries(s.id, s.source, true)
    workActions.notify('系列已解散')
    emit('dissolved')
  } catch (err: any) {
    workActions.notify(`操作失败: ${err?.message || err}`)
  } finally {
    busy.value = false
    confirmDissolve.value = false
  }
}

function openFolder(m: SeriesMemberItem) {
  if (m.full_folder_path) api.systemOpen('folder', m.full_folder_path)
}

function openWeb(m: SeriesMemberItem) {
  if (m.source_url) api.systemOpen('url', m.source_url)
}
</script>

<template>
  <Teleport to="body">
    <Transition name="smd-fade">
      <div v-if="open && series" class="smd-mask" @click.self="emit('close')">
        <aside class="smd-panel" role="dialog" aria-label="管理系列">
          <header class="smd-head">
            <div
              class="smd-head-text"
              data-tip="拖拽或使用 ↑↓ 调整话序；误判的单话可「移出系列」，AI 以后不会再把它们合并回来。"
            >
              <div class="smd-title">管理系列 · {{ series.title }}</div>
              <div class="smd-sub">
                {{ order.length }} 本图集 · {{ formatNumber(series.chapter_count) }} 话 · {{ formatNumber(series.total_pages) }} 页
                <span v-if="series.is_locked" class="smd-lock">已锁定（AI 不会改动）</span>
              </div>
            </div>
            <button type="button" class="smd-close" data-tip="关闭" @click="emit('close')">×</button>
          </header>

          <div class="smd-hint info-detail-only">拖拽或使用 ↑↓ 调整话序；误判的单话可「移出系列」，AI 以后不会再把它们合并回来。</div>

          <ol class="smd-list">
            <li
              v-for="(m, idx) in order"
              :key="m.work_row_id"
              class="smd-row"
              :class="{ over: dragOver === idx && dragFrom !== idx, dragging: dragFrom === idx }"
              draggable="true"
              @dragstart="onDragStart(idx, $event)"
              @dragover.prevent="dragOver = idx"
              @dragleave="dragOver = -1"
              @drop.prevent="onDrop(idx)"
              @dragend="((dragFrom = -1), (dragOver = -1))"
            >
              <span class="smd-grip" aria-hidden="true">⋮⋮</span>
              <span class="smd-no">{{ idx + 1 }}</span>
              <img class="smd-cover" :src="thumbUrl(m.work_row_id, 0, 120, series.source)" alt="" loading="lazy" />
              <div class="smd-info">
                <div class="smd-name" :data-tip="m.title">{{ m.title || `图集 #${m.work_row_id}` }}</div>
                <div class="smd-meta">{{ formatNumber(m.media_count || 0) }} 页<template v-if="(m.chapter_count || 1) > 1"> · {{ m.chapter_count }} 话</template></div>
              </div>
              <div class="smd-actions">
                <button type="button" class="smd-btn" :disabled="busy || idx === 0" data-tip="上移" @click="move(idx, -1)">↑</button>
                <button type="button" class="smd-btn" :disabled="busy || idx === order.length - 1" data-tip="下移" @click="move(idx, 1)">↓</button>
                <button v-if="m.full_folder_path" type="button" class="smd-btn txt" @click="openFolder(m)">目录</button>
                <button v-if="m.source_url" type="button" class="smd-btn txt" @click="openWeb(m)">原站</button>
                <button
                  v-if="supportsMove"
                  type="button"
                  class="smd-btn txt"
                  :disabled="busy"
                  @click="workActions.moveFavoriteSingle(asWorkItem(m), series.creator_id)"
                >移至…</button>
                <button type="button" class="smd-btn txt" :disabled="busy" @click="removeMember(m)">移出</button>
                <button type="button" class="smd-btn txt danger" :disabled="busy" @click="workActions.deleteSingleWork(asWorkItem(m))">删除</button>
              </div>
            </li>
          </ol>

          <footer class="smd-foot">
            <button type="button" class="smd-dissolve" :class="{ armed: confirmDissolve }" :disabled="busy" @click="dissolveAll">
              {{ confirmDissolve ? '再次点击确认解散（不删除文件）' : '解散整个系列' }}
            </button>
          </footer>
        </aside>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.smd-mask {
  position: fixed;
  inset: 0;
  z-index: 1200;
  background: var(--overlay-backdrop);
  display: flex;
  justify-content: flex-end;
}
.smd-panel {
  width: min(560px, 96vw);
  height: 100%;
  background: var(--bg-surface);
  border-left: 1px solid var(--border-strong);
  display: flex;
  flex-direction: column;
  box-shadow: var(--shadow-modal);
}
.smd-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 16px 18px 8px;
}
.smd-head-text {
  min-width: 0;
}
.smd-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.smd-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-muted);
}
.smd-lock {
  margin-left: 8px;
  color: var(--status-warning);
}
.smd-close {
  width: 28px;
  height: 28px;
  border-radius: 6px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  color: var(--text-secondary);
  font-size: 16px;
  cursor: pointer;
}
.smd-close:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.smd-hint {
  padding: 0 18px 10px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.5;
}
.smd-list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  margin: 0;
  padding: 0 14px 10px;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.smd-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 7px 9px;
  border-radius: 7px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  transition: border-color 0.14s ease, background 0.14s ease, opacity 0.14s ease;
}
.smd-row.over {
  border-color: var(--accent);
  background: var(--accent-soft);
}
.smd-row.dragging {
  opacity: 0.5;
}
.smd-grip {
  cursor: grab;
  color: var(--text-muted);
  user-select: none;
  letter-spacing: -2px;
}
.smd-no {
  width: 22px;
  text-align: center;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: var(--text-muted);
}
.smd-cover {
  width: 36px;
  height: 48px;
  border-radius: 4px;
  object-fit: cover;
  background: var(--bg-surface);
  border: 1px solid var(--border-subtle);
  flex-shrink: 0;
}
.smd-info {
  flex: 1;
  min-width: 0;
}
.smd-name {
  font-size: 13px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.smd-meta {
  margin-top: 3px;
  font-size: 11.5px;
  color: var(--text-muted);
}
.smd-actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 4px;
  max-width: 220px;
}
.smd-btn {
  min-width: 24px;
  height: 24px;
  padding: 0 7px;
  border-radius: 5px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  color: var(--text-secondary);
  font-size: 11.5px;
  cursor: pointer;
}
.smd-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
  border-color: var(--border-strong);
}
.smd-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.smd-btn.danger:hover:not(:disabled) {
  color: var(--status-danger);
  border-color: var(--status-danger-border);
  background: var(--status-danger-bg);
}
.smd-foot {
  padding: 12px 18px 16px;
  border-top: 1px solid var(--border-subtle);
}
.smd-dissolve {
  width: 100%;
  height: 32px;
  border-radius: 6px;
  border: 1px solid var(--status-danger-border);
  background: var(--bg-elevated);
  color: var(--status-danger);
  font-size: 12.5px;
  cursor: pointer;
}
.smd-dissolve.armed,
.smd-dissolve:hover:not(:disabled) {
  background: var(--status-danger-bg);
}
.smd-fade-enter-active,
.smd-fade-leave-active {
  transition: opacity 0.16s ease;
}
.smd-fade-enter-from,
.smd-fade-leave-to {
  opacity: 0;
}
</style>
