<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  ElButton,
  ElButtonGroup,
  ElDrawer,
  ElInput,
  ElMessage,
  ElMessageBox,
  ElOption,
  ElPagination,
  ElSelect,
} from 'element-plus'
import { Monitor, RefreshCw, Send, TerminalSquare } from 'lucide-vue-next'
import { agentNames, formatTime, message, statusNames, statusTone } from '../domain'
import RolePicker from './RolePicker.vue'
import PlacementPicker from './PlacementPicker.vue'
import type { AgentRole, Placement, FleetMachine, FleetTask, FleetTaskDetail, RequestApi, TaskTimeRange } from '../types'
import StatusBadge from './StatusBadge.vue'
import TaskTimeline from './TaskTimeline.vue'

const props = defineProps<{ request: RequestApi; initialTask?:string;initialNode?:string }>()
const machines = ref<FleetMachine[]>([])
const machineId = ref('')
const projectId = ref('')
const terminalId = ref('')
const instruction = ref('')
const role = ref<AgentRole | null>(null)
const pinned = ref<Placement | null>(null)
watch([machineId, projectId, terminalId], () => { pinned.value = null }, { flush: 'sync' })
function choose(candidate: Placement) {
  machineId.value = candidate.machine_id
  projectId.value = candidate.project_id
  terminalId.value = candidate.terminal_id
  pinned.value = candidate
}
const inventoryError = ref('')
const refreshing = ref(false)
const submitting = ref(false)
const submission = ref<{ body: string; id: string }>()
const machine = computed(() => machines.value.find((entry) => entry.machine_id === machineId.value))
const terminals = computed(
  () =>
    machine.value?.terminals.filter((terminal) => terminal.project_id === projectId.value) ?? [],
)
const terminal = computed(() =>
  terminals.value.find((entry) => entry.terminal_id === terminalId.value),
)
const draft = computed(() => {
  if (!machine.value || !terminal.value || !instruction.value.trim()) return null
  return {
    machine_id: machine.value.machine_id,
    project_id: projectId.value,
    terminal_id: terminal.value.terminal_id,
    agent: terminal.value.agent,
    instruction: instruction.value.trim(),
    target_stamp: pinned.value?.target_stamp,
    role: role.value ? { role_id: role.value.role_id, revision: role.value.revision } : undefined,
  }
})
const retrying = computed(
  () => !!draft.value && submission.value?.body === JSON.stringify(draft.value),
)
const canSubmit = computed(
  () =>
    !!draft.value &&
    (!pinned.value || pinned.value.agent === terminal.value?.agent) &&
    instruction.value.trim().length + (role.value?.prefix.length || 0) <= 1000 &&
    (retrying.value ||
      (!inventoryError.value && !!machine.value?.online && !!terminal.value?.ready)),
)

const records = ref<FleetTask[]>([])
const recordMachine = ref('')
const recordView = ref<'list' | 'timeline'>('list')
const recordStatus = ref<FleetTask['status'] | ''>('')
const timelineRange = ref<TaskTimeRange | null>(null)
const recordError = ref('')
const recordsLoading = ref(false)
const count = ref(0)
const page = ref(1)
const pageSize = computed(() => (recordView.value === 'timeline' ? 24 : 15))
const taskDate = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'short' })
const selectedTaskId = ref('')
const selectedNodeId = ref('')
const detail = ref<FleetTaskDetail | null>(null)
const detailError = ref('')
const screenshotUrl = ref('')
const screenshotLoading = ref(false)
const stopping = ref(false)
const canStop = computed(() => {
  const task = detail.value
  if (!task || task.finished || task.stopping || inventoryError.value) return false
  return (
    !task.sent || !!machines.value.find((entry) => entry.machine_id === task.machine_id)?.can_stop
  )
})

let timer: ReturnType<typeof setInterval>
let disposed = false
let listRequest = 0
let detailRequest = 0
let imageRequest = 0

watch(
  machineId,
  () => {
    projectId.value = ''
    terminalId.value = ''
  },
  { flush: 'sync' },
)
watch(
  projectId,
  () => {
    terminalId.value = ''
  },
  { flush: 'sync' },
)
const recordFilters = [recordMachine, recordView, recordStatus, timelineRange] as const
watch(
  recordFilters,
  () => {
    page.value = 1
    records.value = []
    count.value = 0
  },
  { flush: 'sync' },
)
watch([page, ...recordFilters], () => {
  void loadRecords()
})

