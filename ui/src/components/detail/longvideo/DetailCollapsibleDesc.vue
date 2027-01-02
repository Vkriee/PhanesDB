<!-- @role: 作品长文案折叠容器（短文案零额外开销，超阈值自动折叠并保留插槽内链接） -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { shouldCollapseDescription } from '../../../composables/detail/longVideoFormatters'

const props = defineProps<{
  text: string
}>()

const expanded = ref(false)
const collapsible = computed(() => shouldCollapseDescription(props.text))

watch(
  () => props.text,
  () => {
    expanded.value = false
  },
)
</script>

<template>
  <div v-if="!collapsible" class="meta-text selectable-text"><slot /></div>
  <div v-else class="desc-collapsible">
    <div class="meta-text selectable-text" :class="{ collapsed: !expanded }"><slot /></div>
    <button type="button" class="desc-toggle-btn" @click="expanded = !expanded">
      {{ expanded ? '收起' : '展开全部' }}
    </button>
  </div>
</template>

<style scoped>
.desc-collapsible { display: flex; flex-direction: column; align-items: flex-start; gap: 4px; }
.meta-text { font-size: 17px; color: var(--text-primary); line-height: 1.65; white-space: pre-wrap; word-break: break-word; }
.meta-text.collapsed { max-height: 6.6em; overflow: hidden;
  -webkit-mask-image: linear-gradient(to bottom, var(--text-primary) 64%, transparent 100%);
  mask-image: linear-gradient(to bottom, var(--text-primary) 64%, transparent 100%); }
.desc-toggle-btn { padding: 2px 8px; margin-left: -8px; border: none; border-radius: 5px;
  background: var(--surface-transparent); color: var(--text-link); font-size: 13.5px; cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease; }
.desc-toggle-btn:hover { background: var(--bg-hover); }
</style>
