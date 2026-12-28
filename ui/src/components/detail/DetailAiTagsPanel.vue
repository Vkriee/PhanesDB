<!-- @role: 详情页 AI 标签折叠面板与 EHentai 分类双语表组件 -->
<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useAiTagPreferences } from '../../composables/useAiTagPreferences'
import type { AiTagLanguage, MediaFileItem, WorkDetail } from '../../types'
import {
  groupAiTagsByCategory,
  resolveActiveAiTagsWithScope,
  type ActiveAiTagsScope,
} from '../../utils/aiTagFormat'
import { getPluginManifest } from '../../utils/pluginRegistry'

const props = defineProps<{
  detail: WorkDetail
  currentMedia?: MediaFileItem | null
  language?: AiTagLanguage
}>()

const emit = defineEmits<{
  (e: 'searchTag', tag: string): void
}>()

const { aiTagLanguage, ensureAiTagLanguageLoaded } = useAiTagPreferences()
const expanded = ref(false)
const showConfidence = ref(false)
const scopeOverride = ref<ActiveAiTagsScope | null>(null)

onMounted(() => {
  if (!props.language) {
    void ensureAiTagLanguageLoaded()
  }
})

watch(
  () => [props.detail?.source, props.detail?.id, props.currentMedia?.media_index],
  () => {
    scopeOverride.value = null
  },
)

const isAlbum = computed(() => Boolean(getPluginManifest(props.detail?.source)?.work_as_folder))
const workTagsCount = computed(() => props.detail?.ai_tags?.length || 0)
const mediaTagsCount = computed(() => props.currentMedia?.ai_tags?.length || 0)
const hasBothScopes = computed(() => workTagsCount.value > 0 && mediaTagsCount.value > 0)

const activeLanguage = computed<AiTagLanguage>(() => props.language ?? aiTagLanguage.value)
const resolvedAiTags = computed(() => {
  const preferWorkTags =
    scopeOverride.value === 'work'
      ? true
      : scopeOverride.value === 'media'
        ? false
        : isAlbum.value
  return resolveActiveAiTagsWithScope(props.detail, props.currentMedia, { preferWorkTags })
})
const activeAiTags = computed(() => resolvedAiTags.value.tags)
const activeScope = computed<ActiveAiTagsScope>(() => resolvedAiTags.value.scope)
const isPageScoped = computed(() =>
  Boolean(activeScope.value === 'media' && (props.detail.media_count || 0) > 1),
)
const categoryRows = computed(() =>
  groupAiTagsByCategory(activeAiTags.value, activeLanguage.value, showConfidence.value),
)
const categoryColon = computed(() => (activeLanguage.value === 'zh' ? '：' : ':'))
</script>

