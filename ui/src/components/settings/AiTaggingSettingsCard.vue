<!-- @role: 设置页本地 AI 打标运行环境、模型下载与阈值即时调节卡片 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api, formatNumber } from '../../api'
import { useAiRealtimeSignals } from '../../composables/useAiTagging'
import { setAiTagLanguage } from '../../composables/useAiTagPreferences'
import {
  aiCoverageSyncTick,
  aiLibraryRunningProgressTick,
} from '../../composables/useRealtimeSync'
import { ICONS } from '../../icons'
import type {
  AiModelsCoverageResponse,
  AiPacingMode,
  AiRuntimeStatus,
  AiTaggingConfig,
  AiTagLanguage,
  ModelProfileInfo,
} from '../../types'
import FluentSelect from '../FluentSelect.vue'
import AiLibraryTaggingPanel from './AiLibraryTaggingPanel.vue'
import AiRatingRecomputeSection from './AiRatingRecomputeSection.vue'
import AiTagDataPurgeSection from './AiTagDataPurgeSection.vue'

const emit = defineEmits<{
  (e: 'notify', msg: string): void
}>()

const { modelDownloads, thresholdsFtsProgress, setModelDownloadState, seedModelDownloads } =
  useAiRealtimeSignals()

const runtime = ref<AiRuntimeStatus | null>(null)
const coverage = ref<AiModelsCoverageResponse | null>(null)
const loading = ref(false)
const checking = ref(false)
const switching = ref(false)
const applyingThresh = ref(false)

const generalThresh = ref(0.45)
const charThresh = ref(0.85)

const pacingOptions = [
  { label: '极静默 (eco)', value: 'eco' },
  { label: '平衡推荐 (balanced)', value: 'balanced' },
  { label: '高速优先 (fast)', value: 'fast' },
  { value: 'max', label: '最高速 · 满载 GPU 不限速' },
]

const tagLanguageOptions: Array<{ value: AiTagLanguage; label: string }> = [
  { value: 'zh', label: '中文' },
  { value: 'en', label: 'English' },
]

const currentTagLanguage = computed<AiTagLanguage>(() =>
  runtime.value?.config.tag_language === 'en' ? 'en' : 'zh',
)

const installedMap = computed(() => {
  const m = new Map<string, ModelProfileInfo>()
  for (const p of runtime.value?.profiles || []) m.set(p.model_id, p)
  return m
})

function formatProfileOption(p: ModelProfileInfo, recId?: string): string {
  const flags: string[] = []
  if (p.model_id === recId) flags.push('推荐')
  if (!p.installed) flags.push('未下载')
  return flags.length > 0 ? `${p.display_name} (${flags.join(' · ')})` : p.display_name
}

const wdSelectOptions = computed(() =>
  (runtime.value?.profiles || [])
    .filter((p) => p.family === 'tagger_danbooru')
    .map((p) => ({
      value: p.model_id,
      label: formatProfileOption(p, runtime.value?.hardware.recommended_wd_model),
    })),
)

const faceSelectOptions = computed(() =>
  (runtime.value?.profiles || [])
    .filter((p) => p.family === 'face_detector')
    .map((p) => ({
      value: p.model_id,
      label: formatProfileOption(p, runtime.value?.hardware.recommended_face_model),
    })),
)

const hardwareSummary = computed(() => {
  const hw = runtime.value?.hardware
  if (!hw) return '尚未探测硬件'
  const gpuName = hw.selected_gpu?.name || 'CPU 模式'
  const vram = hw.vram_gb > 0 ? `${hw.vram_gb.toFixed(1)} GB` : '共享/无独显'
  const tierText = hw.tier === 'quality' || hw.tier === 'high' ? '高质量档 (≥8GB)' : '轻量档 (<8GB)'
  return `${gpuName} (${vram}) · Provider: ${hw.provider} · 推荐${tierText}`
})

const coverageSummary = computed(() => {
  const g = coverage.value?.global
  if (!g) return ''
  return `全库已打标 ${formatNumber(g.tagged_works)} / ${formatNumber(g.total_works)} 个作品 · 已检测人脸 ${formatNumber(g.faced_works)} 个作品`
})

