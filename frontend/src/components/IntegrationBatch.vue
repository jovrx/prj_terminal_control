<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElButton, ElDialog, ElMessageBox } from 'element-plus'
import type { AutonomousRun, RequestApi } from '../types'
import { message } from '../domain'

interface Preview {
  sources: { run_id: string; branch: string; head: string; minimum_level: number }[]
  target: string
  target_sha: string
  token: string
  overlap: string[]
  overlap_count: number
  check_count: number
}
const states = {
  ready: '等待确认',
  merged: '已合入',
  conflict: '存在冲突',
  failed: '未通过检查',
  preparing: '准备中',
}
interface Batch extends Preview {
  request_id: string
  status: keyof typeof states
  result_sha: string | null
  detail: string
  integration_path: string
  repair_pool_id?: string
}
const props = defineProps<{ runs: AutonomousRun[]; projectId: string; request: RequestApi }>()
const root = `/api/projects/${encodeURIComponent(props.projectId)}/integrations`
const eligible = computed(() =>
  props.runs.filter((r) => r.status === 'COMPLETED' && (r.minimum_level || 1) >= 2),
)
const selected = ref<string[]>([])
const preview = ref<Preview | null>(null)
const history = ref<Batch[]>([])
const busy = ref(false),
  opened = ref(false),
  error = ref('')
async function perform(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await action()
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
function load() {
  opened.value = true
  void perform(async () => {
    history.value = await props.request<Batch[]>(root)
  })
}
function post<T>(path: string, data: unknown) {
  return props.request<T>(root + path, {
    method: 'POST',
    body: JSON.stringify(data),
    timeoutMs: 600000,
  })
}
function inspect() {
  preview.value = null
  void perform(async () => {
    preview.value = await post<Preview>('/preview', { run_ids: selected.value })
  })
}
function show(result: Batch) {
  history.value = [result, ...history.value.filter((b) => b.request_id !== result.request_id)]
}
function prepare() {
  const data = preview.value
  if (!data) return
  preview.value = null
  void perform(async () => {
    show(await post<Batch>('', { run_ids: selected.value, token: data.token }))
    selected.value = []
  })
}
function repair(item: Batch) {
  void perform(async () => {
    const result = await post<{ pool_id: string }>(`/${item.request_id}/repair-task`, {})
    item.repair_pool_id = result.pool_id
  })
}
async function confirm(item: Batch) {
  try {
    await ElMessageBox.confirm(
      `确认将 ${item.result_sha} 合入 ${item.target}？本机主分支将更新，系统不会推送远端。`,
      '确认更新主分支',
      { type: 'warning', confirmButtonText: '更新主分支', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  await perform(async () => {
    show(
      await post<Batch>(`/${item.request_id}/confirm`, {
        target_sha: item.target_sha,
        result_sha: item.result_sha,
      }),
    )
  })
}
</script>
<template>
  <ElButton size="small" @click="load">多分支集成</ElButton>
  <ElDialog
    v-model="opened"
    title="多分支集成"
    width="min(720px,95vw)"
    append-to-body
    :close-on-click-modal="false"
  >
    <p>选择 2–12 个通过 L2 及以上验收的计划，包含全部前置计划。每个计划需使用不同的受管工作区。</p>
    <div class="choices">
      <label v-for="run in eligible" :key="run.run_id">
        <input
          v-model="selected"
          :disabled="busy || (selected.length >= 12 && !selected.includes(run.run_id))"
          type="checkbox"
          :value="run.run_id"
          @change="preview = null"
        />
        {{ run.steps[0]?.title }} · {{ run.run_id }} · L{{ run.minimum_level }}
      </label>
      <small v-if="!eligible.length">当前没有符合验收等级的已完成计划。</small>
    </div>
    <ElButton :disabled="busy || selected.length < 2" @click="inspect">预览集成</ElButton>
    <ElButton text :loading="busy" @click="load">刷新申请</ElButton>
    <p v-if="error" role="alert" class="form-error">{{ error }}</p>
    <article v-if="preview">
      <strong>合入 {{ preview.target }} · {{ preview.target_sha.slice(0, 12) }}</strong>
      <ol>
        <li v-for="s in preview.sources" :key="s.run_id">
          {{ s.run_id }} · {{ s.branch }} · {{ s.head }}
        </li>
      </ol>
      <p>重叠文件 {{ preview.overlap_count }} 个 · 集成检查 {{ preview.check_count }} 项</p>
      <pre v-if="preview.overlap.length">{{ preview.overlap.join('\n') }}</pre>
      <p>将在隔离工作区运行项目代码。仅对可信项目执行，检查通过后仍需单独确认。</p>
      <ElButton type="primary" :disabled="busy" @click="prepare">试合并并检查</ElButton>
    </article>
    <article v-for="item in history" :key="item.request_id">
      <strong
        >{{ states[item.status] }} · {{ item.target }} · {{ item.request_id.slice(0, 10) }}</strong
      >
      <ol>
        <li v-for="s in item.sources" :key="s.run_id">
          {{ s.run_id }} · L{{ s.minimum_level }} · {{ s.branch }} · {{ s.head }}
        </li>
      </ol>
      <small>{{ item.integration_path }}</small>
      <p v-if="item.result_sha">{{ item.target_sha }} → {{ item.result_sha }}</p>
      <pre v-if="item.detail">{{ item.detail }}</pre>
      <ElButton
        v-if="item.status === 'conflict' && !item.repair_pool_id"
        :disabled="busy"
        @click="repair(item)"
        >将修复任务加入任务池</ElButton
      >
      <p v-if="item.repair_pool_id">
        已创建修复模板 {{ item.repair_pool_id }}，请手动选择独立终端执行。
      </p>
      <ElButton
        v-if="item.status === 'ready'"
        type="danger"
        plain
        :disabled="busy"
        @click="confirm(item)"
        >确认合入</ElButton
      >
    </article>
  </ElDialog>
</template>
<style scoped>
.choices {
  display: grid;
  gap: 8px;
  margin: 12px 0;
  max-height: 180px;
  overflow: auto;
}
article {
  margin-top: 16px;
  border: 1px solid var(--border);
  border-radius: 10px;
  line-height: 1.65;
  padding: 14px;
  overflow-wrap: anywhere;
}
pre {
  max-height: 180px;
  overflow: auto;
  white-space: pre-wrap;
  font-size: 12px;
  background: var(--surface-subtle);
  padding: 8px;
}
</style>
