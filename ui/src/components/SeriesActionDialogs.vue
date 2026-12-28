<!-- @role: 多话系列手动管理对话框（合并 / 加入已有 / 重命名 / 解散） -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api } from '../api'
import { closeSeriesDialog, seriesDialogRequest } from '../composables/useSeriesDialogs'
import { useWorkActionBus } from '../composables/workActionBus'
import type { SeriesFolderSummary } from '../types'
import FluentConfirmModal from './FluentConfirmModal.vue'

const workActions = useWorkActionBus()

const req = seriesDialogRequest
const busy = ref(false)
const titleInput = ref('')
const existing = ref<SeriesFolderSummary[]>([])
const selectedSeriesId = ref<number | null>(null)
const loadingList = ref(false)
let loadSeq = 0

const kind = computed(() => req.value?.kind ?? null)

const dialogTitle = computed(() => {
  switch (kind.value) {
    case 'merge':
      return '合并为系列'
    case 'add':
      return '加入已有系列'
    case 'rename':
      return '重命名系列'
    case 'dissolve':
      return '解散系列'
    default:
      return ''
  }
})

const confirmText = computed(() => (kind.value === 'dissolve' ? '确认解散' : '确定'))
const tone = computed<'primary' | 'danger'>(() => (kind.value === 'dissolve' ? 'danger' : 'primary'))

watch(
  req,
  async (r) => {
    busy.value = false
    selectedSeriesId.value = null
    existing.value = []
    titleInput.value = r && r.kind === 'rename' ? r.title : ''
    if (r && r.kind === 'add') {
      const seq = ++loadSeq
      loadingList.value = true
      try {
        const res = await api.listFolderSeries(r.source, r.creatorId)
        if (seq === loadSeq) existing.value = res.items || []
      } catch (e: any) {
        if (seq === loadSeq) workActions.notify(`获取系列列表失败: ${e?.message || e}`)
      } finally {
        if (seq === loadSeq) loadingList.value = false
      }
    }
  },
  { immediate: true },
)

async function onConfirm() {
  const r = req.value
  if (!r || busy.value) return
  busy.value = true
  try {
    if (r.kind === 'merge') {
      if (r.workIds.length < 2) {
        workActions.notify('请至少选择 2 本图集')
        return
      }
      await api.createSeries(r.source, r.creatorId, r.workIds, titleInput.value.trim() || undefined)
      workActions.notify(`已合并 ${r.workIds.length} 本图集为系列`)
    } else if (r.kind === 'add') {
      if (!selectedSeriesId.value) {
        workActions.notify('请先选择一个系列')
        return
      }
      await api.patchSeries(selectedSeriesId.value, r.source, { add_work_ids: r.workIds })
      workActions.notify(`已加入系列（${r.workIds.length} 本）`)
    } else if (r.kind === 'rename') {
      const t = titleInput.value.trim()
      if (!t) {
        workActions.notify('系列名称不能为空')
        return
      }
      await api.patchSeries(r.seriesId, r.source, { title: t })
      workActions.notify('已重命名系列')
    } else if (r.kind === 'dissolve') {
      await api.dissolveSeries(r.seriesId, r.source, true)
      workActions.notify('已解散系列')
    }
    closeSeriesDialog()
  } catch (e: any) {
    workActions.notify(`操作失败: ${e?.message || e}`)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <FluentConfirmModal
    :open="Boolean(req)"
    :title="dialogTitle"
    :confirm-text="confirmText"
    :tone="tone"
    :busy="busy"
    width="460px"
    @cancel="closeSeriesDialog"
    @confirm="onConfirm"
  >
    <template v-if="kind === 'merge' || kind === 'rename'">
      <div class="sad-hint" v-if="kind === 'merge'" data-tip="手动创建的系列不会被 AI 自动改动">
        将所选 {{ req && 'workIds' in req ? req.workIds.length : 0 }} 本图集按当前顺序合为一个系列<span class="info-detail-only">（手动创建的系列不会被 AI 自动改动）</span>。
      </div>
      <input
        v-model="titleInput"
        type="text"
        class="sad-input"
        maxlength="120"
        :placeholder="kind === 'merge' ? '系列名称（留空则取首话标题）' : '系列名称'"
        @keydown.enter.prevent="onConfirm"
      />
    </template>

    <template v-else-if="kind === 'add'">
      <div v-if="loadingList" class="sad-hint">正在加载系列…</div>
      <div v-else-if="existing.length === 0" class="sad-hint">当前文件夹暂无系列，可改用「合并为系列」。</div>
      <div v-else class="sad-list">
        <button
          v-for="s in existing"
          :key="s.id"
          type="button"
          class="sad-row"
          :class="{ active: selectedSeriesId === s.id }"
          @click="selectedSeriesId = s.id"
        >
          <span class="sad-row-title">{{ s.title || `系列 #${s.id}` }}</span>
          <span class="sad-row-meta">{{ s.work_count }} 话{{ s.is_locked ? ' · 已锁定' : '' }}</span>
        </button>
      </div>
    </template>

    <template v-else-if="kind === 'dissolve'">
      将解散系列「{{ req && 'title' in req ? req.title : '' }}」，成员图集恢复为独立卡片，并记录为「非同系列」避免 AI 再次合并。不会删除任何文件。
    </template>
  </FluentConfirmModal>
</template>

<style scoped>
.sad-hint {
  color: var(--text-secondary);
  font-size: 12.5px;
  margin-bottom: 10px;
  line-height: 1.5;
}
.sad-input {
  width: 100%;
  box-sizing: border-box;
  padding: 7px 10px;
  border-radius: 6px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  color: var(--text-primary);
  font-size: 13px;
  outline: none;
}
.sad-input:focus {
  border-color: var(--accent);
}
.sad-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 260px;
  overflow-y: auto;
}
.sad-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding: 7px 10px;
  border-radius: 6px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  color: var(--text-primary);
  font-size: 13px;
  cursor: pointer;
  text-align: left;
}
.sad-row:hover {
  background: var(--bg-hover);
}
.sad-row.active {
  border-color: var(--accent);
  background: var(--accent-soft);
}
.sad-row-title {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sad-row-meta {
  flex-shrink: 0;
  color: var(--text-muted);
  font-size: 11.5px;
}
</style>