const COVERAGE_PROGRESS_THROTTLE_MS = 15_000
let coverageReqGen = 0
let lastCoverageProgressRefreshAt = 0
let coverageProgressTimer: ReturnType<typeof setTimeout> | null = null
let unmounted = false

function clearCoverageProgressTimer() {
  if (coverageProgressTimer !== null) {
    clearTimeout(coverageProgressTimer)
    coverageProgressTimer = null
  }
}

async function refreshCoverageSilent() {
  const gen = ++coverageReqGen
  try {
    const cov = await api.aiTagModelsCoverage()
    if (!unmounted && gen === coverageReqGen) {
      coverage.value = cov
    }
  } catch {
    // 后台静默刷新覆盖率失败不打扰用户
  }
}

function scheduleThrottledCoverageRefresh() {
  if (unmounted) return
  const now = Date.now()
  const elapsed = now - lastCoverageProgressRefreshAt
  if (lastCoverageProgressRefreshAt === 0 || elapsed >= COVERAGE_PROGRESS_THROTTLE_MS) {
    clearCoverageProgressTimer()
    lastCoverageProgressRefreshAt = now
    void refreshCoverageSilent()
    return
  }
  if (coverageProgressTimer !== null) return
  const waitMs = Math.max(0, COVERAGE_PROGRESS_THROTTLE_MS - elapsed)
  coverageProgressTimer = setTimeout(() => {
    coverageProgressTimer = null
    if (unmounted) return
    lastCoverageProgressRefreshAt = Date.now()
    void refreshCoverageSilent()
  }, waitMs)
}

const dataPurgeBusy = computed(
  () => checking.value || switching.value || applyingThresh.value || (runtime.value?.active_jobs_count ?? 0) > 0,
)

async function onDataPurged() {
  const gen = ++coverageReqGen
  try {
    const cov = await api.aiTagModelsCoverage()
    if (!unmounted && gen === coverageReqGen) {
      coverage.value = cov
      lastCoverageProgressRefreshAt = Date.now()
    }
  } catch (e: any) {
    emit('notify', `刷新打标统计失败：${e?.message || e}`)
  }
}

async function loadAll(isCheck = false) {
  if (isCheck) checking.value = true
  else loading.value = true
  const covGen = ++coverageReqGen
  try {
    const [rt, cov] = await Promise.all([api.aiTagRuntime(), api.aiTagModelsCoverage()])
    if (unmounted) return
    runtime.value = rt
    if (covGen === coverageReqGen) {
      coverage.value = cov
      lastCoverageProgressRefreshAt = Date.now()
    }
    seedModelDownloads(rt.downloads)
    setAiTagLanguage(rt.config.tag_language)
    generalThresh.value = rt.config.tag_thresholds?.general ?? 0.45
    charThresh.value = rt.config.tag_thresholds?.character ?? 0.85
    if (isCheck) {
      emit('notify', rt.ai_venv_ready ? 'AI 推理环境自检通过' : '未检测到有效的本地 AI 推理环境')
    }
  } catch (e: any) {
    emit('notify', `读取 AI 配置失败：${e?.message || e}`)
  } finally {
    loading.value = false
    checking.value = false
  }
}

async function patchAiConfig(patch: Partial<AiTaggingConfig>, toastMsg?: string) {
  if (switching.value) return
  const prevLang = runtime.value?.config.tag_language
  switching.value = true
  try {
    const res = await api.saveSettings({ ai_tagging: patch })
    if (runtime.value) {
      runtime.value.config = {
        ...runtime.value.config,
        ...(res?.ai_tagging || patch),
      }
    }
    if (patch.tag_language) {
      setAiTagLanguage(res?.ai_tagging?.tag_language || patch.tag_language)
    }
    if (toastMsg) emit('notify', toastMsg)
  } catch (e: any) {
    if (patch.tag_language) setAiTagLanguage(prevLang)
    emit('notify', `更新配置失败：${e?.message || e}`)
  } finally {
    switching.value = false
  }
}

