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
  recheck: '修复后重新检查',
  confirm: '确认合入',
}
function tone(status: string) {
  if (status === 'merged') return 'green'
  if (['conflict', 'ready', 'interrupted'].includes(status)) return 'amber'
  return status === 'failed' ? 'red' : 'blue'
}
const guidance = computed(() => {
  switch (detail.value?.status) {
    case 'ready':
      return '检查已通过，在飞书卡片点击「确认合入」。'
    case 'conflict':
      return '在集成目录解决冲突并提交，然后在飞书卡片点击「修复后重新检查」。'
    case 'failed':
    case 'interrupted':
      return '查看下方记录，处理失败原因后在飞书卡片重试。'
    default:
      return ''
  }
})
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
    <div v-if="visibleEntries.length" class="merge-list" aria-label="合并申请列表">
      <button
        v-for="entry in visibleEntries"
        :key="entry.id"
        type="button"
        :aria-pressed="entry.id === (detail?.id || selected)"
        @click="selected = entry.id"
      >
        <span
          ><strong>{{ entry.title }}</strong
          ><small>{{ entry.branch }} → {{ entry.target }}</small></span
        >
        <StatusBadge :label="labels[entry.status] || entry.status" :tone="tone(entry.status)" />
      </button>
    </div>
    <p v-if="detailError" role="alert">{{ detailError }}</p>
    <p v-else-if="selected && !detail">正在加载合并详情…</p>
    <article v-if="detail" class="merge-details" aria-label="合并详情">
      <header>
        <h4>{{ detail.title }}</h4>
        <StatusBadge :label="labels[detail.status] || detail.status" :tone="tone(detail.status)" />
      </header>
      <p v-if="guidance">{{ guidance }}</p>
      <dl v-if="detail.source_sha || detail.result_sha || detail.integration_path">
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
        <template v-if="detail.integration_path">
          <dt>集成目录</dt>
          <dd>
            <code>{{ detail.integration_path }}</code>
          </dd>
        </template>
      </dl>
      <section v-for="[operation, group] in history" :key="operation" class="merge-attempt">
        <h5>{{ actions[group.action] || group.action }}</h5>
        <ol>
          <li v-for="event in group.events" :key="event.id">
            <time :datetime="event.at">{{ formatTime(event.at) }}</time>
            <div>
              <strong>{{ labels[event.stage] || event.stage }}</strong>
              <pre v-if="event.detail">{{ event.detail }}</pre>
            </div>
          </li>
        </ol>
      </section>
      <pre v-if="detail.detail && !history.length">{{ detail.detail }}</pre>
    </article>
  </section>
</template>

<style scoped>
.merge-history {
  margin-top: 14px;
  padding: 16px;
}
header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}
h3,
h4,
h5 {
  margin: 0;
}
.merge-list {
  display: grid;
  gap: 4px;
  margin-top: 12px;
  max-height: 18rem;
  overflow: auto;
}
.merge-list button {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  text-align: left;
  font: inherit;
  color: inherit;
  background: transparent;
  border: 1px solid var(--el-border-color);
  border-radius: 6px;
  padding: 8px 12px;
  cursor: pointer;
}
.merge-list button[aria-pressed='true'] {
  border-color: var(--el-color-primary);
}
.merge-list small {
  display: block;
  color: var(--el-text-color-secondary);
  overflow-wrap: anywhere;
}
.merge-details {
  border-top: 1px solid var(--el-border-color);
  margin-top: 14px;
  padding-top: 14px;
}
dl {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 4px 12px;
}
dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.merge-attempt {
  margin-top: 16px;
}
ol {
  margin: 6px 0 0;
  padding-inline-start: 18px;
}
li {
  padding: 5px 0;
}
time {
  color: var(--el-text-color-secondary);
  font-size: 0.85em;
  margin-inline-end: 12px;
}
li div {
  display: inline;
}
pre {
  margin: 4px 0 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  background: var(--el-fill-color-light);
  padding: 6px 8px;
  border-radius: 4px;
}
</style>
