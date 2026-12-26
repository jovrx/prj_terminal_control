<script setup lang="ts">
import { ArrowUpRight, ClipboardList } from 'lucide-vue-next'
import { agentNames, elapsed, formatTime, statusNames, statusTone } from '../domain'
import type { Task } from '../types'
import StatusBadge from './StatusBadge.vue'
defineProps<{ tasks: Task[]; compact?: boolean }>()
defineEmits<{ inspect: [id: string] }>()
</script>
<template>
  <div v-if="tasks.length" class="task-table-scroll">
    <table class="task-table">
      <thead>
        <tr>
          <th>任务 / 目标终端</th>
          <th>状态</th>
          <th v-if="!compact">Agent</th>
          <th>创建时间</th>
          <th>耗时</th>
          <th><span class="sr-only">操作</span></th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="task in tasks" :key="task.task_id" @click="$emit('inspect', task.task_id)">
          <td class="task-title-cell">
            <button class="task-title" @click.stop="$emit('inspect', task.task_id)">
              {{ task.pool_title || task.instruction.split('\n')[0] }}</button
            ><code>{{ task.terminal_id }}</code
            ><small v-if="task.source === 'task_pool'"
              >任务池 · {{ task.pool_project_name || '未分组' }}</small
            >
            <small v-if="!compact">{{ task.project_name || '未分组' }}</small>
          </td>
          <td><StatusBadge :label="statusNames[task.status]" :tone="statusTone(task.status)" /></td>
          <td v-if="!compact">
            <span class="agent-name-inline">{{ agentNames[task.agent] }}</span>
          </td>
          <td class="time-cell">{{ formatTime(task.created_at) }}</td>
          <td class="time-cell">{{ elapsed(task) }}</td>
          <td>
            <button
              class="icon-button"
              aria-label="查看任务详情"
              @click.stop="$emit('inspect', task.task_id)"
            >
              <ArrowUpRight :size="17" />
            </button>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
  <div v-else class="empty-state small">
    <span class="empty-icon"><ClipboardList :size="27" /></span>
    <h3>还没有任务记录</h3>
    <p>选择一个已就绪的终端，开始你的第一个任务。</p>
  </div>
</template>