<template>
  <div v-if="activeAiTags.length > 0" class="ai-tags-panel">
    <div v-if="!expanded" class="ai-tags-collapsed">
      <button
        type="button"
        class="ai-tags-toggle-btn"
        @click="expanded = true"
      >
        <span>展开 AI 标签 ({{ activeAiTags.length }})</span>
        <span v-if="isPageScoped" class="ai-tags-scope-badge">当前页</span>
        <span v-else-if="isAlbum && hasBothScopes" class="ai-tags-scope-badge">整本</span>
      </button>
    </div>

    <div v-else class="ai-tags-expanded">
      <div class="ai-tags-toolbar">
        <div class="ai-tags-toolbar-left">
          <button
            type="button"
            class="ai-tags-toggle-btn active"
            @click="expanded = false"
          >
            <span>收起 AI 标签 ({{ activeAiTags.length }})</span>
          </button>

          <div
            v-if="hasBothScopes"
            class="ai-scope-segmented"
            role="group"
            aria-label="AI 标签范围"
          >
            <button
              type="button"
              class="ai-scope-seg-btn"
              :class="{ active: activeScope === 'work' }"
              :aria-pressed="activeScope === 'work'"
              @click="scopeOverride = 'work'"
            >
              整本 ({{ workTagsCount }})
            </button>
            <button
              type="button"
              class="ai-scope-seg-btn"
              :class="{ active: activeScope === 'media' }"
              :aria-pressed="activeScope === 'media'"
              @click="scopeOverride = 'media'"
            >
              当前页 ({{ mediaTagsCount }})
            </button>
          </div>
          <span v-else-if="isPageScoped" class="ai-tags-scope-badge">当前页</span>
        </div>

        <button
          type="button"
          class="ai-conf-toggle-btn"
          :class="{ active: showConfidence }"
          :aria-pressed="showConfidence"
          :data-tip="showConfidence ? '隐藏置信度分值' : '显示置信度分值（如 :0.99）'"
          @click="showConfidence = !showConfidence"
        >
          可信度
        </button>
      </div>

      <div class="ai-tag-table">
        <div v-for="row in categoryRows" :key="row.key" class="ai-tag-row">
          <span class="ai-tag-cat">{{ row.title }}{{ categoryColon }}</span>
          <div class="ai-tag-list">
            <button
              v-for="item in row.items"
              :key="item.key"
              type="button"
              class="ai-tag-pill"
              :data-tip="item.tooltip || undefined"
              @click="emit('searchTag', item.searchValue)"
            >
              {{ item.label }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.ai-tags-panel {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.ai-tags-collapsed {
  display: flex;
  align-items: center;
}

.ai-tags-expanded {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--surface-transparent);
  border: 1px solid var(--border-subtle);
}

.ai-tags-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.ai-tags-toolbar-left {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.ai-scope-segmented {
  display: inline-flex;
  align-items: center;
  padding: 2px;
  border-radius: 999px;
  background: var(--surface-transparent);
  border: 1px solid var(--border-strong);
  gap: 2px;
}

.ai-scope-seg-btn {
  display: inline-flex;
  align-items: center;
  height: 22px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-secondary);
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}

.ai-scope-seg-btn:hover {
  color: var(--text-primary);
}

.ai-scope-seg-btn.active {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
  font-weight: 600;
}

.ai-tags-toggle-btn,
.ai-conf-toggle-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 28px;
  padding: 0 11px;
  border-radius: 6px;
  border: 1px solid var(--border-strong);
  background: var(--surface-transparent);
  color: var(--text-secondary);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}

.ai-tags-toggle-btn:hover,
.ai-conf-toggle-btn:hover {
  background: var(--surface-transparent);
  border-color: var(--border-control);
  color: var(--text-primary);
}

.ai-tags-toggle-btn.active {
  color: var(--text-primary);
  border-color: var(--border-control);
}

.ai-conf-toggle-btn.active {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}

.ai-conf-toggle-btn.active:hover {
  background: var(--accent-hover);
}

.ai-tags-scope-badge {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 7px;
  border-radius: 999px;
  background: var(--accent-soft);
  border: 1px solid var(--accent-border);
  color: var(--accent);
  font-size: 11.5px;
  font-weight: 600;
}

.ai-tag-table {
  display: grid;
  grid-template-columns: max-content 1fr;
  column-gap: 10px;
  row-gap: 7px;
  align-items: start;
}

.ai-tag-row {
  display: contents;
}

.ai-tag-cat {
  text-align: right;
  font-size: 13.5px;
  font-weight: 500;
  color: var(--text-secondary);
  line-height: 26px;
  white-space: nowrap;
  user-select: none;
  padding-right: 2px;
}

.ai-tag-list {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.ai-tag-pill {
  display: inline-flex;
  align-items: center;
  min-height: 26px;
  padding: 2px 9px;
  border-radius: 5px;
  background: var(--surface-transparent);
  border: 1px solid var(--border-strong);
  color: var(--text-primary);
  font-size: 13px;
  font-weight: 500;
  line-height: 1.3;
  cursor: pointer;
  transition: background 0.12s ease, border-color 0.12s ease, color 0.12s ease;
}

.ai-tag-pill:hover {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--text-primary);
}
</style>
