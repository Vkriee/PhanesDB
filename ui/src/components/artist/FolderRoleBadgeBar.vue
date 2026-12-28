<!-- @role: 文件夹角色身份标签与「长期同步」关联按钮组件 -->
<script setup lang="ts">
import { computed, ref } from 'vue'
import { linkFolderToConfig, type FolderRoleLinkResult } from '../../api/folderLinks'
import type { FolderRole } from '../../types'

const props = withDefaults(
  defineProps<{
    creatorId?: number
    source?: string
    folderRole?: FolderRole | string
    folderRoleLabel?: string
    canLinkToConfig?: boolean
    compact?: boolean
    showLinkButton?: boolean
  }>(),
  {
    compact: false,
    showLinkButton: true,
  },
)

const emit = defineEmits<{
  (e: 'linked', result: FolderRoleLinkResult): void
  (e: 'notify', message: string, kind?: 'info' | 'success' | 'error'): void
}>()

const loading = ref(false)
const localOverride = ref<{
  key: string
  role: string
  label: string
  canLink: boolean
} | null>(null)

const currentKey = computed(() => {
  const src = String(props.source || '').trim().toLowerCase()
  const id = props.creatorId ?? 0
  return src && id ? `${src}:${id}` : ''
})

const matchedOverride = computed(() =>
  localOverride.value && currentKey.value && localOverride.value.key === currentKey.value
    ? localOverride.value
    : null,
)

const effectiveRole = computed(() =>
  matchedOverride.value ? matchedOverride.value.role : String(props.folderRole || '').trim(),
)

const effectiveLabel = computed(() =>
  matchedOverride.value ? matchedOverride.value.label : String(props.folderRoleLabel || '').trim(),
)

const effectiveCanLink = computed(() =>
  matchedOverride.value ? matchedOverride.value.canLink : Boolean(props.canLinkToConfig),
)

const canShowLinkBtn = computed(() =>
  Boolean(
    props.showLinkButton &&
      effectiveCanLink.value &&
      props.creatorId &&
      String(props.source || '').trim(),
  ),
)

const roleToneClass = computed(() => {
  switch (effectiveRole.value) {
    case 'likes':
      return 'tone-likes'
    case 'favorite_folder':
      return 'tone-fav'
    case 'target_list':
      return 'tone-target'
    case 'local':
      return 'tone-local'
    default:
      return 'tone-default'
  }
})

async function onLinkClick(): Promise<void> {
  const src = String(props.source || '').trim()
  const id = props.creatorId
  if (loading.value || !id || !src) return
  const reqKey = currentKey.value
  loading.value = true
  try {
    const res = await linkFolderToConfig(id, src)
    if (reqKey && reqKey === currentKey.value) {
      localOverride.value = {
        key: reqKey,
        role: res.folder_role,
        label: res.folder_role_label,
        canLink: Boolean(res.can_link_to_config),
      }
    }
    emit('linked', res)
    const msg = res.summary || (res.already_linked ? '该文件夹已在长期同步目标中' : '已加入长期同步目标')
    emit('notify', msg, res.already_linked ? 'info' : 'success')
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    emit('notify', `加入长期同步失败: ${msg}`, 'error')
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <span
    v-if="effectiveLabel || canShowLinkBtn"
    class="frb-wrap"
    :class="{ 'is-compact': compact }"
  >
    <span
      v-if="effectiveLabel"
      class="frb-badge"
      :class="[roleToneClass, { 'is-compact': compact }]"
      :data-tip="compact ? undefined : `文件夹角色：${effectiveLabel}`"
    >{{ effectiveLabel }}</span>
    <button
      v-if="canShowLinkBtn"
      type="button"
      class="frb-link-btn"
      :disabled="loading"
      data-tip="将该文件夹加入插件长期同步目标"
      @click.stop="onLinkClick"
    >{{ loading ? '关联中...' : '长期同步' }}</button>
  </span>
</template>

<style scoped>
.frb-wrap {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  flex-shrink: 0;
  vertical-align: middle;
}
.frb-wrap.is-compact {
  gap: 0;
}

.frb-badge {
  display: inline-flex;
  align-items: center;
  font-size: 10.5px;
  font-weight: 600;
  line-height: 1.3;
  padding: 1px 6px;
  border-radius: 999px;
  white-space: nowrap;
  flex-shrink: 0;
  border: 1px solid var(--border-strong);
  background: var(--bg-surface-subtle);
  color: var(--text-secondary);
}
.frb-badge.is-compact {
  font-size: 9.5px;
  font-weight: 500;
  line-height: 1.25;
  padding: 1px 4px;
  border-radius: 4px;
}

.frb-badge.tone-likes {
  background: var(--status-purple-bg);
  color: var(--status-purple);
  border-color: var(--status-purple-border);
}
.frb-badge.tone-fav {
  background: var(--status-warning-bg);
  color: var(--status-warning);
  border-color: var(--status-warning-border);
}
.frb-badge.tone-target {
  background: var(--status-success-bg);
  color: var(--status-success);
  border-color: var(--status-success-border);
}
.frb-badge.tone-local {
  background: var(--bg-surface-subtle);
  color: var(--text-secondary);
  border-color: var(--border-strong);
}
.frb-badge.tone-default {
  background: var(--accent-soft);
  color: var(--accent);
  border-color: var(--accent-border);
}

.frb-link-btn {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 7px;
  border-radius: 999px;
  border: 1px solid var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 10.5px;
  font-weight: 600;
  line-height: 1;
  white-space: nowrap;
  flex-shrink: 0;
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease, opacity 140ms ease;
}
.frb-link-btn:hover:not(:disabled) {
  background: var(--accent-hover);
}
.frb-link-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
</style>
