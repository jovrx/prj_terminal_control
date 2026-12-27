<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  Activity,
  ArrowRight,
  ArrowUpRight,
  CheckCheck,
  ChevronRight,
  CircleAlert,
  CircleHelp,
  ClipboardList,
  Layers,
  Monitor,
  ExternalLink,
  LayoutDashboard,
  LogOut,
  Plus,
  Plug,
  RefreshCw,
  Search,
  Settings2,
  ShieldCheck,
  TerminalSquare,
  Users,
  WifiOff,
  X,
} from 'lucide-vue-next'
import {
  ElButton,
  ElButtonGroup,
  ElConfigProvider,
  ElInput,
  ElMessage,
  ElOption,
  ElPagination,
  ElSelect,
} from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { attention, canSend, formatTime, message, statusNames, stopped } from './domain'
import type { Task, TaskStatus, Terminal } from './types'
import { useConsole } from './useConsole'
import CreateTaskDialog from './components/CreateTaskDialog.vue'
import TeamPanel from './components/TeamPanel.vue'
import WorkbenchPanel from './components/WorkbenchPanel.vue'
import FirstRun from './components/FirstRun.vue'
import LoginView from './components/LoginView.vue'
import SettingsPanel from './components/SettingsPanel.vue'
import ChannelsPanel from './components/ChannelsPanel.vue'
import TaskDrawer from './components/TaskDrawer.vue'
import TaskTable from './components/TaskTable.vue'
import TaskTimeline from './components/TaskTimeline.vue'
import TerminalCard from './components/TerminalCard.vue'
import ProjectTerminals from './components/ProjectTerminals.vue'
import ThemePicker from './components/ThemePicker.vue'
import TaskPoolPanel from './components/TaskPoolPanel.vue'
import AutonomousDevelopmentPanel from './components/AutonomousDevelopmentPanel.vue'
import HookHistory from './components/HookHistory.vue'
import FleetPanel from './components/FleetPanel.vue'

const {
  member,
  authenticated,
  online,
  loading,
  loginError,
  connectionError,
  terminals,
  projects,
  launches,
  tasks,
  taskPool,
  runtime,
  preferences,
  refreshedAt,
  request,
  refresh,
  login,
  logout,
} = useConsole()
type View =
  | 'overview'
  | 'terminals'
  | 'fleet'
  | 'tasks'
  | 'task-pool'
  | 'autonomous'
  | 'hooks'
  | 'channels'
  | 'team'
  | 'settings'
const navigation = [
  { key: 'overview' as View, label: '工作台总览', short: '总览', icon: LayoutDashboard },
  { key: 'terminals' as View, label: '终端管理', short: '终端', icon: TerminalSquare },
  { key: 'fleet' as View, label: '多机管理', short: '多机', icon: Monitor },
  { key: 'tasks' as View, label: '任务记录', short: '记录', icon: ClipboardList },
  { key: 'hooks' as View, label: 'Hook 事件历史', short: '事件', icon: Activity },
  { key: 'task-pool' as View, label: '任务池', short: '任务池', icon: Layers },
  { key: 'autonomous' as View, label: '自动开发', short: '自动', icon: Activity },
  { key: 'channels' as View, label: '渠道', short: '渠道', icon: Plug },
  { key: 'team' as View, label: '团队协作', short: '团队', icon: Users },
  { key: 'settings' as View, label: '设置', short: '设置', icon: Settings2 },
]
const availableNavigation = computed(() =>
  navigation.filter((item) => item.key !== 'fleet' || runtime.value?.fleet_gateway),
)
const initial = (
  window.location.hash === '#feishu-configuration' ? 'channels' : window.location.hash.slice(1)
) as View
const view = ref<View>(navigation.some((item) => item.key === initial) ? initial : 'overview')
const titles = {
  overview: '工作台总览',
  terminals: '终端管理',
  fleet: '多机管理',
  tasks: '任务记录',
  hooks: 'Hook 事件历史',
  'task-pool': '任务池',
  autonomous: '自动开发',
  channels: '渠道',
  team: '团队协作',
  settings: '设置',
}
const subtitles = {
  terminals: '按项目组织终端，在项目目录开启独立窗口。',
  fleet: '查看各机器的项目与终端，并跟踪经网关派发的任务。',
  tasks: '每个任务的执行过程，都有迹可循。',
  hooks: '按终端查看 Hook 事件与关联任务。',
  'task-pool': '维护可重复使用的一次性任务模板。',
  autonomous: '按版本顺序连续开发，完成后自动进入下一版本。',
  channels: '管理消息渠道、任务接收与状态通知。',
  team: '管理本机项目的访问权限、交付指标和共享知识。',
  settings: '按你的工作方式，配置本地控制台。',
}
watch([authenticated, runtime], () => {
  if (authenticated.value && view.value === 'fleet' && !runtime.value?.fleet_gateway)
    view.value = 'overview'
})
watch(
  view,
  (value) => {
    const search = value === 'terminals' ? window.location.search : ''
    window.history.replaceState(null, '', `${window.location.pathname}${search}#${value}`)
  },
  { immediate: true },
)
const query = ref(''),
  filter = ref('all'),
  taskProject = ref('all'),
  taskView = ref<'list' | 'timeline'>('list'),
  currentPage = ref(1)
