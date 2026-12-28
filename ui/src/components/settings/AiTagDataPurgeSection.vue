<!-- @role: 设置页按模型与精度删除已落盘 AI 打标数据面板 -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api, formatNumber } from '../../api'
import { ICONS } from '../../icons'
import type {
  AiModelCoverageBucket,
  AiModelsCoverageResponse,
  ModelProfileInfo,
} from '../../types'

const props = withDefaults(
  defineProps<{
    coverage: AiModelsCoverageResponse | null
    profiles?: ModelProfileInfo[]
    busy?: boolean
    loading?: boolean
  }>(),
  { profiles: () => [], busy: false, loading: false },
)

const emit = defineEmits<{
  (e: 'purged'): void
  (e: 'notify', msg: string): void
}>()

const confirmingKey = ref<string | null>(null)
const purgingKey = ref<string | null>(null)
const errorMsg = ref('')

const profileNameMap = computed(() => {
  const map = new Map<string, string>()
  for (const p of props.coverage?.profiles || []) {
    if (p.model_id && p.display_name) map.set(p.model_id, p.display_name)
  }
  for (const p of props.profiles || []) {
    if (p.model_id && p.display_name) map.set(p.model_id, p.display_name)
  }
  return map
})

const bucketKey = (b: AiModelCoverageBucket) => `${b.family}:${b.model_id}:${b.precision ?? 'none'}`
const modelLabel = (modelId: string) => profileNameMap.value.get(modelId) || modelId
const precisionLabel = (p: AiModelCoverageBucket['precision']) =>
  p === 'fp16' ? 'FP16' : p === 'fp32' ? 'FP32' : ''
const familyLabel = (f: AiModelCoverageBucket['family']) => (f === 'face' ? '人脸' : 'WD14')

const buckets = computed<AiModelCoverageBucket[]>(() => {
  const g = props.coverage?.global
  if (!g) return []

  const raw: AiModelCoverageBucket[] = []
  if (Array.isArray(g.buckets)) {
    for (const item of g.buckets) {
      if (!item?.model_id) continue
      const family: 'wd' | 'face' = item.family === 'face' ? 'face' : 'wd'
      const precision: 'fp32' | 'fp16' | null =
        family === 'face' ? null : item.precision === 'fp16' ? 'fp16' : 'fp32'
      raw.push({
        family,
        model_id: item.model_id,
        precision,
        works: Number(item.works) || 0,
        media: Number(item.media) || 0,
      })
    }
  } else {
    for (const [modelId, stat] of Object.entries(g.wd_models || {})) {
      raw.push({
        family: 'wd',
        model_id: modelId,
        precision: 'fp32',
        works: Number(stat?.works) || 0,
        media: Number(stat?.media) || 0,
      })
    }
    for (const [modelId, stat] of Object.entries(g.face_models || {})) {
      raw.push({
        family: 'face',
        model_id: modelId,
        precision: null,
        works: Number(stat?.works) || 0,
        media: Number(stat?.media) || 0,
      })
    }
  }

  return raw
    .filter((b) => b.works > 0 || b.media > 0)
    .sort((a, b) => {
      if (a.family !== b.family) return a.family === 'wd' ? -1 : 1
      if (a.model_id !== b.model_id) return a.model_id.localeCompare(b.model_id)
      const pa = a.precision === 'fp16' ? 1 : a.precision === 'fp32' ? 0 : 2
      const pb = b.precision === 'fp16' ? 1 : b.precision === 'fp32' ? 0 : 2
      return pa - pb
    })
})

const actionDisabled = computed(() => props.busy || purgingKey.value !== null)
const actionDisabledTip = computed(() => {
  if (purgingKey.value !== null) return '正在清除打标数据，请稍候'
  if (props.busy) return '当前有 AI 任务或配置变更进行中，请稍候再操作'
  return ''
})

function openConfirm(b: AiModelCoverageBucket) {
  if (actionDisabled.value) return
  const key = bucketKey(b)
  errorMsg.value = ''
  confirmingKey.value = confirmingKey.value === key ? null : key
}

function cancelConfirm() {
  if (purgingKey.value !== null) return
  confirmingKey.value = null
}

function formatError(err: unknown): string {
  const raw = err instanceof Error ? err.message : String(err || '未知错误')
  if (/^HTTP\s+409\b/i.test(raw) || raw === '409') {
    return '当前有打标任务正在运行，请先停止任务后再清除打标数据'
  }
  return raw
}

