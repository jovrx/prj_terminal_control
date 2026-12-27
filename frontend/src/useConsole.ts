import { onBeforeUnmount, onMounted, ref } from 'vue'
import { syncTheme, themeRevision } from './theme'
import type {
  Preferences,
  Project,
  RequestApi,
  RuntimeStatus,
  Task,
  TaskPoolItem,
  Terminal,
  TerminalLaunch,
  TeamIdentity,
} from './types'

class ApiError extends Error {
  constructor(
    public status: number,
    text: string,
  ) {
    super(text)
  }
}
const TOKEN_KEY = 'terminal-agent-token'

export function useConsole() {
  const member = ref<TeamIdentity | null>(null)
  const authenticated = ref(false),
    online = ref(false),
    loading = ref(false)
  const loginError = ref(''),
    connectionError = ref(''),
    token = ref('')
  const terminals = ref<Terminal[]>([]),
    tasks = ref<Task[]>([]),
    taskPool = ref<TaskPoolItem[]>([])
  const projects = ref<Project[]>([]),
    launches = ref<TerminalLaunch[]>([])
  const runtime = ref<RuntimeStatus | null>(null),
    preferences = ref<Preferences | null>(null)
  const refreshedAt = ref<string | null>(null)
  const controllers = new Set<AbortController>()
  let generation = 0,
    refreshingEpoch = -1,
    timer: ReturnType<typeof setInterval> | undefined

  function logout(reason = '') {
    generation++
    for (const controller of controllers) controller.abort()
    controllers.clear()
    token.value = ''
    sessionStorage.removeItem(TOKEN_KEY)
    sessionStorage.removeItem('terminal-agent-launch-requests')
    sessionStorage.removeItem('terminal-agent-launch-requests-agents')
    member.value = null
    authenticated.value = false
    online.value = false
    terminals.value = []
    tasks.value = []
    taskPool.value = []
    projects.value = []
    launches.value = []
    preferences.value = null
    runtime.value = null
    refreshedAt.value = null
    loginError.value = reason
    connectionError.value = ''
  }
  const request: RequestApi = async <T>(
    path: string,
    { timeoutMs = 18000, ...options }: RequestInit & { timeoutMs?: number } = {},
    responseType: 'json' | 'blob' = 'json',
  ): Promise<T> => {
    const epoch = generation
    const requestToken = token.value
    const controller = new AbortController()
    controllers.add(controller)
    const timeout = setTimeout(() => controller.abort(), timeoutMs)
    try {
      const response = await fetch(path, {
        ...options,
        signal: controller.signal,
        headers: {
          'Content-Type': 'application/json',
          ...options.headers,
          Authorization: `Bearer ${requestToken}`,
        },
      })
      if (response.status === 401) {
        if (epoch === generation) logout('访问令牌已失效，请重新登录')
        throw new ApiError(401, '访问令牌无效')
      }
      if (epoch !== generation) throw new ApiError(409, '会话已切换，已忽略旧请求的结果')
      if (!response.ok) {
        const data = await response.json().catch(() => ({}))
        const detail = Array.isArray(data.detail)
          ? data.detail.map((entry: { msg: string }) => entry.msg).join('；')
          : data.detail
        throw new ApiError(response.status, detail || `请求失败（${response.status}）`)
      }
      const result = (await (responseType === 'blob' ? response.blob() : response.json())) as T
      if (epoch !== generation) throw new ApiError(409, '会话已切换，已忽略旧请求的结果')
      return result
    } finally {
      clearTimeout(timeout)
      controllers.delete(controller)
    }
  }
  async function refresh() {
    if (refreshingEpoch === generation || !token.value) return
    const epoch = generation
    refreshingEpoch = epoch
    const appearanceRevision = themeRevision()
    try {
      if (token.value.startsWith('tlm_')) {
        const profile = await request<TeamIdentity | { role: 'admin' }>('/api/team/me')
        if (epoch !== generation) return
        if (profile.role !== 'admin') {
          member.value = profile
          authenticated.value = true
          online.value = true
          connectionError.value = ''
          sessionStorage.setItem(TOKEN_KEY, token.value)
          return
        }
      }
      const [windows, records, status, config, groups, starts, pool] = await Promise.all([
        request<Terminal[]>('/api/terminals'),
        request<Task[]>('/api/tasks?limit=1000'),
        request<RuntimeStatus>('/api/status'),
        request<Preferences>('/api/settings'),
        request<Project[]>('/api/projects'),
        request<TerminalLaunch[]>('/api/terminal-launches'),
        request<TaskPoolItem[]>('/api/task-pool'),
      ])
      if (epoch !== generation) return
      terminals.value = windows
      tasks.value = records
      runtime.value = status
      preferences.value = config
      syncTheme(config.appearance, appearanceRevision)
      projects.value = groups
      launches.value = starts
      taskPool.value = pool
      // A stale or failed monitoring cycle must not authorize input even if HTTP is up.
      const sampledAt = status.last_tick_at ? Date.parse(status.last_tick_at) : 0
      const monitorFresh =
        Date.now() - sampledAt < Math.max(45000, config.service.poll_seconds * 4000)
      online.value = !status.last_error && monitorFresh
      connectionError.value =
        status.last_error || (!monitorFresh ? '终端监控尚未就绪，暂时无法操作' : '')
      refreshedAt.value = new Date().toISOString()
      authenticated.value = true
      sessionStorage.setItem(TOKEN_KEY, token.value)
    } catch (error) {
      if (epoch !== generation) return
      online.value = false
      connectionError.value = '连接已中断，当前显示上次同步的数据'
      throw error
    } finally {
      if (refreshingEpoch === epoch) refreshingEpoch = -1
    }
  }
  async function login(value: string) {
    if (!value.trim()) {
      loginError.value = '请输入本地访问令牌'
      return
    }
    generation++
    token.value = value.trim()
    loginError.value = ''
    loading.value = true
    try {
      await refresh()
    } catch (error) {
      if (error instanceof ApiError && error.status === 403)
        loginError.value = '该令牌不能用于控制台登录'
      else if (!(error instanceof ApiError && error.status === 401))
        loginError.value = '无法连接服务，请确认本地服务正在运行'
    } finally {
      loading.value = false
    }
  }
  onMounted(() => {
    const saved = sessionStorage.getItem(TOKEN_KEY)
    if (saved) void login(saved)
    timer = setInterval(() => {
      if (authenticated.value) void refresh().catch(() => {})
    }, 3000)
  })
  onBeforeUnmount(() => {
    if (timer) clearInterval(timer)
  })
  return {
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
  }
}
