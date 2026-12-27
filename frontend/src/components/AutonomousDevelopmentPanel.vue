<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { ElButton, ElInput, ElMessage, ElOption, ElSelect, ElTag } from 'element-plus'
import { message } from '../domain'
import IntegrationBatch from './IntegrationBatch.vue'
import RunGraph from './RunGraph.vue'
import DeliveryReport from './DeliveryReport.vue'
import RoadmapDraftPanel from './RoadmapDraftPanel.vue'
import RolePicker from './RolePicker.vue'
import type { AgentRole, AutonomousRun, Project, RequestApi, RoadmapPlan, RoadmapSnapshot, TaskAgent, Terminal } from '../types'

const role = ref<AgentRole | null>(null)
const roleRef = computed(() => role.value ? { role_id: role.value.role_id, revision: role.value.revision } : undefined)
const props = defineProps<{ initialProject?: string; projects: Project[]; terminals: Terminal[]; online: boolean; request: RequestApi }>()
const runs = ref<AutonomousRun[]>([])
const dependsOn = ref<string[]>([])
const gate = ref('pass')
watch(dependsOn, value => { if (!value.length) gate.value = 'pass' })
const scheduledAt = ref('')
const maxMinutes = ref('')
function dispatchWindow() {
  const start = scheduledAt.value ? new Date(scheduledAt.value) : null
  if (start && !(start.getTime() > Date.now())) throw new Error('定时启动时间必须晚于当前时间')
  const limit = Number(maxMinutes.value)
  if (maxMinutes.value && (!Number.isInteger(limit) || limit < 1 || limit > 10080)) {
    throw new Error('派发时长须为 1 到 10080 之间的整数分钟')
  }
  return { scheduled_at: start?.toISOString(), max_run_minutes: limit || undefined }
}
function resetWindow() {
  scheduledAt.value = ''
  maxMinutes.value = ''
}
function runLabel(run: AutonomousRun) {
  return run.status === 'RUNNING' && run.scheduled_at && run.scheduled_at * 1000 > Date.now()
    ? '待定时启动' : statusLabel(run.status)
}
const predecessors = computed(() => runs.value.filter((run) => run.status !== 'CANCELLED'))
let latestRequest = 0
const roadmap = ref<RoadmapSnapshot | null>(null)
const loading = ref(false)
const roadmapLoading = ref(false)
const submitting = ref(false)
const planning = ref(false)
const planningPlanId = ref('')
const planningStatus = ref<RoadmapPlan['status'] | ''>('')
let planPollTimer: ReturnType<typeof setInterval> | null = null
let planPollBusy = false
const projectId = ref('')
const terminalId = ref('')
const agent = ref<TaskAgent>('codex')
const versionCount = ref('10')
const steps = reactive([{ title: '', instruction: '' }, { title: '', instruction: '' }])
const availableTerminals = computed(() => props.terminals.filter((terminal) => terminal.project_id === projectId.value && terminal.present))
const selectedProject = computed(() => props.projects.find((project) => project.project_id === projectId.value))
const roadmapSteps = computed(() => roadmap.value?.steps || [])
watch(projectId, () => {
  clearPlanPoll()
  role.value = null
  resetWindow()
  planningPlanId.value = ''
  dependsOn.value = []
  runs.value = []
  roadmap.value = null
  terminalId.value = availableTerminals.value[0]?.terminal_id || ''
  void Promise.all([loadRuns(), loadRoadmap()])
})
if (props.initialProject) projectId.value = props.initialProject
watch(availableTerminals, (value) => { if (!value.some((terminal) => terminal.terminal_id === terminalId.value)) terminalId.value = value[0]?.terminal_id || '' })
async function loadRuns(silent = false) {
  const id = projectId.value
  if (!id || !props.online) return
  const request = ++latestRequest
  loading.value = true
  try {
    const result = await props.request<AutonomousRun[]>(`/api/projects/${encodeURIComponent(id)}/autonomous-runs`)
    if (request === latestRequest && id === projectId.value) runs.value = result
  } catch (err) {
    if (!silent && request === latestRequest) ElMessage.error(message(err))
  } finally {
    if (request === latestRequest) loading.value = false
  }
}
const refreshRuns = setInterval(() => {
  if (!loading.value && !document.hidden && runs.value.some((run) => ['RUNNING', 'WAITING_MANUAL'].includes(run.status))) {
    void loadRuns(true)
  }
}, 5000)
onBeforeUnmount(() => clearInterval(refreshRuns))
async function loadRoadmap() {
  const id = projectId.value
  if (!id || !props.online) return
  roadmapLoading.value = true
  try {
    const result = await props.request<RoadmapSnapshot>(`/api/projects/${encodeURIComponent(id)}/roadmap`)
    if (id === projectId.value) roadmap.value = result
  } catch (err) {
    if (id === projectId.value) { roadmap.value = null; ElMessage.error(message(err)) }
  } finally { if (id === projectId.value) roadmapLoading.value = false }
}
function stepLabel(run: AutonomousRun, step: AutonomousRun['steps'][number]) {
  if (step.status === 'COMPLETED') return step.check_status === 'PASS' ? '已验收' : '已完成 · 仅自报'
  if (step.check_status === 'REVIEWING') return '独立审查中'
  if (step.status === 'PENDING') return '待执行'
  if (['FAILED', 'WAITING_MANUAL', 'CANCELLED'].includes(run.status)) return statusLabel(run.status)
  if (['RUNNING', 'PENDING'].includes(step.check_status || '')) return '命令验收中'
  return run.attempts?.some((a) => a.step_no === step.step_no) ? '重试中' : '执行中'
}
function addStep() { if (steps.length < 100) steps.push({ title: '', instruction: '' }) }
function removeStep(index: number) { if (steps.length > 1) steps.splice(index, 1) }
function statusLabel(status: AutonomousRun['status']) { return ({ RUNNING: '自动运行中', PAUSED: '已暂停', WAITING_MANUAL: '等待人工处理', FAILED: '失败，可重试', COMPLETED: '已完成', CANCELLED: '已取消' })[status] }
function clearPlanPoll() {
  if (planPollTimer !== null) {
    clearInterval(planPollTimer)
    planPollTimer = null
  }
  planPollBusy = false
}
function roadmapPlanLabel(status: RoadmapPlan['status'] | '') {
  if (!status) return ''
  const labels: Record<RoadmapPlan['status'], string> = {
    PLANNING: '规划中', PAUSED: '已暂停', RUNNING: '已生成，连续开发已启动', WAITING_MANUAL: '等待人工处理',
    FAILED: '规划失败', COMPLETED: '连续开发已完成', CANCELLED: '已取消',
  }
  return labels[status]
}
async function pollRoadmapPlan(planId: string) {
  if (planPollBusy || !props.online) return
  planPollBusy = true
  try {
    const plan = await props.request<RoadmapPlan>(`/api/roadmap-plans/${encodeURIComponent(planId)}`)
    if (planningPlanId.value !== planId) return
    planningStatus.value = plan.status
    if (['RUNNING', 'PAUSED', 'WAITING_MANUAL', 'FAILED', 'COMPLETED', 'CANCELLED'].includes(plan.status)) {
      clearPlanPoll()
      await Promise.all([loadRoadmap(), loadRuns()])
      if (plan.status === 'RUNNING') ElMessage.success('ROADMAP 已生成，连续开发已自动启动')
      else if (plan.status === 'FAILED') ElMessage.error(plan.last_error || '路线图规划失败')
    }
  } catch (err) {
    clearPlanPoll()
    ElMessage.error(message(err))
  } finally {
    planPollBusy = false
  }
}
function watchRoadmapPlan(planId: string) {
  clearPlanPoll()
  planningPlanId.value = planId
  planningStatus.value = 'PLANNING'
  planPollTimer = setInterval(() => { void pollRoadmapPlan(planId) }, 2000)
  void pollRoadmapPlan(planId)
}
async function planRoadmap() {
  if (!projectId.value || !terminalId.value) { ElMessage.warning('请先选择项目和可见终端'); return }
  const count = Number(versionCount.value)
  if (!Number.isInteger(count) || count < 1 || count > 100) { ElMessage.warning('版本数量必须是 1 到 100 之间的整数'); return }
  planning.value = true
  try {
    const plan = await props.request<RoadmapPlan>(`/api/projects/${encodeURIComponent(projectId.value)}/roadmap/plan`, {
      method: 'POST', body: JSON.stringify({ terminal_id: terminalId.value, agent: agent.value, version_count: count }),
    })
    ElMessage.success(`规划任务已发送（${plan.task_id}），完成后会自动启动连续开发`)
    watchRoadmapPlan(plan.plan_id)
  } catch (err) { ElMessage.error(message(err)) }
  finally { planning.value = false }
}
async function importRoadmap() {
  if (!projectId.value || !terminalId.value || !roadmapSteps.value.length) { ElMessage.warning('请先读取包含待开发版本的 ROADMAP.md'); return }
  submitting.value = true
  try {
    await props.request<AutonomousRun>(`/api/projects/${encodeURIComponent(projectId.value)}/autonomous-runs/from-roadmap`, {
      method: 'POST', body: JSON.stringify({ terminal_id: terminalId.value, agent: agent.value, ...dispatchWindow() }),
    })
    ElMessage.success(`已导入 ${roadmapSteps.value.length} 个版本并创建计划`)
    resetWindow()
    await loadRuns()
  } catch (err) { ElMessage.error(message(err)) }
  finally { submitting.value = false }
}
function draftStarted() {
  resetWindow()
  dependsOn.value = []
  void loadRuns()
}
async function start() {
  if (!projectId.value || !terminalId.value || steps.some((step) => !step.title.trim() || !step.instruction.trim())) { ElMessage.warning('请选择项目和终端，并填写每个版本的标题与需求'); return }
  submitting.value = true
  try {
    await props.request<AutonomousRun>(`/api/projects/${encodeURIComponent(projectId.value)}/autonomous-runs`, { method: 'POST', body: JSON.stringify({ terminal_id: terminalId.value, agent: agent.value, steps, role: roleRef.value, dependency_gate: dependsOn.value.length ? gate.value : undefined, depends_on: dependsOn.value, ...dispatchWindow() }) })
    resetWindow()
    dependsOn.value = []
    ElMessage.success('计划已创建，验收通过后才会进入下一版')
    steps.splice(0, steps.length, { title: '', instruction: '' }, { title: '', instruction: '' })
    await loadRuns()
  } catch (err) { ElMessage.error(message(err)) }
  finally { submitting.value = false }
}
onBeforeUnmount(clearPlanPoll)
async function operate(run: AutonomousRun, action: 'pause' | 'resume' | 'cancel') {
  try { await props.request<AutonomousRun>(`/api/autonomous-runs/${encodeURIComponent(run.run_id)}/${action}`, { method: 'POST' }); await loadRuns() }
  catch (err) { ElMessage.error(message(err)) }
}
</script>
<template>
  <div class="autonomous-layout">
    <section class="panel autonomous-builder">
      <div class="section-heading"><h2>启动连续版本开发</h2><span class="section-meta">共用当前终端会话</span></div>
      <p class="autonomous-help">可先确认规划草案，也可直接执行路线图或手动计划。每版末行需为 TERMLOOPER: PASS，已配置的本机检查也必须通过。未配置检查时仅依据 Agent 声明。</p>
      <div class="autonomous-form">
        <label>项目<ElSelect v-model="projectId" placeholder="选择项目"><ElOption v-for="project in projects" :key="project.project_id" :label="project.name" :value="project.project_id" /></ElSelect></label>
        <label>终端<ElSelect v-model="terminalId" placeholder="选择项目终端" :disabled="!projectId"><ElOption v-for="terminal in availableTerminals" :key="terminal.terminal_id" :label="terminal.display_name || terminal.title" :value="terminal.terminal_id" /></ElSelect></label>
        <label>Agent<ElSelect v-model="agent"><ElOption label="Codex" value="codex" /><ElOption label="Claude Code" value="claude" /><ElOption label="DeepSeek Harness" value="deepseek" /></ElSelect></label>
      </div>
      <div class="autonomous-form dispatch-window">
        <label>定时启动（本地时间）<ElInput v-model="scheduledAt" type="datetime-local" /></label>
        <label>派发时长（分钟）<ElInput v-model="maxMinutes" type="number" min="1" max="10080" placeholder="不限" /></label>
      </div>
      <small class="autonomous-help">留空立即启动、不限时。到期只停止派发新版本，不中断当前任务。</small>
      <RunGraph v-if="runs.length" :key="projectId" v-model="dependsOn" :runs="runs" :status-label="statusLabel" @retry="operate($event,'resume')" />
      <label v-if="predecessors.length" class="autonomous-help">前置计划（仅草案和手动计划，全部验收后启动，不自动合并）
        <ElSelect v-model="dependsOn" multiple collapse-tags :multiple-limit="20" placeholder="选择同项目的前置计划">
          <ElOption v-for="prior in predecessors" :key="prior.run_id" :value="prior.run_id"
            :label="`${prior.steps[0]?.title} · ${prior.agent} · ${statusLabel(prior.status)} · ${prior.run_id}`" />
        </ElSelect>
      </label>
      <RoadmapDraftPanel :key="projectId" :project-id="projectId" :terminal-id="terminalId"
        :agent="agent" :online="online" :request="request" :scheduled-at="scheduledAt" :max-minutes="maxMinutes" :dispatch-window="dispatchWindow"
        :predecessors="dependsOn" @started="draftStarted" />
      <div class="roadmap-source">
        <div class="section-heading"><div><h3>从 ROADMAP.md 规划并执行</h3><small v-if="selectedProject">{{ selectedProject.directory }}/ROADMAP.md</small></div><ElButton text :loading="roadmapLoading" :disabled="!projectId" @click="loadRoadmap">读取 ROADMAP</ElButton></div>
        <div class="roadmap-actions">
          <ElInput v-model="versionCount" type="number" min="1" max="100" placeholder="版本数量" />
          <ElButton :loading="planning" :disabled="!online || !terminalId || !!scheduledAt || !!maxMinutes" @click="planRoadmap">让 Agent 规划并自动启动</ElButton>
          <ElButton type="primary" :loading="submitting" :disabled="!online || !terminalId || !roadmapSteps.length" @click="importRoadmap">{{ scheduledAt ? '定时导入计划' : '导入并启动' }}</ElButton>
        </div>
        <div v-if="planningPlanId" class="roadmap-plan-status">规划计划 {{ planningPlanId }}：{{ roadmapPlanLabel(planningStatus) }}<span v-if="planningStatus === 'PLANNING'">，系统会持续等待当前终端完成规划</span></div>
        <div v-if="!roadmap" class="roadmap-empty">选择项目后可以读取项目根目录的 ROADMAP.md。</div>
        <div v-else-if="!roadmap.exists" class="roadmap-empty">项目根目录还没有 ROADMAP.md。点击“让 Agent 规划并自动启动”，系统会在规划完成后自动读取并执行。</div>
        <div v-else-if="!roadmapSteps.length" class="roadmap-empty">ROADMAP.md 中没有待开发版本，可能全部已完成或已跳过。</div>
        <ol v-else class="roadmap-preview"><li v-for="step in roadmapSteps" :key="step.title"><span>{{ step.title }}</span><small>{{ step.status === 'IN_PROGRESS' ? '开发中' : '待开发' }}</small></li></ol>
      </div>
      <div class="manual-divider"><span>或手动输入版本</span></div>
      <label v-if="dependsOn.length" class="autonomous-help">手动计划启动条件
        <ElSelect v-model="gate" aria-label="手动计划启动条件">
          <ElOption label="全部前置验收通过" value="pass" />
          <ElOption label="额外要求前置提交证据" value="commit" />
          <ElOption label="工作区已包含前置提交" value="included" />
        </ElSelect>
        <small v-if="gate !== 'pass'">传递前置计划末版的分支、提交及验收等级，需要 L2 或更高。不会自动合并。</small>
      </label>
      <RolePicker v-model="role" :request="request" :disabled="submitting || !online" />
      <div class="autonomous-steps">
        <div v-for="(step, index) in steps" :key="index" class="autonomous-step-editor">
          <div class="step-heading"><strong>版本 {{ index + 1 }}</strong><button v-if="steps.length > 1" class="text-action" @click="removeStep(index)">删除</button></div>
          <ElInput v-model="step.title" maxlength="120" show-word-limit placeholder="版本标题，例如：V1.1 终端连接优化" />
          <ElInput v-model="step.instruction" type="textarea" :rows="3" maxlength="850" show-word-limit placeholder="该版本的开发要求、验收标准和测试要求" />
        </div>
      </div>
      <div class="autonomous-actions"><ElButton @click="addStep">添加版本</ElButton><ElButton type="primary" :loading="submitting" :disabled="!online || !selectedProject" @click="start">{{ scheduledAt ? '定时启动手动计划' : '启动手动计划' }}</ElButton></div>
    </section>
    <section class="panel autonomous-runs">
      <div class="section-heading"><h2>连续开发计划 <span class="section-meta">{{ runs.length }} 个</span></h2><IntegrationBatch v-if="projectId" :key="projectId" :project-id="projectId" :runs="runs" :request="request" /><ElButton text :loading="loading" @click="loadRuns()">刷新</ElButton></div>
      <div v-if="!runs.length" class="empty-state"><h3>还没有连续开发计划</h3><p>创建计划后，系统会自动按版本顺序推进。</p></div>
      <article v-for="run in runs" :key="run.run_id" class="autonomous-run-card">
        <div class="run-header"><div><strong>{{ runLabel(run) }}</strong><small>{{ run.agent }} · {{ run.run_id }}</small></div><ElTag :type="run.status === 'COMPLETED' ? 'success' : run.status === 'FAILED' ? 'danger' : run.status === 'WAITING_MANUAL' ? 'warning' : 'info'">{{ runLabel(run) }}</ElTag></div>
        <small v-if="run.minimum_level">最低验收等级 L{{ run.minimum_level }}</small>
        <small v-if="run.scheduled_at">计划启动：{{ new Date(run.scheduled_at * 1000).toLocaleString() }}</small>
        <small v-if="run.dispatch_until">派发截止：{{ new Date(run.dispatch_until * 1000).toLocaleString() }}</small>
        <small v-for="parent in run.dependencies" :key="parent.run_id">
          前置计划 {{ parent.run_id }} · {{ parent.status === 'MISSING' ? '已移除' : statusLabel(parent.status) }}
        </small>
        <p v-if="run.last_error" class="run-error">{{ run.last_error }}</p>
        <ol><li v-for="step in run.steps" :key="step.step_no" :class="`step-${step.status.toLowerCase()}`"><span>{{ step.title }}</span><small>{{ stepLabel(run, step) }}</small></li></ol>
        <details v-if="run.attempts?.length" class="acceptance-report">
          <summary>验收记录 · {{ run.attempts.length }} 次</summary>
          <div v-for="attempt in run.attempts" :key="attempt.task_id">
            <strong>版本 {{ attempt.step_no + 1 }} · {{ attempt.verdict }}</strong>
            <small>任务 {{ attempt.task_id }}</small>
            <pre>{{ attempt.evidence }}</pre>
          </div>
        </details>
        <div class="run-actions"><DeliveryReport :run-id="run.run_id" :request="request" /><ElButton v-if="run.status === 'RUNNING' || run.waiting_task" size="small" @click="operate(run, 'pause')">暂停后续版本</ElButton><ElButton v-if="['PAUSED', 'FAILED', 'WAITING_MANUAL'].includes(run.status)" size="small" type="primary" @click="operate(run, 'resume')">恢复并继续</ElButton><ElButton v-if="!['COMPLETED', 'CANCELLED'].includes(run.status)" size="small" type="danger" plain @click="operate(run, 'cancel')">取消计划</ElButton></div>
      </article>
    </section>
  </div>
