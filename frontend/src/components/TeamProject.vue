<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElButton, ElInput, ElMessage, ElMessageBox, ElOption, ElSelect } from 'element-plus'
import { formatTime, isTaskAgent, message, statusNames } from '../domain'
import type { RequestApi, TeamIdentity, Terminal, Task } from '../types'

const props = defineProps<{
  request: RequestApi
  pid: string
  online: boolean
  member?: TeamIdentity
  terminals: Terminal[]
}>()
const roles = { observer: '观察者', developer: '开发者', integration: '外部集成' }
type Role = keyof typeof roles
type Grant = {
  member_id: string
  name: string
  role: Role
  project_id: string
  terminal_id: string
  revoked_at: string | null
}
type Note = {
  title: string
  content: string
  source: string
  note_id: string
  revision: number
  updated_at: string
}
type Event = {
  id: number
  at: string
  actor: string
  action: string
  target: string
  result: string
}
type Issue = {
  issue_id: string
  provider: string
  external_id: string
  title: string
  description: string
}
const busy = ref(false),
  error = ref(''),
  token = ref('')
const members = ref<Grant[]>([]),
  events = ref<Event[]>([]),
  issues = ref<Issue[]>([])
const tasks = ref<Pick<Task, 'task_id' | 'status' | 'agent' | 'created_at'>[]>([])
const notes = ref<Note[]>([]),
  metrics = ref<Record<string, number | null>>({})
const role = ref<Role>('observer'),
  name = ref(''),
  tid = ref(''),
  appId = ref(''),
  userId = ref('')
const draft = ref({ title: '', content: '', source: '' }),
  editing = ref<Note>(),
  attached = ref<Note>()
const instruction = ref(''),
  review = ref<Issue>(),
  reviewTitle = ref(''),
  reviewText = ref(''),
  target = ref('')
const choices = computed(() =>
  props.terminals.filter(
    (t) => t.project_id === props.pid && isTaskAgent(t.agent) && t.visible && t.present,
  ),
)
const endpoint = (path: string) => `/api/team/${path}?project_id=${encodeURIComponent(props.pid)}`
const call = <T,>(path: string, method = 'GET', body?: unknown) =>
  props.request<T>(endpoint(path), { method, body: JSON.stringify(body) })
