<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  ChevronDown,
  ChevronRight,
  Folder,
  FolderOpen,
  Plus,
  Settings2,
  TerminalSquare,
  Trash2,
} from 'lucide-vue-next'
import { ElButton, ElDialog, ElMessage, ElMessageBox, ElOption, ElSelect } from 'element-plus'
import { canSend, message, terminalState } from '../domain'
import type {
  Project,
  InstalledAgent,
  ProjectAgentStatus,
  ProjectSuggestion,
  ProjectSuggestionResult,
  RequestApi,
  Task,
  Terminal,
  TerminalLaunch,
} from '../types'
import ProjectCleanup from './ProjectCleanup.vue'
import ProjectDialog from './ProjectDialog.vue'
import ProjectMergeHistory from './ProjectMergeHistory.vue'
import TerminalCard from './TerminalCard.vue'

const props = defineProps<{
  projects: Project[]
  agents: InstalledAgent[]
  launches: TerminalLaunch[]
  terminals: Terminal[]
  tasks: Task[]
  online: boolean
  minimumConfidence: number
  query: string
  filter: string
  request: RequestApi
}>()
const emit = defineEmits<{ refresh: []; create: [terminal: Terminal]; inspect: [id: string] }>()
const selectedProject = ref(''),
  selectedTerminal = ref('')
const mergeLink = new URLSearchParams(window.location.search)
const linkedProject = mergeLink.get('mergeProject')
const linkedMerge = mergeLink.get('merge') || ''
const mergeHistoryOpen = ref(!!linkedProject && !!linkedMerge)
const cleanupOpen = ref(false)
let followMergeLink = mergeHistoryOpen.value
const collapsed = ref(new Set<string>())
const dialogOpen = ref(false),
  editing = ref<Project | null>(null)
const busy = ref(false),
  error = ref(''),
  assigning = ref(false)
