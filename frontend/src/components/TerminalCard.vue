<script setup lang="ts">
import { computed } from 'vue'
import { ArrowUpRight, CircleHelp, Code2, Folder, TerminalSquare } from 'lucide-vue-next'
import { ElButton, ElTooltip } from 'element-plus'
import {
  agentNames,
  canSend,
  formatTime,
  freshObservation,
  terminalReason,
  terminalState,
} from '../domain'
import type { Task, Terminal } from '../types'
import StatusBadge from './StatusBadge.vue'

const props = defineProps<{
  terminal: Terminal
  tasks: Task[]
  online: boolean
  minimumConfidence: number
  directory?: string
}>()
defineEmits<{ create: [terminal: Terminal]; inspect: [id: string] }>()
const state = computed(() => terminalState(props.terminal, props.tasks, props.minimumConfidence))
const eligible = computed(() => canSend(props.terminal, props.minimumConfidence))
const hint = computed(() => {
  if (props.terminal.current_task_id) return '窗口已被任务预留，完成后或人工检查后释放。'
  if (!freshObservation(props.terminal)) return '窗口采样已过期，等待重新采集后才可发送任务。'
  if (props.terminal.agent === 'shell' && eligible.value)
    return 'Shell 已就绪，提交任务后将先启动所选 Agent。'
  if (eligible.value && props.terminal.reason === 'verified agent input draft')
    return terminalReason(props.terminal.reason)
  if (eligible.value) return 'Agent 已就绪，可以接收新的任务。'
  if (props.terminal.screen_state === 'busy') return 'Agent 正在执行其他任务，暂时无法接收新任务。'
  if (
    props.terminal.screen_state === 'ready' &&
    props.terminal.confidence < props.minimumConfidence
  )
    return '识别置信度低于服务配置的最低门槛，暂时无法发送任务。'
  return terminalReason(props.terminal.reason)
})
</script>
<template>
  <article class="terminal-card" :class="{ 'card-unknown': terminal.agent === 'unknown' }">
    <div class="terminal-card-top">
      <span class="agent-icon" :class="terminal.agent"
        ><Code2 v-if="terminal.agent === 'claude'" :size="23" /><TerminalSquare v-else :size="23"
      /></span>
      <div class="terminal-identity">
        <h3 :title="terminal.title">
          {{ terminal.display_name || terminal.title || '未命名终端' }}
        </h3>
        <div class="terminal-agent">
          {{ agentNames[terminal.agent] }}<span>·</span
          ><code :title="terminal.terminal_id">{{ terminal.terminal_id }}</code>
        </div>
      </div>
    </div>
    <StatusBadge :label="state.name" :tone="state.tone" />
    <div class="terminal-meta">
      <span :title="directory"
        ><Folder :size="14" />{{
          directory ? `项目配置目录：${directory}` : 'Windows Terminal'
        }}</span
      ><span>PID {{ terminal.pid }}</span>
    </div>
    <div class="confidence">
      <div class="confidence-row">
        <span
          >识别置信度
          <ElTooltip :content="terminal.reason" placement="top"
            ><CircleHelp :size="13" /></ElTooltip></span
        ><strong>{{ Math.round(terminal.confidence * 100) }}%</strong>
      </div>
      <div class="confidence-track">
        <span
          :style="{ width: `${Math.round(terminal.confidence * 100)}%` }"
          :class="state.tone"
        ></span>
      </div>
    </div>
    <p class="terminal-hint">{{ hint }}</p>
    <div class="terminal-card-bottom">
      <span>{{ formatTime(terminal.updated_at) }} 更新</span>
      <ElButton
        v-if="terminal.current_task_id"
        text
        @click="$emit('inspect', terminal.current_task_id)"
        >查看任务 <ArrowUpRight :size="14"
      /></ElButton>
      <ElButton v-else text :disabled="!online || !eligible" @click="$emit('create', terminal)"
        >发送任务 <ArrowUpRight :size="14"
      /></ElButton>
    </div>
  </article>
</template>
