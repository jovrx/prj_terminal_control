<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElButton, ElOption, ElSelect } from 'element-plus'
import { canSend, message } from '../domain'
import type { Preferences, Project, RequestApi, Task, Terminal, TerminalLaunch } from '../types'
import ProjectDialog from './ProjectDialog.vue'

const props = defineProps<{
  data: Preferences
  projects: Project[]
  terminals: Terminal[]
  launches: TerminalLaunch[]
  request: RequestApi
  online: boolean
}>()
const emit = defineEmits<{ refresh: []; channels: []; settings: []; inspect: [id: string] }>()
const open = ref(!props.projects.length && sessionStorage.getItem('termlooper.guide') !== 'hidden')
const adding = ref(false)
const installed = computed(() => props.data.agents?.filter((a) => a.installed) ?? [])
const agent = ref(installed.value[0]?.agent)
const selected = computed(() => installed.value.find((a) => a.agent === agent.value))
const projectId = ref(props.projects[0]?.project_id || '')
const project = computed(() => props.projects.find((p) => p.project_id === projectId.value))
const busy = ref(false),
  error = ref(''),
  requestId = ref(''),
  taskId = ref(''),
  result = ref('')
const launch = computed(() =>
  props.launches.find(
    (l) =>
      l.request_id === requestId.value &&
      l.project_id === projectId.value &&
      l.agent === agent.value,
  ),
)
const target = computed(() =>
  props.terminals.find(
    (t) => t.terminal_id === launch.value?.terminal_id && t.project_id === projectId.value,
  ),
)
const ready = computed(
  () =>
    launch.value?.status === 'opened' &&
    project.value &&
    target.value &&
    target.value.agent === agent.value &&
    target.value.screen_state === 'ready' &&
    canSend(target.value, props.data.service.minimum_confidence),
)
const instruction = '只回复“连接成功”，不要执行命令或修改文件。'
function hide() {
  open.value = false
  sessionStorage.setItem('termlooper.guide', 'hidden')
}
function added(p: Project) {
  adding.value = false
  projectId.value = p.project_id
  emit('refresh')
}
function reset() {
  requestId.value = ''
  taskId.value = ''
  result.value = ''
  error.value = ''
}
async function start() {
  if (
    !props.online ||
    !selected.value ||
    !project.value ||
    busy.value ||
    !props.data.desktop?.terminal
  )
    return
  busy.value = true
  error.value = ''
  requestId.value ||= crypto.randomUUID()
  try {
    await props.request(`/api/projects/${projectId.value}/terminals`, {
      method: 'POST',
      body: JSON.stringify({ request_id: requestId.value, agent: agent.value }),
    })
    emit('refresh')
  } catch (e) {
    error.value = message(e)
  } finally {
    busy.value = false
  }
}
async function send() {
  if (!props.online || !ready.value || !target.value || busy.value || result.value) return
  busy.value = true
  error.value = ''
  taskId.value ||= crypto.randomUUID()
  try {
    const task = await props.request<Task>('/api/tasks', {
      method: 'POST',
      body: JSON.stringify({
        terminal_id: target.value.terminal_id,
        agent: agent.value,
        task_id: taskId.value,
        instruction,
      }),
    })
    result.value = task.task_id
    emit('refresh')
    emit('inspect', result.value)
  } catch (e) {
    error.value = message(e)
  } finally {
    busy.value = false
  }
}
</script>
<template>
  <section v-if="open" class="panel guide" aria-label="首次使用引导">
    <div class="section-heading">
      <h2>首次使用 · 连接一个开发项目</h2>
      <button class="text-action" @click="hide">收起引导</button>
    </div>
    <div class="steps">
      <div>
        <strong>01　检查环境</strong>
        <p>
          {{
            data.desktop?.terminal
              ? 'Windows Terminal 已就绪'
              : '请在 Microsoft Store 安装 Windows Terminal，启用 wt.exe 执行别名，重启托盘。'
          }}
        </p>
        <p v-if="!installed.length">
          安装 Codex、Claude Code 或 DeepSeek Harness，在终端登录，并在设置中检测启动命令。
        </p>
        <button class="text-action" @click="emit('settings')">检查 Agent 设置</button>
      </div>
      <div>
        <strong>02　选择 Agent 与项目</strong>
        <ElSelect
          v-model="agent"
          aria-label="引导 Agent"
          placeholder="选择已安装的 Agent"
          :disabled="!!requestId || busy"
          ><ElOption v-for="a in installed" :key="a.agent" :value="a.agent" :label="a.name"
        /></ElSelect>
        <ElSelect
          v-if="projects.length"
          v-model="projectId"
          aria-label="引导项目"
          :disabled="!!requestId || busy"
          ><ElOption
            v-for="p in projects"
            :key="p.project_id"
            :value="p.project_id"
            :label="p.name"
        /></ElSelect>
        <button v-if="!requestId" class="text-action" @click="adding = true">添加开发项目</button>
        <p>{{ project?.directory }}</p>
      </div>
      <div>
        <strong>03　启动与测试</strong>
        <button class="text-action" @click="emit('channels')">配置飞书机器人（可选）</button>
        <ElButton
          v-if="!requestId || (!launch && error)"
          type="primary"
          :loading="busy"
          :disabled="!online || !project || !selected || !data.desktop?.terminal"
          @click="start"
          >启动 {{ selected?.name || 'Agent' }}</ElButton
        >
        <template v-else>
          <p>
            {{ launch?.display_name }} ·
            {{
              launch?.error ||
              (ready || result ? selected?.name : '等待匹配的终端就绪，请在新窗口完成登录或授权。')
            }}
          </p>
          <p v-if="!result">{{ instruction }}</p>
          <ElButton v-if="result" type="primary" @click="emit('inspect', result)"
            >查看测试结果</ElButton
          >
          <ElButton
            v-else
            type="primary"
            :disabled="!online || !ready"
            :loading="busy"
            @click="send"
            >发送测试任务</ElButton
          >
        </template>
        <button v-if="requestId && !busy" class="text-action" @click="reset">
          重新选择（保留原窗口）
        </button>
        <p v-if="error" role="alert">{{ error }}</p>
      </div>
    </div>
    <ProjectDialog
      :open="adding"
      :project="null"
      :online="online"
      :request="request"
      @saved="added"
      @close="adding = false"
    />
  </section>
  <button v-else class="text-action" @click="open = true">打开首次使用引导</button>
</template>
<style scoped>
.guide {
  padding: 20px;
  margin-bottom: 16px;
}
.steps {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 220px), 1fr));
  gap: 24px;
}
.steps > div {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 10px;
  font-size: 14px;
  min-width: 0;
}
.steps p {
  font-size: 13px;
  line-height: 1.6;
  color: var(--secondary);
  overflow-wrap: anywhere;
  margin: 0;
}
.steps [role='alert'] {
  color: var(--danger);
}
</style>
