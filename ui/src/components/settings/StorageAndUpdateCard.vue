<script setup lang="ts">
import { api, formatNumber } from '../../api'
import { ICONS } from '../../icons'
import type { CacheStats, PluginItem, SummaryCounts, UpdateStatus } from '../../types'
import UpdateBackupsSection from './UpdateBackupsSection.vue'

defineProps<{
  summary: SummaryCounts
  cacheStats: CacheStats
  plugins: PluginItem[]
  scanning: boolean
  hideUpdate?: boolean
  updateStatus?: UpdateStatus | null
  checkingUpdate?: boolean
  applyingUpdate?: boolean
}>()

const emit = defineEmits<{
  (e: 'triggerScan'): void
  (e: 'checkUpdate'): void
  (e: 'applyUpdate'): void
  (e: 'requestReset'): void
}>()

function openPluginsDir() {
  api.systemOpen('plugins_dir')
}
</script>

<template>
  <!-- 3. 数据库与缓存 -->
  <div>
    <div class="s-group-title">数据库与缓存</div>
    <div class="s-list">
      <div class="s-card">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.db"></div>
          <div>
            <div class="s-name">本地数据库</div>
            <div class="s-hint selectable-text">
              <template v-if="summary.databases && summary.databases.length > 0">
                <div v-for="dbItem in summary.databases" :key="dbItem.source">
                  [{{ dbItem.source }}] {{ dbItem.db_path }} ({{ dbItem.db_size_mb }} MB ·
                  {{ formatNumber(dbItem.media_count) }} 媒体 /
                  {{ formatNumber(dbItem.work_count) }} 作品 /
                  {{ formatNumber(dbItem.tag_count) }} 标签)
                </div>
              </template>
              <template v-else>
                {{ summary.db_path }} ({{ summary.db_size_mb }} MB)
              </template>
            </div>
          </div>
        </div>
        <div class="s-ctrl">
          <button class="act-btn" :disabled="scanning" @click="emit('triggerScan')">
            {{ scanning ? '正在扫描新文件...' : '扫描并同步本地文件' }}
          </button>
        </div>
      </div>

      <div class="s-card" data-tip="缩略图和画师头像统一保存在本地缓存文件中，用来加快浏览加载速度">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.gallery"></div>
          <div>
            <div class="s-name">缩略图缓存</div>
            <div class="s-hint">
              已缓存 {{ formatNumber(cacheStats.file_count) }} 项 · {{ cacheStats.size_mb }} MB
            </div>
          </div>
        </div>
      </div>

      <UpdateBackupsSection />

      <div class="s-card" data-tip="每个插件的作品、标签和作者记录都独立保存在各自的插件文件夹中">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.plug"></div>
          <div>
            <div class="s-name">插件数据目录</div>
            <div class="s-hint">
              已加载: {{ plugins.map((p) => p.manifest.name).join(', ') || '无' }}
            </div>
          </div>
        </div>
        <div class="s-ctrl">
          <button class="act-btn" @click="openPluginsDir">打开插件目录</button>
        </div>
      </div>
    </div>
  </div>

  <!-- 4. 应用更新 -->
  <div v-if="!hideUpdate">
    <div class="s-group-title">应用更新</div>
    <div class="s-list">
      <div class="s-card">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.bolt"></div>
          <div>
            <div class="s-name">
              版本更新
              <span v-if="updateStatus?.has_update" class="upd-badge">
                <template v-if="updateStatus.update_mode === 'release'">
                  {{ updateStatus.requires_full_package ? '需下载完整包' : `新版本 ${updateStatus.remote_tag || updateStatus.remote_version || ''}`.trim() }}
                </template>
                <template v-else>
                  有 {{ updateStatus.behind_count }} 项新更新
                </template>
              </span>
            </div>
            <div class="s-hint">
              <template v-if="updateStatus && updateStatus.update_mode === 'release'">
                当前版本: {{ updateStatus.local_tag || (updateStatus.local_version ? `v${updateStatus.local_version}` : '正式版') }}
                <template v-if="updateStatus.has_update && updateStatus.requires_full_package">
                  · 本次升级需重新下载完整安装包
                </template>
                <template v-else-if="updateStatus.has_update && updateStatus.latest_subject">
                  · 最新更新: {{ updateStatus.latest_subject }}
                </template>
                <template v-else-if="updateStatus.error">
                  · {{ updateStatus.error }}
                </template>
                <template v-else-if="updateStatus.checked_at">
                  · 当前已是最新版本
                </template>
              </template>
              <template v-else-if="updateStatus && updateStatus.is_git_repo">
                当前分支: {{ updateStatus.branch || 'main' }}
                <template v-if="updateStatus.local_commit">
                  · 本地版本 {{ updateStatus.local_commit }}
                </template>
                <template v-if="updateStatus.has_update && updateStatus.latest_subject">
                  · 最新更新: {{ updateStatus.latest_subject }}
                </template>
                <template v-else-if="updateStatus.error">
                  · {{ updateStatus.error }}
                </template>
                <template v-else-if="updateStatus.checked_at">
                  · 当前已是最新版本
                </template>
              </template>
              <template v-else>
                当前文件夹未检测到可用更新源
              </template>
            </div>
          </div>
        </div>
        <div class="s-ctrl">
          <button class="act-btn" :disabled="checkingUpdate || applyingUpdate" @click="emit('checkUpdate')">
            {{ checkingUpdate ? '检查中...' : '检查更新' }}
          </button>
          <button v-if="updateStatus && (updateStatus.can_update || updateStatus.is_git_repo || (updateStatus.update_mode === 'release' && updateStatus.requires_full_package))"
            class="act-btn" :class="{ 'act-btn-primary': updateStatus.has_update }"
            :disabled="applyingUpdate || checkingUpdate" @click="emit('applyUpdate')">
            {{ updateStatus.update_mode === 'release' && updateStatus.requires_full_package ? '下载完整包' : (applyingUpdate ? '正在启动更新...' : '一键更新') }}
          </button>
        </div>
      </div>
    </div>
  </div>

  <!-- 5. 重置与恢复默认配置 -->
  <div>
    <div class="s-group-title">重置与恢复</div>
    <div class="s-list">
      <div class="s-card" data-tip="将所有界面设置、主题、开机自启、侧栏布局、排序方式和窗口位置恢复为默认（不会删除作品、记录或登录凭证）">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.trash"></div>
          <div class="s-name">重置所有配置项</div>
        </div>
        <div class="s-ctrl">
          <button class="act-btn act-btn-danger" @click="emit('requestReset')">
            重置所有配置项
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.s-group-title { font-size: 13.5px; font-weight: 600; color: var(--text-primary); margin-bottom: 8px; }
.s-list { display: flex; flex-direction: column; gap: 5px; }
.s-card { background: var(--bg-elevated); border: 1px solid var(--border-subtle); border-radius: 6px; min-height: 52px; padding: 11px 18px;
  display: flex; align-items: center; justify-content: space-between; gap: 18px; }
