<script setup lang="ts">
import { getCandidateImageUrl, handleCandidateImgError } from '../../composables/useHunterSessionActions'
import { ICONS } from '../../icons'
import type { HuntCandidateItem } from '../../types'

defineProps<{
  sessionId: string
  loading: boolean
  decisionFilter: 'pending' | 'all' | 'accepted'
  acceptedCount: number
  totalFiltered: number
  activeCandidate: HuntCandidateItem | null
  heroZoom: number
  heroPan: { x: number; y: number }
  isDraggingHero: boolean
  isPanningHero: boolean
}>()

const emit = defineEmits<{
  (e: 'step', delta: number): void
  (e: 'pointerDown', ev: PointerEvent): void
  (e: 'dblClick', ev: MouseEvent): void
  (e: 'wheel', ev: WheelEvent): void
}>()
</script>

<template>
  <div class="hero-stage">
    <div v-if="loading" class="hero-empty">
      <div class="hero-skeleton"></div>
      <div class="empty-sub">正在加载候选作品...</div>
    </div>

    <div v-else-if="!activeCandidate" class="hero-empty">
      <div class="empty-ico" v-html="ICONS.target"></div>
      <div class="empty-title">
        {{ decisionFilter === 'pending' && acceptedCount > 0 ? '待审候选已全部处理完' : '暂无候选作品' }}
      </div>
      <div class="empty-sub">配置标签后点击「老吴？内个！」开始抓取</div>
    </div>

    <template v-else>
      <button
        v-if="totalFiltered > 1"
        type="button"
        class="hero-nav-btn prev"
        data-tip="上一张 (←)"
        @click="emit('step', -1)"
      >
        ‹
      </button>

      <div
        class="hero-card"
        :class="{ dragging: isDraggingHero, zoomed: heroZoom > 1, panning: isPanningHero }"
        data-tip="按住拖向上方「收藏 / 入库 / 丢弃」槽位（快捷键 D/F/J），或双击直接放大"
        @pointerdown="emit('pointerDown', $event)"
        @dblclick="emit('dblClick', $event)"
        @wheel="emit('wheel', $event)"
      >
        <img
          :src="getCandidateImageUrl(sessionId, activeCandidate)"
          :alt="activeCandidate.title"
          class="hero-img"
          :class="{ zoomed: heroZoom > 1, panning: isPanningHero }"
          :style="
            heroZoom > 1
              ? { transform: `translate3d(${heroPan.x}px, ${heroPan.y}px, 0) scale(${heroZoom})` }
              : undefined
          "
          draggable="false"
          @error="handleCandidateImgError($event, activeCandidate)"
        />
        <span v-if="activeCandidate.decision === 'accepted'" class="hero-accepted-tag">已入库</span>
        <div v-if="heroZoom > 1" class="hero-drag-tip">{{ Math.round(heroZoom * 100) }}%</div>
        <div class="hero-info-strip">
          <div class="info-badges">
            <span class="site-tag">{{ activeCandidate.source_site.toUpperCase() }}</span>
            <span class="meta-pill">{{ activeCandidate.width }}×{{ activeCandidate.height }}</span>
            <span v-if="activeCandidate.vlm_reason" class="meta-pill">{{ activeCandidate.vlm_reason }}</span>
            <span v-else class="meta-pill">热度 {{ Math.round(activeCandidate.taste_score || 0) }}</span>
          </div>
        </div>
      </div>

      <button
        v-if="totalFiltered > 1"
        type="button"
        class="hero-nav-btn next"
        data-tip="下一张 (→)"
        @click="emit('step', 1)"
      >
        ›
      </button>
    </template>
  </div>
</template>

<style scoped>
.hero-stage {
  flex: 1;
  min-height: 0;
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 10px;
  background: var(--detail-viewport-bg);
  border: 1px solid var(--border-subtle);
  overflow: hidden;
}
.hero-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  padding: 24px;
  gap: 10px;
  max-width: 420px;
}
.hero-skeleton {
  width: 240px;
  height: 180px;
  border-radius: 10px;
  background: linear-gradient(90deg, var(--skeleton-base) 25%, var(--skeleton-highlight) 50%, var(--skeleton-base) 75%);
  background-size: 200% 100%;
  animation: shimmer 1.3s infinite linear;
}
@keyframes shimmer {
  0% { background-position: 200% 0; }
  100% { background-position: -200% 0; }
}
.empty-ico {
  width: 32px;
  height: 32px;
  color: var(--accent);
  opacity: 0.75;
}
.empty-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}
.empty-sub {
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-muted);
}

.hero-card {
  position: relative;
  width: 100%;
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: grab;
  user-select: none;
  padding: 12px 48px 54px;
}
.hero-card:active,
.hero-card.dragging,
.hero-card.panning { cursor: grabbing; }
.hero-card.zoomed { cursor: grab; }
.hero-img {
  max-width: 100%;
  max-height: 100%;
  object-fit: contain;
  border-radius: 8px;
  box-shadow: var(--shadow-card);
  pointer-events: none;
  transition: transform 0.16s ease;
  will-change: transform;
}
.hero-img.panning { transition: none; }
.hero-accepted-tag {
  position: absolute;
  top: 12px;
  left: 14px;
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  color: var(--status-success);
  background: var(--media-scrim-strong);
  border: 1px solid var(--status-success-border);
}
.hero-drag-tip {
  position: absolute;
  top: 12px;
  right: 14px;
  font-size: 11px;
  color: var(--media-fg);
  background: var(--media-scrim);
  border: 1px solid var(--media-track);
  padding: 3px 9px;
  border-radius: 999px;
  pointer-events: none;
}
.hero-info-strip {
  position: absolute;
  left: 12px;
  right: 12px;
  bottom: 8px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 6px 10px;
  border-radius: 8px;
  background: var(--surface-transparent);
  border: none;
}
.info-badges {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.site-tag {
  font-size: 10.5px;
  font-weight: 700;
  padding: 2px 6px;
  border-radius: 5px;
  color: var(--accent);
  background: var(--accent-soft);
}
.meta-pill { font-size: 11px; color: var(--text-secondary); }

.hero-nav-btn {
  position: absolute;
  top: 50%;
  transform: translateY(-50%);
  z-index: 3;
  width: 34px;
  height: 52px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--detail-float-bg);
  color: var(--text-primary);
  font-size: 22px;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
}
.hero-nav-btn:hover {
  background: var(--accent-hover);
  border-color: var(--accent-border);
}
.hero-nav-btn.prev { left: 8px; }
.hero-nav-btn.next { right: 8px; }
</style>
