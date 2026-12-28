<!-- @role: 存储设置内嵌数据库备份列表与清理区块 -->
<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { formatBytes, formatDateTime, formatNumber } from '../../api'
import {
  clearAllMigrationBackups,
  deleteMigrationBackup,
  fetchMigrationBackups,
} from '../../api/backups'
import { ICONS } from '../../icons'
import type { MigrationBackupItem } from '../../types'

const backupsExpanded = ref(false)
const backupsLoaded = ref(false)
const backupsLoading = ref(false)
const backupsBusy = ref(false)
const backupItems = ref<MigrationBackupItem[]>([])
const backupsTotalBytes = ref(0)
const backupsError = ref('')
const backupsNotice = ref('')
const confirmingBackupId = ref<string | null>(null)
const confirmingClearAll = ref(false)

let backupsAbort: AbortController | null = null

function abortBackupRequest() {
  if (backupsAbort) {
    backupsAbort.abort()
    backupsAbort = null
  }
}

function applyBackupsResponse(res: {
  backups?: MigrationBackupItem[]
  total_bytes?: number
}) {
  const list = Array.isArray(res.backups) ? res.backups : []
  backupItems.value = list
  backupsTotalBytes.value =
    typeof res.total_bytes === 'number'
      ? res.total_bytes
      : list.reduce((sum, item) => sum + (item.size_bytes || 0), 0)
  if (
    confirmingBackupId.value &&
    !list.some((item) => item.backup_id === confirmingBackupId.value)
  ) {
    confirmingBackupId.value = null
  }
  if (list.length === 0) {
    confirmingClearAll.value = false
  }
}

function backupTooltip(item: MigrationBackupItem): string {
  if (!item.migrations || item.migrations.length === 0) return item.label
  return `包含迁移：${item.migrations.join('、')}`
}

async function loadBackups() {
  abortBackupRequest()
  const ctrl = new AbortController()
  backupsAbort = ctrl
  backupsLoading.value = true
  backupsError.value = ''
  try {
    const res = await fetchMigrationBackups(ctrl.signal)
    if (ctrl.signal.aborted) return
    if (res.ok === false) {
      backupsError.value = res.error || '加载备份列表失败'
      return
    }
    applyBackupsResponse(res)
    backupsLoaded.value = true
  } catch (err: unknown) {
    if (ctrl.signal.aborted) return
    if (err instanceof Error && err.name === 'AbortError') return
    backupsError.value = err instanceof Error ? err.message : '加载备份列表失败'
  } finally {
    if (backupsAbort === ctrl) backupsAbort = null
    backupsLoading.value = false
  }
}

function toggleBackupsPanel() {
  backupsExpanded.value = !backupsExpanded.value
  if (backupsExpanded.value) {
    backupsNotice.value = ''
    if (!backupsLoaded.value) {
      void loadBackups()
    }
  } else {
    confirmingBackupId.value = null
    confirmingClearAll.value = false
  }
}

function requestDeleteBackup(backupId: string) {
  confirmingClearAll.value = false
  confirmingBackupId.value = confirmingBackupId.value === backupId ? null : backupId
}

async function confirmDeleteBackup(item: MigrationBackupItem) {
  if (backupsBusy.value) return
  abortBackupRequest()
  const ctrl = new AbortController()
  backupsAbort = ctrl
  backupsBusy.value = true
  backupsError.value = ''
  backupsNotice.value = ''
  try {
    const res = await deleteMigrationBackup(item.backup_id, ctrl.signal)
    if (ctrl.signal.aborted) return
    if (res.ok === false) {
      backupsError.value = res.error || '删除备份失败'
      return
    }
    applyBackupsResponse(res)
    backupsLoaded.value = true
    confirmingBackupId.value = null
    backupsNotice.value = `已删除「${item.label}」，释放 ${formatBytes(res.freed_bytes || 0)}`
  } catch (err: unknown) {
    if (ctrl.signal.aborted) return
    if (err instanceof Error && err.name === 'AbortError') return
    backupsError.value = err instanceof Error ? err.message : '删除备份失败'
  } finally {
    if (backupsAbort === ctrl) backupsAbort = null
    backupsBusy.value = false
  }
}

function requestClearAll() {
  confirmingBackupId.value = null
  confirmingClearAll.value = true
}

function cancelClearAll() {
  confirmingClearAll.value = false
}

