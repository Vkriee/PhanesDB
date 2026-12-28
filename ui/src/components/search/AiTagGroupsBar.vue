<!-- @role: AI 自然语言搜图命中 OR 条件组胶囊可视化与单组剔除栏 -->
<script setup lang="ts">
import { computed } from 'vue'
import type { AiSearchMeta } from '../../composables/useAiTagSearch'
import { ICONS } from '../../icons'
import type { NlTagDisplayItem, NlTagGroup } from '../../types'

const props = defineProps<{
  groups: NlTagGroup[]
  meta?: AiSearchMeta | null
}>()

const emit = defineEmits<{
  (e: 'removeGroup', index: number): void
}>()

const summaryTip = computed(() => {
  const parts = [`AI 命中 ${props.groups.length} 组条件（组间 AND，组内 OR）`]
  if (props.meta?.model) parts.push(props.meta.model)
  if (props.meta?.elapsedMs) parts.push(`${props.meta.elapsedMs} ms`)
  if (props.meta && props.meta.droppedCount > 0) {
    parts.push(`已过滤 ${props.meta.droppedCount} 个词库外标签`)
  }
  return parts.join(' · ')
})

function getDisplayTags(group: NlTagGroup): NlTagDisplayItem[] {
  if (Array.isArray(group.display_tags) && group.display_tags.length > 0) {
    return group.display_tags
  }
  return (group.tags || []).map((name) => ({ name, zh: '', count: 0 }))
}

function formatTagTip(tag: NlTagDisplayItem): string {
  const segs: string[] = [tag.name]
  if (tag.zh) segs.push(tag.zh)
  if (tag.count > 0) segs.push(`${tag.count} 作品`)
  return segs.join(' · ')
}
</script>

<template>
  <div v-if="groups.length > 0" class="ai-groups-bar" role="region" aria-label="AI 检索条件组">
    <span class="ai-bar-badge" :data-tip="summaryTip" v-html="ICONS.sparkle"></span>

    <TransitionGroup name="ai-pill" tag="div" class="ai-groups-list">
      <div
        v-for="(grp, gIdx) in groups"
        :key="grp.expr || grp.tags.join('|')"
        class="ai-group-pill"
        :class="{ 'is-or-group': grp.tags.length > 1 }"
      >
        <div class="ai-group-tokens">
          <template v-for="(tag, tIdx) in getDisplayTags(grp)" :key="tag.name">
            <span v-if="tIdx > 0" class="ai-or-sep">OR</span>
            <span class="ai-tag-token" :data-tip="formatTagTip(tag)">{{ tag.name }}</span>
          </template>
        </div>

        <button
          type="button"
          class="ai-group-remove"
          data-tip="剔除此条件组并立即重查"
          @click="emit('removeGroup', gIdx)"
          v-html="ICONS.clear"
        ></button>
      </div>
    </TransitionGroup>
  </div>
</template>

<style scoped>
.ai-groups-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0 0 10px 0;
  padding: 6px 10px;
  border-radius: 7px;
  background: color-mix(in srgb, var(--bg-surface) 74%, transparent);
  border: 1px solid var(--border-subtle);
  flex-shrink: 0;
}

.ai-bar-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  border-radius: 5px;
  color: var(--accent);
  background: color-mix(in srgb, var(--accent) 14%, transparent);
  flex-shrink: 0;
}

.ai-bar-badge :deep(svg) {
  width: 13px;
  height: 13px;
}

.ai-groups-list {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  min-width: 0;
  flex: 1;
}

.ai-group-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  max-width: 100%;
  padding: 2px 4px 2px 8px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--accent) 10%, var(--bg-elevated));
  border: 1px solid color-mix(in srgb, var(--accent) 28%, var(--border-subtle));
  color: var(--text-primary);
  font-size: 12px;
  line-height: 1.35;
  transition: background 0.14s ease, border-color 0.14s ease, transform 0.14s ease, opacity 0.14s ease;
}

.ai-group-pill:hover {
  border-color: color-mix(in srgb, var(--accent) 55%, var(--border-subtle));
  background: color-mix(in srgb, var(--accent) 15%, var(--bg-elevated));
}

.ai-group-tokens {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  min-width: 0;
}

.ai-tag-token {
  color: var(--text-primary);
  font-weight: 500;
  white-space: nowrap;
}

.ai-or-sep {
  font-size: 9.5px;
  font-weight: 700;
  letter-spacing: 0.3px;
  color: var(--accent);
  background: color-mix(in srgb, var(--accent) 16%, transparent);
  padding: 0 4px;
  border-radius: 3px;
  line-height: 1.4;
  user-select: none;
}

.ai-group-remove {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  border: none;
  background: transparent;
  color: var(--text-muted);
  cursor: pointer;
  flex-shrink: 0;
  transition: background 0.14s ease, color 0.14s ease;
}

.ai-group-remove :deep(svg) {
  width: 10px;
  height: 10px;
}

.ai-group-remove:hover {
  color: var(--text-primary);
  background: color-mix(in srgb, var(--text-primary) 12%, transparent);
}

.ai-pill-enter-active,
.ai-pill-leave-active {
  transition: opacity 0.16s ease, transform 0.16s ease;
}

.ai-pill-enter-from,
.ai-pill-leave-to {
  opacity: 0;
  transform: scale(0.92);
}
</style>