.s-left { display: flex; align-items: center; gap: 16px; min-width: 0; }
.s-ico { width: 22px; display: flex; align-items: center; justify-content: center; color: var(--text-secondary); flex-shrink: 0; }
.s-name { font-size: 14px; color: var(--text-primary); }
.s-hint { font-size: 12px; color: var(--text-muted); margin-top: 3px; line-height: 1.45; }
.s-ctrl { display: flex; align-items: center; gap: 11px; font-size: 13px; color: var(--text-secondary); flex-shrink: 0; }
.act-btn { background: var(--bg-active); border: 1px solid var(--border-strong); border-radius: 5px; padding: 7px 14px; font-size: 12.5px;
  color: var(--text-primary); cursor: pointer; transition: background 0.14s ease; }
.act-btn:hover:not(:disabled) { background: var(--bg-hover); }
.act-btn:disabled { opacity: 0.6; cursor: default; }
.act-btn-primary { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); }
.act-btn-primary:hover:not(:disabled) { filter: brightness(1.08); }
.act-btn-danger { background: var(--status-danger-bg); border-color: var(--status-danger-border); color: var(--status-danger); }
.act-btn-danger:hover:not(:disabled) { background: var(--status-danger-hover); color: var(--status-danger); }
.upd-badge { display: inline-block; margin-left: 8px; padding: 1px 7px; border-radius: 999px; font-size: 11px;
  background: var(--accent-soft); color: var(--accent); border: 1px solid var(--accent); vertical-align: middle; }
</style>