async function confirmPurge(b: AiModelCoverageBucket) {
  const key = bucketKey(b)
  if (props.busy || purgingKey.value !== null) return
  purgingKey.value = key
  errorMsg.value = ''
  try {
    const res = await api.aiTagPurgeModelData({
      family: b.family,
      model_id: b.model_id,
      precision: b.precision,
    })
    if (!res.ok) throw new Error(res.error || '清除失败')
    const name = modelLabel(b.model_id)
    const pText = b.precision ? ` · ${precisionLabel(b.precision)}` : ''
    const faceSuffix =
      typeof res.deleted_faces === 'number' && res.deleted_faces > 0
        ? `，清理 ${formatNumber(res.deleted_faces)} 条人脸记录`
        : ''
    emit(
      'notify',
      `已清除「${name}」${pText}的打标记录：清空 ${formatNumber(res.deleted_media)} 张图片，涉及 ${formatNumber(res.affected_works)} 个作品${faceSuffix}，原图与作品未改动`,
    )
    confirmingKey.value = null
    emit('purged')
  } catch (e) {
    const msg = formatError(e)
    errorMsg.value = msg
    emit('notify', `清除打标数据失败：${msg}`)
  } finally {
    purgingKey.value = null
  }
}

watch(buckets, (list) => {
  if (confirmingKey.value && !list.some((b) => bucketKey(b) === confirmingKey.value)) {
    confirmingKey.value = null
  }
})
</script>