</template>
<style scoped>
.acceptance-report { font-size: 13px; margin: 12px 0; }
.acceptance-report summary { cursor: pointer; }
.acceptance-report div { margin-top: 8px; overflow-wrap: anywhere; }
.acceptance-report pre { white-space: pre-wrap; margin: 4px 0; }
.autonomous-run-card > small { display: block; margin-top: 8px; }
.autonomous-layout { display: grid; gap: 18px; grid-template-columns: minmax(0, 1.05fr) minmax(360px, .95fr); }
.autonomous-help { color: var(--text-secondary); font-size: 13px; line-height: 1.7; margin: 0 0 18px; }
.autonomous-form { display: grid; gap: 12px; grid-template-columns: repeat(3, minmax(0, 1fr)); }
.dispatch-window { margin: 14px 0 6px; grid-template-columns: minmax(0, 3fr) minmax(0, 2fr); }
.run-actions { flex-wrap: wrap; }
.autonomous-form label { color: var(--text-secondary); display: grid; font-size: 12px; gap: 6px; }
.roadmap-source { background: var(--surface-subtle); border: 1px solid var(--border); border-radius: 10px; margin-top: 16px; padding: 14px; }
.roadmap-source h3 { font-size: 14px; margin: 0 0 4px; }.roadmap-source small { color: var(--text-secondary); font-size: 11px; }
.roadmap-actions { align-items: center; display: flex; gap: 8px; margin: 12px 0; }.roadmap-actions .el-input { max-width: 110px; }
.roadmap-empty, .roadmap-plan-status { color: var(--text-secondary); font-size: 12px; line-height: 1.6; padding: 8px 0; }.roadmap-plan-status { color: var(--text-primary); }.roadmap-preview { display: grid; gap: 6px; margin: 10px 0 0; padding-left: 20px; }.roadmap-preview li { display: flex; font-size: 13px; justify-content: space-between; }.roadmap-preview small { color: var(--text-secondary); }
.manual-divider { align-items: center; color: var(--text-secondary); display: flex; font-size: 12px; gap: 10px; margin: 18px 0 0; }.manual-divider::before, .manual-divider::after { background: var(--border); content: ''; flex: 1; height: 1px; }
.autonomous-steps { display: grid; gap: 12px; margin-top: 12px; }
.autonomous-step-editor { background: var(--surface-subtle); border: 1px solid var(--border); border-radius: 10px; display: grid; gap: 8px; padding: 12px; }
.step-heading, .run-header, .run-actions, .autonomous-actions { align-items: center; display: flex; gap: 8px; justify-content: space-between; }
.autonomous-actions { justify-content: flex-end; margin-top: 14px; }
.autonomous-run-card { border-bottom: 1px solid var(--border); padding: 14px 0; }.autonomous-run-card:last-child { border-bottom: 0; }
.run-header small { color: var(--text-secondary); display: block; font-size: 11px; margin-top: 4px; }.run-error { color: var(--danger); font-size: 12px; }
.autonomous-run-card ol { display: grid; gap: 6px; margin: 12px 0; padding-left: 20px; }.autonomous-run-card li { display: flex; justify-content: space-between; font-size: 13px; }.autonomous-run-card li small { color: var(--text-secondary); }
.step-completed { color: var(--success); }.step-running { color: var(--text-primary); }.step-pending { color: var(--text-secondary); }
@media (max-width: 1000px) { .autonomous-layout { grid-template-columns: 1fr; } .autonomous-form { grid-template-columns: 1fr; } .roadmap-actions { align-items: stretch; flex-direction: column; }.roadmap-actions .el-input { max-width: none; } }
</style>