const metricLabels = {
  completion_rate: '任务完成率',
  independent_rate: '独立验收通过率',
  first_pass_rate: '首次验收通过率',
  avg_repairs: '平均重试次数',
  observed_seconds: '观察运行秒数',
  attention_events: '需人工处理事件',
  avg_delivery_seconds: '平均交付秒数',
  tokens: 'Token',
  cost: '费用',
}
function value(key: string) {
  const v = metrics.value[key]
  return v == null
    ? '—'
    : key.endsWith('_rate')
      ? `${Number((v * 100).toFixed(1))}%`
      : Number(v.toFixed(2))
}
async function load() {
  const [stats, list] = await Promise.all([
    call<typeof metrics.value>('metrics'),
    call<Note[]>('knowledge'),
  ])
  metrics.value = stats
  notes.value = list
  if (props.member) {
    tasks.value = await call<typeof tasks.value>('tasks')
    return
  }
  const [grants, log, inbox] = await Promise.all([
    call<Grant[]>('members'),
    call<Event[]>('audit'),
    call<Issue[]>('issues'),
  ])
  members.value = grants.filter((g) => g.project_id === props.pid)
  events.value = log
  issues.value = inbox
}
async function run(action?: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    if (action) await action()
    await load()
  } catch (e) {
    if (e !== 'cancel' && e !== 'close') error.value = message(e)
  } finally {
    busy.value = false
  }
}
onMounted(() => run())
async function grant() {
  const data = {
    name: name.value,
    role: role.value,
    project_id: props.pid,
    terminal_id: role.value === 'developer' ? tid.value : null,
    app_id: appId.value || null,
    user_id: userId.value || null,
  }
  if (role.value === 'developer')
    await ElMessageBox.confirm(
      `允许 ${data.name} 向 ${data.terminal_id} 下发任务？Agent 仍具有本机权限，只授权可信成员。`,
      '确认开发者授权',
    )
  token.value = (await call<{ token: string }>('members', 'POST', data)).token
  name.value = appId.value = userId.value = tid.value = ''
  role.value = 'observer'
}
async function revoke(g: Grant) {
  await ElMessageBox.confirm(`撤销 ${g.name} 的令牌？已发送的任务不会停止。`, '撤销授权')
  await call(`members/${g.member_id}`, 'DELETE')
}
function edit(n?: Note) {
  editing.value = n
  draft.value = { title: n?.title || '', source: n?.source || '', content: n?.content || '' }
}
async function publish() {
  const n = editing.value
  await call(n ? `knowledge/${n.note_id}` : 'knowledge', n ? 'PUT' : 'POST', {
    ...draft.value,
    revision: n?.revision,
  })
  edit()
}
async function remove(n: Note) {
  await ElMessageBox.confirm(`删除「${n.title}」？`, '删除知识')
  await props.request(`${endpoint(`knowledge/${n.note_id}`)}&revision=${n.revision}`, {
    method: 'DELETE',
  })
  if (editing.value?.note_id === n.note_id) edit()
}
async function send() {
  const n = attached.value
  const result = await call<{ task_id: string }>('tasks', 'POST', {
    instruction: instruction.value,
    knowledge: n && { note_id: n.note_id, revision: n.revision },
  })
  instruction.value = ''
  attached.value = undefined
  ElMessage.success(`已接收 ${result.task_id}`)
}
function startReview(i: Issue) {
  review.value = i
  reviewTitle.value = reviewText.value = target.value = ''
}
async function decide(i: Issue, approve: boolean) {
  const terminal = choices.value.find((t) => t.terminal_id === target.value)
  if (approve && !terminal) throw new Error('请重新选择终端')
  const body = approve
    ? {
        terminal_id: target.value,
        agent: terminal?.agent,
        title: reviewTitle.value,
        instruction: reviewText.value,
      }
    : undefined
  await ElMessageBox.confirm(
    approve
      ? `确认向 ${body?.terminal_id} 派发「${body?.title}」并按项目策略验收？`
      : `拒绝 ${i.external_id}？`,
    '处理外部需求',
  )
  await call(`issues/${i.issue_id}/${approve ? 'approve' : 'reject'}`, 'POST', body)
  review.value = undefined
  ElMessage.success(approve ? '已创建自动开发计划' : '已拒绝')
}
</script>
<template>
  <div class="team">
    <section class="panel">
      <div class="line">
        <h2>研发统计</h2>
        <ElButton :loading="busy" @click="run()">刷新数据</ElButton>
      </div>
      <div class="numbers">
        <div v-for="(label, key) in metricLabels" :key="key">
          <small>{{ label }}</small
          ><strong>{{ value(key) }}</strong>
        </div>
      </div>
      <small
        >本机留存数据 · 终态任务 {{ metrics.finished_tasks ?? 0 }} · 独立验收
        {{ metrics.independent_attempts ?? 0 }} 次 · 已评估版本
        {{ metrics.evaluated_versions ?? 0 }} · — 表示暂无数据。独立验收不含纯自报。</small
      >
    </section>
    <p v-if="error" role="alert" class="error">{{ error }}</p>
    <template v-if="!member">
      <section class="panel">
        <h2>项目成员</h2>
        <p>
          观察者只读。开发者可向指定 Agent 派发任务，不限制 Agent
          的系统权限。外部集成仅用于提交需求与查询自身结果。
        </p>
        <div class="line">
          <ElInput v-model.trim="name" placeholder="成员名称" maxlength="50" />
          <ElSelect v-model="role" aria-label="成员权限"
            ><ElOption v-for="(label, key) in roles" :key="key" :label="label" :value="key"
          /></ElSelect>
          <ElSelect v-if="role === 'developer'" v-model="tid" placeholder="授权终端"
            ><ElOption
              v-for="t in choices"
              :key="t.terminal_id"
              :label="`${t.agent} · ${t.terminal_id}`"
              :value="t.terminal_id"
          /></ElSelect>
          <ElButton
            type="primary"
            :disabled="!online || busy || !name || !!token || (role === 'developer' && !tid)"
            @click="run(grant)"
            >生成令牌</ElButton
          >
        </div>
        <details>
          <summary>关联已绑定的飞书私聊（可选）</summary>
          <div class="line">
            <ElInput v-model.trim="appId" placeholder="App ID" /><ElInput
              v-model.trim="userId"
              placeholder="用户 ID"
            />
          </div>
        </details>
        <div v-if="token" class="secret">
          令牌仅显示一次，请安全保存。<code>{{ token }}</code
          ><ElButton @click="token = ''">已保存</ElButton>
        </div>
        <div v-for="g in members" :key="g.member_id" class="line entry">
          <b>{{ g.name }}</b
          ><span>{{ roles[g.role] }} {{ g.terminal_id }}</span
          ><small>{{ g.member_id }}</small
          ><small v-if="g.revoked_at">已撤销</small
          ><ElButton v-else type="danger" plain :disabled="busy" @click="run(() => revoke(g))"
            >撤销</ElButton
          >
        </div>
      </section>
      <section class="panel">
        <h2>待审核需求 · {{ issues.length }}</h2>
        <p v-if="!issues.length">外部提交的需求将在这里等待确认。</p>
        <article v-for="i in issues" :key="i.issue_id" class="entry">
          <div class="line">
            <strong>{{ i.title }}</strong
            ><small>{{ i.provider }} · {{ i.external_id }}</small
            ><ElButton @click="startReview(i)">审核</ElButton
            ><ElButton :disabled="busy" @click="run(() => decide(i, false))">拒绝</ElButton>
          </div>
          <template v-if="review?.issue_id === i.issue_id"
            ><p class="text">{{ i.description }}</p>
            <p>外部内容未经验证，请独立填写实际发送的标题和任务。</p>
            <div class="line">
              <ElInput v-model="reviewTitle" placeholder="版本标题" /><ElSelect
                v-model="target"
                placeholder="执行终端"
                ><ElOption
                  v-for="t in choices"
                  :key="t.terminal_id"
                  :label="`${t.agent} · ${t.terminal_id}`"
                  :value="t.terminal_id"
              /></ElSelect>
            </div>
            <ElInput v-model="reviewText" type="textarea" placeholder="核对后的开发要求" /><ElButton
              type="primary"
              :disabled="!online || busy || !target || !reviewText || !reviewTitle"
              @click="run(() => decide(i, true))"
              >确认派发</ElButton
            ></template
          >
        </article>
      </section>
    </template>
    <section class="panel">
      <h2>项目知识</h2>
      <template v-if="!member"
        ><div class="line">
          <ElInput v-model="draft.title" placeholder="知识标题" /><ElInput
            v-model="draft.source"
            placeholder="来源（文件、决策编号等）"
          />
        </div>
        <ElInput
          v-model="draft.content"
          type="textarea"
          placeholder="仅发布已确认且适合项目成员查看的内容"
          :rows="3"
          maxlength="4000"
          show-word-limit
        />
        <ElButton
          type="primary"
          :disabled="busy || !draft.title || !draft.content || !draft.source"
          @click="run(publish)"
          >{{ editing ? '更新知识' : '确认发布' }}</ElButton
        ><ElButton v-if="editing" @click="edit()">取消</ElButton></template
      >
      <p v-else-if="!notes.length">暂无已确认的项目知识。</p>
      <article v-for="n in notes" :key="n.note_id" class="entry">
        <div class="line">
          <strong>{{ n.title }}</strong
          ><small>{{ n.source }} · v{{ n.revision }} · {{ formatTime(n.updated_at) }}</small>
          <template v-if="!member"
            ><ElButton @click="edit(n)">编辑</ElButton
            ><ElButton :disabled="busy" @click="run(() => remove(n))">删除</ElButton></template
          >
          <ElButton v-if="member?.role === 'developer'" @click="attached = n">附加到任务</ElButton>
        </div>
        <p class="text">{{ n.content }}</p>
      </article>
    </section>
    <section v-if="member?.role === 'developer'" class="panel">
      <h2>派发至 {{ member.agent }} · {{ member.terminal_id }}</h2>
      <p v-if="attached">
        附加：{{ attached.title }} v{{ attached.revision }}
        <ElButton link @click="attached = undefined">移除</ElButton>
      </p>
      <div class="line">
        <ElInput v-model="instruction" placeholder="单行任务正文" maxlength="1000" /><ElButton
          type="primary"
          :disabled="!online || busy || !instruction"
          @click="run(send)"
          >派发任务</ElButton
        >
      </div>
    </section>
    <section v-if="member" class="panel">
      <h2>最近任务</h2>
      <p v-if="!tasks.length">暂无任务</p>
      <div v-for="t in tasks" :key="t.task_id" class="line entry">
        <strong>{{ statusNames[t.status] }}</strong
        ><span>{{ t.agent }}</span
        ><small>{{ t.task_id }} · {{ formatTime(t.created_at) }}</small>
      </div>
    </section>
    <section v-else class="panel">
      <h2>协作审计</h2>
      <p v-if="!events.length">暂无操作记录</p>
      <div v-for="e in events" :key="e.id" class="line entry">
        <small>{{ formatTime(e.at) }}</small
        ><span>{{ members.find((g) => g.member_id === e.actor)?.name || e.actor }}</span
        ><strong>{{ e.action }} · {{ e.result }}</strong
        ><small>{{ e.target }}</small>
      </div>
    </section>
  </div>
