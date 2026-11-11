<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { ArrowRight, TerminalSquare } from 'lucide-vue-next'
import {
  ElButton,
  ElDialog,
  ElForm,
  ElFormItem,
  ElInput,
  ElInputNumber,
  ElOption,
  ElSelect,
} from 'element-plus'
import { agentNames, canSend, message } from '../domain'
import type { RequestApi, Task, Terminal } from '../types'
const props = defineProps<{
  open: boolean
  terminals: Terminal[]
  selected: string | null
  timeout: number
  online: boolean
  minimumConfidence: number
  request: RequestApi
}>()
const emit = defineEmits<{ close: []; created: [task: Task] }>()
const form = reactive({
  terminal_id: '',
  agent: 'codex' as 'codex' | 'claude',
  instruction: '',
  minutes: 30,
})
const busy = ref(false),
  error = ref('')
const submissionId = ref('')
const available = computed(() =>
  props.terminals.filter((terminal) => canSend(terminal, props.minimumConfidence)),
)
const target = computed(() => props.terminals.find((t) => t.terminal_id === form.terminal_id))
const submittable = computed(
  () =>
    !!target.value &&
    canSend(target.value, props.minimumConfidence) &&
    (target.value.agent === 'shell' || target.value.agent === form.agent) &&
    props.online &&
    !!form.instruction.trim() &&
    form.instruction.length <= 32000 &&
    form.minutes >= 1 &&
    form.minutes <= 1440,
)
watch(
  () => props.open,
  (open) => {
    if (!open) return
    submissionId.value = crypto.randomUUID()
    form.terminal_id = props.selected || available.value[0]?.terminal_id || ''
    form.instruction = ''
    form.minutes = Math.max(1, Math.ceil(props.timeout / 60))
    error.value = ''
    if (target.value?.agent === 'claude') form.agent = 'claude'
    else form.agent = 'codex'
  },
)
watch(
  () => [form.terminal_id, target.value?.agent],
  () => {
    if (target.value?.agent === 'codex' || target.value?.agent === 'claude')
      form.agent = target.value.agent
  },
)
async function submit() {
  if (!submittable.value || busy.value) return
  busy.value = true
  error.value = ''
  try {
    const task = await props.request<Task>('/api/tasks', {
      method: 'POST',
      body: JSON.stringify({
        terminal_id: form.terminal_id,
        task_id: submissionId.value,
        agent: form.agent,
        instruction: form.instruction,
        timeout_seconds: form.minutes * 60,
      }),
    })
    emit('created', task)
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
</script>
<template>
  <ElDialog
    :model-value="open"
    title="新建任务"
    width="600px"
    :close-on-click-modal="false"
    :close-on-press-escape="!busy"
    :show-close="!busy"
    @close="emit('close')"
  >
    <p class="dialog-intro">将任务发送到指定终端，由对应 Agent 执行。</p>
    <ElForm label-position="top" @submit.prevent="submit">
      <ElFormItem label="目标终端"
        ><ElSelect
          v-model="form.terminal_id"
          aria-label="目标终端"
          placeholder="选择一个空闲终端"
          :disabled="busy"
          ><ElOption
            v-for="terminal in available"
            :key="terminal.terminal_id"
            :label="terminal.display_name || terminal.title || terminal.terminal_id"
            :value="terminal.terminal_id" /></ElSelect
      ></ElFormItem>
      <div v-if="target" class="target-preview">
        <TerminalSquare :size="18" />
        <div>
          <strong>{{ target.display_name || target.title }}</strong
          ><code>{{ target.terminal_id }}</code>
        </div>
        <span>{{ agentNames[target.agent] }}</span>
      </div>
      <div class="form-two-col">
        <ElFormItem label="Agent"
          ><ElSelect
            v-model="form.agent"
            aria-label="Agent"
            :disabled="busy || target?.agent !== 'shell'"
            ><ElOption label="Codex" value="codex" /><ElOption
              label="Claude Code"
              value="claude" /></ElSelect
        ></ElFormItem>
        <ElFormItem label="任务超时（分钟）"
          ><ElInputNumber
            v-model="form.minutes"
            aria-label="任务超时（分钟）"
            :min="1"
            :max="1440"
            :disabled="busy"
            controls-position="right"
        /></ElFormItem>
      </div>
      <ElFormItem label="任务内容" for="task-instruction"
        ><ElInput
          id="task-instruction"
          v-model="form.instruction"
          type="textarea"
          :rows="7"
          :maxlength="32000"
          show-word-limit
          :disabled="busy"
          placeholder="描述需要 Agent 完成的工作，可使用多行说明要求和验收标准。"
      /></ElFormItem>
    </ElForm>
    <div v-if="target?.agent === 'shell'" class="inline-notice">
      提交后将先在此 Shell 中启动 {{ agentNames[form.agent] }}，确认就绪后再发送正文。
    </div>
    <p v-if="!online" class="form-error" role="alert">服务尚未就绪或连接已中断，暂时无法提交。</p>
    <p v-if="error" class="form-error" role="alert">{{ error }}</p>
    <template #footer
      ><div class="dialog-actions">
        <ElButton :disabled="busy" @click="emit('close')">取消</ElButton
        ><ElButton type="primary" :loading="busy" :disabled="!submittable" @click="submit"
          >提交任务 <ArrowRight :size="15"
        /></ElButton></div
    ></template>
  </ElDialog>
</template>
