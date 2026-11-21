<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ElButton } from 'element-plus'
import { formatTime, message } from '../domain'
import type { RequestApi } from '../types'
import StatusBadge from './StatusBadge.vue'

type MergeEntry = {
  id: string
  request_id: string | null
  title: string
  branch: string
  target: string
  source_sha: string | null
  result_sha: string | null
  integration_path: string | null
  detail: string
  status: string
  updated_at: string | null
  stash_state?: string | null
  last_action?: string | null
  attention?: { message: string; next_action: string | null } | null
}
type MergeEvent = {
  id: number
  operation_id: string
  action: string
  at: string
  stage: string
  detail: string
}
type MergeDetails = MergeEntry & { events: MergeEvent[] }

const props = defineProps<{ projectId: string; initialEntry: string; request: RequestApi }>()
const endpoint = `/api/projects/${encodeURIComponent(props.projectId)}/development/merges`
const entries = ref<MergeEntry[]>([])
const selected = ref(props.initialEntry)
const detail = ref<MergeDetails | null>(null)
const listError = ref('')
const detailError = ref('')
const loaded = ref(false)
let refreshing = false
let detailVersion = 0
let timer: ReturnType<typeof setInterval>

const labels: Record<string, string> = {
  queued: '已排队',
  submitting: '正在提交需求分支',
  committed: '已确定提交',
  pending: '待准备',
  starting_prepare: '正在读取主分支',
  preparing: '正在试合并',
  integrated: '试合并完成',
  repairing: 'Agent 正在修复冲突',
  rechecking: '正在验证集成版本',
  checking: '正在运行检查',
  ready: '待确认合入',
  confirming: '正在确认合入',
  merged: '已合入',
  conflict: '合并冲突',
  failed: '失败',
  interrupted: '操作中断',
}
const actions: Record<string, string> = {
  submit: '提交并申请合并',
  prepare: '重新准备合并',
  repair: '一键修复冲突',
  recheck: '修复后重新检查',
  confirm: '确认合入',
}
const phases = ['提交需求', '试合并并检查', '确认合入', '已合入']
const phaseByStatus: Record<string, number> = {
  submitting: 0,
  committed: 0,
  pending: 1,
  starting_prepare: 1,
  preparing: 1,
  integrated: 1,
  repairing: 1,
  rechecking: 1,
  checking: 1,
  conflict: 1,
  ready: 2,
  confirming: 2,
  merged: 3,
}
const displayLabels: Record<string, string> = {
  committed: '正在提交需求分支',
  starting_prepare: '正在试合并',
  integrated: '正在试合并',
  rechecking: '正在运行检查',
}
function statusLabel(entry: MergeEntry) {
  if (entry.attention && entry.status !== 'merged') return '需要处理'
  return displayLabels[entry.status] || labels[entry.status] || entry.status
}
function tone(entry: MergeEntry) {
  if (entry.attention || entry.status === 'failed') return 'red'
  if (entry.status === 'merged') return 'green'
  if (['conflict', 'ready', 'interrupted'].includes(entry.status)) return 'amber'
  return 'blue'
}
const currentPhase = computed(() => {
  const entry = detail.value
  if (!entry) return 0
  if (['prepare', 'repair', 'recheck'].includes(entry.attention?.next_action ?? ''))
    return 1
  if (entry.status in phaseByStatus) return phaseByStatus[entry.status]
  if (entry.last_action === 'confirm') return 2
  if (!entry.request_id) return 0
  return 1
})
const guidance = computed(() => {
  const entry = detail.value
  if (!entry) return ''
  if (entry.attention) return entry.attention.message
  switch (entry.status) {
    case 'ready':
      return '在飞书卡片点击「确认合入」。'
    case 'conflict':
      return '在飞书卡片点击「一键修复冲突」。'
    case 'failed':
      return entry.integration_path && entry.result_sha
        ? '查看检查输出，修复后在飞书卡片点击「修复后重新检查」。'
        : '查看操作记录，在飞书卡片重新准备合并。'
    case 'interrupted':
      return '查看操作记录，处理原因后在飞书卡片重试。'
    case 'pending':
      return '在飞书卡片点击「准备合并」。'
    default:
      return ''
  }
})
const showRepairPath = computed(
  () =>
    detail.value?.status === 'conflict' ||
    detail.value?.attention?.next_action === 'recheck' ||
    (detail.value?.status === 'failed' && !!detail.value.result_sha),
)
const history = computed(() => {
  const groups = new Map<string, { action: string; events: MergeEvent[] }>()
  for (const event of detail.value?.events || []) {
    const group = groups.get(event.operation_id)
    if (group) group.events.push(event)
    else groups.set(event.operation_id, { action: event.action, events: [event] })
  }
  return [...groups]
})
const visibleEntries = computed(() => {
  const current = detail.value
  if (current && !entries.value.some((entry) => entry.id === current.id))
    return [current, ...entries.value]
  return entries.value
})