</template>
<style scoped>
.team {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px;
  overflow-wrap: anywhere;
  font-size: 14px;
}
.panel {
  padding: 20px;
  min-width: 0;
}
h2 {
  margin: 0;
  font-size: 17px;
}
small,
p,
summary {
  color: var(--secondary);
  line-height: 1.65;
}
summary {
  cursor: pointer;
  margin-top: 12px;
}
.line {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  justify-content: space-between;
}
.line :is(.el-select, .el-input) {
  flex: 1 1 190px;
  min-width: 0;
}
.line > * {
  min-width: 0;
}
.line + .line,
h2 + .line,
.entry,
.el-textarea {
  margin: 12px 0;
}
.entry {
  border-top: 1px solid var(--line);
  padding-top: 14px;
}
.entry:last-child {
  margin-bottom: 0;
}
.text {
  white-space: pre-wrap;
  color: var(--ink);
}
.numbers {
  display: grid;
  gap: 12px;
  grid-template-columns: repeat(auto-fit, minmax(108px, 1fr));
  margin: 18px 0;
}
.numbers strong {
  display: block;
  font-size: 22px;
  margin-top: 3px;
  font-variant-numeric: tabular-nums;
}
.secret {
  margin-top: 12px;
  padding: 14px;
  background: var(--accent-soft);
  border-radius: 10px;
}
.secret code {
  user-select: all;
  display: block;
  margin: 8px 0;
}
.error {
  color: var(--danger);
  margin: 0;
}
</style>