const createOpen = ref(false),
  selectedTerminal = ref<string | null>(null),
  selectedTask = ref<string | null>(null)
const discovering = ref(false),
  pageSize = 12
watch(view, () => {
  if (view.value !== 'fleet') fleetDetail.value = undefined
  if (view.value !== 'autonomous') initialPlanProject.value = ''
  query.value = ''
  filter.value = 'all'
  taskProject.value = 'all'
  currentPage.value = 1
})
watch([query, filter, taskProject], () => {
  currentPage.value = 1
})
watch(authenticated, (value) => {
  if (!value) {
    createOpen.value = false
    selectedTask.value = null
  }
})
const minimumConfidence = computed(() => preferences.value?.service.minimum_confidence ?? 0.9)
const available = computed(() =>
  terminals.value.filter((terminal) => canSend(terminal, minimumConfidence.value)),
)
const activeTasks = computed(() => tasks.value.filter((task) => !stopped.has(task.status)))
const runningTasks = computed(() =>
  activeTasks.value.filter(
    (task) => !['WAITING_APPROVAL', 'WAITING_RECOVERY'].includes(task.status),
  ),
)
const attentionTasks = computed(() =>
  tasks.value.filter((task) => attention.has(task.status) && task.reserved),
)
const completedTasks = computed(() => tasks.value.filter((task) => task.status === 'COMPLETED'))
const taskProjects = computed(() => {
  const names = new Map<string, string>()
  for (const task of tasks.value) {
    if (task.project_id && !names.has(task.project_id)) {
      names.set(task.project_id, task.project_name || task.project_id)
    }
  }
  return [...names].sort((a, b) => a[1].localeCompare(b[1], 'zh-CN'))
})
const filteredTasks = computed(() =>
  tasks.value.filter(
    (task) =>
      `${task.instruction} ${task.project_name || ''} ${task.pool_title || ''} ${task.source === 'task_pool' ? '任务池' : task.source === 'autonomous' ? '自动开发' : task.source === 'roadmap' ? '路线图规划' : '手动输入'} ${task.task_id} ${task.terminal_id}`
        .toLowerCase()
        .includes(query.value.toLowerCase()) &&
      (taskProject.value === 'all' || (task.project_id || 'ungrouped') === taskProject.value) &&
      (filter.value === 'all' || task.status === filter.value),
  ),
)
const paginatedTasks = computed(() =>
  filteredTasks.value.slice((currentPage.value - 1) * pageSize, currentPage.value * pageSize),
)
const needsInspection = computed(() => terminals.value.filter((t) => t.agent === 'unknown').length)
function create(terminal?: Terminal) {
  if (!online.value || !available.value.length) return
  selectedTerminal.value = terminal?.terminal_id || available.value[0].terminal_id
  createOpen.value = true
}
function inspect(id: string) {
  selectedTask.value = id
}
async function created(task: Task) {
  createOpen.value = false
  selectedTask.value = task.task_id
  ElMessage.success('任务已接收，正在等待调度')
  await refresh().catch(() => {})
}
async function discover() {
  if (!online.value || discovering.value) return
  discovering.value = true
  try {
    await request('/api/terminals/refresh', { method: 'POST' })
    await refresh()
    ElMessage.success('终端列表已刷新')
  } catch (err) {
    ElMessage.error(message(err))
  } finally {
    discovering.value = false
  }
}
const initialPlanProject = ref('')
const fleetDetail = ref<{ id?: string; node?: string }>()
function openFleet(id?: string, node?: string) {
  fleetDetail.value = { id, node }
  view.value = 'fleet'
}
function openPlan(id: string) {
  initialPlanProject.value = id
  view.value = 'autonomous'
}
function openProject(id: string, merge?: string) {
  const params = new URLSearchParams({ mergeProject: id })
  if (merge) params.set('merge', merge)
  window.history.replaceState(null, '', `?${params}`)
  view.value = 'terminals'
}
function retry() {
  void refresh().catch(() => {})
}
</script>
<template>
  <ElConfigProvider :locale="zhCn">
    <LoginView v-if="!authenticated" :loading="loading" :error="loginError" @login="login" />
    <main v-else-if="member" class="team-page">
      <div class="team-header">
        <div>
          <small
            >{{ member.name }} · {{ member.role === 'developer' ? '开发者' : '观察者' }} ·
            {{ member.machine_id }}</small
          >
          <h1>{{ member.project_name }}</h1>
        </div>
        <ElButton @click="logout()">退出登录</ElButton>
      </div>
      <p v-if="connectionError" role="alert">{{ connectionError }}</p>
      <TeamPanel :member="member" :request="request" :online="online" />
    </main>
    <div v-else class="app-shell" :class="{ 'has-fleet-navigation': runtime?.fleet_gateway }">
      <aside class="sidebar">
        <a class="brand" href="/#overview" @click.prevent="view = 'overview'">
          <picture>
            <source media="(max-width: 950px)" srcset="/assets/termlooper-symbol.svg" />
            <img class="brand-logo" src="/assets/termlooper-logo.svg" alt="TermLooper Logo" />
          </picture>
        </a>
        <span class="nav-label">工作空间</span>
        <nav aria-label="主导航">
          <button
            v-for="item in availableNavigation"
            :key="item.key"
            :aria-label="item.label"
            :title="item.label"
            :data-short="item.short"
            :aria-current="view === item.key ? 'page' : undefined"
            :class="{ active: view === item.key }"
            @click="view = item.key"
          >
            <component :is="item.icon" :size="19" /><span>{{ item.label }}</span
            ><span v-if="item.key === 'terminals'" class="nav-counter">{{ terminals.length }}</span
            ><span v-if="item.key === 'tasks' && activeTasks.length" class="nav-counter">{{
              activeTasks.length
            }}</span>
          </button>
        </nav>
        <div class="sidebar-bottom">
          <a class="sidebar-link" href="/docs" target="_blank" rel="noopener"
            ><CircleHelp :size="16" />API 文档<ExternalLink :size="13"
          /></a>
          <div class="sidebar-footer">
            <span class="avatar"><Monitor :size="17" /></span>
            <div><strong>本地操作者</strong><span>本地工作空间</span></div>
            <button
              class="icon-button logout-button"
              data-short="退出"
              aria-label="退出登录"
              title="退出登录"
              @click="logout()"
            >
              <LogOut :size="17" />
            </button>
          </div>
        </div>
      </aside>
      <div class="main-region">
        <header class="topbar">
          <div class="breadcrumb">
            <Monitor :size="16" />{{ view === 'fleet' ? '网关工作空间' : '本地工作空间'
            }}<ChevronRight :size="13" /><span>{{ titles[view] }}</span>
          </div>
          <div class="topbar-right">
            <span v-if="view !== 'fleet'" class="last-sync"
              ><RefreshCw :size="13" />{{ formatTime(refreshedAt) }} 同步</span
            >
            <span v-if="view !== 'fleet'" class="live-connection" :class="{ disconnected: !online }"
              ><span class="live-dot"></span>{{ online ? '服务在线' : '连接异常' }}</span
            >
            <span class="topbar-separator"></span>
            <ThemePicker :request="request" />
          </div>
        </header>
        <main class="main-content">
          <div class="page-heading">
            <div>
              <h1>{{ titles[view] }}</h1>
              <p v-if="view !== 'overview'">{{ subtitles[view] }}</p>
            </div>
            <div class="page-actions">
              <ElButton
                v-if="view === 'terminals'"
                :loading="discovering"
                :disabled="!online"
                @click="discover"
                ><RefreshCw :size="15" />重新发现</ElButton
              ><ElButton
                v-if="['overview', 'terminals', 'tasks', 'task-pool'].includes(view)"
                type="primary"
                :disabled="!online || !available.length"
                @click="create()"
                ><Plus :size="17" />新建任务</ElButton
              >
            </div>
          </div>
          <div v-if="connectionError && view !== 'fleet'" class="connection-banner" role="alert">
            <WifiOff :size="19" />
            <div>
              <strong>{{ online ? '监控提示' : '连接已中断或监控未就绪' }}</strong
              ><span>{{ connectionError }}</span>
            </div>
            <ElButton size="small" @click="retry">重新连接</ElButton>
          </div>
          <FirstRun
            v-if="preferences?.desktop"
            v-show="view === 'overview'"
            :data="preferences"
            :online="online"
            :projects="projects"
            :terminals="terminals"
            :launches="launches"
            :request="request"
            @refresh="retry"
            @channels="view = 'channels'"
            @settings="view = 'settings'"
            @inspect="inspect"
          />
          <template v-if="view === 'overview'">
            <section class="metrics-grid" aria-label="工作台统计">
              <article class="metric-card">
                <span class="metric-icon"><TerminalSquare :size="21" /></span>
                <span>已发现终端</span><strong>{{ terminals.length }}</strong>
              </article>
              <article class="metric-card">
                <span class="metric-icon blue"><Activity :size="21" /></span>
                <span>正在执行</span><strong>{{ runningTasks.length }}</strong>
              </article>
              <article class="metric-card">
                <span class="metric-icon amber"><CircleAlert :size="21" /></span>
                <span>待人工处理</span><strong>{{ attentionTasks.length }}</strong>
              </article>
              <article class="metric-card">
                <span class="metric-icon green"><CheckCheck :size="21" /></span>
                <span>已完成任务</span><strong>{{ completedTasks.length }}</strong>
              </article>
            </section>
            <div v-if="attentionTasks.length" class="attention-strip">
              <CircleAlert :size="18" /><span
                ><strong>{{ attentionTasks.length }} 项任务需要你的关注</strong> ·
                请到对应终端检查审批或执行状态</span
              ><button class="text-action" @click="inspect(attentionTasks[0].task_id)">
                查看任务 <ArrowUpRight :size="14" />
              </button>
            </div>
            <WorkbenchPanel
              :request="request"
              :projects="projects"
              :available="available"
              :active="activeTasks"
              :attention="attentionTasks"
              :online="online"
              @inspect="inspect"
              @project="openProject"
              @plan="openPlan"
              @fleet="openFleet"
              @terminals="view = 'terminals'"
            />
            <section class="panel terminal-section">
              <div class="section-heading">
                <h2>
                  终端窗口
                  <span v-if="terminals.length && online" class="section-meta"
                    >{{ available.length }} / {{ terminals.length }} 空闲可用</span
                  >
                </h2>
                <button class="text-action" @click="view = 'terminals'">
                  管理所有终端 <ArrowRight :size="15" />
                </button>
              </div>
              <div v-if="terminals.length" class="terminal-grid">
                <TerminalCard
                  v-for="terminal in terminals.slice(0, 3)"
                  :key="terminal.terminal_id"
                  :terminal="terminal"
                  :minimum-confidence="minimumConfidence"
                  :tasks="tasks"
                  :online="online"
                  @create="create"
                  @inspect="inspect"
                />
              </div>
              <div v-else class="empty-state">
                <span class="empty-icon"><TerminalSquare :size="30" /></span>
                <h3>还没有发现终端窗口</h3>
                <p>打开独立的 Windows Terminal 窗口，控制台会自动发现。</p>
                <ElButton :disabled="!online" @click="discover"
                  ><RefreshCw :size="14" />重新发现终端</ElButton
                >
              </div>
            </section>
            <section class="panel recent-tasks">
              <div class="section-heading">
                <h2>
                  最近任务 <span class="section-meta">{{ tasks.length }} 条记录</span>
                </h2>
                <button class="text-action" @click="view = 'tasks'">
                  全部记录 <ArrowRight :size="14" />
                </button>
              </div>
              <TaskTable :tasks="tasks.slice(0, 5)" compact @inspect="inspect" />
            </section>
          </template>
          <template v-else-if="view === 'terminals'"
            ><div class="filter-toolbar">
              <ElInput
                v-model="query"
                :prefix-icon="Search"
                placeholder="搜索项目、目录、终端名称或 Agent"
                aria-label="搜索终端"
                clearable
              />
              <div class="filter-tabs">
                <button
                  v-for="group in [
                    { value: 'all', label: '全部终端' },
                    { value: 'available', label: '空闲可用' },
                    { value: 'attention', label: '待检查' },
                  ]"
                  :key="group.value"
                  :class="{ active: filter === group.value }"
                  @click="filter = group.value"
                >
                  {{ group.label }}
                </button>
              </div>
            </div>
            <div v-if="needsInspection" class="subtle-notice">
              <CircleAlert :size="16" /><span
                >{{ needsInspection }} 个终端无法可靠识别。请检查窗口中的
                Agent，识别明确后才可发送任务。</span
              >
            </div>
            <ProjectTerminals
              :projects="projects"
              :agents="preferences?.agents || []"
              :launches="launches"
              :terminals="terminals"
              :tasks="tasks"
              :online="online"
              :minimum-confidence="minimumConfidence"
              :query="query"
              :filter="filter"
              :request="request"
              @refresh="retry"
              @create="create"
              @inspect="inspect"
          /></template>
          <template v-else-if="view === 'tasks'"
            ><div class="filter-toolbar">
              <ElInput
                v-model="query"
                :prefix-icon="Search"
                placeholder="搜索任务内容、项目、任务 ID 或终端"
                aria-label="搜索任务"
                clearable
              />
              <ElSelect v-model="taskProject" aria-label="筛选任务项目" class="status-filter">
                <ElOption label="全部项目" value="all" />
                <ElOption label="未分组" value="ungrouped" />
                <ElOption v-for="[id, name] in taskProjects" :key="id" :label="name" :value="id" />
              </ElSelect>
              <ElSelect v-model="filter" aria-label="筛选任务状态" class="status-filter"
                ><ElOption label="全部状态" value="all" /><ElOption
                  v-for="(label, value) in statusNames"
                  :key="value"
                  :label="label"
                  :value="value"
              /></ElSelect>
            </div>
            <section class="panel task-records">
              <div class="records-heading">
                <span
                  >任务记录
                  <strong v-if="taskView === 'list'">{{ filteredTasks.length }}</strong></span
                >
                <ElButtonGroup aria-label="任务记录视图">
                  <ElButton
                    size="small"
                    :type="taskView === 'list' ? 'primary' : 'default'"
                    :aria-pressed="taskView === 'list'"
                    @click="taskView = 'list'"
                    >列表</ElButton
                  >
                  <ElButton
                    size="small"
                    :type="taskView === 'timeline' ? 'primary' : 'default'"
                    :aria-pressed="taskView === 'timeline'"
                    @click="taskView = 'timeline'"
                    >执行时间轴</ElButton
                  >
                </ElButtonGroup>
              </div>
              <TaskTimeline
                v-if="taskView === 'timeline'"
                :tasks="filteredTasks"
                @inspect="(task) => inspect(task.task_id)"
              />
              <TaskTable v-else :tasks="paginatedTasks" @inspect="inspect" />
              <div
                v-if="taskView === 'list' && filteredTasks.length > pageSize"
                class="pagination-footer"
              >
                <ElPagination
                  v-model:current-page="currentPage"
                  :total="filteredTasks.length"
                  :page-size="pageSize"
                  layout="prev, pager, next"
                />
              </div></section
          ></template>
          <FleetPanel
            :initial-task="fleetDetail?.id"
            :initial-node="fleetDetail?.node"
            v-else-if="view === 'fleet' && runtime?.fleet_gateway"
            :request="request"
          />
          <AutonomousDevelopmentPanel
            v-else-if="view === 'autonomous'"
            :initial-project="initialPlanProject"
            :projects="projects"
            :terminals="terminals"
            :online="online"
            :request="request"
          />
          <TaskPoolPanel
            v-else-if="view === 'task-pool'"
            :items="taskPool"
            :projects="projects"
            :online="online"
            :request="request"
            @changed="retry"
          />
          <HookHistory
            v-else-if="view === 'hooks'"
            :request="request"
            :projects="projects"
            :online="online"
          />
          <ChannelsPanel
            v-else-if="view === 'channels' && preferences"
            :data="preferences"
            :online="online"
            :has-active-tasks="!!activeTasks.length"
            :request="request"
            :terminals="terminals"
            :runtime="runtime"
            @saved="retry"
          />
          <TeamPanel
            v-else-if="view === 'team'"
            :request="request"
            :projects="
              projects.filter(
                (p) =>
                  !p.machine_id || !runtime?.machine || p.machine_id === runtime.machine.machine_id,
              )
            "
            :terminals="terminals"
            :online="online"
          />
          <SettingsPanel
            v-else-if="view === 'settings' && preferences"
            :data="preferences"
            :online="online"
            :has-active-tasks="!!activeTasks.length"
            :request="request"
            :terminals="terminals"
            @saved="retry"
          />
          <footer class="page-footer">
            <span><ShieldCheck :size="13" /> 本地运行 · 保留 Agent 原有权限确认</span
            ><span>TermLooper <span class="footer-version">v0.6.4</span></span>
          </footer>
        </main>
      </div>
      <CreateTaskDialog
        :open="createOpen"
        :terminals="terminals"
        :minimum-confidence="minimumConfidence"
        :selected="selectedTerminal"
        :timeout="preferences?.editable.timeout_seconds || 1800"
        :online="online"
        :request="request"
        :task-pool="taskPool"
        @close="createOpen = false"
        @created="created"
      />
      <TaskDrawer
        v-if="selectedTask"
        :key="selectedTask"
        :task-id="selectedTask"
        :online="online"
        :request="request"
        @close="selectedTask = null"
        @changed="retry"
      />
    </div>
  </ElConfigProvider>
</template>