function statusText(task: FleetTask) {
  if (task.status === 'PENDING') return '待派发'
  if (task.status === 'REJECTED') return '未受理'
  if (task.status === 'CANCELLED' && task.source !== 'node') return '已停止跟踪'
  return statusNames[task.status]
}

const sourceNames: Record<FleetTask['source'], string> = {
  feishu: '飞书',
  web: 'Web',
  fleet_autonomous: '自动开发',
  node: '节点本机',
}

function tone(task: FleetTask) {
  if (task.status === 'PENDING') return 'neutral'
  if (task.status === 'REJECTED') return 'red'
  return statusTone(task.status)
}

function taskTime(task: FleetTask) {
  return taskDate.format(task.created_at * 1000)
}

async function loadInventory() {
  try {
    const result = await props.request<FleetMachine[]>('/api/fleet/machines')
    if (disposed) return
    machines.value = result
    if (!machineId.value) machineId.value = result[0]?.machine_id ?? ''
    if (
      projectId.value &&
      !machine.value?.projects.some((project) => project.project_id === projectId.value)
    )
      projectId.value = ''
    if (terminalId.value && !terminal.value) terminalId.value = ''
    inventoryError.value = ''
  } catch (error) {
    if (!disposed) inventoryError.value = message(error)
  }
}

async function loadRecords() {
  const generation = ++listRequest
  const params = new URLSearchParams({
    limit: String(pageSize.value),
    offset: String((page.value - 1) * pageSize.value),
  })
  if (recordMachine.value) params.set('machine_id', recordMachine.value)
  if (recordView.value === 'timeline') {
    if (timelineRange.value) {
      params.set('from_time', String(timelineRange.value.start / 1000))
      params.set('to_time', String(timelineRange.value.end / 1000))
    }
    if (recordStatus.value) params.set('status', recordStatus.value)
  }
  recordsLoading.value = true
  try {
    const result = await props.request<{ tasks: FleetTask[]; total: number }>(
      `/api/fleet/tasks?${params}`,
    )
    if (generation !== listRequest || disposed) return
    records.value = result.tasks
    count.value = result.total
    recordError.value = ''
  } catch (error) {
    if (generation === listRequest && !disposed) recordError.value = message(error)
  } finally {
    if (generation === listRequest && !disposed) recordsLoading.value = false
  }
}

async function loadDetail() {
  if (!selectedTaskId.value || stopping.value) return
  const generation = ++detailRequest
  const id = encodeURIComponent(selectedTaskId.value)
  const prefix = selectedNodeId.value
    ? `/api/fleet/nodes/${encodeURIComponent(selectedNodeId.value)}`
    : '/api/fleet'
  try {
    const task = await props.request<FleetTaskDetail>(`${prefix}/tasks/${id}`)
    if (generation !== detailRequest || disposed) return
    detail.value = task
    detailError.value = ''
    if (!task.has_screenshot) clearImage()
  } catch (error) {
    if (generation === detailRequest && !disposed) detailError.value = message(error)
  }
}

async function refresh() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    await Promise.all([loadInventory(), loadRecords(), loadDetail()])
  } finally {
    refreshing.value = false
  }
}

function clearImage() {
  imageRequest++
  if (screenshotUrl.value) URL.revokeObjectURL(screenshotUrl.value)
  screenshotUrl.value = ''
  screenshotLoading.value = false
}

function closeTask() {
  detailRequest++
  selectedTaskId.value = ''
  selectedNodeId.value = ''
  detail.value = null
  detailError.value = ''
  clearImage()
}

function openTask(task: FleetTask) {
  closeTask()
  selectedTaskId.value = task.task_id
  selectedNodeId.value = task.source === 'node' ? task.machine_id : ''
  void loadDetail()
}

async function submit() {
  const target = draft.value
  if (!canSubmit.value || !target || submitting.value) return
  submitting.value = true
  try {
    const body = JSON.stringify(target)
    if (body !== submission.value?.body) submission.value = { body, id: crypto.randomUUID() }
    const task = await props.request<FleetTaskDetail>('/api/fleet/tasks', {
      method: 'POST',
      body: JSON.stringify({ ...target, request_id: submission.value.id }),
    })
    if (disposed) return
    submission.value = undefined
    instruction.value = ''
    role.value = null
    pinned.value = null
    openTask(task)
    recordMachine.value = ''
    page.value = 1
    await Promise.all([loadRecords(), loadInventory()])
    ElMessage.success('任务已排队')
  } catch (error) {
    if (!disposed) ElMessage.error(message(error))
  } finally {
    submitting.value = false
  }
}

