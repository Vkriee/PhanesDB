<script setup lang="ts">
import { computed, ref } from 'vue'
import { ICONS } from '../../icons'

const props = defineProps<{
  field: Record<string, any>
  value: any
  placeholder?: string
  multiline?: boolean
}>()

const emit = defineEmits<{
  (e: 'update', value: string): void
  (e: 'notify', text: string): void
}>()

const revealed = ref(false)
const secretLength = computed(() => String(props.value ?? '').trim().length)

async function copySecret() {
  const text = String(props.value ?? '').trim()
  if (!text) {
    emit('notify', '当前内容为空，无可复制内容')
    return
  }
  try {
    await navigator.clipboard.writeText(text)
    emit('notify', '已复制到剪贴板')
  } catch {
    emit('notify', '复制失败，请手动选中复制')
  }
}
</script>

<template>
  <!-- 脱敏多行输入（Cookies：默认遮罩防泄露，展开后可编辑） -->
  <div v-if="multiline" class="secret-area-wrap">
    <div class="secret-area-bar">
      <span
        class="secret-mask-status"
        :class="{ filled: secretLength > 0 }"
        :data-tip="
          secretLength > 0
            ? '凭证默认隐藏保护，可点击右侧展开查看或编辑'
            : '可点击右侧展开粘贴，或点击上方「更新 Cookies」一键同步'
        "
      >
        <span class="status-dot" :class="{ filled: secretLength > 0 }"></span>
        <template v-if="secretLength > 0">
          已配置 · {{ secretLength }} 字符
        </template>
        <template v-else>未配置</template>
      </span>
      <div class="secret-bar-btns">
        <button
          type="button"
          class="mini-btn"
          @click="revealed = !revealed"
        >
          <span class="mini-ico" v-html="revealed ? ICONS.eyeOff : ICONS.eye"></span>
          <span>{{ revealed ? '收起内容' : '查看 / 编辑' }}</span>
        </button>
        <button
          v-if="secretLength > 0"
          type="button"
          class="mini-btn icon-only"
          data-tip="复制凭证"
          @click="copySecret"
        >
          <span class="mini-ico" v-html="ICONS.copy"></span>
        </button>
        <button
          v-if="secretLength > 0"
          type="button"
          class="mini-btn icon-only"
          data-tip="清空凭证"
          @click="emit('update', '')"
        >
          <span class="mini-ico" v-html="ICONS.clear"></span>
        </button>
      </div>
    </div>
    <textarea
      v-if="revealed"
      rows="3"
      class="flat-textarea selectable-text"
      :placeholder="placeholder || field.placeholder || ''"
      :value="value ?? ''"
      @change="emit('update', ($event.target as HTMLTextAreaElement).value.trim())"
    ></textarea>
  </div>

  <!-- 脱敏单行输入 -->
  <div v-else class="action-input-row">
    <input
      :type="revealed ? 'text' : 'password'"
      class="flat-input mono"
      :placeholder="placeholder || field.placeholder || ''"
      :value="value ?? ''"
      @change="emit('update', ($event.target as HTMLInputElement).value.trim())"
    />
    <button
      type="button"
      class="mini-btn icon-only"
      :data-tip="revealed ? '隐藏内容' : '显示内容'"
      @click="revealed = !revealed"
    >
      <span class="mini-ico" v-html="revealed ? ICONS.eyeOff : ICONS.eye"></span>
    </button>
    <button
      v-if="secretLength > 0"
      type="button"
      class="mini-btn icon-only"
      data-tip="复制内容"
      @click="copySecret"
    >
      <span class="mini-ico" v-html="ICONS.copy"></span>
    </button>
  </div>
</template>

<style scoped>
.flat-input {
  width: 100%;
  height: 34px;
  padding: 0 10px;
  border-radius: 6px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-primary);
  font-size: 12.5px;
  outline: none;
  transition: border-color 0.14s ease;
}
.flat-input.mono {
  font-family: Consolas, 'Cascadia Mono', 'Microsoft YaHei UI', monospace;
}
.flat-input:hover {
  border-color: var(--border-strong);
}
.flat-input:focus {
  border-color: var(--accent);
}

.flat-textarea {
  width: 100%;
  padding: 8px 10px;
  border-radius: 6px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-primary);
  font-family: Consolas, 'Cascadia Mono', 'Microsoft YaHei UI', monospace;
  font-size: 12px;
  line-height: 1.5;
  resize: vertical;
  outline: none;
  transition: border-color 0.14s ease;
}
.flat-textarea:hover {
  border-color: var(--border-strong);
}
.flat-textarea:focus {
  border-color: var(--accent);
}

.action-input-row {
  display: flex;
  align-items: center;
  gap: 6px;
}
.action-input-row .flat-input {
  flex: 1;
  min-width: 0;
}

.secret-area-wrap {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.secret-area-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 7px 10px;
  border-radius: 6px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
}
.secret-mask-status {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
  color: var(--text-muted);
}
.secret-mask-status.filled {
  color: var(--text-secondary);
}
.status-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--text-muted);
  flex-shrink: 0;
}
.status-dot.filled {
  background: var(--status-success);
}
.secret-bar-btns {
  display: flex;
  align-items: center;
  gap: 6px;
}

.mini-btn {
  height: 32px;
  padding: 0 10px;
  border-radius: 6px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-card);
  color: var(--text-secondary);
  font-size: 11.5px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}
.mini-btn.icon-only {
  width: 32px;
  padding: 0;
}
.mini-btn:hover {
  background: var(--bg-hover);
  border-color: var(--border-strong);
  color: var(--text-primary);
}
.mini-ico {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
</style>
