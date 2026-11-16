<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ElButton, ElCheckbox, ElOption, ElSelect, ElTable, ElTableColumn } from 'element-plus'
import { agentNames, message } from '../domain'
import type { HookHistoryEvent, HookRegistration, Project, RequestApi, Terminal } from '../types'

const props = defineProps<{ request: RequestApi; projects: Project[]; online: boolean }>()
const terminals = ref<Terminal[]>([])
const terminalId = ref(''),
  projectId = ref('')
const excludeResumed = ref(false)
const events = ref<HookHistoryEvent[]>([])
const registrations = ref<HookRegistration[]>([])
const selections = ref<Record<string, string>>({})
const registrationError = ref('')
const registrationBusy = ref('')
const scopedRegistrations = computed(() =>
  registrations.value.filter((row) => !projectId.value || row.project_id === projectId.value),
)
const terminalMap = computed(() => new Map(terminals.value.map((t) => [t.terminal_id, t])))
function closedSession(row: HookRegistration) {
  return (
    row.status === 'stale' ||
    (!!row.terminal_id && !terminalMap.value.get(row.terminal_id)?.present)
  )
}
const registrationGroups = computed(() =>
  [
    { closed: false, rows: scopedRegistrations.value.filter((row) => !closedSession(row)) },
    { closed: true, rows: scopedRegistrations.value.filter(closedSession) },
  ].filter((group) => group.rows.length),
)
const eventGroups = computed(() =>
  [
    {
      closed: false,
      rows: events.value.filter((row) => terminalMap.value.get(row.terminal_id)?.present),
    },
    {
      closed: true,
      rows: events.value.filter((row) => !terminalMap.value.get(row.terminal_id)?.present),
    },
  ].filter((group) => group.rows.length || !group.closed),
)
const error = ref(''),
  busy = ref(false),
  hasMore = ref(false)
