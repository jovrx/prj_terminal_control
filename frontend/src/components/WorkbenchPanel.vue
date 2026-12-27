<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { statusNames } from '../domain'
import type { Project, RequestApi, Task, Terminal } from '../types'
interface Summary {
  runs: {
    run_id: string
    project_id: string
    agent: string
    done: number
    total: number
    status: string
  }[]
  merges: {
    id: string
    project_id: string
    title: string
    status: 'ready' | 'conflict' | 'failed'
  }[]
  machines: { machine_id: string; name: string; online: boolean; idle: string[] }[]
  remote: {
    machine_id: string
    source: string
    machine_name: string
    project_name: string
    terminal_name: string
    status: Task['status'] | 'PENDING'
    task_id: string
    agent: string
  }[]
}
const props = defineProps<{
  request: RequestApi
  projects: Project[]
  available: Terminal[]
  active: Task[]
  attention: Task[]
  online: boolean
}>()
const emit = defineEmits<{
  project: [id: string, merge?: string]
  plan: [id: string]
  inspect: [id: string]
  fleet: [id?: string, node?: string]
  terminals: []
}>()
const summary = ref<Summary>(),
  unavailable = ref(false)
const labels: Record<string, string> = {
  PAUSED: '计划暂停',
  WAITING_MANUAL: '需要人工处理',
  RUNNING: '开发中',
  COMPLETED: '已完成 · 查看交付',
  FAILED: '计划失败',
}
const merges = { ready: '可验收', conflict: '合并冲突', failed: '检查失败' }
const tasks = computed(() => [...new Set([...props.attention, ...props.active])])
const projectNames = computed(() => new Map(props.projects.map((p) => [p.project_id, p.name])))
const agents = (items: string[]) =>
  [...new Set(items)].map((a) => `${a} × ${items.filter((x) => x === a).length}`).join('、') ||
  '暂无空闲终端'
let loading = false
async function load() {
  if (loading || document.hidden) return
  loading = true
  try {
    summary.value = await props.request<Summary>('/api/workbench')
    unavailable.value = false
  } catch {
    unavailable.value = true
  } finally {
    loading = false
  }
}
onMounted(load)
const timer = setInterval(load, 10000)
onUnmounted(() => clearInterval(timer))
</script>
<template>
  <section class="panel workbench" aria-label="项目与待办">
    <div class="section-heading">
      <h2>项目与待办</h2>
      <button class="text-action" @click="load">
        {{ unavailable ? '汇总暂不可用 · 重试' : '刷新看板' }}
      </button>
    </div>
    <div class="columns">
      <div>
        <h3>开发进度 · {{ projects.length }} 个项目</h3>
        <div v-if="!projects.length">还未添加项目</div>
        <article v-for="p in projects" :key="p.project_id">
          <button class="line" @click="emit('project', p.project_id)">
            <strong>{{ p.name }}</strong
            ><small>项目终端 →</small>
          </button>
          <button
            v-for="run in summary?.runs.filter((r) => r.project_id === p.project_id)"
            :key="run.run_id"
            class="line"
            @click="emit('plan', p.project_id)"
          >
            <span>{{ run.agent }} · {{ labels[run.status] || run.status }}</span>
            <progress :value="run.done" :max="run.total" />
            <small>{{ run.done }} / {{ run.total }}</small>
          </button>
        </article>
      </div>
      <div>
        <h3>任务与验收</h3>
        <button
          v-for="t in tasks"
          :key="t.task_id"
          class="line"
          @click="emit('inspect', t.task_id)"
        >
          <span>{{ t.project_name || t.terminal_id }} · {{ t.instruction }}</span
          ><small>{{ statusNames[t.status] }}</small>
        </button>
        <button
          v-for="m in summary?.merges"
          :key="m.id"
          class="line"
          @click="emit('project', m.project_id, m.id)"
        >
          <span>{{ projectNames.get(m.project_id) }} · {{ m.title }}</span
          ><small>{{ merges[m.status] }} →</small>
        </button>
        <button
          v-for="t in summary?.remote"
          :key="`${t.machine_id}:${t.source}:${t.task_id}`"
          class="line"
          @click="emit('fleet', t.task_id, t.source === 'node' ? t.machine_id : '')"
        >
          <span
            >{{ t.machine_name }} · {{ t.project_name }} · {{ t.terminal_name }} ·
            {{ t.agent }}</span
          ><small>{{ t.status === 'PENDING' ? '排队中' : statusNames[t.status] }}</small>
        </button>
        <p
          v-if="
            summary &&
            !unavailable &&
            !tasks.length &&
            !summary.merges.length &&
            !summary.remote.length
          "
        >
          暂无进行中任务或待处理合并
        </p>
      </div>
      <div>
        <h3>设备与空闲 Agent</h3>
        <button class="line" @click="emit('terminals')">
          <strong>本机</strong
          ><span>{{ online ? agents(available.map((t) => t.agent)) : '监控未就绪' }}</span>
        </button>
        <button
          v-for="m in summary?.machines"
          :key="m.machine_id"
          class="line"
          @click="emit('fleet')"
        >
          <strong>{{ m.name }}</strong
          ><span>{{
            !online || unavailable ? '状态待刷新' : m.online ? agents(m.idle) : '离线'
          }}</span>
        </button>
      </div>
    </div>
  </section>
</template>
<style scoped>
.workbench {
  padding: 20px;
  margin-bottom: 16px;
}
.columns {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr));
  gap: 24px;
  font-size: 13px;
  color: var(--secondary);
}
.columns > div {
  min-width: 0;
  max-height: 280px;
  overflow: auto;
}
.columns h3 {
  font-size: 13px;
  margin: 0 0 8px;
}
.line {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  min-width: 0;
  background: transparent;
  border: 0;
  border-top: 1px solid var(--line);
  padding: 10px 0;
  color: var(--ink);
  font: inherit;
  text-align: left;
  cursor: pointer;
}
.line:hover {
  color: var(--el-color-primary);
}
span,
strong {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
small {
  flex-shrink: 0;
  font-size: 12px;
  color: var(--el-color-primary);
}
progress {
  width: 24%;
  height: 7px;
  accent-color: var(--el-color-primary);
}
</style>