const activeEntries = computed(() =>
  visibleEntries.value.filter((entry) => entry.status !== 'merged' || entry.attention),
)
const completedEntries = computed(() =>
  visibleEntries.value.filter((entry) => entry.status === 'merged' && !entry.attention),
)
const selectedId = computed(() => detail.value?.id || selected.value)

async function loadDetail() {
  const id = selected.value
  if (!id) return
  const version = ++detailVersion
  try {
    const result = await props.request<MergeDetails>(`${endpoint}/${encodeURIComponent(id)}`)
    if (version !== detailVersion) return
    detail.value = result
    detailError.value = ''
  } catch (err) {
    if (version === detailVersion) detailError.value = message(err)
  }
}
async function loadList() {
  try {
    entries.value = await props.request<MergeEntry[]>(endpoint)
    if (!selected.value) {
      selected.value = activeEntries.value[0]?.id || ''
    }
    listError.value = ''
  } catch (err) {
    listError.value = message(err)
  } finally {
    loaded.value = true
  }
}
async function refresh() {
  if (refreshing) return
  refreshing = true
  try {
    await Promise.all([loadList(), loadDetail()])
  } finally {
    refreshing = false
  }
}
watch(selected, () => {
  detail.value = null
  detailError.value = ''
  void loadDetail()
})
onMounted(() => {
  void refresh()
  timer = setInterval(() => void refresh(), 3000)
})
onBeforeUnmount(() => {
  clearInterval(timer)
  detailVersion++
})
</script>

<template>
  <section id="project-merge-history" class="panel merge-history" aria-labelledby="merge-heading">
    <header>
      <h3 id="merge-heading">合并申请</h3>
      <ElButton size="small" @click="refresh">刷新进度</ElButton>
    </header>
    <p v-if="listError" role="alert">{{ listError }}</p>
    <p v-else-if="!loaded">正在加载合并申请…</p>
    <p v-else-if="!visibleEntries.length">此项目还没有合并申请。</p>
    <div v-if="visibleEntries.length || selected" class="merge-layout">
      <nav v-if="visibleEntries.length" class="merge-list" aria-label="合并申请列表">
        <button
          v-for="entry in activeEntries"
          :key="entry.id"
          type="button"
          :aria-pressed="entry.id === selectedId"
          @click="selected = entry.id"
        >
          <span>{{ entry.title }}</span>
          <StatusBadge :label="statusLabel(entry)" :tone="tone(entry)" />
        </button>
        <details
          v-if="completedEntries.length"
          :open="completedEntries.some((entry) => entry.id === selectedId) || undefined"
        >
          <summary>已合入历史（{{ completedEntries.length }}）</summary>
          <button
            v-for="entry in completedEntries"
            :key="entry.id"
            type="button"
            :aria-pressed="entry.id === selectedId"
            @click="selected = entry.id"
          >
            <span>{{ entry.title }}</span>
            <StatusBadge :label="statusLabel(entry)" :tone="tone(entry)" />
          </button>
        </details>
      </nav>
      <div class="merge-content">
        <p v-if="detailError" role="alert">{{ detailError }}</p>
        <p v-else-if="selected && !detail">正在加载合并详情…</p>
        <article v-if="detail" :key="selected" class="merge-details" aria-label="合并详情">
          <h4>{{ detail.title }}</h4>
          <p class="merge-target">合入目标 · {{ detail.target }}</p>

          <ol class="merge-phases" aria-label="合并阶段">
            <li
              v-for="(phase, index) in phases"
              :key="phase"
              :aria-current="index === currentPhase ? 'step' : undefined"
              :class="{ 'phase-complete': index < currentPhase }"
            >
              {{ phase }}
            </li>
          </ol>

          <div class="merge-current" aria-label="当前状态">
            <div class="merge-status">
              <StatusBadge :label="statusLabel(detail)" :tone="tone(detail)" />
              <time
                v-if="detail.status === 'merged' && detail.updated_at"
                :datetime="detail.updated_at"
              >
                {{ formatTime(detail.updated_at) }}
              </time>
            </div>
            <p v-if="detail.status === 'ready' && !detail.attention">
              检查通过，等待合入 {{ detail.target }}。
            </p>
            <p v-if="guidance" :class="{ 'merge-blocked': detail.attention }">{{ guidance }}</p>
            <p v-if="showRepairPath && detail.integration_path">
              集成目录 <code>{{ detail.integration_path }}</code>
            </p>
          </div>

          <details class="merge-extra">
            <summary>提交与工作区</summary>
            <dl>
              <dt>需求分支</dt>
              <dd>
                <code>{{ detail.branch }}</code>
              </dd>
              <template v-if="detail.source_sha">
                <dt>需求提交</dt>
                <dd>
                  <code>{{ detail.source_sha }}</code>
                </dd>
              </template>
              <template v-if="detail.result_sha">
                <dt>集成提交</dt>
                <dd>
                  <code>{{ detail.result_sha }}</code>
                </dd>
              </template>
              <template v-if="detail.integration_path && !showRepairPath">
                <dt>集成目录</dt>
                <dd>
                  <code>{{ detail.integration_path }}</code>
                </dd>
              </template>
            </dl>
          </details>

          <details v-if="history.length || detail.detail" class="merge-extra">
            <summary>操作记录</summary>
            <section v-for="[operation, group] in history" :key="operation" class="merge-attempt">
              <h5>{{ actions[group.action] || group.action }}</h5>
              <ol>
                <li v-for="event in group.events" :key="event.id">
                  <time :datetime="event.at">{{ formatTime(event.at) }}</time>
                  <strong>{{ labels[event.stage] || event.stage }}</strong>
                  <pre v-if="event.detail">{{ event.detail }}</pre>
                </li>
              </ol>
            </section>
            <pre v-if="detail.detail && (!history.length || detail.stash_state === 'conflict')">{{
              detail.detail
            }}</pre>
          </details>
        </article>
      </div>
    </div>
  </section>