const pageSize = 50
let version = 0
let timer: ReturnType<typeof setInterval> | undefined
let registrationVersion = 0
const registrationLabels = { pending: '待确认绑定', active: '已接入', stale: '已失效' }
function candidates(row: HookRegistration) {
  return terminals.value.filter((t) => t.present && t.project_id === row.project_id)
}
async function loadRegistrations() {
  const current = ++registrationVersion
  try {
    const [rows, windows] = await Promise.all([
      props.request<HookRegistration[]>('/api/agent-hooks/registrations'),
      props.request<Terminal[]>('/api/terminals?include_closed=true'),
    ])
    if (current !== registrationVersion) return
    registrations.value = rows
    terminals.value = windows
    registrationError.value = ''
  } catch (err) {
    if (current === registrationVersion) registrationError.value = message(err)
  }
}
async function bind(row: HookRegistration) {
  const id = row.registration_id
  if (!props.online || registrationBusy.value || !selections.value[id]) return
  registrationBusy.value = id
  try {
    await props.request(`/api/agent-hooks/registrations/${id}/confirm`, {
      method: 'POST',
      body: JSON.stringify({ terminal_id: selections.value[id] }),
    })
    await loadRegistrations()
  } catch (err) {
    registrationError.value = message(err)
  } finally {
    registrationBusy.value = ''
  }
}
async function revoke(row: HookRegistration) {
  if (!props.online || registrationBusy.value) return
  registrationBusy.value = row.registration_id
  try {
    await props.request(`/api/agent-hooks/registrations/${row.registration_id}`, {
      method: 'DELETE',
    })
    await loadRegistrations()
  } catch (err) {
    registrationError.value = message(err)
  } finally {
    registrationBusy.value = ''
  }
}
function refresh() {
  void load()
  void loadRegistrations()
}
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
        projectId: t.project_id,
        present: !!t.present,
      },
    ]),
  )
  for (const event of events.value) {
    if (!options.has(event.terminal_id))
      options.set(event.terminal_id, {
        id: event.terminal_id,
        name: `${event.terminal_name}（已关闭）`,
        projectId: event.project_id,
        present: false,
      })
  }
  return [...options.values()]
    .filter((t) => !projectId.value || t.projectId === projectId.value)
    .sort((a, b) => Number(b.present) - Number(a.present))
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
  if (excludeResumed.value) params.set('exclude_resumed', 'true')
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
watch(
  projectId,
  () => {
    terminalId.value = ''
  },
  { flush: 'sync' },
)
watch([terminalId, projectId, excludeResumed], () => {
  events.value = []
  hasMore.value = false
  void load()
})
onMounted(() => {
  refresh()
  timer = setInterval(() => {
    if (props.online && !busy.value && events.value.length <= pageSize) void load()
    if (props.online && !registrationBusy.value) void loadRegistrations()
  }, 5000)
})
onBeforeUnmount(() => {
  version++
  registrationVersion++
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
      <ElCheckbox v-model="excludeResumed">排除已恢复</ElCheckbox>
      <ElButton :loading="busy" :disabled="!online" @click="refresh()">刷新事件</ElButton>
    </div>
    <p class="field-help">
      项目启用 Hook 后，直接启动 Agent 会在首次事件时尝试接入。 展示已接收的项目 Hook
      事件；已关闭终端的记录默认收起，各组内最新事件在前。
    </p>
    <p v-if="error" class="form-error" role="alert">{{ error }}</p>
    <p v-if="registrationError" class="form-error" role="alert">{{ registrationError }}</p>
    <section v-if="scopedRegistrations.length" aria-label="手动启动的 Agent 会话">
      <h3>手动启动的 Agent 会话</h3>
      <p class="field-help">
        无法自动识别窗口时，请选择该会话所在的终端确认绑定；确认后发送下一条消息开始记录。
        手动会话事件会保留在历史中，未关联任务的事件不会改变控制器任务状态。
      </p>
      <component
        :is="group.closed ? 'details' : 'div'"
        v-for="group in registrationGroups"
        :key="String(group.closed)"
      >
        <summary v-if="group.closed">已关闭 / 已失效会话（{{ group.rows.length }}）</summary>
        <ElTable :data="group.rows" row-key="registration_id">
          <ElTableColumn label="Agent / 会话" min-width="220">
            <template #default="{ row }">
              <strong>{{ agentNames[row.agent as keyof typeof agentNames] }}</strong>
              <small class="hook-detail">{{
                projects.find((p) => p.project_id === row.project_id)?.name || row.project_id
              }}</small>
              <small class="hook-detail">{{ row.session_id }}</small>
              <small class="hook-detail">进程 {{ row.process_id }}</small>
            </template>
          </ElTableColumn>
          <ElTableColumn label="接入状态" min-width="180">
            <template #default="{ row }">
              <span>{{ registrationLabels[row.status as keyof typeof registrationLabels] }}</span>
              <small v-if="row.reason" class="hook-detail">{{ row.reason }}</small>
            </template>
          </ElTableColumn>
          <ElTableColumn label="绑定终端" min-width="280">
            <template #default="{ row }">
              <template v-if="row.status === 'pending'">
                <ElSelect
                  v-model="selections[row.registration_id]"
                  :aria-label="`绑定终端 ${row.session_id}`"
                  placeholder="选择会话所在终端"
                  filterable
                  :disabled="!online || !!registrationBusy"
                >
                  <ElOption
                    v-for="t in candidates(row as HookRegistration)"
                    :key="t.terminal_id"
                    :value="t.terminal_id"
                    :label="t.display_name || t.title || t.terminal_id"
                  />
                </ElSelect>
                <ElButton
                  :disabled="!online || !!registrationBusy || !selections[row.registration_id]"
                  @click="bind(row as HookRegistration)"
                  >确认绑定</ElButton
                >
              </template>
              <template v-else>
                {{
                  terminalOptions.find((t) => t.id === row.terminal_id)?.name ||
                  row.terminal_id ||
                  '—'
                }}
              </template>
            </template>
          </ElTableColumn>
          <ElTableColumn label="操作" width="120">
            <template #default="{ row }">
              <ElButton
                v-if="row.status !== 'stale'"
                :disabled="!online || !!registrationBusy"
                @click="revoke(row as HookRegistration)"
                >解除绑定</ElButton
              >
            </template>
          </ElTableColumn>
        </ElTable>
      </component>
    </section>
    <component
      :is="group.closed ? 'details' : 'div'"
      v-for="group in eventGroups"
      :key="String(group.closed)"
    >
      <summary v-if="group.closed">已关闭终端事件（{{ group.rows.length }}）</summary>
      <ElTable :data="group.rows" empty-text="暂无 Hook 事件" row-key="id">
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
            ><span>{{ row.task_id || '手动会话' }}</span
            ><small class="hook-detail">{{ row.session_id }}</small></template
          ></ElTableColumn
        >
        <ElTableColumn label="接收时间" min-width="180"
          ><template #default="{ row }">{{ time(row.received_at) }}</template></ElTableColumn
        >
      </ElTable>
    </component>
    <div v-if="hasMore" class="pagination-footer">
      <ElButton :loading="busy" :disabled="!online" @click="load(true)">加载更早事件</ElButton>
    </div>
  </section>
</template>

<style scoped>
details {
  margin-top: 16px;
  border-top: 1px solid var(--el-border-color-lighter);
}
summary {
  padding: 12px 0;
  cursor: pointer;
  color: var(--el-text-color-secondary);
  font-weight: 500;
}
</style>
