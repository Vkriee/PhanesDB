<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api } from '../../api'
import { ICONS } from '../../icons'
import type { HuntSessionItem } from '../../types'

const props = defineProps<{
  session: HuntSessionItem
  runtimeLabel: string
}>()

const emit = defineEmits<{
  (e: 'sessionUpdated', session: HuntSessionItem): void
  (e: 'requestDelete'): void
  (e: 'notify', text: string): void
}>()

const titleDraft = ref(props.session.title)
const posTagInput = ref('')
const negTagInput = ref('')

const policy = computed(() => props.session.policy)
const pinnedSet = computed(() => new Set(policy.value?.pinned_tags || []))

watch(
  () => props.session.title,
  (t) => {
    titleDraft.value = t
  },
)

function tagMappingTip(tag: string): string {
  const preview = props.session.tag_previews?.[tag]
  if (preview) return `多站映射：${preview}`
  return `标签 #${tag}`
}

async function saveTitle() {
  const next = titleDraft.value.trim()
  if (!next || next === props.session.title) {
    titleDraft.value = props.session.title
    return
  }
  try {
    const res = await api.updateHunterSession(props.session.id, { title: next })
    emit('sessionUpdated', res.session)
  } catch (err: any) {
    emit('notify', `修改标题失败: ${err?.message || err}`)
    titleDraft.value = props.session.title
  }
}

async function patchPolicy(patch: Record<string, any>) {
  try {
    const res = await api.updateHunterSession(props.session.id, {
      policy: { ...policy.value, ...patch },
    })
    emit('sessionUpdated', res.session)
  } catch (err: any) {
    emit('notify', `更新捕猎条件失败: ${err?.message || err}`)
  }
}