function selectTagLanguage(lang: AiTagLanguage) {
  if (switching.value || currentTagLanguage.value === lang) return
  setAiTagLanguage(lang)
  void patchAiConfig(
    { tag_language: lang },
    lang === 'zh' ? '已更新 AI 标签语言为中文' : '已更新 AI 标签语言为 English',
  )
}

async function patchSwitch(payload: Parameters<typeof api.aiTagSwitchModels>[0], toastMsg?: string) {
  if (switching.value) return
  switching.value = true
  try {
    const res = await api.aiTagSwitchModels(payload)
    if (runtime.value && res.config) {
      runtime.value.config = res.config
    }
    if ('active_wd_model' in payload || 'active_face_model' in payload) {
      coverage.value = await api.aiTagModelsCoverage()
    }
    if (toastMsg) emit('notify', toastMsg)
  } catch (e: any) {
    emit('notify', `切换配置失败：${e?.message || e}`)
  } finally {
    switching.value = false
  }
}

function toggleFp16() {
  if (switching.value || !runtime.value) return
  const nextVal = !Boolean(runtime.value.config.fp16_enabled)
  void patchSwitch(
    { fp16_enabled: nextVal },
    nextVal ? '已开启 FP16 半精度加速（首次运行自动校验缓存）' : '已切换回原版 FP32 精度',
  )
}

async function startDownload(modelId: string) {
  try {
    const res = await api.aiTagDownloadModel(modelId, false)
    if (res.download) setModelDownloadState(res.download)
    emit('notify', `开始后台下载模型 ${modelId}`)
  } catch (e: any) {
    emit('notify', `启动下载失败：${e?.message || e}`)
  }
}

async function cancelDownload(modelId: string) {
  try {
    await api.aiTagCancelModelDownload(modelId)
    emit('notify', `已取消下载 ${modelId}`)
  } catch (e: any) {
    emit('notify', `取消下载失败：${e?.message || e}`)
  }
}

async function applyThresholds() {
  applyingThresh.value = true
  try {
    const res = await api.aiTagApplyThresholds({
      general: generalThresh.value,
      character: charThresh.value,
      refresh_fts: true,
    })
    if (runtime.value) runtime.value.config.tag_thresholds = res.tag_thresholds
    emit('notify', '展示阈值已即时生效（0 GPU 重跑）')
  } catch (e: any) {
    emit('notify', `应用阈值失败：${e?.message || e}`)
  } finally {
    applyingThresh.value = false
  }
}

watch(
  () => Object.values(modelDownloads.value).map((d) => `${d.model_id}:${d.status}`).join('|'),
  (cur, prev) => {
    if (prev && cur !== prev && cur.includes(':completed')) void loadAll(false)
  },
)

watch(aiCoverageSyncTick, () => {
  clearCoverageProgressTimer()
  lastCoverageProgressRefreshAt = Date.now()
  void refreshCoverageSilent()
})

watch(aiLibraryRunningProgressTick, () => {
  scheduleThrottledCoverageRefresh()
})

onMounted(() => void loadAll(false))

onBeforeUnmount(() => {
  unmounted = true
  clearCoverageProgressTimer()
})
</script>

