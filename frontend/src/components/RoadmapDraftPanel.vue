<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElButton, ElInput, ElMessage, ElMessageBox, ElOption, ElSelect, ElTag } from 'element-plus'
import { message } from '../domain'
import type { RequestApi, RoadmapPlan, TaskAgent } from '../types'

interface DraftStep {
  key: string
  title: string
  risk: '低' | '中' | '高'
  requires: string[]
  scope: string
  acceptance: string
  tests: string
}
interface Draft extends Omit<RoadmapPlan, 'status'> {
  status: 'DRAFTING' | 'AWAITING_CONFIRMATION' | RoadmapPlan['status']
  requirement: string
  draft_steps: DraftStep[]
}
const props = defineProps<{
  projectId: string
  terminalId: string
  agent: TaskAgent
  online: boolean
  request: RequestApi
  scheduledAt: string
  maxMinutes: string
  dispatchWindow: () => { scheduled_at?: string; max_run_minutes?: number }
  predecessors: string[]
}>()
const emit = defineEmits<{ started: [] }>()
const endpoint = `/api/projects/${encodeURIComponent(props.projectId)}/roadmap/draft`
const requirement = ref('')
const count = ref('3')
const draft = ref<Draft | null>(null)
const steps = ref<DraftStep[]>([])
const busy = ref(false)
const error = ref('')
let timer: ReturnType<typeof setTimeout> | undefined
let closed = false
let nextKey = 1