function addPositiveTag() {
  const tag = posTagInput.value.trim().replace(/^#+/, '')
  if (!tag) return
  posTagInput.value = ''
  const next = Array.from(new Set([...(policy.value.positive_tags || []), tag]))
  patchPolicy({ positive_tags: next })
}

function removePositiveTag(tag: string) {
  const nextPos = (policy.value.positive_tags || []).filter((t) => t !== tag)
  const nextPin = (policy.value.pinned_tags || []).filter((t) => t !== tag)
  patchPolicy({ positive_tags: nextPos, pinned_tags: nextPin })
}

function togglePinTag(tag: string) {
  const cur = new Set(policy.value.pinned_tags || [])
  if (cur.has(tag)) cur.delete(tag)
  else cur.add(tag)
  patchPolicy({ pinned_tags: Array.from(cur) })
}

function addNegativeTag() {
  const tag = negTagInput.value.trim().replace(/^#+/, '')
  if (!tag) return
  negTagInput.value = ''
  const next = Array.from(new Set([...(policy.value.negative_tags || []), tag]))
  patchPolicy({ negative_tags: next })
}

function removeNegativeTag(tag: string) {
  const next = (policy.value.negative_tags || []).filter((t) => t !== tag)
  patchPolicy({ negative_tags: next })
}
</script>

<template>
  <div class="session-header">
    <div class="header-top-row">
      <div class="title-wrap">
        <span class="title-ico" v-html="ICONS.paw"></span>
        <input
          v-model="titleDraft"
          class="title-input"
          type="text"
          maxlength="40"
          @blur="saveTitle"
          @keydown.enter="($event.target as HTMLInputElement).blur()"
        />
      </div>
      <div class="header-actions">
        <span class="status-pill" :class="runtimeLabel">{{ runtimeLabel }}</span>
        <button type="button" class="tb-danger compact" @click="emit('requestDelete')">
          删除会话
        </button>
      </div>
    </div>

    <div class="policy-bar">
      <div class="tag-group">
        <span class="group-lbl pos">正向</span>
        <span
          v-for="tag in policy.positive_tags"
          :key="'p-' + tag"
          class="tag-chip pos"
          :class="{ pinned: pinnedSet.has(tag) }"
          :data-tip="tagMappingTip(tag)"
        >
          <button
            type="button"
            class="pin-btn"
            :data-tip="pinnedSet.has(tag) ? '取消锁定' : '锁定（防 AI 覆盖）'"
            @click="togglePinTag(tag)"
            v-html="pinnedSet.has(tag) ? ICONS.starFilled : ICONS.star"
          ></button>
          <span>#{{ tag }}</span>
          <button type="button" class="rm-btn" @click="removePositiveTag(tag)" v-html="ICONS.clear"></button>
        </span>
        <input
          v-model="posTagInput"
          class="tag-add-input"
          type="text"
          placeholder="+ 正向标签"
          @keydown.enter.prevent="addPositiveTag"
        />

        <span class="group-lbl neg">排除</span>
        <span
          v-for="tag in policy.negative_tags"
          :key="'n-' + tag"
          class="tag-chip neg"
          :data-tip="tagMappingTip(tag)"
        >
          <span>-{{ tag }}</span>
          <button type="button" class="rm-btn" @click="removeNegativeTag(tag)" v-html="ICONS.clear"></button>
        </span>
        <input
          v-model="negTagInput"
          class="tag-add-input"
          type="text"
          placeholder="+ 排除标签"
          @keydown.enter.prevent="addNegativeTag"
        />
      </div>
    </div>
  </div>
</template>

<style scoped>
.session-header {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 14px;
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  flex-shrink: 0;
}
.header-top-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.title-wrap {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 1;
  min-width: 0;
}
.title-ico {
  width: 18px;
  height: 18px;
  color: var(--accent);
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.title-input {
  flex: 1;
  min-width: 0;
  background: transparent;
  border: 1px solid transparent;
  border-radius: 6px;
  color: var(--text-primary);
  font-size: 15px;
  font-weight: 600;
  padding: 3px 8px;
  outline: none;
}
.title-input:hover,
.title-input:focus {
  background: var(--bg-input);
  border-color: var(--border-strong);
}
.header-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.status-pill {
  font-size: 11px;
  padding: 3px 9px;
  border-radius: 999px;
  background: var(--bg-surface-subtle);
  color: var(--text-secondary);
  border: 1px solid var(--border-subtle);
}
.status-pill.running {
  background: var(--accent-soft);
  color: var(--accent);
  border-color: var(--accent-border);
}
.tb-danger.compact {
  height: 28px;
  padding: 0 11px;
  font-size: 12px;
}
.policy-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding-top: 6px;
  border-top: 1px solid var(--border-subtle);
}
.tag-group {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  flex: 1;
  min-width: 0;
}
.group-lbl {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 6px;
  border-radius: 5px;
}
.group-lbl.pos { color: var(--status-success); background: var(--status-success-bg); }
.group-lbl.neg { color: var(--status-danger); background: var(--status-danger-bg); }
.tag-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 7px;
  border-radius: 999px;
  font-size: 11.5px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface-subtle);
  color: var(--text-primary);
}
.tag-chip.pos.pinned {
  border-color: var(--accent-border);
  background: var(--accent-soft);
}
.tag-chip.neg {
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}
.pin-btn,
.rm-btn {
  background: transparent;
  border: none;
  color: inherit;
  cursor: pointer;
  padding: 0;
  width: 13px;
  height: 13px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  opacity: 0.78;
}
.pin-btn :deep(svg),
.rm-btn :deep(svg) { width: 11px; height: 11px; }
.pin-btn:hover,
.rm-btn:hover { opacity: 1; }
.tag-add-input {
  width: 96px;
  height: 24px;
  border-radius: 999px;
  border: 1px dashed var(--border-strong);
  background: transparent;
  color: var(--text-primary);
  font-size: 11.5px;
  padding: 0 8px;
  outline: none;
}
.tag-add-input:focus {
  border-color: var(--accent);
  background: var(--bg-input);
}
</style>
