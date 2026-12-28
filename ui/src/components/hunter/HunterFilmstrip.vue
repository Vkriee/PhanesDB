<script setup lang="ts">
import { computed, ref } from 'vue'
import { getCandidateImageUrl, handleCandidateImgError } from '../../composables/useHunterSessionActions'
import { ICONS } from '../../icons'
import type { HuntCandidateItem } from '../../types'

const props = defineProps<{
  sessionId: string
  items: HuntCandidateItem[]
  activeIndex: number
  activeCandidate: HuntCandidateItem | null
}>()

const emit = defineEmits<{
  (e: 'select', id: number): void
  (e: 'toggleZoom'): void
}>()

const filmstripRef = ref<HTMLElement | null>(null)

const leftThumbs = computed(() => props.items.slice(0, props.activeIndex))
const rightThumbs = computed(() => props.items.slice(props.activeIndex + 1))

function onFilmstripWheel(ev: WheelEvent) {
  if (!filmstripRef.value) return
  if (Math.abs(ev.deltaY) > Math.abs(ev.deltaX)) {
    ev.preventDefault()
    filmstripRef.value.scrollLeft += ev.deltaY
  }
}
</script>

<template>
  <div v-if="items.length > 0" ref="filmstripRef" class="filmstrip-bar" @wheel="onFilmstripWheel">
    <div class="filmstrip-side left">
      <button
        v-for="c in leftThumbs"
        :key="'l-' + c.id"
        type="button"
        class="thumb-tile"
        :class="{ accepted: c.decision === 'accepted' }"
        @click="emit('select', c.id)"
      >
        <img
          :src="getCandidateImageUrl(sessionId, c)"
          :alt="c.title"
          loading="lazy"
          @error="handleCandidateImgError($event, c)"
        />
        <span v-if="c.decision === 'accepted'" class="thumb-dot" v-html="ICONS.check"></span>
      </button>
    </div>

    <button
      v-if="activeCandidate"
      type="button"
      class="thumb-tile active"
      @click="emit('toggleZoom')"
    >
      <img
        :src="getCandidateImageUrl(sessionId, activeCandidate)"
        :alt="activeCandidate.title"
        @error="handleCandidateImgError($event, activeCandidate)"
      />
    </button>

    <div class="filmstrip-side right">
      <button
        v-for="c in rightThumbs"
        :key="'r-' + c.id"
        type="button"
        class="thumb-tile"
        :class="{ accepted: c.decision === 'accepted' }"
        @click="emit('select', c.id)"
      >
        <img
          :src="getCandidateImageUrl(sessionId, c)"
          :alt="c.title"
          loading="lazy"
          @error="handleCandidateImgError($event, c)"
        />
        <span v-if="c.decision === 'accepted'" class="thumb-dot" v-html="ICONS.check"></span>
      </button>
    </div>
  </div>
</template>

<style scoped>
.filmstrip-bar {
  height: 74px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  overflow-x: auto;
  padding: 4px 6px;
  border-radius: 9px;
  background: var(--bg-surface-subtle);
  border: 1px solid var(--border-subtle);
}
.filmstrip-side {
  display: flex;
  align-items: center;
  gap: 6px;
}
.thumb-tile {
  position: relative;
  width: 58px;
  height: 58px;
  flex-shrink: 0;
  padding: 0;
  border-radius: 7px;
  overflow: hidden;
  border: 2px solid transparent;
  background: var(--bg-card);
  cursor: pointer;
  opacity: 0.72;
  transition: opacity 0.12s ease, border-color 0.12s ease, transform 0.12s ease;
}
.thumb-tile:hover {
  opacity: 1;
  transform: translateY(-1px);
}
.thumb-tile.active {
  opacity: 1;
  width: 64px;
  height: 64px;
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--accent-hover);
}
.thumb-tile img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.thumb-dot {
  position: absolute;
  right: 3px;
  bottom: 3px;
  width: 15px;
  height: 15px;
  border-radius: 50%;
  background: var(--media-scrim-strong);
  color: var(--status-success);
  display: flex;
  align-items: center;
  justify-content: center;
}
.thumb-dot :deep(svg) {
  width: 10px;
  height: 10px;
}
</style>