<template>
  <div>
    <div class="s-group-title">本地 AI 自动打标</div>
    <div class="s-list">
      <div class="s-card">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.sparkle"></div>
          <div class="s-info">
            <div class="s-name">
              推理环境与硬件探测
              <span v-if="runtime" class="ai-pill" :class="runtime.ai_venv_ready ? 'ok' : 'warn'">
                {{ runtime.ai_venv_ready ? '推理环境就绪' : '推理环境未就绪' }}
              </span>
            </div>
            <div class="s-hint">{{ loading && !runtime ? '正在检测硬件与环境…' : hardwareSummary }}</div>
          </div>
        </div>
        <button type="button" class="act-btn" :disabled="checking" @click="loadAll(true)">
          {{ checking ? '自检中…' : '一键自检' }}
        </button>
      </div>

      <AiLibraryTaggingPanel
        :auto-tag-on-ingest="Boolean(runtime?.config.auto_tag_on_ingest)"
        :runtime-ready="Boolean(runtime?.ai_venv_ready)"
        :busy-disabled="(loading && !runtime) || switching"
        @toggle-auto-tag="
          patchAiConfig(
            { auto_tag_on_ingest: $event },
            $event ? '已开启新入库自动打标' : '已关闭新入库自动打标',
          )
        "
        @notify="emit('notify', $event)"
      />

      <div class="s-card" data-tip="切换作品详情页等处的 AI 标签展示语言，实时生效">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.compass"></div>
          <div class="s-info">
            <div class="s-name">AI 标签语言</div>
            <div class="s-hint info-detail-only">切换标签展示语言，已打开的详情页即时同步</div>
          </div>
        </div>
        <div class="ai-seg" role="tablist" aria-label="AI 标签语言">
          <button
            v-for="opt in tagLanguageOptions"
            :key="opt.value"
            type="button"
            class="ai-seg-btn"
            :class="{ active: currentTagLanguage === opt.value }"
            :disabled="switching"
            role="tab"
            :aria-selected="currentTagLanguage === opt.value"
            @click="selectTagLanguage(opt.value)"
          >
            {{ opt.label }}
          </button>
        </div>
      </div>

      <div class="s-card" data-tip="控制批间让步与显卡占用，确保后台打标时刷图零卡顿">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.bolt"></div>
          <div class="s-info">
            <div class="s-name">批打标防卡顿档位 (Pacing)</div>
            <div class="s-hint info-detail-only">控制批间让步与显卡占用，确保后台打标时刷图零卡顿</div>
            <div class="s-hint s-hint-warn">最高速仅推荐进行长时间大量图片打标时使用，且会明显感到UI交互卡顿，日常使用建议平衡档位</div>
          </div>
        </div>
        <FluentSelect
          :model-value="runtime?.config.pacing_mode || 'balanced'"
          :options="pacingOptions"
          min-width="210px"
          @update:model-value="patchSwitch({ pacing_mode: $event as AiPacingMode }, '已更新防卡顿档位')"
        />
      </div>

      <div class="s-card" data-tip="仅对独立 GPU（DirectML/CUDA）生效，首次开启自动生成并校验 model.fp16.onnx">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.sparkle"></div>
          <div class="s-info">
            <div class="s-name">FP16 半精度加速</div>
            <div class="s-hint">
              仅对独立 GPU（DirectML/CUDA）生效；首次开启会在本地基于原版模型一次性生成 <code>model.fp16.onnx</code> 缓存并自动完成 FP32/FP16 一致性校验，原版模型不动，异常自动回退 FP32 保障打标质量。
            </div>
          </div>
        </div>
        <div class="s-ctrl">
          <span>{{ runtime?.config.fp16_enabled ? '开' : '关' }}</span>
          <div
            class="fluent-switch"
            role="switch"
            tabindex="0"
            :aria-checked="Boolean(runtime?.config.fp16_enabled)"
            aria-label="FP16 半精度加速"
            :class="{ on: Boolean(runtime?.config.fp16_enabled) }"
            @click="toggleFp16"
            @keydown.enter.prevent="toggleFp16"
            @keydown.space.prevent="toggleFp16"
          ></div>
        </div>
      </div>

      <div class="s-card s-card-col">
        <div class="s-left" data-tip="支持断点下载与按文件夹增量升级打标模型">
          <div class="s-ico" v-html="ICONS.sliders"></div>
          <div class="s-info">
            <div class="s-name">模型配置与下载</div>
            <div v-if="coverageSummary" class="s-hint">{{ coverageSummary }}</div>
            <div v-else class="s-hint info-detail-only">支持断点下载与按文件夹增量升级打标模型</div>
          </div>
        </div>
        <div class="ai-stack">
          <div class="ai-row spread">
            <span class="ai-label">打标模型 (WD14)</span>
            <div class="ai-ctrl-inline">
              <FluentSelect
                :model-value="runtime?.config.active_wd_model || ''"
                :options="wdSelectOptions"
                min-width="240px"
                @update:model-value="patchSwitch({ active_wd_model: String($event) }, '已切换打标模型')"
              />
              <template v-if="runtime && modelDownloads[runtime.config.active_wd_model]?.status === 'downloading'">
                <button
                  type="button"
                  class="act-btn"
                  @click="cancelDownload(runtime.config.active_wd_model)"
                >
                  取消 ({{ Math.round(modelDownloads[runtime.config.active_wd_model]?.percent || 0) }}%)
                </button>
              </template>
              <button
                v-else-if="runtime && !installedMap.get(runtime.config.active_wd_model)?.installed"
                type="button"
                class="act-btn act-btn-primary"
                @click="startDownload(runtime.config.active_wd_model)"
              >
                下载模型
              </button>
            </div>
          </div>
          <div class="ai-row spread">
            <span class="ai-label">人脸检测模型 (SCRFD)</span>
            <div class="ai-ctrl-inline">
              <FluentSelect
                :model-value="runtime?.config.active_face_model || ''"
                :options="faceSelectOptions"
                min-width="240px"
                @update:model-value="patchSwitch({ active_face_model: String($event) }, '已切换人脸检测模型')"
              />
              <template v-if="runtime && modelDownloads[runtime.config.active_face_model]?.status === 'downloading'">
                <button
                  type="button"
                  class="act-btn"
                  @click="cancelDownload(runtime.config.active_face_model)"
                >
                  取消 ({{ Math.round(modelDownloads[runtime.config.active_face_model]?.percent || 0) }}%)
                </button>
              </template>
              <button
                v-else-if="runtime && !installedMap.get(runtime.config.active_face_model)?.installed"
                type="button"
                class="act-btn act-btn-primary"
                @click="startDownload(runtime.config.active_face_model)"
              >
                下载模型
              </button>
            </div>
          </div>
        </div>
      </div>

      <AiTagDataPurgeSection
        :coverage="coverage"
        :profiles="runtime?.profiles || []"
        :busy="dataPurgeBusy"
        :loading="loading"
        @purged="onDataPurged"
        @notify="emit('notify', $event)"
      />

      <div class="s-card s-card-col">
        <div class="s-row-top" data-tip="拖动即时调整过滤门槛，免重新运行模型">
          <div class="s-left">
            <div class="s-ico" v-html="ICONS.target"></div>
            <div class="s-info">
              <div class="s-name">
                展示阈值调节（0 GPU 重跑）
                <span v-if="thresholdsFtsProgress?.status === 'running'" class="ai-pill warn">
                  {{
                    thresholdsFtsProgress.total > 0
                      ? `同步索引 ${thresholdsFtsProgress.done}/${thresholdsFtsProgress.total}`
                      : '同步索引中…'
                  }}
                </span>
                <span v-else-if="thresholdsFtsProgress?.status === 'done'" class="ai-pill ok">
                  索引已同步
                </span>
              </div>
              <div class="s-hint info-detail-only">拖动即时调整过滤门槛，免重新运行模型</div>
            </div>
          </div>
          <button type="button" class="act-btn act-btn-primary" :disabled="applyingThresh" @click="applyThresholds">
            {{ applyingThresh ? '应用中…' : '应用阈值' }}
          </button>
        </div>
        <div class="ai-stack">
          <label class="ai-row">
            <span class="ai-label">WD14 通用标签阈值</span>
            <input v-model.number="generalThresh" type="range" min="0.20" max="0.90" step="0.01" class="ai-range" />
            <span class="ai-val">{{ generalThresh.toFixed(2) }}</span>
          </label>
          <label class="ai-row">
            <span class="ai-label">WD14 角色标签阈值</span>
            <input v-model.number="charThresh" type="range" min="0.40" max="0.95" step="0.01" class="ai-range" />
            <span class="ai-val">{{ charThresh.toFixed(2) }}</span>
          </label>
        </div>
      </div>

      <div class="s-card" data-tip="关闭时归入 R15；开启后从严归入 R18">
        <div class="s-left">
          <div class="s-ico" v-html="ICONS.shield"></div>
          <div class="s-info">
            <div class="s-name">将 questionable 归类为 R18</div>
            <div class="s-hint info-detail-only">关闭时归入 R15；开启后从严归入 R18</div>
          </div>
        </div>
        <div class="s-ctrl">
          <span>{{ runtime?.config.questionable_as_r18 ? '开' : '关' }}</span>
          <div
            class="fluent-switch"
            :class="{ on: Boolean(runtime?.config.questionable_as_r18) }"
            @click="patchSwitch({ questionable_as_r18: !runtime?.config.questionable_as_r18 }, '已更新分级策略')"
          ></div>
        </div>
      </div>

      <AiRatingRecomputeSection />
    </div>
  </div>
