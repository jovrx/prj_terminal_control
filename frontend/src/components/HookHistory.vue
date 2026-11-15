<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ElButton, ElOption, ElSelect, ElTable, ElTableColumn } from 'element-plus'
import { agentNames, message } from '../domain'
import type { HookHistoryEvent, Project, RequestApi, Terminal } from '../types'

const props = defineProps<{ request: RequestApi; projects: Project[]; online: boolean }>()
const terminals = ref<Terminal[]>([])
const terminalId = ref(''),
  projectId = ref('')
const events = ref<HookHistoryEvent[]>([])
const error = ref(''),
  busy = ref(false),
  hasMore = ref(false)
const pageSize = 50
let version = 0
let timer: ReturnType<typeof setInterval> | undefined
const labels: Record<HookHistoryEvent['event'], string> = {
  started: '已开始',
  resumed: '已恢复',
  waiting_approval: '等待确认',
  completed: '已完成',
  failed: '失败',
  interrupted: '已中断',
}
const terminalOptions = computed(() => {
  const options = new Map(
    terminals.value.map((t) => [
      t.terminal_id,
      {
        id: t.terminal_id,
        name: `${t.display_name || t.title || t.terminal_id}${t.present ? '' : '（已关闭）'}`,
      },
    ]),
  )
  for (const event of events.value) {
    if (!options.has(event.terminal_id))
      options.set(event.terminal_id, {
        id: event.terminal_id,
        name: event.terminal_name,
      })
  }
  return [...options.values()]
})
function time(value: number) {
  return new Date(value * 1000).toLocaleString('zh-CN', { hour12: false })
}
async function load(older = false) {
  const current = ++version
  busy.value = true
  const params = new URLSearchParams({ limit: String(pageSize) })
  if (terminalId.value) params.set('terminal_id', terminalId.value)
  if (projectId.value) params.set('project_id', projectId.value)
  const last = events.value.at(-1)
  if (older && last) params.set('before', String(last.id))
  try {
    const rows = await props.request<HookHistoryEvent[]>(`/api/agent-hooks/history?${params}`)
    if (current !== version) return
    events.value = older ? [...events.value, ...rows] : rows
    hasMore.value = rows.length === pageSize
    error.value = ''
  } catch (err) {
    if (current === version) error.value = message(err)
  } finally {
    if (current === version) busy.value = false
  }
}
watch([terminalId, projectId], () => {
  events.value = []
  hasMore.value = false
  void load()
})
onMounted(() => {
  void load()
  void props
    .request<Terminal[]>('/api/terminals?include_closed=true')
    .then((rows) => {
      terminals.value = rows
    })
    .catch((err) => {
      error.value = message(err)
    })
  timer = setInterval(() => {
    if (props.online && !busy.value && events.value.length <= pageSize) void load()
  }, 5000)
})
onBeforeUnmount(() => {
  version++
  if (timer) clearInterval(timer)
})
</script>
<template>
  <section class="panel hook-history-panel" aria-label="Hook 历史记录">
    <div class="hook-history-controls">
      <ElSelect v-model="terminalId" aria-label="筛选 Hook 终端" placeholder="全部终端" filterable>
        <ElOption label="全部终端" value="" />
        <ElOption
          v-for="item in terminalOptions"
          :key="item.id"
          :value="item.id"
          :label="item.name"
        />
      </ElSelect>
      <ElSelect v-model="projectId" aria-label="筛选 Hook 项目" placeholder="全部项目" filterable>
        <ElOption label="全部项目" value="" />
        <ElOption
          v-for="item in projects"
          :key="item.project_id"
          :value="item.project_id"
          :label="item.name"
        />
      </ElSelect>
      <ElButton :loading="busy" :disabled="!online" @click="load()">刷新事件</ElButton>
    </div>
    <p class="field-help">展示已接收的项目 Hook 事件，包含已关闭的终端；最新事件在前。</p>
    <p v-if="error" class="form-error" role="alert">{{ error }}</p>
    <ElTable :data="events" empty-text="暂无 Hook 事件" row-key="id">
      <ElTableColumn label="事件时间" min-width="180"
        ><template #default="{ row }">{{ time(row.occurred_at) }}</template></ElTableColumn
      >
      <ElTableColumn label="终端" min-width="200"
        ><template #default="{ row }"
          ><strong>{{ row.terminal_name }}</strong
          ><small class="hook-detail">{{ row.terminal_id }}</small></template
        ></ElTableColumn
      >
      <ElTableColumn label="Agent" width="120"
        ><template #default="{ row }">{{
          agentNames[row.agent as keyof typeof agentNames]
        }}</template></ElTableColumn
      >
      <ElTableColumn label="事件" width="110"
        ><template #default="{ row }">{{
          labels[row.event as keyof typeof labels]
        }}</template></ElTableColumn
      >
      <ElTableColumn label="关联任务 / 会话" min-width="220"
        ><template #default="{ row }"
          ><span>{{ row.task_id }}</span
          ><small class="hook-detail">{{ row.session_id }}</small></template
        ></ElTableColumn
      >
      <ElTableColumn label="接收时间" min-width="180"
        ><template #default="{ row }">{{ time(row.received_at) }}</template></ElTableColumn
      >
    </ElTable>
    <div v-if="hasMore" class="pagination-footer">
      <ElButton :loading="busy" :disabled="!online" @click="load(true)">加载更早事件</ElButton>
    </div>
  </section>
</template>
