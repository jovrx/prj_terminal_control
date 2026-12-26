<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { ElButton, ElDialog, ElMessage, ElTag } from 'element-plus'
import { message } from '../domain'
import type { RequestApi } from '../types'

interface Attempt {
  task_id: string
  status: string
  summary: string
  created_at: string
  agent_verdict: string | null
  screenshot_status: string
  minimum_level: number | null
  verdict: string | null
  evidence: string
  check_status: string | null
  checks: { number: number; level: number; exit_code: number; seconds: number }[]
  git: {
    branch: string
    base: string
    head?: string
    commits: string[]
    files: string[]
    file_count: number
    stat: string
  } | null
  review: {
    task_id: string
    agent: string
    verdict: string | null
    status: string
    opinion: string
    screenshot_status: string
  } | null
  merge: { request_id: string; target: string; status: string } | null
}
interface Report {
  run_id: string
  status: string
  minimum_level: number | null
  requirement: string | null
  last_error: string
  versions: {
    step_no: number
    title: string
    instruction: string
    status: string
    retries: number
    attempts: Attempt[]
  }[]
}
const props = defineProps<{ runId: string; request: RequestApi }>()
const endpoint = `/api/autonomous-runs/${encodeURIComponent(props.runId)}/delivery`
const report = ref<Report>()
const open = ref(false)
const busy = ref(false)
const diff = ref<{ id: string; text: string; truncated: boolean }>()
const image = ref<{ id: string; url: string }>()
const labels: Record<string, string> = {
  PENDING: '待开发',
  RUNNING: '进行中',
  COMPLETED: '已验收',
  FAILED: '失败',
  WAITING_MANUAL: '等待人工',
  PAUSED: '已暂停',
  CANCELLED: '已取消',
  REVIEWING: '独立审查中',
}
const levels: Record<number, string> = { 3: '编译 / 规范', 4: '测试', 5: '功能验证' }
let generation = 0
function clear() {
  generation++
  busy.value = false
  if (image.value) URL.revokeObjectURL(image.value.url)
  image.value = undefined
  diff.value = undefined
  report.value = undefined
}
onBeforeUnmount(clear)
async function load(taskId?: string, screenshot = false) {
  const id = generation
  busy.value = true
  try {
    if (!taskId) {
      const data = await props.request<Report>(endpoint)
      if (id !== generation) return
      report.value = data
      open.value = true
    } else if (screenshot) {
      const png = await props.request<Blob>(
        `/api/tasks/${encodeURIComponent(taskId)}/screenshot`,
        {},
        'blob',
      )
      if (id !== generation) return
      if (image.value) URL.revokeObjectURL(image.value.url)
      image.value = { id: taskId, url: URL.createObjectURL(png) }
    } else {
      const patch = await props.request<{ text: string; truncated: boolean }>(
        `${endpoint}/${encodeURIComponent(taskId)}/diff`,
      )
      if (id === generation) diff.value = { id: taskId, ...patch }
    }
  } catch (err) {
    if (id === generation) ElMessage.error(message(err))
  } finally {
    if (id === generation) busy.value = false
  }
}
function download() {
  const blob = new Blob([JSON.stringify(report.value, null, 2)], { type: 'application/json' })
  const link = document.createElement('a')
  link.href = URL.createObjectURL(blob)
  link.download = `${props.runId}-delivery.json`
  link.click()
  setTimeout(() => URL.revokeObjectURL(link.href), 1000)
}
</script>
<template>
  <ElButton size="small" :loading="busy && !open" @click="load()">交付报告</ElButton>
  <ElDialog
    v-model="open"
    title="版本交付报告"
    width="min(840px, 95vw)"
    append-to-body
    destroy-on-close
    @closed="clear"
  >
    <div v-if="report" class="delivery">
      <div class="line">
        <strong>{{ report.run_id }} · {{ labels[report.status] || report.status }}</strong>
        <ElTag v-if="report.minimum_level">最低 L{{ report.minimum_level }}</ElTag>
        <ElButton size="small" :loading="busy" @click="load()">刷新报告</ElButton>
        <ElButton size="small" type="primary" @click="download">导出 JSON</ElButton>
      </div>
      <p v-if="report.requirement">原始需求：{{ report.requirement }}</p>
      <p v-if="report.last_error" class="error">待处理：{{ report.last_error }}</p>
      <small>仅展示验收证据，不执行合并。导出包含需求和审查摘要，不含差异正文及截图。</small>
      <article v-for="version in report.versions" :key="version.step_no">
        <div class="line">
          <strong>{{ version.step_no + 1 }} · {{ version.title }}</strong>
          <span>{{ labels[version.status] || version.status }}</span>
          <span v-if="version.retries">重试 {{ version.retries }} 次</span>
        </div>
        <pre>{{ version.instruction }}</pre>
        <section v-for="(a, index) in version.attempts" :key="a.task_id">
          <div class="line">
            <ElTag :type="a.verdict === 'PASS' ? 'success' : a.verdict ? 'danger' : 'info'">{{
              a.verdict ||
              (a.check_status && labels[a.check_status]) ||
              (a.status === 'COMPLETED' ? '待确认验收' : a.status)
            }}</ElTag>
            <b>第 {{ index + 1 }} 次</b><small>{{ a.task_id }} · {{ a.created_at }}</small>
          </div>
          <p v-if="a.agent_verdict">
            Agent 自报：{{ a.agent_verdict }}
            <span v-if="a.verdict === 'PASS' && !a.check_status">（仅自报，未独立验收）</span>
          </p>
          <pre v-if="a.summary">{{ a.summary }}</pre>
          <template v-if="a.git?.head">
            <p>分支 {{ a.git.branch }} · {{ a.git.file_count }} 个文件 · {{ a.git.stat }}</p>
            <code>{{ a.git.base }} → {{ a.git.head }}</code>
            <details>
              <summary>提交和文件列表</summary>
              <pre
                >{{ a.git.commits.join('\n') }}
{{ a.git.files.join('\n') }}</pre>
            </details>
            <ElButton size="small" :disabled="busy" @click="load(a.task_id)">查看差异</ElButton>
            <pre v-if="diff?.id === a.task_id" class="patch"
              >{{ diff.text }}{{ diff.truncated ? '\n（内容已截断）' : '' }}</pre>
          </template>
          <div v-for="c in a.checks" :key="c.number" :class="{ error: c.exit_code !== 0 }">
            #{{ c.number }} {{ a.minimum_level === 1 ? '项目检查' : levels[c.level] }} · 退出码
            {{ c.exit_code }} · {{ c.seconds }} 秒
          </div>
          <pre v-if="a.evidence">{{ a.evidence }}</pre>
          <template v-if="a.review">
            <b>独立审查 · {{ a.review.agent }} · {{ a.review.verdict || a.review.status }}</b>
            <small>{{ a.review.task_id }}</small>
            <pre>{{ a.review.opinion }}</pre>
          </template>
          <p v-if="a.merge">
            合并申请 {{ a.merge.request_id }} → {{ a.merge.target }} · {{ a.merge.status }}
          </p>
          <ElButton
            v-if="a.screenshot_status === 'captured'"
            size="small"
            :disabled="busy"
            @click="load(a.task_id, true)"
            >开发终端截图</ElButton
          >
          <ElButton
            v-if="a.review?.screenshot_status === 'captured'"
            size="small"
            :disabled="busy"
            @click="load(a.review.task_id, true)"
            >审查终端截图</ElButton
          >
          <img
            v-if="image && (image.id === a.task_id || image.id === a.review?.task_id)"
            :src="image.url"
            alt="任务完成截图"
          />
        </section>
      </article>
    </div>
  </ElDialog>
</template>
<style scoped>
.delivery {
  overflow-wrap: anywhere;
  line-height: 1.6;
}
.line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}
.line .el-button {
  margin: 0;
}
article {
  margin-top: 18px;
  padding: 16px;
  border: 1px solid var(--border);
  border-radius: 10px;
}
section {
  padding-top: 12px;
  border-top: 1px solid var(--border);
  margin-top: 12px;
}
pre {
  white-space: pre-wrap;
  font: inherit;
  margin: 8px 0;
}
.patch {
  max-height: 350px;
  overflow: auto;
  background: var(--surface-subtle);
  padding: 12px;
  font: 12px/1.6 monospace;
}
small {
  display: block;
  color: var(--text-secondary);
}
summary {
  cursor: pointer;
  margin: 8px 0;
}
.error {
  color: var(--danger);
}
img {
  display: block;
  width: 100%;
  margin-top: 12px;
}
</style>