</template>

<style scoped>
.s-group-title { font-size: 13.5px; font-weight: 600; color: var(--text-primary); margin-bottom: 8px; }
.s-list { display: flex; flex-direction: column; gap: 5px; }
.s-card {
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  border-radius: 6px;
  min-height: 52px;
  padding: 11px 18px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
}
.s-card-col { flex-direction: column; align-items: stretch; gap: 12px; }
.s-row-top { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
.s-left { display: flex; align-items: center; gap: 16px; min-width: 0; }
.s-info { min-width: 0; }
.s-ico { color: var(--text-secondary); width: 22px; display: flex; justify-content: center; flex-shrink: 0; }
.s-name { font-size: 13.5px; color: var(--text-primary); display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.s-hint { font-size: 12px; color: var(--text-muted); margin-top: 2px; }
.s-hint-warn { color: var(--status-warning); line-height: 1.45; }
.s-ctrl { display: flex; align-items: center; gap: 10px; font-size: 12.5px; color: var(--text-secondary); flex-shrink: 0; }
.ai-pill { padding: 1px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
.ai-pill.ok { color: var(--status-success); background: var(--status-success-bg); border: 1px solid var(--status-success-border); }
.ai-pill.warn { color: var(--status-warning); background: var(--status-warning-bg); border: 1px solid var(--status-warning-border); }
.ai-stack { display: flex; flex-direction: column; gap: 8px; }
.ai-row { display: flex; align-items: center; gap: 10px; }
.ai-row.spread { justify-content: space-between; }
.ai-ctrl-inline { display: flex; align-items: center; gap: 8px; }
.ai-label { font-size: 12.5px; color: var(--text-secondary); min-width: 140px; flex-shrink: 0; }
.ai-seg {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: 6px;
  background: var(--dialog-seg-track-bg);
  border: 1px solid var(--border-subtle);
  flex-shrink: 0;
}
.ai-seg-btn {
  border: 1px solid var(--border-transparent);
  background: var(--surface-transparent);
  color: var(--text-secondary);
  font-size: 12px;
  padding: 4px 12px;
  border-radius: 4px;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease;
}
.ai-seg-btn:hover:not(:disabled):not(.active) { color: var(--text-primary); background: var(--bg-hover); }
.ai-seg-btn.active {
  background: var(--dialog-seg-active-bg);
  color: var(--text-primary);
  border-color: var(--border-subtle);
  font-weight: 600;
}
.ai-seg-btn:disabled { opacity: 0.6; cursor: default; }
.ai-range { flex: 1; accent-color: var(--accent); }
.ai-val { min-width: 38px; text-align: right; font-size: 12.5px; font-variant-numeric: tabular-nums; color: var(--text-primary); }
.act-btn {
  background: var(--bg-active); border: 1px solid var(--border-strong); border-radius: 5px;
  padding: 6px 12px; font-size: 12px; color: var(--text-primary); cursor: pointer; transition: background 0.14s ease;
}
.act-btn:hover:not(:disabled) { background: var(--bg-hover); }
.act-btn:disabled { opacity: 0.55; cursor: default; }
.act-btn-primary { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); }
</style>