async function stopTask() {
  const task = detail.value
  if (!canStop.value || !task || stopping.value) return
  try {
    await ElMessageBox.confirm('排队中的任务将撤回。已启动的 Agent 会继续运行。', '确认停止跟踪', {
      confirmButtonText: '停止跟踪',
      cancelButtonText: '返回',
      type: 'warning',
    })
  } catch {
    return
  }
  if (disposed || selectedTaskId.value !== task.task_id) return
  stopping.value = true
  detailRequest++
  try {
    const result = await props.request<{ task: FleetTaskDetail; message: string }>(
      `/api/fleet/tasks/${encodeURIComponent(task.task_id)}/stop-tracking`,
      { method: 'POST' },
    )
    if (disposed) return
    if (selectedTaskId.value === task.task_id) detail.value = result.task
    ElMessage.success(result.message)
    await loadRecords()
  } catch (error) {
    if (!disposed) ElMessage.error(message(error))
  } finally {
    stopping.value = false
  }
}

async function showScreenshot() {
  if (!detail.value?.has_screenshot || screenshotLoading.value) return
  const id = selectedTaskId.value
  const generation = ++imageRequest
  screenshotLoading.value = true
  try {
    const png = await props.request<Blob>(
      `/api/fleet/tasks/${encodeURIComponent(id)}/screenshot`,
      {},
      'blob',
    )
    if (!disposed && generation === imageRequest) screenshotUrl.value = URL.createObjectURL(png)
  } catch (error) {
    if (!disposed && generation === imageRequest) ElMessage.error(message(error))
  } finally {
    if (generation === imageRequest) screenshotLoading.value = false
  }
}

onMounted(() => {
  if(props.initialTask){
    selectedTaskId.value=props.initialTask
    selectedNodeId.value=props.initialNode || ''
    void loadDetail()
  }
  void refresh()
  timer = setInterval(() => {
    void refresh()
  }, 3000)
})
onBeforeUnmount(() => {
  disposed = true
  clearInterval(timer)
  clearImage()
})
</script>