async function confirmClearAllBackups() {
  if (backupsBusy.value || backupItems.value.length === 0) return
  abortBackupRequest()
  const ctrl = new AbortController()
  backupsAbort = ctrl
  backupsBusy.value = true
  backupsError.value = ''
  backupsNotice.value = ''
  try {
    const res = await clearAllMigrationBackups(ctrl.signal)
    if (ctrl.signal.aborted) return
    if (res.ok === false) {
      backupsError.value = res.error || '清空备份失败'
      return
    }
    applyBackupsResponse(res)
    backupsLoaded.value = true
    confirmingClearAll.value = false
    const freed = formatBytes(res.freed_bytes || 0)
    const count = res.deleted_dirs || 0
    backupsNotice.value =
      count > 0 ? `已清理 ${count} 个备份目录，释放 ${freed}` : '当前没有可清理的备份'
  } catch (err: unknown) {
    if (ctrl.signal.aborted) return
    if (err instanceof Error && err.name === 'AbortError') return
    backupsError.value = err instanceof Error ? err.message : '清空备份失败'
  } finally {
    if (backupsAbort === ctrl) backupsAbort = null
    backupsBusy.value = false
  }
}

onBeforeUnmount(() => {
  abortBackupRequest()
})
</script>

<template>
  <div
    class="bak-card"
    data-tip="版本更新前执行数据迁移时自动创建的数据库回滚备份，正常运行满 7 天后自动清理"
  >
    <div class="s-card-head">
      <div class="s-left">
        <div class="s-ico" v-html="ICONS.restore"></div>
        <div>
          <div class="s-name">数据库备份</div>
          <div class="s-hint">
            <template v-if="backupsLoaded">
              <template v-if="backupItems.length > 0">
                共 {{ formatNumber(backupItems.length) }} 份数据库备份 · {{ formatBytes(backupsTotalBytes) }}
              </template>
              <template v-else>当前没有数据库备份</template>
            </template>
            <template v-else>
              <span class="info-detail-only">每次更新触发数据迁移前自动保留，正常运行 7 天后自动清理</span>
              <span class="bak-compact-only">点击展开查看与清理</span>
            </template>
          </div>
        </div>
      </div>
      <div class="s-ctrl">
        <button
          type="button"
          class="act-btn"
          :class="{ 'act-btn-primary': backupsExpanded }"
          :aria-expanded="backupsExpanded"
          @click="toggleBackupsPanel"
        >
          {{ backupsExpanded ? '收起列表' : '展开列表' }}
        </button>
      </div>
    </div>

    <div v-if="backupsExpanded" class="bak-panel" role="region" aria-label="数据库备份列表">
      <div class="bak-toolbar">
        <div class="bak-summary">
          <template v-if="backupsLoading && !backupsLoaded">正在扫描数据库备份…</template>
          <template v-else>
            共 {{ formatNumber(backupItems.length) }} 份 · {{ formatBytes(backupsTotalBytes) }}
            <span class="info-detail-only"> · 满 7 天自动清理</span>
          </template>
        </div>
        <div class="bak-toolbar-actions">
          <button
            type="button"
            class="act-btn act-btn-sm"
            :disabled="backupsLoading || backupsBusy"
            @click="loadBackups"
          >
            {{ backupsLoading ? '刷新中…' : '刷新' }}
          </button>
          <template v-if="backupItems.length > 0">
            <template v-if="confirmingClearAll">
              <button
                type="button"
                class="act-btn act-btn-sm act-btn-danger"
                :disabled="backupsBusy"
                @click="confirmClearAllBackups"
              >
                {{ backupsBusy ? '清理中…' : '确认清空全部？' }}
              </button>
              <button
                type="button"
                class="act-btn act-btn-sm"
                :disabled="backupsBusy"
                @click="cancelClearAll"
              >
                取消
              </button>
            </template>
            <button
              v-else
              type="button"
              class="act-btn act-btn-sm act-btn-danger"
              :disabled="backupsLoading || backupsBusy"
              @click="requestClearAll"
            >
              一键清理
            </button>
          </template>
        </div>
      </div>

      <div v-if="backupsError" class="bak-feedback is-error" role="alert">
        {{ backupsError }}
      </div>
      <div v-else-if="backupsNotice" class="bak-feedback is-success" role="status">
        {{ backupsNotice }}
      </div>

      <div v-if="backupsLoading && !backupsLoaded" class="bak-empty">
        正在读取备份列表…
      </div>
      <div v-else-if="backupItems.length === 0" class="bak-empty">
        暂无可清理的数据库备份
      </div>
      <div v-else class="bak-list">
        <div
          v-for="item in backupItems"
          :key="item.backup_id"
          class="bak-item"
        >
          <div class="bak-meta">
            <div class="bak-label" :title="backupTooltip(item)">
              {{ item.label }}
              <span
                v-if="item.migrations.length > 1"
                class="bak-count-chip"
                :title="backupTooltip(item)"
              >
                {{ item.migrations.length }} 项迁移
              </span>
            </div>
            <div class="bak-sub">
              <span>{{ formatDateTime(item.created_at) }}</span>
              <span>· {{ formatBytes(item.size_bytes) }}</span>
              <span class="info-detail-only">· {{ formatNumber(item.file_count) }} 个文件</span>
              <span>
                ·
                {{
                  item.remaining_days > 0
                    ? `${item.remaining_days} 天后自动清理`
                    : '即将自动清理'
                }}
              </span>
            </div>
          </div>
          <div class="bak-actions">
            <template v-if="confirmingBackupId === item.backup_id">
              <button
                type="button"
                class="act-btn act-btn-sm act-btn-danger"
                :disabled="backupsBusy"
                @click="confirmDeleteBackup(item)"
              >
                {{ backupsBusy ? '删除中…' : '确认删除' }}
              </button>
              <button
                type="button"
                class="act-btn act-btn-sm"
                :disabled="backupsBusy"
                @click="confirmingBackupId = null"
              >
                取消
              </button>
            </template>
            <button
              v-else
              type="button"
              class="act-btn act-btn-sm act-btn-danger"
              :disabled="backupsBusy"
              @click="requestDeleteBackup(item.backup_id)"
            >
              删除
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.bak-card {
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  border-radius: 6px;
  min-height: 52px;
  padding: 11px 18px;
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 12px;
}
.s-card-head {
  width: 100%;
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
.act-btn {
  background: var(--bg-active);
  border: 1px solid var(--border-strong);
  border-radius: 5px;
  padding: 7px 14px;
  font-size: 12.5px;
  color: var(--text-primary);
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
  transition: background 0.14s ease;
}
.act-btn:hover:not(:disabled) {
  background: var(--bg-hover);
}
.act-btn:disabled {
  opacity: 0.6;
  cursor: default;
}
.act-btn-primary {
  background: var(--accent-soft);
  border-color: var(--accent);
  color: var(--accent);
}
.act-btn-primary:hover:not(:disabled) {
  filter: brightness(1.08);
}
.act-btn-danger {
  background: var(--status-danger-bg);
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}
.act-btn-danger:hover:not(:disabled) {
  background: var(--status-danger-hover);
  color: var(--status-danger);
}
.act-btn-sm {
  padding: 5px 10px;
  font-size: 12px;
}
.bak-compact-only {
  display: none;
}
:root[data-info-mode='compact'] .bak-compact-only {
  display: inline;
}
.bak-panel {
  border-top: 1px solid var(--border-subtle);
  padding-top: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.bak-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.bak-summary {
  font-size: 12px;
  color: var(--text-secondary);
}
.bak-toolbar-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.bak-feedback {
  font-size: 12px;
  border-radius: 5px;
  padding: 7px 10px;
  border: 1px solid var(--border-subtle);
}
.bak-feedback.is-error {
  color: var(--status-danger);
  background: var(--status-danger-bg);
  border-color: var(--status-danger-border);
}
.bak-feedback.is-success {
  color: var(--status-success);
  background: var(--status-success-bg);
  border-color: var(--status-success-border);
}
.bak-empty {
  font-size: 12px;
  color: var(--text-muted);
  padding: 10px 4px;
}
.bak-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.bak-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 9px 12px;
  border-radius: 5px;
  background: var(--bg-surface-subtle);
  border: 1px solid var(--border-subtle);
}
.bak-meta {
  min-width: 0;
  flex: 1;
}
.bak-label {
  font-size: 13px;
  color: var(--text-primary);
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.bak-count-chip {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 999px;
  color: var(--text-secondary);
  background: var(--bg-active);
  border: 1px solid var(--border-subtle);
}
.bak-sub {
  margin-top: 3px;
  font-size: 11.5px;
  color: var(--text-muted);
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
}
.bak-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
</style>
