<script setup lang="ts">
import { computed } from 'vue'
import { useHunterDragReview, type DropZoneType } from '../../composables/useHunterDragReview'
import { ICONS } from '../../icons'
import type { HuntCandidateItem } from '../../types'
import HunterFilmstrip from './HunterFilmstrip.vue'
import HunterHeroStage from './HunterHeroStage.vue'

const props = defineProps<{
  sessionId: string
  loading: boolean
  decisionFilter: 'pending' | 'all' | 'accepted'
  pendingCount: number
  acceptedCount: number
  filteredCandidates: HuntCandidateItem[]
  safeActiveIndex: number
  activeCandidate: HuntCandidateItem | null
  busyCandidateIds: Set<number>
  batchBusy: boolean
  modalOpen: boolean
}>()

const emit = defineEmits<{
  (e: 'update:decisionFilter', val: 'pending' | 'all' | 'accepted'): void
  (e: 'executeZone', zone: DropZoneType, cand?: HuntCandidateItem | null): void
  (e: 'stepCandidate', delta: number): void
  (e: 'selectById', id: number): void
  (e: 'batchAcceptAll'): void
  (e: 'requestBatchReject'): void
}>()

const drag = useHunterDragReview({
  activeCandidate: computed(() => props.activeCandidate),
  modalOpen: computed(() => props.modalOpen),
  onExecuteZone: (z, c) => emit('executeZone', z, c),
  onStepCandidate: (d) => emit('stepCandidate', d),
})

defineExpose({ resetHeroZoom: drag.resetHeroZoom })
</script>