</template>

<style scoped>
.merge-history {
  margin-top: 14px;
  padding: 16px;
}
header,
.merge-list button,
.merge-status {
  display: flex;
  align-items: center;
  gap: 10px;
}
header,
.merge-list button {
  justify-content: space-between;
}
h3,
h4,
h5 {
  margin: 0;
}
.merge-layout {
  display: grid;
  grid-template-columns: minmax(12rem, 1fr) minmax(0, 2fr);
  gap: 16px;
  margin-top: 12px;
}
.merge-list {
  display: grid;
  align-content: start;
  gap: 4px;
  max-height: 22rem;
  overflow: auto;
}
.merge-list button {
  width: 100%;
  padding: 8px 10px;
  text-align: left;
  font: inherit;
  color: inherit;
  background: transparent;
  border: 1px solid transparent;
  border-radius: 6px;
  cursor: pointer;
}
.merge-list button:hover {
  background: var(--el-fill-color-light);
}
.merge-list button[aria-pressed='true'] {
  background: var(--el-color-primary-light-9);
  border-color: var(--el-color-primary-light-5);
}
.merge-list button span:first-child {
  min-width: 0;
  overflow-wrap: anywhere;
}
.merge-list button :deep(.status-badge) {
  flex-shrink: 0;
}
.merge-content {
  min-width: 0;
}
.merge-content:only-child {
  grid-column: 1 / -1;
}
.merge-details {
  border: 1px solid var(--el-border-color);
  border-radius: 8px;
  padding: 14px;
}
.merge-target {
  color: var(--el-text-color-secondary);
  margin: 4px 0 14px;
  overflow-wrap: anywhere;
}
.merge-phases {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 6px;
  list-style: none;
  padding: 0;
  margin: 0 0 14px;
}
.merge-phases li {
  border-top: 3px solid var(--el-border-color);
  padding-top: 7px;
  color: var(--el-text-color-secondary);
  font-size: 0.85em;
}
.merge-phases .phase-complete,
.merge-phases [aria-current='step'] {
  border-color: var(--el-color-primary);
}
.merge-phases [aria-current='step'] {
  color: var(--el-color-primary);
  font-weight: 700;
}
.merge-current {
  display: grid;
  gap: 6px;
  padding-bottom: 10px;
}
.merge-current p {
  margin: 0;
  overflow-wrap: anywhere;
}
.merge-blocked {
  font-weight: 600;
}
.merge-extra {
  border-top: 1px solid var(--el-border-color-lighter);
}
summary {
  padding: 8px 0;
  color: var(--el-text-color-secondary);
  cursor: pointer;
}
dl {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 4px 12px;
  margin: 0 0 8px;
}
dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.merge-attempt {
  margin: 8px 0;
}
.merge-attempt ol {
  margin: 6px 0 0;
  padding-inline-start: 18px;
}
.merge-attempt li {
  padding: 5px 0;
}
time {
  color: var(--el-text-color-secondary);
  font-size: 0.85em;
  margin-inline-end: 10px;
}
pre {
  margin: 4px 0 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  background: var(--el-fill-color-light);
  padding: 6px 8px;
  border-radius: 4px;
}
@media (max-width: 700px) {
  .merge-layout {
    grid-template-columns: minmax(0, 1fr);
    gap: 10px;
  }
  .merge-list {
    max-height: 10rem;
  }
}
</style>