<template>
  <div class="fleet-layout">
    <div class="fleet-workspace">
      <section class="panel fleet-panel">
        <div class="section-heading fleet-heading">
          <h2>机器</h2>
          <ElButton size="small" :loading="refreshing" @click="refresh">
            <RefreshCw :size="14" />刷新
          </ElButton>
        </div>
        <p v-if="inventoryError" role="alert" class="fleet-error">{{ inventoryError }}</p>
        <p v-if="!machines.length && refreshing" class="fleet-muted">正在加载机器…</p>
        <div class="machine-list">
          <button
            v-for="entry in machines"
            :key="entry.machine_id"
            class="machine-choice"
            :class="{ 'is-selected': entry.machine_id === machineId }"
            :aria-pressed="entry.machine_id === machineId"
            :disabled="submitting"
            @click="machineId = entry.machine_id"
          >
            <Monitor :size="19" />
            <span class="machine-label">
              <strong>{{ entry.name }}</strong>
              <small>{{ entry.machine_id }}{{ entry.local ? ' · 网关本机' : '' }}</small>
            </span>
            <StatusBadge
              :label="entry.online ? '在线' : '离线'"
              :tone="entry.online ? 'green' : 'neutral'"
            />
          </button>
        </div>
      </section>

      <section class="panel fleet-panel">
        <div class="section-heading fleet-heading">
          <h2>派发任务</h2>
          <span v-if="machine" class="fleet-muted">{{ machine.name }}</span>
        </div>
        <p v-if="machine && !machine.online" class="fleet-muted">
          {{
            machine.last_seen
              ? `节点离线，上次连接 ${formatTime(machine.last_seen)}`
              : '等待节点首次接入'
          }}
        </p>
        <RolePicker v-model="role" :request="request" :disabled="submitting" />
        <PlacementPicker :role="role" :machines="machines" :request="request" :disabled="submitting || !!inventoryError" @choose="choose" />
        <p v-if="pinned" class="fleet-muted">已锁定推荐工作区 · {{ pinned.agent }}，变更或离线时不会转派。</p>
        <form class="dispatch-form" @submit.prevent="submit">
          <div class="dispatch-target">
            <label>
              <span>项目</span>
              <ElSelect
                v-model="projectId"
                aria-label="项目"
                placeholder="选择项目"
                :disabled="!machine?.projects.length || submitting"
              >
                <ElOption
                  v-for="project in machine?.projects"
                  :key="project.project_id"
                  :value="project.project_id"
                  :label="project.name"
                />
              </ElSelect>
            </label>
            <label>
              <span>终端</span>
              <ElSelect
                v-model="terminalId"
                aria-label="终端"
                placeholder="选择终端"
                :disabled="!terminals.length || submitting"
              >
                <ElOption
                  v-for="entry in terminals"
                  :key="entry.terminal_id"
                  :value="entry.terminal_id"
                  :label="`${entry.name} · ${agentNames[entry.agent]}${entry.ready ? '' : ' · 暂不可用'}`"
                  :disabled="!entry.ready"
                />
              </ElSelect>
            </label>
          </div>
          <p v-if="machine?.online && !machine.projects.length" class="fleet-muted">
            请在目标机器登记项目并分配终端。
          </p>
          <p v-else-if="machine?.online && projectId && !terminals.length" class="fleet-muted">
            此项目尚无可见终端。
          </p>
          <label>
            <span>任务内容</span>
            <ElInput
              v-model="instruction"
              aria-label="任务内容"
              type="textarea"
              :rows="4"
              :maxlength="1000 - (role?.prefix.length || 0)"
              show-word-limit
              :disabled="submitting"
            />
          </label>
          <div class="dispatch-actions">
            <ElButton
              native-type="submit"
              type="primary"
              :loading="submitting"
              :disabled="!canSubmit"
            >
              <Send :size="15" />{{ retrying && !submitting ? '重试提交' : '提交任务' }}
            </ElButton>
          </div>
        </form>
      </section>
    </div>

    <section class="panel fleet-panel">
      <div class="section-heading fleet-heading fleet-records-heading">
        <h2>
          多机任务 <span v-if="recordView === 'list'" class="section-meta">{{ count }} 条记录</span>
        </h2>
        <div class="fleet-record-controls">
          <ElSelect
            v-model="recordMachine"
            aria-label="按机器筛选任务"
            placeholder="全部机器"
            class="machine-filter"
          >
            <ElOption value="" label="全部机器" />
            <ElOption
              v-for="entry in machines"
              :key="entry.machine_id"
              :value="entry.machine_id"
              :label="entry.name"
            />
          </ElSelect>
          <ElSelect
            v-if="recordView === 'timeline'"
            v-model="recordStatus"
            aria-label="筛选多机任务状态"
            class="machine-filter"
          >
            <ElOption value="" label="全部状态" />
            <ElOption value="PENDING" label="待派发" />
            <ElOption value="REJECTED" label="未受理" />
            <ElOption v-for="(label, key) in statusNames" :key="key" :value="key" :label="label" />
          </ElSelect>
          <ElButtonGroup aria-label="多机任务视图">
            <ElButton
              size="small"
              :type="recordView === 'list' ? 'primary' : 'default'"
              :aria-pressed="recordView === 'list'"
              @click="recordView = 'list'"
              >列表</ElButton
            >
            <ElButton
              size="small"
              :type="recordView === 'timeline' ? 'primary' : 'default'"
              :aria-pressed="recordView === 'timeline'"
              @click="recordView = 'timeline'"
              >执行时间轴</ElButton
            >
          </ElButtonGroup>
        </div>
      </div>
      <p v-if="recordError" role="alert" class="fleet-error">{{ recordError }}</p>
      <TaskTimeline
        v-if="recordView === 'timeline'"
        class="fleet-timeline"
        :tasks="records"
        :loading="recordsLoading"
        :pagination="{ page, size: pageSize, total: count }"
        fleet
        @inspect="openTask"
        @range="timelineRange = $event"
        @page="page = $event"
      />
      <div v-else-if="records.length" class="task-table-scroll">
        <table class="task-table">
          <thead>
            <tr>
              <th scope="col">任务</th>
              <th scope="col">机器与项目</th>
              <th scope="col">来源</th>
              <th scope="col">状态</th>
              <th scope="col">提交时间</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="task in records" :key="`${task.source}:${task.machine_id}:${task.task_id}`">
              <td>
                <button class="text-action task-link" @click="openTask(task)">
                  {{ task.instruction }}
                </button>
              </td>
              <td>{{ task.machine_name }} · {{ task.project_name || '未分组' }}</td>
              <td>{{ sourceNames[task.source] }}</td>
              <td><StatusBadge :label="statusText(task)" :tone="tone(task)" /></td>
              <td>{{ taskTime(task) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else-if="!refreshing && !recordError" class="fleet-muted">暂无任务记录。</p>
      <div v-if="recordView === 'list' && count > pageSize" class="pagination-footer">
        <ElPagination
          v-model:current-page="page"
          :page-size="pageSize"
          :total="count"
          layout="prev, pager, next"
        />
      </div>
    </section>

    <ElDrawer
      :model-value="!!selectedTaskId"
      title="多机任务详情"
      size="min(100%, 620px)"
      @update:model-value="
        (open) => {
          if (!open) closeTask()
        }
      "
    >
      <p v-if="detailError" role="alert" class="fleet-error">{{ detailError }}</p>
      <div v-if="detail" class="fleet-detail">
        <div>
          <StatusBadge :label="statusText(detail)" :tone="tone(detail)" />
          <span class="fleet-muted">{{ detail.task_id.slice(0, 8) }}</span>
        </div>
        <div class="detail-target">
          <TerminalSquare :size="17" />
          {{ detail.machine_name }} · {{ detail.project_name || '未分组' }} ·
          {{ detail.terminal_name || detail.terminal_id }} · {{ agentNames[detail.agent] }}
        </div>
        <section>
          <h3>任务内容</h3>
          <pre>{{ detail.instruction }}</pre>
        </section>
        <section v-if="detail.result">
          <h3>{{ detail.source === 'node' ? '结果摘要' : '结果' }}</h3>
          <pre>{{ detail.result }}</pre>
        </section>
        <ElButton
          v-if="detail.has_screenshot && !screenshotUrl"
          :loading="screenshotLoading"
          @click="showScreenshot"
          >查看结果截图</ElButton
        >
        <img
          v-if="screenshotUrl"
          class="fleet-screenshot"
          :src="screenshotUrl"
          alt="任务结果截图"
        />
        <p v-if="detail.stopping" class="fleet-muted">正在等待执行节点确认停止跟踪。</p>
        <ElButton
          v-else-if="detail.source !== 'node' && !detail.finished"
          :loading="stopping"
          :disabled="!canStop"
          @click="stopTask"
          >停止跟踪</ElButton
        >
      </div>
      <p v-else-if="!detailError" class="fleet-muted">正在加载任务…</p>
    </ElDrawer>
  </div>
</template>

<style scoped>
.fleet-layout,
.fleet-workspace,
.dispatch-form,
.fleet-detail {
  display: grid;
  gap: 16px;
}
.fleet-layout {
  grid-template-columns: minmax(0, 1fr);
}
.fleet-workspace {
  grid-template-columns: minmax(235px, 0.85fr) minmax(0, 1.65fr);
  align-items: start;
}
.fleet-panel {
  min-width: 0;
  padding: 20px;
}
.fleet-heading {
  padding: 0;
  margin-bottom: 16px;
}
.fleet-records-heading,
.fleet-record-controls {
  flex-wrap: wrap;
  gap: 10px;
}
.fleet-record-controls {
  display: flex;
  align-items: center;
}
.fleet-timeline {
  padding: 0;
}
.machine-list {
  display: grid;
  gap: 8px;
  max-height: 380px;
  overflow: auto;
}
.machine-choice {
  min-width: 0;
  width: 100%;
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--surface);
  color: var(--ink);
  text-align: left;
  cursor: pointer;
}
.machine-choice.is-selected {
  background: var(--accent-soft);
  border-color: var(--brand-accent);
}
.machine-label {
  display: grid;
  gap: 3px;
  overflow-wrap: anywhere;
}
.machine-label small,
.fleet-muted {
  color: var(--el-text-color-secondary);
  font-size: 13px;
}
.fleet-error {
  color: var(--el-color-danger);
  overflow-wrap: anywhere;
}
.dispatch-target {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
.dispatch-form label {
  display: grid;
  gap: 6px;
  font-size: 13px;
  min-width: 0;
}
.dispatch-actions {
  display: flex;
  justify-content: flex-end;
}
.machine-filter {
  width: min(170px, 42%);
}
.task-link {
  display: block;
  max-width: 300px;
  text-align: left;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.detail-target {
  display: flex;
  gap: 8px;
  align-items: center;
  overflow-wrap: anywhere;
}
.detail-target svg {
  flex: none;
}
.fleet-detail {
  justify-items: start;
}
.fleet-detail section {
  width: 100%;
  min-width: 0;
}
.fleet-detail h3 {
  font-size: 14px;
  margin: 0 0 8px;
}
.fleet-detail pre {
  margin: 0;
  padding: 12px;
  background: var(--accent-soft);
  border-radius: 8px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.fleet-screenshot {
  display: block;
  max-width: 100%;
  height: auto;
  border: 1px solid var(--line);
  border-radius: 8px;
}
@media (max-width: 800px) {
  .fleet-workspace {
    grid-template-columns: 1fr;
  }
}
@media (max-width: 520px) {
  .dispatch-target {
    grid-template-columns: 1fr;
  }
}
</style>