function show(plan: Draft | null) {
  if (closed) return
  clearTimeout(timer)
  draft.value = null
  if (!plan) return
  if (plan.status === 'DRAFTING') {
    draft.value = plan
    timer = setTimeout(load, 2000)
  } else if (plan.status === 'AWAITING_CONFIRMATION') {
    draft.value = plan
    steps.value = plan.draft_steps
    nextKey = steps.value.length + 1
  } else if (plan.last_error) error.value = plan.last_error
}
async function load() {
  if (
    !props.projectId ||
    !props.online ||
    busy.value ||
    draft.value?.status === 'AWAITING_CONFIRMATION'
  )
    return
  const id = draft.value?.plan_id
  busy.value = true
  error.value = ''
  try {
    show(
      await props.request<Draft | null>(
        id ? `/api/roadmap-plans/${encodeURIComponent(id)}` : endpoint,
      ),
    )
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
watch(() => props.online, load, { immediate: true })
onBeforeUnmount(() => {
  closed = true
  clearTimeout(timer)
})

async function generate() {
  const versions = Number(count.value)
  if (!Number.isInteger(versions) || versions < 1 || versions > 100) {
    ElMessage.warning('版本数量必须是 1 到 100 之间的整数')
    return
  }
  busy.value = true
  error.value = ''
  try {
    show(
      await props.request<Draft>(endpoint, {
        method: 'POST',
        body: JSON.stringify({
          requirement: requirement.value.trim(),
          version_count: versions,
          agent: props.agent,
          terminal_id: props.terminalId,
        }),
      }),
    )
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
function insert(index: number) {
  steps.value.splice(index + 1, 0, {
    key: `V${nextKey++}`,
    title: '',
    risk: '中',
    requires: [],
    scope: '',
    acceptance: '',
    tests: '',
  })
}
function move(index: number, offset: number) {
  const [step] = steps.value.splice(index, 1)
  steps.value.splice(index + offset, 0, step)
}
const problem = computed(() => {
  if (
    !draft.value ||
    draft.value.terminal_id !== props.terminalId ||
    draft.value.agent !== props.agent
  )
    return '请先选回生成草案时的终端和 Agent。'
  if (!steps.value.length) return '至少需要一个版本。'
  const seen = new Set<string>()
  for (const step of steps.value) {
    const missing = step.requires.find((key) => !seen.has(key))
    if (missing) return `${step.key} 需要先完成 ${missing}，请调整顺序或前置版本。`
    if (![step.title, step.scope, step.acceptance, step.tests].every((text) => text.trim()))
      return `请补全 ${step.key} 的标题、开发内容、验收标准和测试要求。`
    seen.add(step.key)
  }
  return ''
})
async function finish(action: 'confirm' | 'discard') {
  if (!draft.value || busy.value) return
  if (action === 'discard') {
    const ok = await ElMessageBox.confirm(
      '放弃草案及本页编辑？不会删除项目中的草案文件。',
      '放弃规划草案',
    ).catch(() => false)
    if (!ok || closed) return
  }
  busy.value = true
  error.value = ''
  try {
    await props.request(`/api/roadmap-plans/${encodeURIComponent(draft.value.plan_id)}/${action}`, {
      method: 'POST',
      body:
        action === 'confirm'
          ? JSON.stringify({
              steps: steps.value,
              depends_on: props.predecessors,
              ...props.dispatchWindow(),
            })
          : undefined,
    })
    if (closed) return
    draft.value = null
    steps.value = []
    if (action === 'confirm') {
      requirement.value = ''
      ElMessage.success('规划已确认，已创建连续开发计划')
      emit('started')
    }
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="draft-panel">
    <div class="draft-row">
      <h3>从需求生成规划</h3>
      <ElTag v-if="draft" :type="draft.status === 'DRAFTING' ? 'info' : 'warning'">{{
        draft.status === 'DRAFTING' ? '规划中' : '待确认'
      }}</ElTag>
    </div>
    <small v-if="!projectId">选择项目和终端后，输入需求生成可编辑的版本草案。</small>
    <template v-else-if="!draft">
      <small>Agent 立即分析项目，只生成草案。确认版本后才会按上方时间派发开发任务。</small>
      <ElInput
        v-model="requirement"
        type="textarea"
        :rows="3"
        maxlength="500"
        show-word-limit
        placeholder="描述要实现的需求"
      />
      <div class="draft-row">
        <label>版本数 <ElInput v-model="count" type="number" min="1" max="100" /></label>
        <ElButton
          type="primary"
          :loading="busy"
          :disabled="!online || !terminalId || !requirement.trim()"
          @click="generate"
          >生成规划草案</ElButton
        >
      </div>
    </template>
    <template v-else>
      <strong>{{ draft.requirement }}</strong>
      <small
        >目标：{{ draft.agent }} · {{ draft.terminal_id }} <br />草案文件：ROADMAP.{{
          draft.plan_id
        }}.md</small
      >
      <div v-if="draft.status === 'AWAITING_CONFIRMATION'" class="draft-editor">
        <small
          >按列表顺序逐版验收，编号不随移动改变。修改只用于本次执行，离开页面会丢失未确认的编辑。</small
        >
        <article v-for="(step, index) in steps" :key="step.key">
          <div class="draft-row">
            <strong>{{ index + 1 }} · {{ step.key }}</strong>
            <div class="tools">
              <ElButton link :disabled="!index" @click="move(index, -1)">上移</ElButton>
              <ElButton link :disabled="index === steps.length - 1" @click="move(index, 1)"
                >下移</ElButton
              >
              <ElButton link :disabled="steps.length >= 100" @click="insert(index)"
                >插入版本</ElButton
              >
              <ElButton
                link
                type="danger"
                :disabled="steps.length === 1 || steps.some((s) => s.requires.includes(step.key))"
                @click="steps.splice(index, 1)"
                >删除</ElButton
              >
            </div>
          </div>
          <ElInput v-model="step.title" maxlength="114" placeholder="版本标题" />
          <div class="metadata">
            <label
              >风险<ElSelect v-model="step.risk"
                ><ElOption
                  v-for="level in ['低', '中', '高']"
                  :key="level"
                  :value="level" /></ElSelect
            ></label>
            <label
              >前置版本<ElSelect v-model="step.requires" multiple clearable placeholder="无">
                <ElOption
                  v-for="prior in steps.slice(0, index)"
                  :key="prior.key"
                  :value="prior.key"
                  :label="`${prior.key} ${prior.title}`"
                /> </ElSelect
            ></label>
          </div>
          <label
            >开发内容<ElInput
              v-model="step.scope"
              type="textarea"
              :autosize="{ minRows: 2, maxRows: 8 }"
          /></label>
          <label>验收标准<ElInput v-model="step.acceptance" type="textarea" autosize /></label>
          <label>测试要求<ElInput v-model="step.tests" type="textarea" autosize /></label>
          <small v-if="steps.some((s) => s.requires.includes(step.key))"
            >删除前须先解除其他版本对 {{ step.key }} 的依赖。</small
          >
        </article>
        <small
          >共 {{ steps.length }} 版 · {{ draft.agent }} · {{ draft.terminal_id }}<br />{{
            scheduledAt ? `定时启动：${scheduledAt.replace('T', ' ')}` : '确认后立即启动'
          }}
          · {{ maxMinutes ? `派发 ${maxMinutes} 分钟` : '不限时' }}</small
        >
        <small v-if="predecessors.length">前置计划：{{ predecessors.join('、') }}</small>
        <small v-if="problem" class="problem">{{ problem }}</small>
        <div class="draft-row">
          <ElButton :disabled="busy || !online" @click="finish('discard')">放弃草案</ElButton>
          <ElButton
            type="primary"
            :disabled="!online || !!problem"
            :loading="busy"
            @click="finish('confirm')"
            >{{ scheduledAt ? '确认并定时启动' : '确认并启动' }}</ElButton
          >
        </div>
      </div>
    </template>
    <div v-if="error" class="problem" role="alert">
      {{ error }}
      <ElButton v-if="draft?.status !== 'AWAITING_CONFIRMATION'" link @click="load"
        >重新读取</ElButton
      >
    </div>
  </section>
</template>

<style scoped>
.draft-panel,
.draft-editor,
article {
  display: grid;
  gap: 10px;
  min-width: 0;
  grid-template-columns: minmax(0, 1fr);
}
.draft-panel {
  margin-top: 16px;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 14px;
  overflow-wrap: anywhere;
  font-size: 13px;
}
h3 {
  margin: 0;
  font-size: 14px;
}
small,
label {
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.6;
}
.draft-row,
.tools {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
}
.draft-row .el-input {
  max-width: 84px;
}
.tools .el-button {
  margin: 0;
  font-size: 12px;
}
article {
  border-radius: 8px;
  padding: 12px;
  background: var(--surface-subtle);
}
.metadata {
  display: grid;
  grid-template-columns: 86px minmax(0, 1fr);
  gap: 12px;
}
.problem {
  color: var(--danger);
}
</style>
