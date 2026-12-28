<script setup lang="ts">
import { Alignment, Fit, Layout, Rive, RuntimeLoader } from '@rive-app/canvas'
import riveWasmUrl from '@rive-app/canvas/rive.wasm?url'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ICONS } from '../icons'

RuntimeLoader.setWasmUrl(riveWasmUrl)

const props = defineProps<{
  mascotState: string
  sessionStatus: string
  progressText?: string
  collapsed?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:collapsed', val: boolean): void
}>()

const STATE_META: Record<string, { label: string; dot: string; idx: number }> = {
  waiting: { label: '待命中', dot: 'var(--accent)', idx: 0 },
  starting: { label: '准备出发', dot: 'var(--accent)', idx: 1 },
  hunting: { label: '正在捕猎', dot: 'var(--status-success)', idx: 2 },
  paused: { label: '已暂停', dot: 'var(--text-muted)', idx: 3 },
  aborted: { label: '已中止', dot: 'var(--text-muted)', idx: 4 },
  caught: { label: '抓到猎物', dot: 'var(--status-info)', idx: 5 },
  finished: { label: '本轮完成', dot: 'var(--accent)', idx: 6 },
  chewing_gum: { label: '嚼口香糖摸鱼', dot: 'var(--status-info)', idx: 7 },
}

const canvasRef = ref<HTMLCanvasElement | null>(null)
const hasAsset = ref(false)
const assetChecked = ref(false)
let riveInstance: Rive | null = null

const currentMeta = computed(
  () => STATE_META[props.mascotState] || STATE_META.waiting,
)

function syncRiveInputs() {
  if (!riveInstance) return
  try {
    const inputs = riveInstance.stateMachineInputs('HuntMascotSM') || []
    for (const inp of inputs) {
      if (inp.name === 'state' || inp.name === 'stateIndex') {
        inp.value = currentMeta.value.idx
      } else if (inp.name === props.mascotState && typeof inp.fire === 'function') {
        inp.fire()
      }
    }
  } catch {}
}

function updatePlayback() {
  if (!riveInstance) return
  try {
    if (props.collapsed || document.hidden) {
      riveInstance.pause()
    } else {
      riveInstance.play()
    }
  } catch {}
}

function onVisibilityChange() {
  updatePlayback()
}

async function initRive() {
  try {
    const res = await fetch('/api/plugins/hunter/mascot-asset', { method: 'HEAD' })
    hasAsset.value = res.ok
  } catch {
    hasAsset.value = false
  } finally {
    assetChecked.value = true
  }

  if (!hasAsset.value || !canvasRef.value) return
  try {
    riveInstance = new Rive({
      src: '/api/plugins/hunter/mascot-asset',
      canvas: canvasRef.value,
      stateMachines: 'HuntMascotSM',
      autoplay: !props.collapsed && !document.hidden,
      layout: new Layout({ fit: Fit.Contain, alignment: Alignment.Center }),
      onLoad: () => {
        riveInstance?.resizeDrawingSurfaceToCanvas()
        syncRiveInputs()
        updatePlayback()
      },
      onLoadError: () => {
        hasAsset.value = false
        riveInstance?.cleanup()
        riveInstance = null
      },
    })
  } catch {
    hasAsset.value = false
  }
}

watch(() => props.mascotState, () => {
  syncRiveInputs()
})

watch(() => props.collapsed, () => {
  updatePlayback()
})

onMounted(() => {
  document.addEventListener('visibilitychange', onVisibilityChange)
  initRive()
})

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', onVisibilityChange)
  if (riveInstance) {
    try {
      riveInstance.cleanup()
    } catch {}
    riveInstance = null
  }
})
</script>

<template>
  <div
    class="stage-card"
    :class="{ collapsed }"
    :style="{ '--stage-dot': currentMeta.dot }"
  >
    <div class="stage-bar">
      <div class="stage-state-pill">
        <span class="stage-dot"></span>
        <span class="stage-ico" v-html="ICONS.paw"></span>
        <span class="stage-label">哈基米 · {{ currentMeta.label }}</span>
      </div>
      <span v-if="progressText" class="stage-progress">{{ progressText }}</span>
      <button
        type="button"
        class="stage-toggle"
        :data-tip="collapsed ? '展开舞台' : '折叠为紧凑条'"
        @click="emit('update:collapsed', !collapsed)"
      >
        {{ collapsed ? '展开舞台 ⌄' : '收起 ⌃' }}
      </button>
    </div>

    <div v-show="!collapsed" class="stage-body">
      <canvas
        v-show="hasAsset"
        ref="canvasRef"
        class="rive-canvas"
        width="320"
        height="168"
      ></canvas>

      <div v-if="assetChecked && !hasAsset" class="stage-fallback">
        <div class="fallback-avatar" v-html="ICONS.paw"></div>
        <div
          class="fallback-meta"
          data-tip="未安装动态立绘资源，当前以简洁模式显示状态"
        >
          <div class="fallback-title">哈基米舞台 · {{ currentMeta.label }}</div>
          <div class="fallback-hint">简洁状态显示</div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.stage-card {
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  overflow: hidden;
  flex-shrink: 0;
  transition: border-color 0.2s ease;
}
.stage-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border-subtle);
}
.stage-card.collapsed .stage-bar {
  border-bottom: none;
}
.stage-state-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-primary);
}
.stage-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--stage-dot, var(--text-link));
  box-shadow: 0 0 6px color-mix(in srgb, var(--stage-dot, var(--text-link)) 60%, transparent);
}
.stage-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--text-secondary);
}
.stage-progress {
  font-size: 11.5px;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  flex: 1;
}
.stage-toggle {
  margin-left: auto;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  color: var(--text-secondary);
  border-radius: 6px;
  padding: 2px 8px;
  font-size: 11.5px;
  cursor: pointer;
}
.stage-toggle:hover {
  background: var(--bg-active);
  color: var(--text-primary);
}
.stage-body {
  height: 152px;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 8px 12px;
}
.rive-canvas {
  width: 100%;
  height: 100%;
  display: block;
}
.stage-fallback {
  display: flex;
  align-items: center;
  gap: 14px;
  width: 100%;
  padding: 12px 14px;
  border-radius: 8px;
  background: var(--bg-card);
  border: 1px solid var(--border-subtle);
}
.fallback-avatar {
  width: 48px;
  height: 48px;
  border-radius: 12px;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  color: var(--text-link);
  background: var(--accent-soft);
  border: 1px solid var(--accent-border);
}
.fallback-avatar :deep(svg) {
  width: 24px;
  height: 24px;
}
.fallback-meta {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.fallback-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
}
.fallback-hint {
  font-size: 11.5px;
  color: var(--text-muted);
  line-height: 1.45;
}
</style>
