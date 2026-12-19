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
  Command,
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
  Wifi,
  WifiOff,
  X,
} from 'lucide-vue-next'
import {
  ElButton,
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
import LoginView from './components/LoginView.vue'
import SettingsPanel from './components/SettingsPanel.vue'
import ChannelsPanel from './components/ChannelsPanel.vue'
import TaskDrawer from './components/TaskDrawer.vue'
import TaskTable from './components/TaskTable.vue'
import TerminalCard from './components/TerminalCard.vue'
import ProjectTerminals from './components/ProjectTerminals.vue'
import ThemePicker from './components/ThemePicker.vue'
import TaskPoolPanel from './components/TaskPoolPanel.vue'
import HookHistory from './components/HookHistory.vue'

const {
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
type View = 'overview' | 'terminals' | 'tasks' | 'task-pool' | 'hooks' | 'channels' | 'settings'
const navigation = [
  { key: 'overview' as View, label: '工作台总览', icon: LayoutDashboard },
  { key: 'terminals' as View, label: '终端管理', icon: TerminalSquare },
  { key: 'tasks' as View, label: '任务记录', icon: ClipboardList },
  { key: 'hooks' as View, label: 'Hook 事件历史', icon: Activity },
  { key: 'task-pool' as View, label: '任务池', icon: ClipboardList },
  { key: 'channels' as View, label: '渠道', icon: Plug },
  { key: 'settings' as View, label: '设置', icon: Settings2 },
]
const initial = (
  window.location.hash === '#feishu-configuration' ? 'channels' : window.location.hash.slice(1)
) as View
const view = ref<View>(navigation.some((item) => item.key === initial) ? initial : 'overview')
const titles = {
  overview: '工作台总览',
  terminals: '终端管理',
  tasks: '任务记录',
  hooks: 'Hook 事件历史',
  'task-pool': '任务池',
  channels: '渠道',
  settings: '设置',
}
const subtitles = {
  overview: '所有终端与任务，一目了然。',
  terminals: '按项目组织终端，在项目目录开启独立窗口。',
  tasks: '每个任务的执行过程，都有迹可循。',
  hooks: '按终端查看 Hook 事件与关联任务。',
  'task-pool': '维护可重复使用的一次性任务模板。',
  channels: '管理消息渠道、任务接收与状态通知。',
  settings: '按你的工作方式，配置本地控制台。',
}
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
  currentPage = ref(1)
const createOpen = ref(false),
  selectedTerminal = ref<string | null>(null),
  selectedTask = ref<string | null>(null)
const discovering = ref(false),
  pageSize = 12
watch(view, () => {
  query.value = ''
  filter.value = 'all'
  currentPage.value = 1
})
watch([query, filter], () => {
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
const filteredTasks = computed(() =>
  tasks.value.filter(
    (task) =>
      `${task.instruction} ${task.pool_title || ''} ${task.source === 'task_pool' ? '任务池' : '手动输入'} ${task.task_id} ${task.terminal_id}`
        .toLowerCase()
        .includes(query.value.toLowerCase()) &&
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
function retry() {
  void refresh().catch(() => {})
}
</script>
<template>
  <ElConfigProvider :locale="zhCn">
    <LoginView v-if="!authenticated" :loading="loading" :error="loginError" @login="login" />
    <div v-else class="app-shell">
      <aside class="sidebar">
        <a class="brand" href="/#overview" @click.prevent="view = 'overview'"
          ><img class="brand-icon" src="/assets/termlooper-logo.png" alt="TermLooper Logo" />
          <span>Term<span class="brand-light">Looper</span></span></a
        >
        <div class="workspace-label">
          <span class="workspace-initial">L</span>
          <div><strong>本地工作空间</strong><span>PERSONAL WORKSPACE</span></div>
          <ChevronRight :size="14" />
        </div>
        <span class="nav-label">工作空间</span>
        <nav aria-label="主导航">
          <button
            v-for="item in navigation"
            :key="item.key"
            :aria-label="item.label"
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
          <div class="local-note">
            <ShieldCheck :size="19" /><strong>运行于你的电脑</strong>
            <p>终端由你掌控，<br />每一步操作都可追踪。</p>
          </div>
          <a class="sidebar-link" href="/docs" target="_blank" rel="noopener"
            ><CircleHelp :size="16" />API 文档<ExternalLink :size="13"
          /></a>
          <div class="sidebar-footer">
            <span class="avatar">L</span>
            <div><strong>本地操作者</strong><span>Local operator</span></div>
            <button
              class="icon-button logout-button"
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
            工作空间<ChevronRight :size="13" /><span>{{ titles[view] }}</span>
          </div>
          <div class="topbar-right">
            <ThemePicker :request="request" />
            <span class="live-connection" :class="{ disconnected: !online }"
              ><span class="live-dot"></span>{{ online ? '服务在线' : '连接异常' }}</span
            ><span class="topbar-separator"></span
            ><span class="local-pill"><Command :size="13" />LOCAL</span>
          </div>
        </header>
        <main class="main-content">
          <div class="page-heading">
            <div>
              <div class="page-eyebrow">YOUR AGENT WORKSPACE</div>
              <h1>{{ titles[view] }}</h1>
              <p>{{ subtitles[view] }}</p>
            </div>
            <div class="page-actions">
              <span class="last-sync"
                ><RefreshCw :size="12" />{{ formatTime(refreshedAt) }} 同步</span
              ><ElButton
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
          <div v-if="connectionError" class="connection-banner" role="alert">
            <WifiOff :size="19" />
            <div>
              <strong>{{ online ? '监控提示' : '连接已中断或监控未就绪' }}</strong
              ><span>{{ connectionError }}</span>
            </div>
            <ElButton size="small" @click="retry">重新连接</ElButton>
          </div>
          <template v-if="view === 'overview'">
            <section class="metrics-grid" aria-label="工作台统计">
              <article class="metric-card">
                <span class="metric-name"
                  >已发现终端<span class="metric-icon mint"
                    ><TerminalSquare :size="18" /></span></span
                ><strong>{{ terminals.length }}<small>个</small></strong>
                <p><span class="mini-dot green"></span>{{ available.length }} 个空闲可用</p>
              </article>
              <article class="metric-card">
                <span class="metric-name"
                  >正在执行<span class="metric-icon blue"><Activity :size="18" /></span></span
                ><strong>{{ runningTasks.length }}<small>项</small></strong>
                <p>最近任务中的活动任务</p>
              </article>
              <article class="metric-card">
                <span class="metric-name"
                  >待人工处理<span class="metric-icon sand"><CircleAlert :size="18" /></span></span
                ><strong>{{ attentionTasks.length }}<small>项</small></strong>
                <p>{{ attentionTasks.length ? '检查对应窗口以继续' : '当前没有任务需要处理' }}</p>
              </article>
              <article class="metric-card">
                <span class="metric-name"
                  >已完成任务<span class="metric-icon lilac"><CheckCheck :size="18" /></span></span
                ><strong>{{ completedTasks.length }}<small>项</small></strong>
                <p>最近 {{ tasks.length }} 条任务记录</p>
              </article>
            </section>
            <section class="workspace-welcome">
              <div class="welcome-copy">
                <span class="eyebrow">READY WHEN YOU ARE</span>
                <h2>你的 Agent，准备好协作。</h2>
                <p>选择一个已就绪的终端，下发任务并持续追踪执行进展。</p>
                <button class="text-action" @click="view = 'terminals'">
                  管理所有终端 <ArrowRight :size="15" />
                </button>
              </div>
              <div class="welcome-terminal" aria-hidden="true">
                <div class="welcome-terminal-bar">
                  <i></i><i></i><i></i><span>workspace</span><TerminalSquare :size="12" />
                </div>
                <p><span>❯</span> connect your agents<span class="terminal-cursor"></span></p>
                <small><ShieldCheck :size="12" /> 本地执行，始终由你掌控</small>
              </div>
            </section>
            <div v-if="attentionTasks.length" class="attention-strip">
              <CircleAlert :size="18" /><span
                ><strong>{{ attentionTasks.length }} 项任务需要你的关注</strong> ·
                请到对应终端检查审批或执行状态</span
              ><button class="text-action" @click="inspect(attentionTasks[0].task_id)">
                查看任务 <ArrowUpRight :size="14" />
              </button>
            </div>
            <section class="terminal-section">
              <div class="section-heading">
                <div>
                  <h2>
                    终端窗口 <span class="count-pill">{{ terminals.length }}</span>
                  </h2>
                  <p>每个窗口，一个独立的 Agent 工作空间</p>
                </div>
                <button class="text-action muted-action" @click="view = 'terminals'">
                  查看全部 <ArrowRight :size="14" />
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
              <div v-else class="panel empty-state">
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
                <div>
                  <h2>最近任务</h2>
                  <p>从接收到完成，跟踪每一步进展</p>
                </div>
                <button class="text-action muted-action" @click="view = 'tasks'">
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
                placeholder="搜索任务内容、任务 ID 或终端"
                aria-label="搜索任务"
                clearable
              /><ElSelect v-model="filter" aria-label="筛选任务状态" class="status-filter"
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
                  >任务记录 <strong>{{ filteredTasks.length }}</strong></span
                ><small>展示最近 {{ tasks.length }} 条任务</small>
              </div>
              <TaskTable :tasks="paginatedTasks" @inspect="inspect" />
              <div v-if="filteredTasks.length > pageSize" class="pagination-footer">
                <ElPagination
                  v-model:current-page="currentPage"
                  :total="filteredTasks.length"
                  :page-size="pageSize"
                  layout="prev, pager, next"
                />
              </div></section
          ></template>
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
            ><span>TermLooper <span class="footer-version">v0.1.0</span></span>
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