<template>
  <div
    class="purge-card"
    data-tip="仅清除数据库中的 AI 打标记录，不会删除本地原图或作品，也不影响其他模型与人工锁定分级"
  >
    <div class="s-left">
      <div class="s-ico" v-html="ICONS.trash"></div>
      <div class="s-info">
        <div class="s-name">打标数据管理</div>
        <div class="s-hint info-detail-only">
          仅清除数据库中的 AI 打标记录，不会删除本地原图或作品，也不影响其他模型与人工锁定分级
        </div>
      </div>
    </div>

    <div v-if="errorMsg" class="purge-error" role="alert">{{ errorMsg }}</div>

    <div v-if="loading && !coverage" class="purge-empty">正在统计已落盘的 AI 打标数据…</div>
    <div v-else-if="buckets.length === 0" class="purge-empty">当前尚无已落盘的 AI 打标数据</div>
    <div v-else class="purge-list">
      <div
        v-for="b in buckets"
        :key="bucketKey(b)"
        class="purge-item"
        :class="{ confirming: confirmingKey === bucketKey(b) }"
      >
        <div class="purge-row">
          <div class="purge-meta">
            <div class="purge-title">
              <span class="purge-model-name" :title="b.model_id">{{ modelLabel(b.model_id) }}</span>
              <span class="purge-badge" :class="b.family === 'face' ? 'is-face' : 'is-wd'">
                {{ familyLabel(b.family) }}
              </span>
              <span
                v-if="b.family === 'wd' && b.precision"
                class="purge-badge"
                :class="b.precision === 'fp16' ? 'is-fp16' : 'is-fp32'"
              >
                {{ precisionLabel(b.precision) }}
              </span>
            </div>
            <div class="purge-sub">
              <span>{{ formatNumber(b.works) }} 作品 · {{ formatNumber(b.media) }} 张图片</span>
              <span v-if="modelLabel(b.model_id) !== b.model_id" class="purge-model-id">{{ b.model_id }}</span>
            </div>
          </div>
          <button
            type="button"
            class="act-btn act-btn-danger"
            :disabled="actionDisabled"
            :title="actionDisabled ? actionDisabledTip : '清除该模型与精度的打标记录，不删除原图与作品'"
            @click="openConfirm(b)"
          >
            {{ purgingKey === bucketKey(b) ? '清除中…' : confirmingKey === bucketKey(b) ? '收起' : '清除数据' }}
          </button>
        </div>

        <div v-if="confirmingKey === bucketKey(b)" class="purge-confirm" role="region" aria-label="清除打标数据二次确认">
          <div class="purge-confirm-text">
            <template v-if="b.family === 'face'">
              确认清除「<strong>{{ modelLabel(b.model_id) }}</strong>」的人脸检测记录？将清空 <strong>{{ formatNumber(b.media) }}</strong> 张图片的人脸数据（涉及 <strong>{{ formatNumber(b.works) }}</strong> 个作品），不会删除本地原图文件或作品本身；清除后可随时重新检测。
            </template>
            <template v-else>
              确认清除「<strong>{{ modelLabel(b.model_id) }}</strong>」<template v-if="b.precision">（<strong>{{ precisionLabel(b.precision) }}</strong>）</template>的 AI 打标记录？将清空 <strong>{{ formatNumber(b.media) }}</strong> 张图片的标签与打标状态（涉及 <strong>{{ formatNumber(b.works) }}</strong> 个作品），不会删除本地原图文件或作品本身；清除后可随时重新打标。
            </template>
          </div>
          <div class="purge-confirm-actions">
            <button type="button" class="act-btn" :disabled="purgingKey !== null" @click="cancelConfirm">取消</button>
            <button
              type="button"
              class="act-btn act-btn-danger"
              :disabled="actionDisabled"
              :title="props.busy ? actionDisabledTip : ''"
              @click="confirmPurge(b)"
            >
              {{ purgingKey === bucketKey(b) ? '清除中…' : '确认清除' }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.purge-card {
  background: var(--bg-elevated); border: 1px solid var(--border-subtle); border-radius: 6px;
  min-height: 52px; padding: 11px 18px; display: flex; flex-direction: column; align-items: stretch; gap: 12px;
}
.s-left { display: flex; align-items: center; gap: 16px; min-width: 0; }
.s-info { min-width: 0; }
.s-ico { color: var(--text-secondary); width: 22px; display: flex; justify-content: center; flex-shrink: 0; }
.s-name { font-size: 13.5px; color: var(--text-primary); display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.s-hint { font-size: 12px; color: var(--text-muted); margin-top: 2px; }
.purge-error {
  font-size: 12px; color: var(--status-danger); background: var(--status-danger-bg);
  border: 1px solid var(--status-danger-border); border-radius: 5px; padding: 8px 10px;
}
.purge-empty {
  font-size: 12.5px; color: var(--text-muted); background: var(--bg-surface-subtle);
  border: 1px solid var(--border-subtle); border-radius: 6px; padding: 12px 14px; text-align: center;
}
.purge-list { display: flex; flex-direction: column; gap: 6px; }
.purge-item {
  background: var(--bg-surface-subtle); border: 1px solid var(--border-subtle);
  border-radius: 6px; padding: 9px 12px; display: flex; flex-direction: column; gap: 8px;
}
.purge-item.confirming { border-color: var(--status-danger-border); }
.purge-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.purge-meta { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.purge-title { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; min-width: 0; }
.purge-model-name { font-size: 13px; font-weight: 500; color: var(--text-primary); overflow: hidden; text-overflow: ellipsis; }
.purge-sub {
  font-size: 12px; color: var(--text-muted); display: flex; align-items: center;
  gap: 8px; flex-wrap: wrap; font-variant-numeric: tabular-nums;
}
.purge-model-id { font-size: 11px; opacity: 0.85; }
.purge-badge { padding: 1px 7px; border-radius: 999px; font-size: 10.5px; font-weight: 600; line-height: 1.5; flex-shrink: 0; }
.purge-badge.is-wd { color: var(--text-secondary); background: var(--bg-active); border: 1px solid var(--border-strong); }
.purge-badge.is-face { color: var(--status-purple); background: var(--status-purple-bg); border: 1px solid var(--status-purple-border); }
.purge-badge.is-fp32 { color: var(--status-info); background: var(--status-info-bg); border: 1px solid var(--status-info-border); }
.purge-badge.is-fp16 { color: var(--status-success); background: var(--status-success-bg); border: 1px solid var(--status-success-border); }
.purge-confirm {
  background: var(--status-danger-bg); border: 1px solid var(--status-danger-border); border-radius: 5px;
  padding: 9px 11px; display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
}
.purge-confirm-text { font-size: 12px; color: var(--text-primary); line-height: 1.5; flex: 1; min-width: 220px; }
.purge-confirm-actions { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
.act-btn {
  background: var(--bg-active); border: 1px solid var(--border-strong); border-radius: 5px;
  padding: 5px 11px; font-size: 12px; color: var(--text-primary); cursor: pointer;
  white-space: nowrap; flex-shrink: 0; transition: background 0.14s ease;
}
.act-btn:hover:not(:disabled) { background: var(--bg-hover); }
.act-btn:disabled { opacity: 0.55; cursor: default; }
.act-btn-danger { background: var(--status-danger-bg); border-color: var(--status-danger-border); color: var(--status-danger); }
.act-btn-danger:hover:not(:disabled) { background: var(--status-danger-hover); }
</style>
