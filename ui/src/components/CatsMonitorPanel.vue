<script setup lang="ts">
import { nextTick, onMounted, ref, toRaw, watch } from 'vue'
import { formatBytes, formatNumber } from '../api'
import type { PluginItem } from '../types'
import PluginVerificationBanner from './config/PluginVerificationBanner.vue'

const props = defineProps<{
  plugin: PluginItem
  isRunning: boolean
}>()

const emit = defineEmits<{
  (e: 'notify', text: string): void
}>()

const consoleEl = ref<HTMLElement | null>(null)
const isPinnedToBottom = ref(true)
let ignoreProgrammaticScroll = false
const STICKY_BOTTOM_THRESHOLD_PX = 24

// 为每条日志对象分配稳定递增序号，避免旧日志被挤出时索引复用导致浏览位置漂移
const logSeqMap = new WeakMap<object, number>()
let nextLogSeq = 1
function getLogSeq(lg: object): number {
  const raw = toRaw(lg)
  let seq = logSeqMap.get(raw)
  if (seq === undefined) {
    seq = nextLogSeq++
    logSeqMap.set(raw, seq)
  }
  return seq
}

let anchorSeq: number | null = null
let anchorDeltaPx = 0

function captureViewAnchor() {
  const el = consoleEl.value
  if (!el || isPinnedToBottom.value) {
    anchorSeq = null
    anchorDeltaPx = 0
    return
  }
  const elTop = el.getBoundingClientRect().top
  const children = el.children
  for (let i = 0; i < children.length; i++) {
    const child = children[i] as HTMLElement
    const seqAttr = child.dataset.logSeq
    if (!seqAttr) continue
    const r = child.getBoundingClientRect()
    if (r.bottom > elTop + 1) {
      anchorSeq = Number(seqAttr)
      anchorDeltaPx = r.top - elTop
      return
    }
  }
  anchorSeq = null
  anchorDeltaPx = 0
}

const HUNTER_LOG_TITLES = ['哈基米代码运行中...', '哈基米正在捕猎中...'] as const

function pickRandomHunterLogTitle(): string {
  return HUNTER_LOG_TITLES[Math.floor(Math.random() * HUNTER_LOG_TITLES.length)]
}

const hunterLogTitle = ref<string>(pickRandomHunterLogTitle())

function isNearBottom(el: HTMLElement): boolean {
  return el.scrollHeight - el.scrollTop - el.clientHeight <= STICKY_BOTTOM_THRESHOLD_PX
}

function scrollToBottom(pin = false) {
  if (pin) {
    isPinnedToBottom.value = true
    anchorSeq = null
    anchorDeltaPx = 0
  }
  nextTick(() => {
    const el = consoleEl.value
    if (!el) return
    ignoreProgrammaticScroll = true
    el.scrollTop = el.scrollHeight
    requestAnimationFrame(() => {
      ignoreProgrammaticScroll = false
    })
  })
}

function onLogScroll() {
  const el = consoleEl.value
  if (!el || ignoreProgrammaticScroll) return
  isPinnedToBottom.value = isNearBottom(el)
  if (isPinnedToBottom.value) {
    anchorSeq = null
    anchorDeltaPx = 0
  } else {
    captureViewAnchor()
  }
}

function onLogWheel(ev: WheelEvent) {
  const el = consoleEl.value
  if (!el) return
  if (ev.deltaY < 0 && el.scrollHeight > el.clientHeight + 2) {
    ignoreProgrammaticScroll = false
    isPinnedToBottom.value = false
    captureViewAnchor()
  }
}

function jumpToBottom() {
  scrollToBottom(true)
}

async function copyAllLogs() {
  const lines = props.plugin.logs.map((lg) => `${lg.time} [${lg.level}] ${lg.message}`).join('\n')
  if (!lines) {
    emit('notify', '当前暂无日志可复制')
    return
  }
  try {
    await navigator.clipboard.writeText(lines)
    emit('notify', `已复制 ${props.plugin.logs.length} 条日志`)
  } catch {
    emit('notify', '复制日志失败')
  }
}