<template>
  <div class="review-workbench">
    <div class="drop-zones-row" :class="{ 'drag-active': drag.isDraggingHero.value }">
      <button
        :ref="(el) => drag.setDropZoneEl('favorite', el)"
        type="button"
        class="drop-zone zone-favorite"
        :class="{ over: drag.dragOverZone.value === 'favorite' }"
        :disabled="!activeCandidate || activeCandidate.decision !== 'pending' || busyCandidateIds.has(activeCandidate.id)"
        data-tip="拖入或按 D 键收藏并入库"
        @click="emit('executeZone', 'favorite')"
      >
        <span class="dz-ico" v-html="ICONS.star"></span>
        <span class="dz-name">收藏</span>
        <span class="dz-hint">D</span>
      </button>

      <button
        :ref="(el) => drag.setDropZoneEl('accept', el)"
        type="button"
        class="drop-zone zone-accept"
        :class="{ over: drag.dragOverZone.value === 'accept' }"
        :disabled="!activeCandidate || activeCandidate.decision !== 'pending' || busyCandidateIds.has(activeCandidate.id)"
        data-tip="拖入或按 F 键入库"
        @click="emit('executeZone', 'accept')"
      >
        <span class="dz-ico" v-html="ICONS.check"></span>
        <span class="dz-name">入库</span>
        <span class="dz-hint">F</span>
      </button>

      <button
        :ref="(el) => drag.setDropZoneEl('reject', el)"
        type="button"
        class="drop-zone zone-reject"
        :class="{ over: drag.dragOverZone.value === 'reject' }"
        :disabled="!activeCandidate || busyCandidateIds.has(activeCandidate.id)"
        data-tip="拖入或按 J 键丢弃"
        @click="emit('executeZone', 'reject')"
      >
        <span class="dz-ico" v-html="ICONS.clear"></span>
        <span class="dz-name">丢弃</span>
        <span class="dz-hint">J</span>
      </button>
    </div>

    <div class="workbench-subbar">
      <div class="filter-tabs">
        <button
          type="button"
          class="ftab"
          :class="{ active: decisionFilter === 'pending' }"
          @click="emit('update:decisionFilter', 'pending')"
        >
          待审核 ({{ pendingCount }})
        </button>
        <button
          type="button"
          class="ftab"
          :class="{ active: decisionFilter === 'all' }"
          @click="emit('update:decisionFilter', 'all')"
        >
          全部 ({{ pendingCount + acceptedCount }})
        </button>
        <button
          type="button"
          class="ftab"
          :class="{ active: decisionFilter === 'accepted' }"
          @click="emit('update:decisionFilter', 'accepted')"
        >
          已入库 ({{ acceptedCount }})
        </button>
      </div>
      <div class="subbar-right">
        <template v-if="pendingCount > 0">
          <button type="button" class="mini-btn accent" :disabled="batchBusy" @click="emit('batchAcceptAll')">
            全部入库
          </button>
          <button type="button" class="mini-btn" :disabled="batchBusy" @click="emit('requestBatchReject')">
            全部丢弃
          </button>
        </template>
        <span v-if="filteredCandidates.length > 0" class="idx-counter">
          {{ safeActiveIndex + 1 }} / {{ filteredCandidates.length }}
        </span>
      </div>
    </div>

    <HunterHeroStage
      :session-id="sessionId"
      :loading="loading"
      :decision-filter="decisionFilter"
      :accepted-count="acceptedCount"
      :total-filtered="filteredCandidates.length"
      :active-candidate="activeCandidate"
      :hero-zoom="drag.heroZoom.value"
      :hero-pan="drag.heroPan.value"
      :is-dragging-hero="drag.isDraggingHero.value"
      :is-panning-hero="drag.isPanningHero.value"
      @step="emit('stepCandidate', $event)"
      @pointer-down="drag.onHeroPointerDown"
      @dbl-click="drag.toggleHeroZoomAt"
      @wheel="drag.onHeroWheel"
    />

    <HunterFilmstrip
      :session-id="sessionId"
      :items="filteredCandidates"
      :active-index="safeActiveIndex"
      :active-candidate="activeCandidate"
      @select="emit('selectById', $event)"
      @toggle-zoom="drag.toggleHeroZoomAt()"
    />

    <Teleport to="body">
      <div
        v-if="drag.isDraggingHero.value"
        class="hunter-drag-pill"
        :class="drag.dragOverZone.value ? `zone-${drag.dragOverZone.value}` : ''"
        :style="{
          transform: `translate3d(${drag.dragPillPos.value.x + 14}px, ${drag.dragPillPos.value.y - 18}px, 0)`,
        }"
      >
        <span class="drag-pill-ico" v-html="drag.dragPillIcon.value"></span>
        <span>{{ drag.dragPillLabel.value }}</span>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.review-workbench {
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  overflow: hidden;
}
.drop-zones-row {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  flex-shrink: 0;
}
.drop-zone {
  height: 50px;
  border-radius: 9px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle);
  color: var(--text-primary);
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  cursor: pointer;
  transition: transform 0.14s ease, border-color 0.14s ease, background 0.14s ease, box-shadow 0.14s ease;
}
.drop-zone:disabled { opacity: 0.42; cursor: not-allowed; }
.drop-zones-row.drag-active .drop-zone:not(:disabled) {
  border-style: dashed;
  border-color: var(--accent-border);
  background: var(--accent-soft);
}
.drop-zone:hover:not(:disabled),
.drop-zone.over:not(:disabled) { transform: translateY(-2px); }
.drop-zone.over:not(:disabled) { transform: translateY(-2px) scale(1.02); }
.zone-favorite:hover:not(:disabled),
.zone-favorite.over:not(:disabled) {
  border-color: var(--accent);
  background: var(--accent-hover);
  box-shadow: 0 4px 16px color-mix(in srgb, var(--accent) 18%, transparent);
}
.zone-accept:hover:not(:disabled),
.zone-accept.over:not(:disabled) {
  border-color: var(--status-success-border);
  background: var(--status-success-bg);
  box-shadow: 0 4px 16px color-mix(in srgb, var(--status-success) 16%, transparent);
}
.zone-reject:hover:not(:disabled),
.zone-reject.over:not(:disabled) {
  border-color: var(--border-control);
  background: var(--bg-hover);
}
.dz-ico {
  width: 15px;
  height: 15px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.dz-ico :deep(svg) { width: 15px; height: 15px; }
.zone-favorite .dz-ico { color: var(--accent); }
.zone-accept .dz-ico { color: var(--status-success); }
.dz-name { font-size: 13px; font-weight: 600; }
.dz-hint { font-size: 10.5px; color: var(--text-muted); }

.workbench-subbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-shrink: 0;
}
.filter-tabs { display: flex; align-items: center; gap: 6px; }
.ftab {
  height: 24px;
  padding: 0 10px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: transparent;
  color: var(--text-secondary);
  font-size: 11.5px;
  cursor: pointer;
}
.ftab.active {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
  font-weight: 600;
}
.subbar-right { display: flex; align-items: center; gap: 8px; }
.mini-btn {
  height: 24px;
  padding: 0 9px;
  border-radius: 6px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle);
  color: var(--text-secondary);
  font-size: 11.5px;
  cursor: pointer;
}
.mini-btn:hover:not(:disabled) { color: var(--text-primary); background: var(--bg-hover); }
.mini-btn.accent {
  border-color: var(--accent-border);
  color: var(--accent);
  background: var(--accent-soft);
}
.idx-counter { font-size: 11.5px; color: var(--text-muted); font-variant-numeric: tabular-nums; }

.hunter-drag-pill {
  position: fixed;
  top: 0;
  left: 0;
  z-index: 9999;
  pointer-events: none;
  will-change: transform;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px;
  border-radius: 999px;
  border: 1px solid var(--dialog-border);
  background: var(--dialog-card-bg);
  color: var(--text-primary);
  font-size: 12px;
  font-weight: 600;
  box-shadow: var(--shadow-menu);
}
.hunter-drag-pill.zone-favorite { border-color: var(--accent); color: var(--accent); }
.hunter-drag-pill.zone-accept { border-color: var(--status-success); color: var(--status-success); }
.drag-pill-ico {
  width: 14px;
  height: 14px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.drag-pill-ico :deep(svg) { width: 14px; height: 14px; }
</style>