const suggestionsOpen = ref(false)
const detecting = ref(false)
const confirming = ref('')
const suggestionError = ref('')
const suggestionResult = ref<ProjectSuggestionResult | null>(null)
const confirmedCount = ref(0)
const suggestions = computed(() =>
  (suggestionResult.value?.suggestions || []).filter((suggestion) => {
    const item = props.terminals.find((t) => t.terminal_id === suggestion.terminal_id)
    return (
      (!item || (item.present && !item.project_id)) &&
      props.projects.some((p) => p.project_id === suggestion.project_id)
    )
  }),
)
async function detectProjects() {
  if (!props.online || detecting.value || confirming.value) return
  suggestionsOpen.value = true
  detecting.value = true
  suggestionError.value = ''
  suggestionResult.value = null
  confirmedCount.value = 0
  try {
    suggestionResult.value = await props.request<ProjectSuggestionResult>(
      '/api/terminals/project-suggestions',
      { method: 'POST' },
    )
    emit('refresh')
  } catch (err) {
    suggestionError.value = message(err)
  } finally {
    detecting.value = false
  }
}
async function confirmSuggestion(suggestion: ProjectSuggestion) {
  if (!props.online || confirming.value || detecting.value) return
  confirming.value = suggestion.terminal_id
  suggestionError.value = ''
  try {
    await props.request(`/api/terminals/${suggestion.terminal_id}/project-suggestion`, {
      method: 'POST',
      body: JSON.stringify({ project_id: suggestion.project_id }),
    })
    if (suggestionResult.value) {
      suggestionResult.value.suggestions = suggestionResult.value.suggestions.filter(
        (item) => item.terminal_id !== suggestion.terminal_id,
      )
    }
    confirmedCount.value++
    selectProject(suggestion.project_id)
    collapsed.value.delete(suggestion.project_id)
    emit('refresh')
    ElMessage.success(`已归入「${suggestion.project_name}」`)
  } catch (err) {
    suggestionError.value = message(err)
  } finally {
    confirming.value = ''
  }
}
const storageKey = 'terminal-agent-launch-requests'
function storedRequests(): Record<string, string> {
  try {
    const stored = JSON.parse(sessionStorage.getItem(storageKey) || '{}')
    return stored && typeof stored === 'object' && !Array.isArray(stored) ? stored : {}
  } catch {
    return {}
  }
}
const requests = ref(storedRequests())
const requestAgentsKey = `${storageKey}-agents`
function storedAgents(): Record<string, string> {
  try {
    const value = JSON.parse(sessionStorage.getItem(requestAgentsKey) || '{}')
    if (value && typeof value === 'object' && !Array.isArray(value)) return value
  } catch {
    /* A previous session may not have stored agent selections. */
  }
  return {}
}
const requestAgents = ref(storedAgents())
function persistRequests() {
  sessionStorage.setItem(storageKey, JSON.stringify(requests.value))
  sessionStorage.setItem(requestAgentsKey, JSON.stringify(requestAgents.value))
}
const project = computed(
  () => props.projects.find((p) => p.project_id === selectedProject.value) || null,
)
const terminal = computed(
  () => props.terminals.find((t) => t.terminal_id === selectedTerminal.value) || null,
)
const agentStatus = ref<ProjectAgentStatus | null>(null)
const hookBusy = ref(false)
const launchAgent = ref('shell')
watch(
  [selectedProject, () => props.launches],
  () => {
    const id = selectedProject.value
    if (!requests.value[id]) return
    const existing = props.launches.find((item) => item.request_id === requests.value[id])
    launchAgent.value = existing ? existing.agent || 'shell' : requestAgents.value[id] || 'shell'
  },
  { immediate: true },
)
let statusVersion = 0
async function loadAgentStatus() {
  const id = project.value?.project_id
  const version = ++statusVersion
  if (!id) {
    agentStatus.value = null
    return
  }
  if (agentStatus.value?.project_id !== id) agentStatus.value = null
  try {
    const result = await props.request<ProjectAgentStatus>(`/api/projects/${id}/status`)
    if (version === statusVersion) agentStatus.value = result
  } catch {
    if (version === statusVersion) agentStatus.value = null
  }
}
watch([selectedProject, () => props.terminals], () => void loadAgentStatus(), { immediate: true })
onBeforeUnmount(() => {
  statusVersion++
})
async function enableHooks() {
  const id = project.value?.project_id
  if (!id || !props.online || hookBusy.value) return
  hookBusy.value = true
  try {
    await props.request(`/api/projects/${id}/hooks`, { method: 'POST' })
    await loadAgentStatus()
    ElMessage.success('项目局部 Hook 已配置')
  } catch (err) {
    ElMessage.error(message(err))
  } finally {
    hookBusy.value = false
  }
}
function matchesState(t: Terminal) {
  return (
    props.filter === 'all' ||
    t.agent === props.filter ||
    (props.filter === 'available' && canSend(t, props.minimumConfidence)) ||
    (props.filter === 'attention' && (t.agent === 'unknown' || t.screen_state === 'approval'))
  )
}
const groups = computed(() => {
  const needle = props.query.trim().toLowerCase()
  const entries = [
    ...props.projects.map((p) => ({ id: p.project_id, name: p.name, directory: p.directory })),
    { id: 'ungrouped', name: '未分组终端', directory: '' },
  ]
  return entries
    .map((group) => {
      const all = props.terminals.filter((t) => (t.project_id || 'ungrouped') === group.id)
      const match = `${group.name} ${group.directory}`.toLowerCase().includes(needle)
      const children = all.filter(
        (t) =>
          matchesState(t) &&
          (match ||
            `${t.display_name || ''} ${t.title} ${t.terminal_id} ${t.agent}`
              .toLowerCase()
              .includes(needle)),
      )
      return { ...group, all, children, match }
    })
    .filter((group) =>
      group.id === 'ungrouped'
        ? group.all.length > 0 && (!needle || group.match || group.children.length)
        : !needle || group.match || group.children.length,
    )
})
const currentGroup = computed(() => groups.value.find((g) => g.id === selectedProject.value))
const visibleTerminals = computed(() => {
  const items = currentGroup.value?.children || []
  return selectedTerminal.value
    ? items.filter((t) => t.terminal_id === selectedTerminal.value)
    : items
})
const starts = computed(() =>
  props.launches.filter((l) => l.project_id === selectedProject.value).slice(0, 4),
)
const starting = computed(
  () =>
    busy.value || starts.value.some((l) => l.status === 'pending' || l.status === 'unassociated'),
)
watch(
  [() => props.projects, () => props.terminals],
  () => {
    if (
      followMergeLink &&
      linkedProject &&
      props.projects.some((p) => p.project_id === linkedProject)
    ) {
      selectProject(linkedProject)
      followMergeLink = false
    }
    if (
      !selectedProject.value ||
      (selectedProject.value !== 'ungrouped' &&
        !props.projects.some((p) => p.project_id === selectedProject.value))
    ) {
      selectedProject.value = props.projects[0]?.project_id || 'ungrouped'
    }
    if (selectedTerminal.value && !terminal.value) selectedTerminal.value = ''
    if (terminal.value) selectedProject.value = terminal.value.project_id || 'ungrouped'
  },
  { immediate: true },
)
watch(
  () => props.launches,
  (launches) => {
    for (const launch of launches) {
      if (requests.value[launch.project_id] !== launch.request_id) continue
      if (launch.status === 'opened' && launch.terminal_id) {
        selectedProject.value = launch.project_id
        selectedTerminal.value = launch.terminal_id
        collapsed.value.delete(launch.project_id)
        delete requests.value[launch.project_id]
        delete requestAgents.value[launch.project_id]
        persistRequests()
        error.value = ''
      } else if (launch.status === 'failed') {
        delete requests.value[launch.project_id]
        delete requestAgents.value[launch.project_id]
        persistRequests()
      }
    }
  },
  { immediate: true },
)
function selectProject(id: string) {
  selectedProject.value = id
  selectedTerminal.value = ''
  error.value = ''
}
function selectTerminal(t: Terminal) {
  selectedProject.value = t.project_id || 'ungrouped'
  selectedTerminal.value = t.terminal_id
  error.value = ''
}
function toggle(id: string) {
  if (collapsed.value.has(id)) collapsed.value.delete(id)
  else collapsed.value.add(id)
}
function configure(value: Project | null) {
  editing.value = value
  dialogOpen.value = true
}
function saved(value: Project) {
  dialogOpen.value = false
  selectProject(value.project_id)
  collapsed.value.delete(value.project_id)
  emit('refresh')
  ElMessage.success('项目已保存')
}
async function launch() {
  if (!project.value || !props.online || starting.value) return
  const id = project.value.project_id
  const requestId = requests.value[id] || crypto.randomUUID()
  const original = props.launches.find((item) => item.request_id === requestId)
  const agent = original ? original.agent || 'shell' : requestAgents.value[id] || launchAgent.value
  requests.value[id] = requestId
  requestAgents.value[id] = agent
  persistRequests()
  busy.value = true
  error.value = ''
  try {
    const result = await props.request<TerminalLaunch>(`/api/projects/${id}/terminals`, {
      method: 'POST',
      body: JSON.stringify({
        request_id: requestId,
        agent: agent === 'shell' ? null : agent,
      }),
    })
    if (result.status === 'failed') {
      delete requests.value[id]
      delete requestAgents.value[id]
      persistRequests()
    }
    emit('refresh')
  } catch (err) {
    error.value = `${message(err)}。可重试同一创建请求，请先检查新窗口是否已打开。`
  } finally {
    busy.value = false
  }
}
async function assign(value: string) {
  if (!terminal.value || !props.online || assigning.value) return
  assigning.value = true
  try {
    await props.request(`/api/terminals/${terminal.value.terminal_id}/project`, {
      method: 'PATCH',
      body: JSON.stringify({ project_id: value || null }),
    })
    selectedProject.value = value || 'ungrouped'
    collapsed.value.delete(selectedProject.value)
    emit('refresh')
  } catch (err) {
    ElMessage.error(message(err))
  } finally {
    assigning.value = false
  }
}
async function remove() {
  if (!project.value || busy.value || !props.online) return
  const value = project.value
  try {
    await ElMessageBox.confirm(`删除「${value.name}」的项目配置？任务记录会保留。`, '删除项目', {
      confirmButtonText: '删除配置',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    return
  }
  busy.value = true
  try {
    await props.request(`/api/projects/${value.project_id}`, { method: 'DELETE' })
    emit('refresh')
    ElMessage.success('项目配置已删除')
  } catch (err) {
    ElMessage.error(message(err))
  } finally {
    busy.value = false
  }
}
</script>
<template>
  <div class="project-toolbar">
    <span>{{ projects.length }} 个项目 · {{ terminals.length }} 个终端</span>
    <div class="project-actions">
      <ElButton :disabled="!online || !!confirming" :loading="detecting" @click="detectProjects">
        检测未分组终端
      </ElButton>
      <ElButton type="primary" :disabled="!online" @click="configure(null)"
        ><Plus :size="15" />新建项目</ElButton
      >
    </div>
  </div>
  <div class="project-workspace">
    <aside class="panel project-tree-panel">
      <div class="project-tree-heading"><Folder :size="17" />项目终端</div>
      <div role="tree" aria-label="项目终端" class="project-tree">
        <div
          v-for="group in groups"
          :key="group.id"
          role="treeitem"
          :aria-label="group.name"
          :aria-expanded="!!query || !collapsed.has(group.id)"
          :aria-selected="selectedProject === group.id && !selectedTerminal"
        >
          <div
            class="project-node"
            :class="{ selected: selectedProject === group.id && !selectedTerminal }"
          >
            <button
              class="tree-toggle"
              :aria-label="`${collapsed.has(group.id) ? '展开' : '折叠'}${group.name}`"
              @click="toggle(group.id)"
            >
              <ChevronRight v-if="collapsed.has(group.id) && !query" :size="15" /><ChevronDown
                v-else
                :size="15"
              />
            </button>
            <button
              class="project-node-select"
              :aria-label="`选择项目 ${group.name}`"
              @click="selectProject(group.id)"
            >
              <FolderOpen :size="17" /><span class="project-node-label"
                ><strong>{{ group.name }}</strong
                ><small v-if="group.directory" :title="group.directory">{{
                  group.directory
                }}</small></span
              ><span class="tree-count">{{ group.all.length }}</span>
            </button>
          </div>
          <div v-if="!!query || !collapsed.has(group.id)" role="group" class="terminal-children">
            <button
              v-for="item in group.children"
              :key="item.terminal_id"
              role="treeitem"
              :aria-label="item.display_name || item.title || item.terminal_id"
              :aria-selected="selectedTerminal === item.terminal_id"
              class="terminal-node"
              :class="{ selected: selectedTerminal === item.terminal_id }"
              @click="selectTerminal(item)"
            >
              <TerminalSquare :size="15" /><span>{{
                item.display_name || item.title || item.terminal_id
              }}</span
              ><small>{{ terminalState(item, tasks, minimumConfidence).name }}</small>
            </button>
            <span v-if="!group.children.length" class="tree-empty">{{
              group.all.length ? '没有符合条件的终端' : '暂无终端'
            }}</span>
          </div>
        </div>
        <p v-if="!groups.length" class="tree-empty">
          {{ query ? '没有匹配的项目或终端' : '新建项目，开始组织你的终端。' }}
        </p>
      </div>
    </aside>
    <section class="project-detail">
      <div class="panel project-detail-heading">
        <div class="project-detail-title">
          <h2>{{ project?.name || '未分组终端' }}</h2>
          <p v-if="project" class="project-path">
            <code>{{ project.directory }}</code
            ><span title="越小越靠前">排序值：{{ project.sort_order ?? 0 }}</span>
          </p>
          <p v-else>将已有窗口归入项目，便于统一管理。</p>
          <p v-if="agentStatus" class="project-counts" aria-label="项目 Agent 状态">
            <span>空闲 {{ agentStatus.counts.ready }}</span>
            <span>执行中 {{ agentStatus.counts.running }}</span>
            <span v-if="agentStatus.counts.waiting_approval"
              >等待确认 {{ agentStatus.counts.waiting_approval }}</span
            >
            <span v-if="agentStatus.counts.waiting_recovery"
              >等待恢复 {{ agentStatus.counts.waiting_recovery }}</span
            >
            <span v-if="agentStatus.counts.recovering"
              >验证恢复 {{ agentStatus.counts.recovering }}</span
            >
            <span v-if="agentStatus.counts.completed"
              >已完成 {{ agentStatus.counts.completed }}</span
            >
            <span v-if="agentStatus.counts.failed">失败/超时 {{ agentStatus.counts.failed }}</span>
            <span v-if="agentStatus.counts.unknown">未知 {{ agentStatus.counts.unknown }}</span>
            <span v-if="agentStatus.counts.offline">离线 {{ agentStatus.counts.offline }}</span>
          </p>
          <p v-if="agentStatus?.hook.enabled">
            {{
              agentStatus.hook.auto_registration
                ? '项目 Hook 已启用；直接启动 Agent 可自动接入'
                : '项目 Hook 已启用；更新项目 Hook 可启用自动接入'
            }}
          </p>
          <p v-else-if="project">尚未启用项目 Hook，使用终端状态检测</p>
        </div>
        <div v-if="project" class="project-actions project-launch">
          <ElSelect
            v-model="launchAgent"
            aria-label="新终端 Agent"
            :disabled="!online || starting || !!requests[project.project_id]"
            class="launch-agent-select"
          >
            <ElOption label="仅打开终端" value="shell" />
            <ElOption
              v-for="item in agents"
              :key="item.agent"
              :value="item.agent"
              :label="item.installed ? item.name : `${item.name}（未检测到）`"
              :disabled="!item.installed"
            />
          </ElSelect>
          <ElButton type="primary" :disabled="!online || starting" @click="launch"
            ><Plus :size="15" />{{
              requests[project.project_id] && !starting ? '重试创建请求' : '新建终端'
            }}</ElButton
          >
        </div>
        <div v-if="project" class="project-actions project-tools">
          <ElButton
            :aria-expanded="mergeHistoryOpen"
            aria-controls="project-merge-history"
            @click="mergeHistoryOpen = !mergeHistoryOpen"
            >开发与合并</ElButton
          >
          <ElButton :disabled="!online" @click="cleanupOpen = true">清理预览</ElButton>
          <ElButton :disabled="!online || busy" :loading="hookBusy" @click="enableHooks">{{
            agentStatus?.hook.enabled ? '更新项目 Hook' : '启用项目 Hook'
          }}</ElButton>
          <ElButton :disabled="!online || busy" aria-label="配置项目" @click="configure(project)"
            ><Settings2 :size="15" />配置项目</ElButton
          >
          <ElButton
            :disabled="!online || busy"
            aria-label="删除项目"
            title="删除项目"
            @click="remove"
            ><Trash2 :size="15"
          /></ElButton>
        </div>
      </div>
      <ProjectMergeHistory
        v-if="project && mergeHistoryOpen"
        :key="project.project_id"
        :project-id="project.project_id"
        :initial-entry="project.project_id === linkedProject ? linkedMerge : ''"
        :request="request"
      />
      <ProjectCleanup
        v-if="project && cleanupOpen"
        :key="project.project_id"
        :project-id="project.project_id"
        :request="request"
        @close="cleanupOpen = false"
      />
      <p v-if="busy" class="project-launch-status" role="status">正在打开新窗口…</p>
      <template v-for="start in starts" :key="start.request_id"
        ><p v-if="start.status === 'pending' && !busy" class="project-launch-status" role="status">
          正在打开新窗口…
        </p>
        <p v-else-if="start.error" class="project-error" role="alert">
          {{ start.display_name }}：<span>{{ start.error }}</span>
        </p></template
      >
      <p v-if="error" class="project-error" role="alert">{{ error }}</p>
      <div v-if="terminal" class="terminal-assignment">
        <label id="terminal-project-label">终端所属项目</label
        ><ElSelect
          :model-value="terminal.project_id || ''"
          aria-label="终端所属项目"
          aria-labelledby="terminal-project-label"
          :disabled="!online || assigning"
          @change="assign"
          ><ElOption label="未分组终端" value="" /><ElOption
            v-for="item in projects"
            :key="item.project_id"
            :label="item.name"
            :value="item.project_id" /></ElSelect
        ><small>归属调整不改变窗口当前目录。</small>
      </div>
      <div v-if="visibleTerminals.length" class="project-terminal-grid">
        <TerminalCard
          v-for="item in visibleTerminals"
          :key="item.terminal_id"
          :terminal="item"
          :tasks="tasks"
          :online="online"
          :minimum-confidence="minimumConfidence"
          :directory="project?.directory"
          @create="emit('create', $event)"
          @inspect="emit('inspect', $event)"
        />
      </div>
      <div v-else class="panel empty-state">
        <span class="empty-icon"><TerminalSquare :size="30" /></span>
        <h3>
          {{
            project && !currentGroup?.all.length
              ? '此项目还没有终端'
              : query || filter !== 'all'
                ? '没有符合条件的终端'
                : '还没有发现终端窗口'
          }}
        </h3>
        <p>
          {{
            project
              ? '点击「新建终端」，在项目目录打开一个独立命令窗口。'
              : '新建项目，或刷新列表发现已打开的 Windows Terminal 窗口。'
          }}
        </p>
      </div>
    </section>
  </div>
  <ProjectDialog
    :open="dialogOpen"
    :project="editing"
    :online="online"
    :request="request"
    @close="dialogOpen = false"
    @saved="saved"
  />
  <ElDialog v-model="suggestionsOpen" title="项目归类建议" width="min(640px, calc(100vw - 32px))">
    <p>检测未分组终端的当前目录，匹配项目根目录或子目录；项目嵌套时优先建议最具体的项目。</p>
    <p v-if="detecting" role="status">正在检测终端目录…</p>
    <p v-if="suggestionError" class="project-error" role="alert">{{ suggestionError }}</p>
    <template v-if="suggestionResult">
      <p role="status">
        已检测 {{ suggestionResult.checked }} 个未分组终端，
        {{ suggestionResult.unmatched }} 个目录未匹配，
        {{ suggestionResult.unreadable }} 个无法确认目录。
      </p>
      <p v-if="suggestionResult.unreadable">无法确认目录的终端可在终端所属项目中手动归类。</p>
      <div v-for="item in suggestions" :key="item.terminal_id" class="project-suggestion">
        <div>
          <strong>{{ item.terminal_name || item.terminal_id }}</strong>
          <p>建议归入：{{ item.project_name }}</p>
          <p class="suggestion-directory">{{ item.directory }}</p>
        </div>
        <ElButton
          type="primary"
          :disabled="!online || !!confirming"
          :loading="confirming === item.terminal_id"
          @click="confirmSuggestion(item)"
          >归入项目</ElButton
        >
      </div>
      <p v-if="!suggestions.length">
        {{
          confirmedCount || suggestionResult.suggestions.length
            ? '当前建议已处理'
            : '没有找到可归类的终端'
        }}
      </p>
    </template>
    <template #footer>
      <ElButton @click="suggestionsOpen = false">关闭</ElButton>
      <ElButton :disabled="!online || !!confirming" :loading="detecting" @click="detectProjects"
        >重新检测</ElButton
      >
    </template>
  </ElDialog>
</template>

<style scoped>
.project-suggestion {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 16px 0;
  border-bottom: 1px solid var(--el-border-color);
}
.project-suggestion > div {
  min-width: 0;
  overflow-wrap: anywhere;
}
.project-suggestion p {
  margin: 6px 0 0;
}
.suggestion-directory {
  color: var(--el-text-color-secondary);
}
</style>
