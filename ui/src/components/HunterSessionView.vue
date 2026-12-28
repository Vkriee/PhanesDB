<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useHunterSessionActions } from '../composables/useHunterSessionActions'
import type {
  HuntCandidateItem,
  HuntChatDeltaEvent,
  HuntSessionItem,
} from '../types'
import FluentConfirmModal from './FluentConfirmModal.vue'
import HunterChatPanel from './HunterChatPanel.vue'
import HunterStageCanvas from './HunterStageCanvas.vue'
import HunterControlDock from './hunter/HunterControlDock.vue'
import HunterPolicyHeader from './hunter/HunterPolicyHeader.vue'
import HunterReviewWorkbench from './hunter/HunterReviewWorkbench.vue'

const props = defineProps<{
  session: HuntSessionItem
  latestChatDelta: HuntChatDeltaEvent | null
  latestCandidate: { session_id: string; candidate: HuntCandidateItem } | null
  autoFocusInput?: boolean
}>()

const emit = defineEmits<{
  (e: 'sessionUpdated', session: HuntSessionItem): void
  (e: 'deleteSession', sessionId: string): void
  (e: 'notify', text: string): void
  (e: 'inputFocused'): void
}>()

const stageCollapsed = ref(true)
const confirmAction = ref<null | 'delete_session' | 'batch_reject'>(null)
const workbenchRef = ref<InstanceType<typeof HunterReviewWorkbench> | null>(null)
const dockRef = ref<InstanceType<typeof HunterControlDock> | null>(null)

const constraints = computed(
  () => props.session.policy?.run_constraints || { target_keep_count: 30, min_score: null },
)
const runtimeLabel = computed(
  () => props.session.runtime_state || (props.session.running ? 'running' : 'stopped'),
)
const isActiveRun = computed(
  () =>
    Boolean(props.session.running) ||
    props.session.runtime_state === 'running' ||
    props.session.runtime_state === 'paused',
)
const isPaused = computed(() => props.session.runtime_state === 'paused')
const mascotState = computed(() => props.session.stats?.mascot_state || 'waiting')

const acts = useHunterSessionActions({
  session: computed(() => props.session),
  latestChatDelta: computed(() => props.latestChatDelta),
  latestCandidate: computed(() => props.latestCandidate),
  onSessionUpdated: (s) => emit('sessionUpdated', s),
  onNotify: (msg) => emit('notify', msg),
  onAfterSessionLoaded: () => workbenchRef.value?.resetHeroZoom(),
})

async function onConfirmModalAction() {
  const act = confirmAction.value
  confirmAction.value = null
  if (act === 'delete_session') {
    emit('deleteSession', props.session.id)
  } else if (act === 'batch_reject') {
    await acts.executeBatchRejectAll()
  }
}

function focusChatInputIfRequested() {
  if (!props.autoFocusInput) return
  nextTick(() => {
    if (dockRef.value?.focusInput()) {
      emit('inputFocused')
    }
  })
}

watch(
  () => props.session.id,
  () => {
    acts.loadSessionData()
    focusChatInputIfRequested()
  },
)
watch(
  () => props.autoFocusInput,
  (v) => {
    if (v) focusChatInputIfRequested()
  },
)

onMounted(() => {
  acts.loadSessionData()
  focusChatInputIfRequested()
})
</script>

<template>
  <div class="hunter-view">
    <HunterPolicyHeader
      :session="session"
      :runtime-label="runtimeLabel"
      @session-updated="emit('sessionUpdated', $event)"
      @request-delete="confirmAction = 'delete_session'"
      @notify="emit('notify', $event)"
    />

    <div class="hunter-main">
      <HunterReviewWorkbench
        ref="workbenchRef"
        :session-id="session.id"
        :loading="acts.loadingSession.value"
        :decision-filter="acts.decisionFilter.value"
        :pending-count="acts.pendingCount.value"
        :accepted-count="acts.acceptedCount.value"
        :filtered-candidates="acts.filteredCandidates.value"
        :safe-active-index="acts.safeActiveIndex.value"
        :active-candidate="acts.activeCandidate.value"
        :busy-candidate-ids="acts.busyCandidateIds.value"
        :batch-busy="acts.batchBusy.value"
        :modal-open="confirmAction !== null"
        @update:decision-filter="acts.decisionFilter.value = $event"
        @execute-zone="acts.executeZoneAction"
        @step-candidate="acts.stepCandidate"
        @select-by-id="acts.selectById"
        @batch-accept-all="acts.onBatchAcceptAll"
        @request-batch-reject="confirmAction = 'batch_reject'"
      />

      <div class="right-dialog-col">
        <HunterStageCanvas
          :mascot-state="mascotState"
          :session-status="runtimeLabel"
          :progress-text="`已抓取 ${acts.pendingCount.value + acts.acceptedCount.value} / 目标 ${constraints.target_keep_count}`"
          :collapsed="stageCollapsed"
          @update:collapsed="stageCollapsed = $event"
        />
        <HunterChatPanel
          :messages="acts.messages.value"
          :streaming-text="acts.streamingText.value"
          :sending="acts.sending.value"
        />
      </div>
    </div>

    <HunterControlDock
      ref="dockRef"
      :is-active-run="isActiveRun"
      :is-paused="isPaused"
      :action-busy="acts.actionBusy.value"
      :sending="acts.sending.value"
      @start="acts.onStartHunt"
      @pause="acts.onPauseHunt"
      @stop="acts.onStopHunt"
      @send="acts.onSendChat"
    />

    <FluentConfirmModal
      :open="confirmAction !== null"
      :title="confirmAction === 'delete_session' ? '删除当前捕猎会话？' : '批量丢弃全部待选图片？'"
      :message="
        confirmAction === 'delete_session'
          ? `确定删除会话「${session.title}」吗？暂存区中未保存的图片会被一并清理，已保存到图库的作品不受影响。`
          : `确定丢弃当前会话中全部 ${acts.pendingCount.value} 张待选图片吗？此操作不会影响后续的整体推荐偏好。`
      "
      :confirm-text="confirmAction === 'delete_session' ? '删除会话' : '全部丢弃'"
      :danger="true"
      @confirm="onConfirmModalAction"
      @cancel="confirmAction = null"
    />
  </div>
</template>

<style scoped>
.hunter-view {
  height: 100%;
  display: flex;
  flex-direction: column;
  padding: 12px 16px 14px;
  gap: 10px;
  overflow: hidden;
  background: transparent;
}
.hunter-main {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr) 330px;
  gap: 12px;
  overflow: hidden;
}
.right-dialog-col {
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
  overflow: hidden;
}
</style>