watch(
  [
    () => props.plugin.logs.length,
    () => props.plugin.logs[0],
    () => props.plugin.logs[props.plugin.logs.length - 1],
  ],
  () => {
    if (isPinnedToBottom.value) {
      scrollToBottom()
      return
    }
    if (anchorSeq === null) {
      captureViewAnchor()
    }
    const savedSeq = anchorSeq
    const savedDelta = anchorDeltaPx
    if (savedSeq === null) return
    nextTick(() => {
      const el = consoleEl.value
      if (!el || isPinnedToBottom.value) return
      const target = el.querySelector<HTMLElement>(`[data-log-seq="${savedSeq}"]`)
      if (target) {
        const curDelta = target.getBoundingClientRect().top - el.getBoundingClientRect().top
        const diff = curDelta - savedDelta
        if (Math.abs(diff) >= 0.5) {
          ignoreProgrammaticScroll = true
          el.scrollTop = Math.max(0, el.scrollTop + diff)
          requestAnimationFrame(() => {
            ignoreProgrammaticScroll = false
          })
        }
      } else {
        // 锚点行已被挤出 1000 行缓冲上限，保持在当前最旧日志顶部
        ignoreProgrammaticScroll = true
        el.scrollTop = 0
        requestAnimationFrame(() => {
          ignoreProgrammaticScroll = false
          captureViewAnchor()
        })
      }
    })
  },
  { flush: 'pre' },
)

watch(
  () => props.plugin.id,
  () => {
    if (props.plugin.source === 'hunter') {
      hunterLogTitle.value = pickRandomHunterLogTitle()
    }
    scrollToBottom(true)
  },
)

onMounted(() => {
  scrollToBottom(true)
})
</script>

<template>
  <div class="monitor-panel">
    <PluginVerificationBanner
      :plugin="plugin"
      @notify="emit('notify', $event)"
    />

    <!-- 扁平单行四联实时指标条 -->
    <div class="metrics-strip">
      <div class="metric-cell">
        <div class="m-label">{{ plugin.source === 'hunter' ? '捕猎状态 / 入库进度' : '状态 / 进度' }}</div>
        <div class="m-value" :class="{ running: isRunning }">
          <template v-if="isRunning">
            <template v-if="plugin.source === 'hunter'">
              捕猎中 (入库 {{ plugin.status.completed_users }} / {{ plugin.status.users }})
            </template>
            <template v-else>
              抓取中 ({{ plugin.status.completed_users }} / {{ plugin.status.users }})
            </template>
          </template>
          <template v-else>空闲就绪</template>
        </div>
        <div class="m-sub">
          <template v-if="isRunning && plugin.status.active_target">
            {{ plugin.status.active_target }} · 第 {{ plugin.status.active_page || 1 }} 页
          </template>
          <template v-else-if="plugin.source === 'hunter' && plugin.status.active_target">
            {{ plugin.status.active_target }}
          </template>
          <template v-else>等待启动任务</template>
        </div>
      </div>

      <div class="metric-cell">
        <div class="m-label">{{ plugin.source === 'hunter' ? '累计流量消耗' : '下载进度' }}</div>
        <div class="m-value">
          <template v-if="plugin.source === 'hunter'">
            {{ formatBytes(plugin.status.bytes) }} · {{ formatNumber(plugin.status.downloaded) }} 次图片请求
          </template>
          <template v-else>
            {{ formatNumber(plugin.status.downloaded) }} 文件 · {{ formatBytes(plugin.status.bytes) }}
          </template>
        </div>
        <div class="m-sub">
          <template v-if="plugin.source === 'hunter'">
            速率 {{ plugin.status.speed_mb_s || 0 }} MB/s · 待审核 {{ plugin.status.copied }} 张
          </template>
          <template v-else>
            速率 {{ plugin.status.speed_mb_s || 0 }} MB/s · 复用 {{ plugin.status.copied }}
          </template>
        </div>
      </div>

      <div class="metric-cell">
        <div class="m-label">{{ plugin.source === 'hunter' ? '候选预筛与排序池' : '已保存记录' }}</div>
        <div class="m-value">
          <template v-if="plugin.source === 'hunter'">
            预筛 {{ formatNumber(plugin.status.tweets) }} 张
          </template>
          <template v-else>
            {{ formatNumber(plugin.status.db_works_saved || plugin.status.tweets) }}
            {{ plugin.source === 'twitter' ? '推文' : '作品' }} ·
            {{ formatNumber(plugin.status.db_tags_saved || plugin.status.tags) }} 标签
          </template>
        </div>
      </div>

      <div class="metric-cell">
        <div class="m-label">
          {{
            plugin.source === 'twitter' || plugin.source === 'douyin'
              ? '省流与风控'
              : plugin.source === 'hunter'
                ? '筛除与耗时'
                : '去重与异常'
          }}
        </div>
        <div class="m-value">
          <template v-if="plugin.source === 'twitter' || plugin.source === 'douyin'">
            拦截 {{ formatNumber(plugin.status.stubbed_images) }}
            {{ plugin.source === 'douyin' ? '预览媒体' : '预览图' }}
          </template>
          <template v-else-if="plugin.source === 'hunter'">
            筛除 {{ formatNumber(plugin.status.skipped) }} 张 · 失败 {{ plugin.status.failed }}
          </template>
          <template v-else>
            跳过 {{ formatNumber(plugin.status.skipped) }} · 复用 {{ formatNumber(plugin.status.copied) }}
          </template>
        </div>
        <div class="m-sub">
          <template v-if="plugin.source === 'twitter' || plugin.source === 'douyin'">
            失败 {{ plugin.status.failed }}
          </template>
          <template v-else-if="plugin.source === 'hunter'">
            耗时 {{ plugin.status.elapsed || 0 }}s
          </template>
          <template v-else>
            失败 {{ plugin.status.failed }} · 耗时 {{ plugin.status.elapsed || 0 }}s
          </template>
        </div>
      </div>
    </div>

    <!-- 全高实时终端日志 -->
    <div class="log-shell">
      <div class="log-bar">
        <div class="log-bar-left">
          <span class="log-title">{{ plugin.source === 'hunter' ? hunterLogTitle : '实时运行日志' }}</span>
          <span class="log-count">{{ plugin.logs.length }} 条</span>
        </div>
        <div class="log-bar-right">
          <Transition name="log-btn-fade">
            <button
              v-if="!isPinnedToBottom"
              type="button"
              class="log-btn log-btn-bottom"
              @click="jumpToBottom"
            >
              回到底部
            </button>
          </Transition>
          <button type="button" class="log-btn" @click="copyAllLogs">复制日志</button>
        </div>
      </div>

      <div
        ref="consoleEl"
        class="log-body selectable-text"
        @scroll.passive="onLogScroll"
        @wheel.passive="onLogWheel"
      >
        <div v-if="plugin.logs.length === 0" class="log-empty">
          暂无运行日志
        </div>
        <div
          v-for="lg in plugin.logs"
          :key="getLogSeq(lg)"
          :data-log-seq="getLogSeq(lg)"
          class="log-line"
        >
          <span class="log-t">{{ lg.time }}</span>
          <span class="log-lvl" :class="`lvl-${lg.level.toLowerCase()}`">[{{ lg.level }}]</span>
          <span class="log-msg">{{ lg.message }}</span>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.monitor-panel {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
  overflow: hidden;
}

