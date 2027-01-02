<!-- @role: 长视频多P横向分集切换栏（透明极简胶囊，按 media_index 稀疏对齐并自动滚至当前分P） -->
<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { resolveVideoPartItems } from '../../../composables/detail/longVideoFormatters'
import type { WorkDetail } from '../../../types'

const props = defineProps<{
  detail: WorkDetail
  mediaPageIdx: number
}>()

const emit = defineEmits<{
  (e: 'select', mediaPageIdx: number): void
}>()

const trackEl = ref<HTMLElement | null>(null)
const parts = computed(() => resolveVideoPartItems(props.detail.media_files || [], props.detail.extra_metadata))

async function scrollActiveIntoView(smooth: boolean) {
  await nextTick()
  const track = trackEl.value
  if (!track) return
  const active = track.querySelector<HTMLElement>('[data-part-active="true"]')
  if (active && typeof active.scrollIntoView === 'function') {
    active.scrollIntoView({ behavior: smooth ? 'smooth' : 'auto', block: 'nearest', inline: 'nearest' })
  }
}

onMounted(() => {
  void scrollActiveIntoView(false)
})

watch(
  [() => props.detail.id, () => props.detail.source],
  () => {
    void scrollActiveIntoView(false)
  },
)

watch(
  () => props.mediaPageIdx,
  () => {
    void scrollActiveIntoView(true)
  },
)
</script>

<template>
  <div v-if="parts.length > 1" class="parts-bar" role="tablist" aria-label="视频分P列表">
    <span class="parts-heading">分P ({{ parts.length }})</span>
    <div ref="trackEl" class="parts-track">
      <button v-for="part in parts" :key="`${detail.source}:${detail.id}:${part.mediaIndex}`"
        type="button" role="tab" class="part-chip"
        :class="{ active: part.arrayIndex === mediaPageIdx }"
        :aria-selected="part.arrayIndex === mediaPageIdx"
        :data-part-active="part.arrayIndex === mediaPageIdx ? 'true' : undefined"
        :data-tip="part.title !== part.label ? `${part.label} ${part.title}` : part.label"
        @click="emit('select', part.arrayIndex)">
        <span class="part-page">{{ part.label }}</span>
        <span v-if="part.title !== part.label" class="part-title">{{ part.title }}</span>
        <span v-if="part.durationText" class="part-dur">{{ part.durationText }}</span>
      </button>
    </div>
  </div>
</template>

<style scoped>
.parts-bar { display: flex; align-items: center; gap: 10px; min-width: 0; padding: 2px 0 6px;
  background: var(--surface-transparent); border-bottom: 1px solid var(--border-subtle); }
.parts-heading { flex-shrink: 0; font-size: 12.5px; font-weight: 600; color: var(--text-muted); letter-spacing: 0.02em;
  user-select: none; }
.parts-track { flex: 1; min-width: 0; display: flex; align-items: center; gap: 8px; overflow-x: auto; overflow-y: hidden;
  padding: 2px 0 6px; scrollbar-width: thin; scrollbar-color: var(--scrollbar-thumb) transparent; }
.parts-track::-webkit-scrollbar { height: 4px; }
.parts-track::-webkit-scrollbar-thumb { background: var(--scrollbar-thumb); border-radius: 4px; }
.part-chip { flex-shrink: 0; max-width: 280px; height: 30px; padding: 0 11px; border-radius: 999px;
  border: 1px solid var(--border-subtle); background: var(--surface-transparent); color: var(--text-secondary);
  display: inline-flex; align-items: center; gap: 6px; font-size: 13px; cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease; }
.part-chip:hover { background: var(--bg-hover); color: var(--text-primary); }
.part-chip.active { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); }
.part-page { flex-shrink: 0; font-weight: 600; }
.part-title { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.part-dur { flex-shrink: 0; font-size: 11.5px; color: var(--text-muted); font-variant-numeric: tabular-nums; }
.part-chip.active .part-dur { color: var(--accent); opacity: 0.82; }
</style>