.metrics-strip {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  overflow: hidden;
  flex-shrink: 0;
}

.metric-cell {
  padding: 11px 14px;
  min-width: 0;
  border-right: 1px solid var(--border-subtle);
}
.metric-cell:last-child {
  border-right: none;
}

.m-label {
  font-size: 11.5px;
  color: var(--text-muted);
  margin-bottom: 4px;
}

.m-value {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.m-value.running {
  color: var(--accent);
}

.m-sub {
  margin-top: 3px;
  font-size: 11.5px;
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.m-sub.accent {
  color: var(--text-link);
}

.log-shell {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  overflow: hidden;
}

.log-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 14px;
  border-bottom: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle);
  flex-shrink: 0;
}

.log-bar-left,
.log-bar-right {
  display: flex;
  align-items: center;
  gap: 10px;
}

.log-title {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-primary);
}

.log-count {
  font-size: 11px;
  color: var(--text-muted);
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--bg-surface-subtle);
}

.log-btn {
  height: 25px;
  padding: 0 10px;
  border-radius: 5px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-secondary);
  font-size: 11.5px;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease;
}
.log-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.log-btn-bottom {
  color: var(--accent);
  border-color: color-mix(in srgb, var(--accent) 36%, var(--border-subtle));
}
.log-btn-bottom:hover {
  color: var(--accent);
}
.log-btn-fade-enter-active,
.log-btn-fade-leave-active {
  transition: opacity 0.16s ease, transform 0.16s ease;
}
.log-btn-fade-enter-from,
.log-btn-fade-leave-to {
  opacity: 0;
  transform: translateY(-2px);
}

.log-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 10px 14px;
  background: var(--bg-shell);
  font-family: Consolas, 'Cascadia Mono', 'Microsoft YaHei UI', monospace;
  font-size: 12px;
  line-height: 1.55;
}

.log-empty {
  color: var(--text-muted);
  padding: 16px 4px;
}

.log-line {
  display: flex;
  gap: 8px;
  word-break: break-all;
}

.log-t {
  color: var(--text-muted);
  flex-shrink: 0;
}

.log-lvl {
  flex-shrink: 0;
  font-weight: 600;
}
.lvl-info {
  color: var(--accent);
}
.lvl-warn,
.lvl-warning {
  color: var(--status-warning);
}
.lvl-error {
  color: var(--status-danger);
}
.lvl-success {
  color: var(--status-success);
}

.log-msg {
  color: var(--text-primary);
}

@media (max-width: 960px) {
  .metrics-strip {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .metric-cell:nth-child(2) {
    border-right: none;
  }
  .metric-cell:nth-child(1),
  .metric-cell:nth-child(2) {
    border-bottom: 1px solid var(--border-subtle);
  }
}
</style>
