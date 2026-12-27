import { expect, test, type Page } from '@playwright/test'
import type { FleetMachine, FleetTaskDetail } from '../src/types'

const terminal = {
  terminal_id: 'terminal-codex',
  hwnd: 10,
  pid: 100,
  title: 'Login API · Codex',
  process_name: 'WindowsTerminal.exe',
  visible: 1,
  present: 1,
  agent: 'codex',
  screen_state: 'ready',
  confidence: 0.97,
  reason: 'empty input prompt',
  updated_at: new Date().toISOString(),
  last_seen: new Date().toISOString(),
  current_task_id: null,
}
const preferences = {
  agents: [
    {
      agent: 'codex',
      name: 'Codex',
      installed: true,
      executable: 'C:/tools/codex.cmd',
      command: "& 'C:/tools/codex.cmd'",
    },
    { agent: 'claude', name: 'Claude Code', installed: false, executable: null, command: 'claude' },
  ],
  editable: {
    poll_seconds: 2,
    stable_samples: 2,
    uia_timeout_seconds: 5,
    timeout_seconds: 1800,
    startup_seconds: 45,
    unknown_seconds: 30,
    auto_recovery: true,
    recovery_min_minutes: 10,
    recovery_max_minutes: 30,
    recovery_max_wait_hours: 24,
    codex_command: 'codex',
    claude_command: 'claude',
    detector_rules: {},
  },
  service: {
    host: '127.0.0.1',
    port: 8765,
    poll_seconds: 2,
    stable_samples: 2,
    minimum_confidence: 0.9,
    uia_timeout_seconds: 5,
  },
  feishu: {
    event_transport: 'webhook',
    app_id: '',
    event_callback_url: '',
    allowed_users: [] as string[],
    allowed_chats: [] as string[],
    receive_id_type: 'chat_id',
    app_secret_configured: false,
    verification_token_configured: false,
    encrypt_key_configured: false,
    webhook_configured: false,
    webhook_secret_configured: false,
    receive_id: '',
    allowed_user_count: 0,
    allowed_chat_count: 0,
    events_configured: false,
    quick_tasks: [{ label: '运行测试', instruction: '运行当前项目测试并汇报结果。' }],
    shortcut_catalogs: {
      codex: {
        category_order: ['favorites', 'native', 'tasks', 'git'],
        favorites: ['tasks-0'],
        native: [{ id: 'native-0', label: '/compact 压缩上下文', instruction: '/compact' }],
        tasks: [{ id: 'tasks-0', label: '运行测试', instruction: '运行当前项目测试并汇报结果。' }],
        git: [
          { id: 'git-0', label: 'git status 查看状态', instruction: '请检查当前项目 Git 状态。' },
        ],
      },
      claude: {
        category_order: ['favorites', 'native', 'tasks', 'git'],
        favorites: ['tasks-0'],
        native: [{ id: 'native-0', label: '/help 使用帮助', instruction: '/help' }],
        tasks: [{ id: 'tasks-0', label: '运行测试', instruction: '运行当前项目测试并汇报结果。' }],
        git: [
          { id: 'git-0', label: 'git diff 查看差异', instruction: '请检查当前项目 Git 差异。' },
        ],
      },
    },
  },
}

async function backend(
  page: Page,
  options: {
    empty?: boolean
    unknown?: boolean
    reason?: string
    stale?: boolean
    minimumConfidence?: number
    shell?: boolean
    screenshot?: boolean
    screenshotFailed?: boolean
    notificationDraft?: boolean
    terminalDraft?: boolean
    fleet?: boolean
  } = {},
) {
  const currentTerminal = {
    ...terminal,
    project_id: null as string | null,
    display_name: null as string | null,
    updated_at: new Date(Date.now() - (options.stale ? 120000 : 0)).toISOString(),
    agent: options.shell ? 'shell' : terminal.agent,
    screen_state: options.terminalDraft ? 'unknown' : terminal.screen_state,
    reason: options.terminalDraft ? 'verified agent input draft' : terminal.reason,
  }
  const tasks: Record<string, unknown>[] = []
  const projects: Record<string, unknown>[] = []
  const launches: Record<string, unknown>[] = []
  let offline = false
  let unauthorized = false
  let appearance = { theme: 'termlooper' }
  const changes: Record<string, unknown>[] = []
  const imageRequests: string[] = []
  let feishu = {
    ...preferences.feishu,
    app_secret_configured: !!options.notificationDraft,
    receive_id: options.notificationDraft ? 'oc_team' : '',
  }
  await page.route('**/api/**', async (route) => {
    if (offline) return route.abort('connectionrefused')
    const path = new URL(route.request().url()).pathname
    if (path === '/api/appearance' && route.request().method() === 'GET')
      return route.fulfill({ json: appearance })
    if (unauthorized || route.request().headers().authorization !== 'Bearer browser-test-token')
      return route.fulfill({ status: 401, json: { detail: 'Bearer token required' } })
    if (path === '/api/appearance') {
      appearance = route.request().postDataJSON()
      return route.fulfill({ json: appearance })
    }
    if (path.endsWith('/roadmap/draft'))
      return route.fulfill({ body: 'null', contentType: 'application/json' })
    if (path === '/api/agents') return route.fulfill({ json: preferences.agents })
    if (path === '/api/agent-hooks/history') return route.fulfill({ json: [] })
    if (path === '/api/agent-hooks/registrations') return route.fulfill({ json: [] })
    if (path === '/api/projects') {
      if (route.request().method() === 'POST') {
        const body = route.request().postDataJSON()
        const project = {
          ...body,
          project_id: `project-${projects.length + 1}`,
          created_at: new Date().toISOString(),
          updated_at: new Date().toISOString(),
        }
        projects.push(project)
        return route.fulfill({ status: 201, json: project })
      }
      return route.fulfill({
        json: [...projects].sort((a, b) => Number(a.sort_order || 0) - Number(b.sort_order || 0)),
      })
    }
    if (path.startsWith('/api/projects/')) {
      const project = projects.find((p) => p.project_id === path.split('/')[3])!
      if (path.endsWith('/hooks')) {
        project.hookEnabled = true
        changes.push({ project_hook: project.project_id })
        return route.fulfill({ json: { enabled: true } })
      }
      if (path.endsWith('/status')) {
        const scoped = currentTerminal.project_id === project.project_id ? [currentTerminal] : []
        return route.fulfill({
          json: {
            project_id: project.project_id,
            hook: {
              enabled: !!project.hookEnabled,
              auto_registration: !!project.hookEnabled,
              fallback: 'keyword',
            },
            terminals: scoped,
            counts: {
              ready: scoped.length,
              running: 0,
              waiting_approval: 0,
              completed: 0,
              failed: 0,
              unknown: 0,
              offline: 0,
            },
          },
        })
      }
      if (path.endsWith('/terminals')) {
        const body = route.request().postDataJSON()
        const existing = launches.find((l) => l.request_id === body.request_id)
        const launch = existing || {
          ...body,
          project_id: project.project_id,
          display_name: '终端 1',
          status: 'pending',
          terminal_id: null,
          created_at: new Date().toISOString(),
          error: '',
        }
        if (!existing) launches.push(launch)
        return route.fulfill({ status: 202, json: launch })
      }
      if (route.request().method() === 'DELETE') {
        if (currentTerminal.project_id === project.project_id)
          return route.fulfill({ status: 409, json: { detail: '项目仍有打开的终端' } })
        projects.splice(projects.indexOf(project), 1)
        return route.fulfill({ json: { deleted: true } })
      }
      Object.assign(project, route.request().postDataJSON())
      return route.fulfill({ json: project })
    }
    if (path === '/api/terminal-launches') return route.fulfill({ json: launches })
    if (path.startsWith('/api/terminal-launches/')) {
      const launch = launches.find((l) => l.request_id === path.split('/')[3])
      return launch
        ? route.fulfill({ json: launch })
        : route.fulfill({ status: 404, json: { detail: 'not found' } })
    }
    if (path.endsWith('/project') && route.request().method() === 'PATCH') {
      Object.assign(currentTerminal, route.request().postDataJSON())
      return route.fulfill({ json: currentTerminal })
    }
    if (path.endsWith('/project-suggestion') && route.request().method() === 'POST') {
      Object.assign(currentTerminal, route.request().postDataJSON())
      changes.push({ suggested_project: currentTerminal.project_id })
      return route.fulfill({ json: currentTerminal })
    }
    if (path.endsWith('/pairing') && route.request().method() === 'POST')
      return route.fulfill({ json: { command: '绑定 0123456789AB' } })
    if (
      [
        '/api/settings/feishu',
        '/api/settings/feishu/bots/default',
        '/api/settings/feishu/shared',
      ].includes(path)
    ) {
      const change = route.request().postDataJSON()
      changes.push(change)
      feishu = {
        ...feishu,
        ...Object.fromEntries(
          Object.entries(change).filter(
            ([key]) =>
              ![
                'verification_token',
                'encrypt_key',
                'app_secret',
                'webhook_url',
                'webhook_secret',
              ].includes(key),
          ),
        ),
        verification_token_configured:
          change.verification_token === undefined
            ? feishu.verification_token_configured
            : !!change.verification_token,
        app_secret_configured:
          change.app_secret === undefined ? feishu.app_secret_configured : !!change.app_secret,
        encrypt_key_configured:
          change.encrypt_key === undefined ? feishu.encrypt_key_configured : !!change.encrypt_key,
        allowed_user_count: change.allowed_users?.length ?? feishu.allowed_user_count,
        allowed_chat_count: change.allowed_chats?.length ?? feishu.allowed_chat_count,
      }
      feishu.events_configured = !!(
        feishu.app_id &&
        feishu.allowed_user_count &&
        (feishu.event_transport === 'websocket'
          ? feishu.app_secret_configured
          : feishu.verification_token_configured && feishu.encrypt_key_configured)
      )
      return route.fulfill({ json: { ...preferences, feishu } })
    }
    if (path.endsWith('/screenshot')) {
      imageRequests.push(route.request().headers().authorization || '')
      return route.fulfill({
        contentType: 'image/png',
        body: Buffer.from(
          'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aRZkAAAAASUVORK5CYII=',
          'base64',
        ),
      })
    }
    if (path === '/api/status')
      return route.fulfill({
        json: {
          fleet_gateway: !!options.fleet,
          last_tick_at: new Date().toISOString(),
          appearance,
          feishu_connection: {
            state:
              feishu.event_transport === 'websocket' && feishu.app_secret_configured
                ? 'connected'
                : 'disabled',
            last_event: '',
          },
          last_error: '',
          notifications_configured: false,
          notifications: { pending: 0, retrying: 0 },
        },
      })
    if (path === '/api/workbench')
      return route.fulfill({ json: { runs: [], merges: [], machines: [], remote: [] } })
    if (path === '/api/settings') {
      if (route.request().method() === 'PATCH') {
        const change = route.request().postDataJSON()
        changes.push(change)
        return route.fulfill({
          json: { ...preferences, editable: { ...preferences.editable, ...change } },
        })
      }
      return route.fulfill({
        json: {
          ...preferences,
          desktop: { terminal: true, installed: false },
          appearance,
          feishu,
          service: { ...preferences.service, minimum_confidence: options.minimumConfidence ?? 0.9 },
        },
      })
    }
    if (path === '/api/task-pool') return route.fulfill({ json: [] })
    if (path.startsWith('/api/terminals'))
      return route.fulfill({
        json: options.empty
          ? []
          : [
              options.unknown
                ? {
                    ...terminal,
                    updated_at: new Date().toISOString(),
                    agent: 'unknown',
                    screen_state: 'unknown',
                    confidence: 0.2,
                    reason: options.reason || 'agent identity not established from UIA',
                  }
                : currentTerminal,
            ],
      })
    if (path === '/api/tasks' && route.request().method() === 'POST') {
      const task = {
        ...route.request().postDataJSON(),
        task_id: 'task-test',
        status: 'RECEIVED',
        reserved: 1,
        created_at: '2026-11-10T20:00:00+08:00',
        updated_at: '2026-11-10T20:00:00+08:00',
        sent_at: null,
        started_at: null,
        completed_at: null,
        duration_seconds: null,
        time_basis: null,
        summary: '',
        result_summary: '',
        screenshot_status: options.screenshot
          ? 'captured'
          : options.screenshotFailed
            ? 'failed'
            : 'not_captured',
        screenshot_at: options.screenshot ? new Date().toISOString() : null,
        screenshot_error: options.screenshotFailed ? 'window screenshot unavailable' : '',
        error: '',
      }
      tasks.unshift(task)
      return route.fulfill({ status: 201, json: task })
    }
    if (path === '/api/tasks') return route.fulfill({ json: tasks })
    if (path.endsWith('/history'))
      return route.fulfill({
        json: [
          {
            id: 1,
            task_id: 'task-test',
            status: 'RECEIVED',
            at: '2026-11-10T20:00:00+08:00',
            reason: 'task accepted',
          },
        ],
      })
    if (path === '/api/logs') return route.fulfill({ json: [] })
    if (path.endsWith('/cancel')) {
      tasks[0] = { ...tasks[0], status: 'CANCELLED', reserved: 1 }
      return route.fulfill({ json: tasks[0] })
    }
    if (path.endsWith('/release')) {
      const body = route.request().postDataJSON()
      expect(body.confirmed_idle).toBe(true)
      expect(body.reason.trim().length).toBeGreaterThan(0)
      tasks[0] = { ...tasks[0], reserved: 0 }
      return route.fulfill({ json: tasks[0] })
    }
    if (path === '/api/tasks/task-test') return route.fulfill({ json: tasks[0] })
    return route.fulfill({ status: 404, json: { detail: 'not found' } })
  })
  return {
    tasks,
    changes,
    imageRequests,
    projects,
    launches,
    completeLaunch: () => {
      const launch = launches[0]
      Object.assign(launch, { status: 'opened', terminal_id: currentTerminal.terminal_id })
      Object.assign(currentTerminal, {
        project_id: launch.project_id,
        display_name: launch.display_name,
      })
    },
    changeAgent: (agent: string) => {
      currentTerminal.agent = agent
    },
    goOffline: () => {
      offline = true
    },
    expire: () => {
      unauthorized = true
    },
  }
}

async function login(page: Page) {
  await page.goto('/')
  await page.getByLabel('访问令牌').fill('browser-test-token')
  await page.getByRole('button', { name: '进入控制台' }).click()
  await expect(page.getByRole('heading', { name: '工作台总览' })).toBeVisible()
}

test('project cleanup previews skipped items and submits only reviewed candidates', async ({
  page,
}) => {
  const state = await backend(page)
  state.projects.push({ project_id: 'cleanup', name: '清理测试', directory: 'C:/cleanup' })
  const revision = 'a'.repeat(64)
  const ready = {
    branch: 'parallel/dev-old-1',
    kind: 'branch',
    target: 'main',
    path: null,
    reason: null,
    revision,
  }
  const retained = {
    ...ready,
    branch: 'parallel/dev-open-1',
    kind: 'development',
    path: 'C:/cleanup/.worktrees/dev-open',
    reason: '终端关闭未满 7 天',
  }
  let applied: unknown = null
  await page.route('**/api/projects/cleanup/development/cleanup', (route) => {
    if (route.request().method() === 'POST') {
      applied = route.request().postDataJSON()
      return route.fulfill({ json: [{ branch: ready.branch, status: 'removed', reason: null }] })
    }
    return route.fulfill({ json: applied ? [retained] : [ready, retained] })
  })
  await page.goto('/?mergeProject=cleanup&merge=unused#terminals')
  await page.getByLabel('访问令牌').fill('browser-test-token')
  await page.getByRole('button', { name: '进入控制台' }).click()
  await page.getByRole('button', { name: '清理预览' }).click()

  const dialog = page.getByRole('dialog', { name: '清理预览' })
  await expect(dialog.getByText('终端关闭未满 7 天')).toBeVisible()
  await expect(dialog.getByRole('checkbox', { name: ready.branch })).toBeChecked()
  expect(applied).toBeNull()
  await dialog.getByRole('button', { name: '确认清理 1 项' }).click()
  await expect(dialog.getByRole('status')).toContainText('已清理 1 项')
  expect(applied).toEqual({ items: [{ branch: ready.branch, revision }] })
})

test('Feishu merge link follows a queued request and keeps logs collapsed', async ({ page }) => {
  const state = await backend(page)
  state.projects.push(
    { project_id: 'other', name: '其他项目', directory: 'C:/other' },
    { project_id: 'merge-project', name: '合并项目', directory: 'C:/merge' },
  )
  const endpoint = '**/api/projects/merge-project/development/merges'
  const at = '2026-11-21T06:00:00Z'
  const entry = {
    id: 'request-1',
    request_id: 'request-1',
    title: '改进登录流程',
    branch: 'parallel/login',
    target: 'main',
    source_sha: 'a1b2c3d',
    result_sha: null,
    integration_path: 'C:/merge/.worktrees/integration',
    attempt: 1,
    detail: '',
    status: 'checking',
    updated_at: at,
  }
  let queued = true
  const queuedEntry = { ...entry, id: 'op-1', request_id: null, status: 'queued' }
  const mergedEntry = { ...entry, id: 'old-request', title: '过去的申请', status: 'merged' }
  await page.route(endpoint, (route) =>
    route.fulfill({ json: [queued ? queuedEntry : entry, mergedEntry] }),
  )
  await page.route(`${endpoint}/op-1`, (route) =>
    route.fulfill({
      json: {
        ...(queued ? queuedEntry : entry),
        events: [
          { id: 1, operation_id: 'op-1', action: 'submit', at, stage: 'queued', detail: '' },
          {
            id: 2,
            operation_id: 'op-1',
            action: 'submit',
            at,
            stage: entry.status,
            detail: entry.status === 'checking' ? 'npm test' : 'npm test: exit 0',
          },
        ],
      },
    }),
  )
  await page.goto('/?mergeProject=merge-project&merge=op-1#terminals')
  await page.getByLabel('访问令牌').fill('browser-test-token')
  await page.getByRole('button', { name: '进入控制台' }).click()
  await expect(page.getByRole('heading', { name: '合并项目' })).toBeVisible()
  const detail = page.getByRole('article', { name: '合并详情' })
  await expect(detail.getByRole('heading', { name: '改进登录流程' })).toBeVisible()
  const current = detail.getByLabel('当前状态')
  await expect(current.getByText('已排队', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: /过去的申请/ })).toBeHidden()
  queued = false
  await expect(current.getByText('正在运行检查', { exact: true })).toBeVisible()
  await expect(detail.getByText('npm test', { exact: true })).toBeHidden()
  await detail.getByText('操作记录', { exact: true }).click()
  await expect(detail.getByText('npm test', { exact: true })).toBeVisible()
  entry.status = 'ready'
  await expect(detail.getByText('npm test: exit 0', { exact: true })).toBeVisible()
  await expect(detail.getByText('在飞书卡片点击「确认合入」。')).toBeVisible()
  Object.assign(entry, {
    attention: { message: '主分支已变化，请重新准备合并。', next_action: 'prepare' },
  })
  await expect(current.getByText('主分支已变化，请重新准备合并。')).toBeVisible()
  await expect(detail.getByText('试合并并检查', { exact: true })).toHaveAttribute(
    'aria-current',
    'step',
  )
  await expect(detail.getByText('在飞书卡片点击「确认合入」。')).toBeHidden()
})

test('verified terminal draft allows replacement through the task dialog', async ({ page }) => {
  const api = await backend(page, { terminalDraft: true })
  await login(page)
  await expect(page.getByText('发送前会清空终端中未发送的文字。')).toBeVisible()
  await page.getByRole('button', { name: '发送任务', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '新建任务', exact: true })
  await dialog.getByLabel('任务内容').fill('replace old draft')
  await dialog.getByRole('button', { name: '提交任务' }).click()
  await expect.poll(() => api.tasks.length).toBe(1)
  expect(api.tasks[0]?.instruction).toBe('replace old draft')
})

test('project hooks are enabled only for the selected project', async ({ page }) => {
  const state = await backend(page)
  await login(page)
  await page.getByRole('button', { name: '终端管理', exact: true }).click()
  await page.getByRole('button', { name: '新建项目', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '新建项目', exact: true })
  await dialog.getByLabel('项目名称').fill('Hook 项目')
  await dialog.getByLabel('项目目录').fill('D:\\work\\hook-project')
  await dialog.getByRole('button', { name: '保存项目', exact: true }).click()
  await expect(page.getByLabel('项目 Agent 状态')).toContainText('空闲 0')
  await page.getByRole('button', { name: '启用项目 Hook', exact: true }).click()
  await expect(page.getByText('项目 Hook 已启用；直接启动 Agent 可自动接入')).toBeVisible()
  expect(state.changes.filter((c) => c.project_hook)).toEqual([{ project_hook: 'project-1' }])
})

test('projects save sort values and launch the selected detected agent', async ({ page }) => {
  const state = await backend(page)
  await login(page)
  await page.getByRole('button', { name: '终端管理', exact: true }).click()
  for (const [name, order] of [
    ['项目 A', '10'],
    ['项目 B', '-10'],
  ]) {
    await page.getByRole('button', { name: '新建项目', exact: true }).click()
    const dialog = page.getByRole('dialog', { name: '新建项目', exact: true })
    await dialog.getByLabel('项目名称').fill(name!)
    await dialog.getByLabel('项目目录').fill(`D:/work/${order}`)
    await dialog.getByLabel('项目排序值').fill(order!)
    await dialog.getByRole('button', { name: '保存项目', exact: true }).click()
    await expect(dialog).not.toBeVisible()
  }
  await expect(page.locator('.project-node-label strong')).toHaveText([
    '项目 B',
    '项目 A',
    '未分组终端',
  ])
  await page.locator('.launch-agent-select').getByText('仅打开终端', { exact: true }).click()
  await expect(
    page.getByRole('option', { name: 'Claude Code（未检测到）', exact: true }),
  ).toHaveAttribute('aria-disabled', 'true')
  await page.getByRole('option', { name: 'Codex', exact: true }).click()
  await page.getByRole('button', { name: '新建终端', exact: true }).click()
  await expect.poll(() => state.launches[0]?.agent).toBe('codex')
  expect(state.projects.map((p) => p.sort_order)).toEqual([10, -10])
})

test('hook history filters closed terminals and displays event details', async ({ page }) => {
  await backend(page)
  const requests: URL[] = []
  await page.route('**/api/terminals?include_closed=true', (route) =>
    route.fulfill({
      json: [
        { ...terminal, terminal_id: 'closed-terminal', title: '已关闭窗口', present: 0 },
        terminal,
      ],
    }),
  )
  await page.route('**/api/agent-hooks/history**', (route) => {
    const url = new URL(route.request().url())
    requests.push(url)
    return route.fulfill({
      json:
        url.searchParams.get('terminal_id') === 'closed-terminal'
          ? []
          : [
              {
                id: 2,
                event_id: 'event-2',
                terminal_id: terminal.terminal_id,
                terminal_name: terminal.title,
                project_id: 'project-1',
                task_id: 'task-history',
                agent: 'codex',
                event: 'completed',
                session_id: 'session-1',
                occurred_at: Date.now() / 1000,
                received_at: Date.now() / 1000,
              },
            ],
    })
  })
  await login(page)
  await page.getByRole('button', { name: 'Hook 事件历史', exact: true }).click()
  await expect(page.getByRole('cell', { name: '已完成', exact: true })).toBeVisible()
  await expect(page.getByText('task-history', { exact: true })).toBeVisible()
  await page.getByRole('combobox', { name: '筛选 Hook 终端', exact: true }).click()
  await page.getByRole('option', { name: '已关闭窗口（已关闭）', exact: true }).click()
  await expect(page.getByText('暂无 Hook 事件')).toBeVisible()
  expect(requests.at(-1)?.searchParams.get('terminal_id')).toBe('closed-terminal')
})

test('hook history scopes terminal options and collapses closed history with resumed filtering', async ({
  page,
}) => {
  const state = await backend(page)
  state.projects.push(
    { project_id: 'project-1', name: '项目一', directory: 'D:\\one' },
    { project_id: 'project-2', name: '项目二', directory: 'D:\\two' },
  )
  const windows = [
    {
      ...terminal,
      terminal_id: 'closed-one',
      title: '关闭一',
      project_id: 'project-1',
      present: 0,
    },
    { ...terminal, terminal_id: 'open-two', title: '在线二', project_id: 'project-2' },
    { ...terminal, terminal_id: 'open-one', title: '在线一', project_id: 'project-1' },
  ]
  await page.route('**/api/terminals?include_closed=true', (route) =>
    route.fulfill({ json: windows }),
  )
  const requests: URL[] = []
  await page.route('**/api/agent-hooks/history**', (route) => {
    const url = new URL(route.request().url())
    requests.push(url)
    const rows = [
      { id: 5, terminal_id: 'open-one', event: 'resumed', task_id: 'resume-task' },
      { id: 4, terminal_id: 'open-one', event: 'completed', task_id: 'open-task' },
      { id: 3, terminal_id: 'closed-one', event: 'failed', task_id: 'closed-task' },
    ]
      .map((row) => ({
        ...row,
        event_id: `event-${row.id}`,
        terminal_name: row.terminal_id,
        project_id: 'project-1',
        agent: 'codex',
        session_id: 'session',
        occurred_at: Date.now() / 1000,
        received_at: Date.now() / 1000,
      }))
      .filter(
        (row) =>
          (!url.searchParams.get('terminal_id') ||
            row.terminal_id === url.searchParams.get('terminal_id')) &&
          (!url.searchParams.get('project_id') ||
            row.project_id === url.searchParams.get('project_id')) &&
          (url.searchParams.get('exclude_resumed') !== 'true' || row.event !== 'resumed'),
      )
    return route.fulfill({ json: rows })
  })
  await login(page)
  await page.getByRole('button', { name: 'Hook 事件历史', exact: true }).click()
  await expect(page.getByText('open-task', { exact: true })).toBeVisible()
  await expect(page.getByText('closed-task', { exact: true })).not.toBeVisible()
  await page.getByText('已关闭终端事件（1）', { exact: true }).click()
  await expect(page.getByText('closed-task', { exact: true })).toBeVisible()
  await page.getByText('排除已恢复', { exact: true }).click()
  await expect(page.getByRole('checkbox', { name: '排除已恢复', exact: true })).toBeChecked()
  await expect(page.getByText('resume-task', { exact: true })).toHaveCount(0)
  expect(requests.at(-1)?.searchParams.get('exclude_resumed')).toBe('true')
  await page.getByRole('combobox', { name: '筛选 Hook 项目', exact: true }).click()
  await page.getByRole('option', { name: '项目一', exact: true }).click()
  await page.getByRole('combobox', { name: '筛选 Hook 终端', exact: true }).click()
  const options = page.locator('.el-select-dropdown:visible').getByRole('option')
  await expect(options).toHaveText(['全部终端', '在线一', '关闭一（已关闭）'])
  await page.getByRole('option', { name: '在线一', exact: true }).click()
  await expect.poll(() => requests.at(-1)?.searchParams.get('terminal_id')).toBe('open-one')
  await page.getByRole('combobox', { name: '筛选 Hook 项目', exact: true }).click()
  await page.getByRole('option', { name: '项目二', exact: true }).click()
  await expect.poll(() => requests.at(-1)?.searchParams.get('project_id')).toBe('project-2')
  expect(requests.at(-1)?.searchParams.has('terminal_id')).toBe(false)
  await page.getByRole('combobox', { name: '筛选 Hook 终端', exact: true }).click()
  await expect(options).toHaveText(['全部终端', '在线二'])
})

test('manual hook sessions can be confirmed and revoked without exposing credentials', async ({
  page,
}) => {
  await backend(page)
  let confirmed = false
  let revoked = false
  await page.route('**/api/terminals?include_closed=true', (route) =>
    route.fulfill({ json: [{ ...terminal, project_id: 'project-1' }] }),
  )
  await page.route('**/api/agent-hooks/registrations**', async (route) => {
    if (route.request().method() === 'POST') {
      expect(route.request().postDataJSON()).toEqual({ terminal_id: terminal.terminal_id })
      confirmed = true
      return route.fulfill({ json: {} })
    }
    if (route.request().method() === 'DELETE') {
      revoked = true
      return route.fulfill({ json: {} })
    }
    return route.fulfill({
      json: [
        {
          registration_id: 'registration-1',
          project_id: 'project-1',
          agent: 'codex',
          session_id: 'manual-session',
          process_id: 1234,
          terminal_id: confirmed ? terminal.terminal_id : null,
          status: revoked ? 'stale' : confirmed ? 'active' : 'pending',
          reason: revoked
            ? '绑定已由用户解除。'
            : confirmed
              ? ''
              : '无法唯一识别终端，请选择窗口确认绑定。',
        },
      ],
    })
  })
  await page.route('**/api/agent-hooks/history**', (route) =>
    route.fulfill({
      json: [
        {
          id: 1,
          event_id: 'manual-event',
          terminal_id: terminal.terminal_id,
          terminal_name: terminal.title,
          project_id: 'project-1',
          agent: 'codex',
          task_id: '',
          session_id: 'manual-session',
          event: 'started',
          occurred_at: Date.now() / 1000,
          received_at: Date.now() / 1000,
        },
      ],
    }),
  )
  await login(page)
  await page.getByRole('button', { name: 'Hook 事件历史', exact: true }).click()
  await expect(page.getByText('待确认绑定', { exact: true })).toBeVisible()
  await expect(page.getByText('手动会话', { exact: true })).toBeVisible()
  await page.getByRole('combobox', { name: '绑定终端 manual-session', exact: true }).click()
  await page.getByRole('option', { name: terminal.title, exact: true }).click()
  await page.getByRole('button', { name: '确认绑定', exact: true }).click()
  await expect(page.getByText('已接入', { exact: true })).toBeVisible()
  expect(confirmed).toBe(true)
  await page.getByRole('button', { name: '解除绑定', exact: true }).click()
  await expect(page.getByText('已失效', { exact: true })).not.toBeVisible()
  await page.getByText('已关闭 / 已失效会话（1）', { exact: true }).click()
  await expect(page.getByText('已失效', { exact: true })).toBeVisible()
  expect(revoked).toBe(true)
})

test('settings can adopt an installed agent command', async ({ page }) => {
  const state = await backend(page)
  await login(page)
  await page.getByRole('button', { name: '设置', exact: true }).click()
  await page.getByText('选择本机 Agent', { exact: true }).click()
  await page.getByRole('option', { name: 'Codex', exact: true }).click()
  await page.getByRole('button', { name: '使用检测命令', exact: true }).click()
  await expect(page.locator('#codex-command')).toHaveValue("& 'C:/tools/codex.cmd'")
  await page.getByRole('button', { name: '保存设置', exact: true }).click()
  await expect.poll(() => state.changes.at(-1)?.codex_command).toBe("& 'C:/tools/codex.cmd'")
})

test('project tree configures projects and launches an independent terminal then sends a task', async ({
  page,
}, testInfo) => {
  const api = await backend(page)
  await login(page)
  await page.getByRole('button', { name: '终端管理', exact: true }).click()
  await page.getByRole('button', { name: '新建项目', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '新建项目', exact: true })
  await dialog.getByLabel('项目名称').fill('项目 A')
  await dialog.getByLabel('项目目录').fill('D:\\work\\中文 project')
  await dialog.getByRole('button', { name: '保存项目', exact: true }).click()
  await expect(page.getByRole('treeitem', { name: '项目 A', exact: true })).toBeVisible()
  await expect(page.getByText('此项目还没有终端')).toBeVisible()
  await page.getByRole('button', { name: '配置项目', exact: true }).click()
  const edit = page.getByRole('dialog', { name: '配置项目', exact: true })
  await edit.getByLabel('项目名称').fill('开发项目')
  await edit.getByRole('button', { name: '保存项目', exact: true }).click()
  await expect(page.getByRole('treeitem', { name: '开发项目', exact: true })).toBeVisible()
  await page.getByRole('button', { name: '新建终端', exact: true }).click()
  await expect(page.getByText('正在打开新窗口…', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '新建终端', exact: true })).toBeDisabled()
  await expect.poll(() => api.launches.length).toBe(1)
  api.completeLaunch()
  await expect(page.getByRole('heading', { name: '终端 1', exact: true })).toBeVisible({
    timeout: 12000,
  })
  const parent = page.getByRole('treeitem', { name: '开发项目', exact: true })
  await expect(parent.getByRole('treeitem', { name: '终端 1', exact: true })).toBeVisible()
  await page.getByLabel('搜索终端').fill('中文 project')
  await expect(parent).toBeVisible()
  await expect(parent.getByRole('treeitem', { name: '终端 1', exact: true })).toBeVisible()
  await page.getByLabel('搜索终端').clear()
  await page.screenshot({
    path: testInfo.outputPath('project-terminals-desktop.png'),
    fullPage: true,
  })
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await page.getByRole('button', { name: '发送任务', exact: true }).click()
  const taskDialog = page.getByRole('dialog', { name: '新建任务', exact: true })
  await taskDialog.getByLabel('任务内容').fill('检查项目')
  await taskDialog.getByRole('button', { name: '提交任务', exact: true }).click()
  await expect(page.getByRole('dialog', { name: '任务详情' })).toBeVisible()
  expect(api.tasks[0].terminal_id).toBe('terminal-codex')
})

test('manual directory detection suggests a project and requires confirmation to assign', async ({
  page,
}) => {
  const api = await backend(page)
  api.projects.push({ project_id: 'project-1', name: '项目 A', directory: 'D:\\work\\a' })
  let detections = 0
  await page.route('**/api/terminals/project-suggestions', (route) => {
    detections++
    return route.fulfill({
      json: {
        checked: 1,
        unmatched: 0,
        unreadable: 0,
        suggestions: [
          {
            terminal_id: terminal.terminal_id,
            terminal_name: terminal.title,
            project_id: 'project-1',
            project_name: '项目 A',
            directory: 'D:\\work\\a',
          },
        ],
      },
    })
  })
  await login(page)
  await page.getByRole('button', { name: '终端管理', exact: true }).click()
  expect(detections).toBe(0)
  await page.getByRole('button', { name: '检测未分组终端', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '项目归类建议' })
  await expect(dialog.getByText('建议归入：项目 A')).toBeVisible()
  await expect(dialog.getByText('D:\\work\\a', { exact: true })).toBeVisible()
  expect(api.changes.filter((c) => c.suggested_project)).toEqual([])
  await dialog.getByRole('button', { name: '归入项目', exact: true }).click()
  const group = page.getByRole('treeitem', { name: '项目 A', exact: true })
  await expect(group.getByRole('treeitem', { name: terminal.title, exact: true })).toBeVisible()
  await expect(dialog.getByRole('button', { name: '归入项目', exact: true })).toHaveCount(0)
  expect(api.changes.filter((c) => c.suggested_project)).toEqual([
    { suggested_project: 'project-1' },
  ])
})

test('directory detection explains unmatched and unreadable terminals and permits retry', async ({
  page,
}) => {
  await backend(page)
  let fail = true
  await page.route('**/api/terminals/project-suggestions', (route) =>
    fail
      ? route.fulfill({ status: 500, json: { detail: '检测暂时失败' } })
      : route.fulfill({ json: { checked: 2, unmatched: 1, unreadable: 1, suggestions: [] } }),
  )
  await login(page)
  await page.getByRole('button', { name: '终端管理', exact: true }).click()
  await page.getByRole('button', { name: '检测未分组终端', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '项目归类建议' })
  await expect(dialog.getByRole('alert')).toContainText('检测暂时失败')
  fail = false
  await dialog.getByRole('button', { name: '重新检测' }).click()
  await expect(dialog.getByText('没有找到可归类的终端')).toBeVisible()
  await expect(dialog.getByRole('status')).toContainText('1 个目录未匹配')
  await expect(dialog.getByRole('status')).toContainText('1 个无法确认目录')
})

test('ungrouped terminal can be assigned and launch failures remain visible after refresh', async ({
  page,
}) => {
  const api = await backend(page)
  api.projects.push({ project_id: 'project-1', name: '项目 A', directory: 'D:\\work\\a' })
  await login(page)
  await page.getByRole('button', { name: '终端管理', exact: true }).click()
  await page.getByRole('treeitem', { name: 'Login API · Codex', exact: true }).click()
  await page.locator('.terminal-assignment .el-select').click()
  await page.getByRole('option', { name: '项目 A', exact: true }).click()
  const parent = page.getByRole('treeitem', { name: '项目 A', exact: true })
  await expect(
    parent.getByRole('treeitem', { name: 'Login API · Codex', exact: true }),
  ).toBeVisible()
  await parent.locator('.project-node-label').click()
  await page.getByRole('button', { name: '新建终端', exact: true }).click()
  await expect.poll(() => api.launches.length).toBe(1)
  api.launches[0].status = 'unassociated'
  api.launches[0].error = '窗口可能已打开，尚未关联'
  await expect(page.getByText('窗口可能已打开，尚未关联', { exact: true })).toBeVisible({
    timeout: 12000,
  })
  await page.reload()
  await expect(page.getByText('窗口可能已打开，尚未关联', { exact: true })).toBeVisible()
  expect(api.launches).toHaveLength(1)
})

test('login, real terminal card and navigation', async ({ page }, testInfo) => {
  await backend(page)
  await login(page)
  await expect(page.getByRole('button', { name: '多机管理' })).toHaveCount(0)
  await expect(page.getByText('Login API · Codex', { exact: true })).toBeVisible()
  await expect(page.getByText('97%', { exact: false })).toBeVisible()
  await page.screenshot({ path: testInfo.outputPath('overview-desktop.png'), fullPage: true })
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  )
  await page.screenshot({ path: testInfo.outputPath('overview-mobile.png'), fullPage: true })
  await page.getByRole('button', { name: '设置', exact: true }).click()
  await expect(page.getByLabel('默认任务超时（秒）')).toBeVisible()
  await page.setViewportSize({ width: 1440, height: 1000 })
  await page.getByRole('button', { name: '终端管理' }).click()
  await expect(page.getByRole('heading', { name: '终端管理' })).toBeVisible()
  await page.getByRole('button', { name: '退出登录' }).click()
  await expect(page.getByLabel('访问令牌')).toBeVisible()
})

test('task records show project names and filter tasks by project', async ({ page }) => {
  const api = await backend(page)
  for (const [project, instruction] of [
    ['订单系统', '检查订单处理'],
    ['库存系统', '检查库存余额'],
  ]) {
    api.tasks.push({
      task_id: project,
      project_id: project,
      project_name: project,
      terminal_id: 'terminal-codex',
      instruction,
      agent: 'codex',
      status: 'COMPLETED',
      created_at: '2026-11-10T20:00:00+08:00',
      duration_seconds: 3,
    })
  }
  await login(page)
  await page.getByRole('button', { name: '任务记录', exact: true }).click()
  await expect(page.getByRole('row').filter({ hasText: '检查订单处理' })).toContainText('订单系统')
  await expect(page.getByRole('row').filter({ hasText: '检查库存余额' })).toContainText('库存系统')
  await page.getByRole('combobox', { name: '筛选任务项目' }).press('Enter')
  await page.getByRole('option', { name: '库存系统' }).click()
  await expect(page.getByRole('button', { name: '检查订单处理' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '检查库存余额' })).toBeVisible()
})

test('execution timeline clips overnight tasks and marks legacy submissions', async ({ page }) => {
  const api = await backend(page)
  const midnight = new Date()
  midnight.setHours(0, 0, 0, 0)
  const completed = new Date(midnight.getTime() + 10 * 60_000).toISOString()
  const started = new Date(midnight.getTime() - 10 * 60_000).toISOString()
  api.tasks.push(
    {
      task_id: 'task-test',
      project_id: 'inventory',
      project_name: '库存系统',
      terminal_id: 'terminal-codex',
      instruction: '跨午夜检查库存',
      agent: 'codex',
      status: 'COMPLETED',
      created_at: started,
      started_at: started,
      completed_at: completed,
      reserved: 0,
      updated_at: completed,
      screenshot_status: 'not_captured',
    },
    {
      task_id: 'legacy-task',
      project_id: 'inventory',
      project_name: '库存系统',
      terminal_id: 'terminal-codex',
      instruction: '历史库存检查',
      agent: 'codex',
      status: 'COMPLETED',
      created_at: completed,
    },
  )
  for (let index = 0; index < 25; index++) {
    const submitted = new Date(midnight)
    submitted.setDate(submitted.getDate() - index - 2)
    submitted.setHours(14)
    api.tasks.push({
      task_id: `older-${index}`,
      project_name: '库存系统',
      terminal_id: 'terminal-codex',
      instruction: `以往库存检查 ${index + 1}`,
      agent: 'codex',
      status: 'COMPLETED',
      created_at: submitted.toISOString(),
    })
  }
  await login(page)
  await page.getByRole('button', { name: '任务记录', exact: true }).click()
  await page.getByRole('button', { name: '执行时间轴' }).click()
  const chart = page.getByRole('region', { name: '任务执行时间轴' })
  await expect(chart.getByText('共 27 条任务')).toBeVisible()
  await expect(chart.getByText('显示第 1–24 条')).toBeVisible()
  await expect(chart.getByRole('button', { name: /以往库存检查 1 已完成/ })).toBeVisible()
  await chart.locator('.el-pager').getByText('2', { exact: true }).click()
  await expect(chart.getByText('显示第 25–27 条')).toBeVisible()
  await expect(chart.getByRole('button', { name: /以往库存检查 25/ })).toBeVisible()
  await page.getByRole('combobox', { name: '时间轴范围' }).press('Enter')
  await page.getByRole('option', { name: '当天' }).click()
  const overnight = chart.getByRole('button', { name: /跨午夜检查库存/ })
  await expect(overnight).toContainText('20 分 0 秒')
  await expect(overnight.locator('.chart-mark.is-bar')).toHaveCSS('left', '0px')
  const legacy = chart.getByRole('button', { name: /历史库存检查/ })
  await expect(legacy).toContainText('已提交')
  await expect(legacy.locator('.chart-mark.is-bar')).toHaveCount(0)
  await page.getByRole('combobox', { name: '时间轴范围' }).press('Enter')
  await page.getByRole('option', { name: '单小时' }).click()
  await page.getByRole('combobox', { name: '选择小时' }).press('Enter')
  await page.getByRole('option', { name: '00:00', exact: true }).click()
  await expect(chart.getByText('00:15', { exact: true })).toBeVisible()
  await expect(overnight.locator('.chart-mark.is-bar')).toHaveCSS('left', '0px')
  await overnight.click()
  await expect(page.getByRole('dialog', { name: '任务详情' })).toBeVisible()
})

test('gateway console dispatches to the chosen machine and opens shared task results', async ({
  page,
}) => {
  await backend(page, { fleet: true })
  const machines: FleetMachine[] = ['dev-a', 'dev-b', 'dev-c'].map((id, index) => ({
    machine_id: id,
    name: ['开发机 A', '开发机 B', '开发机 C'][index],
    online: index < 2,
    local: index === 0,
    last_seen: null,
    can_stop: index < 2,
    projects: [{ project_id: `project-${id}`, name: '订单系统' }],
    terminals: [
      {
        terminal_id: `terminal-${id}`,
        project_id: `project-${id}`,
        name: `Codex ${index + 1}`,
        agent: 'codex',
        ready: index < 2,
      },
    ],
  }))
  const archived: FleetTaskDetail = {
    task_id: 'a'.repeat(32),
    machine_id: 'dev-b',
    machine_name: '开发机 B',
    project_name: '订单系统',
    terminal_name: 'Codex 2',
    terminal_id: 'terminal-dev-b',
    instruction: '飞书提交的检查',
    agent: 'codex',
    source: 'feishu',
    created_at: Date.now() / 1000,
    status: 'COMPLETED',
    result: '已检查订单流程',
    sent: 1,
    finished: 1,
    stopping: 0,
    has_screenshot: 1,
  }
  const nodeTask: FleetTaskDetail = {
    ...archived,
    task_id: 'node-task',
    source: 'node',
    status: 'RUNNING',
    instruction: '节点本机的检查',
    result: '检查订单',
    started_at: Date.now() / 1000 - 120,
    finished: 0,
    has_screenshot: 0,
  }
  const tasks = [archived, nodeTask]
  const submitted: Record<string, unknown>[] = []
  let allRecordsRequested = false
  let timelineRequested = false
  await page.route('**/api/fleet/**', async (route) => {
    expect(route.request().headers().authorization).toBe('Bearer browser-test-token')
    const url = new URL(route.request().url())
    if (url.pathname === '/api/fleet/machines') return route.fulfill({ json: machines })
    if (url.pathname === '/api/fleet/tasks' && route.request().method() === 'POST') {
      const body = route.request().postDataJSON()
      submitted.push(body)
      const task: FleetTaskDetail = {
        ...archived,
        ...body,
        task_id: 'b'.repeat(32),
        source: 'web',
        status: 'PENDING',
        sent: 0,
        finished: 0,
        has_screenshot: 0,
        result: '',
      }
      tasks.unshift(task)
      return route.fulfill({ status: 201, json: task })
    }
    if (url.pathname === '/api/fleet/tasks') {
      const machine = url.searchParams.get('machine_id')
      allRecordsRequested ||=
        url.searchParams.get('limit') === '24' && !url.searchParams.has('from_time')
      timelineRequested ||= url.searchParams.has('from_time') && url.searchParams.has('to_time')
      const visible = tasks.filter((task) => !machine || task.machine_id === machine)
      return route.fulfill({ json: { tasks: visible, total: visible.length } })
    }
    if (url.pathname === '/api/fleet/nodes/dev-b/tasks/node-task')
      return route.fulfill({ json: nodeTask })
    if (url.pathname.endsWith('/screenshot')) return route.fallback()
    const task = tasks.find((entry) => entry.task_id === url.pathname.split('/')[4])!
    if (url.pathname.endsWith('/stop-tracking')) {
      task.status = 'CANCELLED'
      task.finished = 1
      task.result = '排队中的任务已撤回。'
      return route.fulfill({ json: { task, message: task.result } })
    }
    return route.fulfill({ json: task })
  })

  await page.route('**/api/workbench', (route) =>
    route.fulfill({ json: { runs: [], merges: [], machines: [], remote: [nodeTask] } }),
  )
  await login(page)
  await page
    .getByRole('region', { name: '项目与待办' })
    .getByRole('button', { name: /开发机 B/ })
    .click()
  await expect(
    page.getByRole('dialog', { name: '多机任务详情' }).getByText(nodeTask.instruction),
  ).toBeVisible()
  await page.keyboard.press('Escape')
  await page.getByRole('button', { name: /开发机 C/ }).click()
  await expect(page.getByText('等待节点首次接入')).toBeVisible()
  await expect(page.getByRole('button', { name: '提交任务' })).toBeDisabled()
  await page.getByRole('button', { name: /开发机 B/ }).click()
  await page.getByRole('combobox', { name: '项目', exact: true }).press('Enter')
  await page.getByRole('option', { name: '订单系统' }).click()
  await page.getByRole('combobox', { name: '终端', exact: true }).press('Enter')
  await page.getByRole('option', { name: 'Codex 2 · Codex' }).click()
  await page.getByRole('textbox', { name: '任务内容' }).fill('验证 B 机订单流程')
  await page.getByRole('button', { name: '提交任务' }).click()
  const drawer = page.getByRole('dialog', { name: '多机任务详情' })
  await expect(drawer.getByText('待派发')).toBeVisible()
  expect(submitted).toEqual([
    expect.objectContaining({
      machine_id: 'dev-b',
      project_id: 'project-dev-b',
      terminal_id: 'terminal-dev-b',
      instruction: '验证 B 机订单流程',
    }),
  ])
  await drawer.getByRole('button', { name: '停止跟踪' }).click()
  await page
    .getByRole('dialog', { name: '确认停止跟踪' })
    .getByRole('button', { name: '停止跟踪' })
    .click()
  await expect(drawer.getByText('已停止跟踪')).toBeVisible()
  await page.keyboard.press('Escape')
  await page.getByRole('button', { name: archived.instruction }).click()
  await expect(drawer.getByText(archived.result)).toBeVisible()
  await drawer.getByRole('button', { name: '查看结果截图' }).click()
  await expect(drawer.getByRole('img', { name: '任务结果截图' })).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(drawer).toBeHidden()
  await page.getByRole('button', { name: nodeTask.instruction }).click()
  await expect(drawer.getByRole('heading', { name: '结果摘要' })).toBeVisible()
  await expect(drawer.getByText(nodeTask.result, { exact: true })).toBeVisible()
  await expect(drawer.getByRole('button', { name: '停止跟踪' })).toHaveCount(0)
  await page.keyboard.press('Escape')
  await expect(drawer).toBeHidden()
  await page.getByRole('button', { name: '执行时间轴' }).click()
  const timeline = page.getByRole('region', { name: '任务执行时间轴' })
  const nodeRow = timeline.getByRole('button', { name: /节点本机的检查/ })
  await expect(nodeRow.locator('.chart-mark.is-ongoing')).toBeVisible()
  expect(allRecordsRequested).toBe(true)
  await timeline.getByRole('button', { name: '查看当天' }).first().click()
  await expect.poll(() => timelineRequested).toBe(true)
  await nodeRow.click()
  await expect(drawer.getByRole('heading', { name: '结果摘要' })).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(drawer).toBeHidden()
  await page.setViewportSize({ width: 390, height: 844 })
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    .toBe(true)
})

test('submit Chinese multiline task, inspect, cancel and explicitly release', async ({ page }) => {
  const api = await backend(page)
  await login(page)
  await page.getByRole('button', { name: '新建任务' }).first().click()
  const dialog = page.getByRole('dialog', { name: '新建任务' })
  await dialog.getByLabel('任务内容').fill('修复登录问题\n增加回归测试')
  await dialog.getByRole('button', { name: '提交任务' }).click()
  const drawer = page.getByRole('dialog', { name: '任务详情' })
  await expect(drawer).toBeVisible()
  expect(api.tasks[0].instruction).toBe('修复登录问题\n增加回归测试')
  await expect(drawer.locator('.instruction-text')).toHaveText('修复登录问题\n增加回归测试')
  await drawer.getByRole('button', { name: '取消跟踪' }).click()
  await page.getByRole('button', { name: '确认取消' }).click()
  await expect(drawer.getByText('已取消', { exact: true }).first()).toBeVisible()
  await drawer.getByRole('button', { name: '释放窗口' }).click()
  const release = page.getByRole('dialog', { name: '释放窗口预留' })
  await expect(release.getByRole('button', { name: '确认释放' })).toBeDisabled()
  await release.getByLabel('检查说明').fill('已在本机检查，Agent 空闲')
  await release.getByText('我已确认实际终端空闲', { exact: true }).click()
  await expect(release.getByRole('checkbox')).toBeChecked()
  await release.getByRole('button', { name: '确认释放' }).click()
  await expect(drawer.locator('.reservation-label')).toHaveText('已释放')
  expect(api.tasks[0].reserved).toBe(0)
})

test('unknown terminal cannot receive a task', async ({ page }) => {
  await backend(page, { unknown: true })
  await login(page)
  await expect(page.getByRole('button', { name: '新建任务' }).first()).toBeDisabled()
  await expect(page.getByRole('button', { name: '发送任务' })).toBeDisabled()
  await expect(page.getByText('无法可靠识别').first()).toBeVisible()
})

for (const scenario of [
  { status: 'RUNNING', result: '', message: '任务结束后，可在这里查看已保存的文字结果。' },
  {
    status: 'COMMAND_SENT',
    result: '',
    message: '原生命令输入已发送。请在对应终端核对反馈；此状态不表示命令执行成功。',
  },
  {
    status: 'NEEDS_MANUAL_CHECK',
    result: '',
    message: '此任务没有已保存的文字结果。',
  },
  {
    status: 'COMPLETED',
    result: '',
    message: '此任务没有已保存的文字结果。',
  },
  { status: 'COMPLETED', result: '已修复登录问题，回归测试通过。', legacy: true, message: '' },
  {
    status: 'COMPLETED',
    result: '运行测试\n    32 项通过',
    preview: '运行测试',
    truncated: true,
    message: '',
  },
  {
    status: 'COMPLETED',
    result: '{"passed":32}',
    formatted: '{\n  "passed": 32\n}',
    message: '',
  },
]) {
  test(`task result section: ${scenario.status} ${scenario.result || 'missing'}`, async ({
    page,
  }) => {
    await page.addInitScript(() => {
      Object.defineProperty(navigator, 'clipboard', {
        value: {
          writeText: async (text: string) => {
            document.body.dataset.copiedResult = text
          },
        },
      })
    })
    const api = await backend(page)
    api.tasks.push({
      task_id: 'task-test',
      agent: 'codex',
      terminal_id: 'terminal-codex',
      instruction: '修复登录问题',
      timeout_seconds: 1800,
      status: scenario.status,
      reserved: ['COMPLETED', 'COMMAND_SENT'].includes(scenario.status) ? 0 : 1,
      created_at: '2026-11-10T20:00:00+08:00',
      updated_at: '2026-11-10T20:00:00+08:00',
      sent_at: '2026-11-10T20:00:00+08:00',
      started_at: '2026-11-10T20:00:00+08:00',
      completed_at: scenario.status === 'RUNNING' ? null : '2026-11-10T20:01:00+08:00',
      duration_seconds: scenario.status === 'RUNNING' ? null : 60,
      time_basis: 'observed_running',
      summary: '',
      result_summary: scenario.legacy ? scenario.result : '',
      result_text: scenario.result
        ? {
            text: scenario.result,
            source: scenario.legacy ? 'legacy_summary' : 'terminal_diff',
            truncated: scenario.legacy ? null : Boolean(scenario.truncated),
          }
        : null,
      result_display: scenario.result
        ? {
            language: scenario.formatted ? 'json' : 'text',
            formatted: scenario.formatted ?? null,
            preview: scenario.preview ?? '',
          }
        : undefined,
      error: '',
    })
    await login(page)
    await page.getByRole('button', { name: '查看任务详情' }).first().click()
    const drawer = page.getByRole('dialog', { name: '任务详情' })
    await expect(drawer.getByRole('heading', { name: '完成时的终端截图' })).toBeVisible()
    if (scenario.result) {
      await expect(
        drawer.getByRole('heading', { name: scenario.legacy ? '历史文字摘要' : '任务文字结果' }),
      ).toBeVisible()
      const result = drawer.locator('.result-text:not(.result-preview)')
      if (scenario.preview) {
        await expect(drawer.locator('.result-preview')).toHaveText(scenario.preview)
        await expect(result).not.toBeVisible()
        await drawer.getByText('展开已保存的文字').click()
      }
      await expect(result).toBeVisible()
      expect(await result.textContent()).toBe(scenario.formatted ?? scenario.result)
      if (scenario.formatted) {
        await drawer.getByRole('button', { name: '复制文字' }).click()
        await expect(page.locator('body')).toHaveAttribute('data-copied-result', scenario.result)
      }
      if (scenario.truncated)
        await expect(drawer.getByText('已保存最后 12,000 个字符')).toBeVisible()
    } else {
      await expect(drawer.getByText(scenario.message, { exact: true })).toBeVisible()
      await expect(drawer.locator('.result-text')).toHaveCount(0)
    }
  })
}

test('terminal card explains multiple tabs and how to resolve it', async ({ page }) => {
  await backend(page, { unknown: true, reason: 'multiple terminal tabs detected: 2' })
  await login(page)
  await expect(page.getByText('检测到 2 个标签页，请将目标标签页移到独立窗口。')).toBeVisible()
  await expect(page.getByRole('button', { name: '发送任务' })).toBeDisabled()
})

test('terminal card distinguishes sampling timeout from unknown agent', async ({ page }) => {
  await backend(page, { unknown: true, reason: 'UIA capture timed out after 10s' })
  await login(page)
  await expect(
    page.getByText('窗口读取超时（10 秒），请稍后重试；持续超时可增加采集超时配置。'),
  ).toBeVisible()
  await expect(page.getByRole('button', { name: '发送任务' })).toBeDisabled()
})

test('stale terminal observation cannot receive tasks despite fresh service heartbeat', async ({
  page,
}) => {
  await backend(page, { stale: true })
  await login(page)
  await expect(page.getByRole('button', { name: '新建任务' }).first()).toBeDisabled()
  await expect(page.getByRole('button', { name: '发送任务' })).toBeDisabled()
  await expect(page.getByText('采样已过期').first()).toBeVisible()
})

test('configured confidence threshold controls terminal eligibility', async ({ page }) => {
  await backend(page, { minimumConfidence: 1 })
  await login(page)
  await expect(page.getByRole('button', { name: '新建任务' }).first()).toBeDisabled()
  await expect(page.getByRole('button', { name: '发送任务' })).toBeDisabled()
})

test('agent selection follows the same terminal when polling detects an agent change', async ({
  page,
}) => {
  const api = await backend(page, { shell: true })
  await login(page)
  await page.getByRole('button', { name: '新建任务' }).first().click()
  const dialog = page.getByRole('dialog', { name: '新建任务' })
  await dialog.locator('.el-select').nth(1).click()
  await page.getByRole('option', { name: 'Claude Code', exact: true }).click()
  api.changeAgent('codex')
  await expect(dialog.locator('.target-preview')).toContainText('Codex', { timeout: 12000 })
  await expect(dialog.locator('.el-select').nth(1)).toContainText('Codex')
  await dialog.getByLabel('任务内容').fill('验证正确的 Agent')
  await dialog.getByRole('button', { name: '提交任务' }).click()
  await expect(page.getByRole('dialog', { name: '任务详情' })).toBeVisible()
  expect(api.tasks[0].agent).toBe('codex')
})

test('empty state, settings persist request and narrow layout', async ({ page }) => {
  const api = await backend(page, { empty: true })
  await login(page)
  await expect(page.getByText('还没有发现终端窗口')).toBeVisible()
  await page.getByRole('button', { name: '设置', exact: true }).click()
  await page.getByLabel('默认任务超时（秒）').fill('120')
  await page.getByLabel('检测间隔（秒）', { exact: true }).fill('1')
  await page.getByLabel('完成确认次数', { exact: true }).fill('3')
  await page.getByLabel('窗口读取超时（秒）', { exact: true }).fill('6')
  await expect(page.getByRole('switch', { name: '临时请求错误自动恢复' })).toBeChecked()
  await page.getByLabel('最小尝试间隔（分钟）', { exact: true }).fill('12')
  await page.getByLabel('最大尝试间隔（分钟）', { exact: true }).fill('25')
  await page.getByLabel('最长自动等待（小时）', { exact: true }).fill('48')
  await page.getByRole('button', { name: '保存设置' }).click()
  await expect(page.getByText('设置已保存', { exact: true })).toBeVisible()
  expect(api.changes[0].timeout_seconds).toBe(120)
  expect(api.changes[0].poll_seconds).toBe(1)
  expect(api.changes[0].stable_samples).toBe(3)
  expect(api.changes[0].uia_timeout_seconds).toBe(6)
  expect(api.changes[0].auto_recovery).toBe(true)
  expect(api.changes[0].recovery_min_minutes).toBe(12)
  expect(api.changes[0].recovery_max_minutes).toBe(25)
  expect(api.changes[0].recovery_max_wait_hours).toBe(48)
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.getByRole('heading', { name: '设置', exact: true })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  )
})

test('offline data is marked stale and writes are disabled; 401 signs out', async ({ page }) => {
  const api = await backend(page)
  await login(page)
  api.goOffline()
  await expect(page.getByText('连接已中断', { exact: false }).first()).toBeVisible({
    timeout: 12000,
  })
  await expect(page.getByRole('button', { name: '新建任务' }).first()).toBeDisabled()
})

test('expired credentials clear cached console data', async ({ page }) => {
  const api = await backend(page)
  await login(page)
  api.expire()
  await expect(page.getByLabel('访问令牌')).toBeVisible({ timeout: 12000 })
  await expect(page.getByText('Login API · Codex', { exact: true })).toHaveCount(0)
  expect(await page.evaluate(() => sessionStorage.getItem('terminal-agent-token'))).toBeNull()
})

test('task result shows authenticated terminal screenshot with preview and download', async ({
  page,
}) => {
  const api = await backend(page, { screenshot: true })
  await login(page)
  await page.getByRole('button', { name: '新建任务' }).first().click()
  await page.getByLabel('任务内容').fill('截图结果')
  await page.getByRole('button', { name: '提交任务' }).click()
  const drawer = page.getByRole('dialog', { name: '任务详情' })
  await expect(drawer.getByRole('img', { name: '任务完成时的终端截图' })).toBeVisible()
  const src = await drawer.getByRole('img', { name: '任务完成时的终端截图' }).getAttribute('src')
  expect(src).toMatch(/^blob:/)
  expect(api.imageRequests).toEqual(['Bearer browser-test-token'])
  await expect(drawer.getByRole('link', { name: '下载截图' })).toHaveAttribute(
    'download',
    'terminal-task-test.png',
  )
  await drawer.getByRole('img', { name: '任务完成时的终端截图' }).click()
  await expect(page.locator('.el-image-viewer__wrapper')).toBeVisible()
})

test('failed terminal screenshot has a clear fallback', async ({ page }) => {
  await backend(page, { screenshotFailed: true })
  await login(page)
  await page.getByRole('button', { name: '新建任务' }).first().click()
  await page.getByLabel('任务内容').fill('截图失败提示')
  await page.getByRole('button', { name: '提交任务' }).click()
  await expect(page.getByText('终端截图未能保存，请到对应终端查看实际输出。')).toBeVisible()
})

test('channels menu separates Feishu from runtime settings and survives reload', async ({
  page,
}) => {
  await backend(page)
  await login(page)
  await page.getByRole('button', { name: '设置', exact: true }).click()
  await expect(page.getByRole('heading', { name: '运行设置', exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: '本地服务', exact: true })).toBeVisible()
  await expect(page.getByLabel('App ID', { exact: true })).toHaveCount(0)
  await expect(page.getByRole('heading', { name: '飞书机器人', exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await expect(page).toHaveURL(/#channels$/)
  await expect(page.getByRole('heading', { name: '渠道', exact: true })).toBeVisible()
  await expect(page.getByRole('tab', { name: '飞书', exact: true })).toHaveAttribute(
    'aria-selected',
    'true',
  )
  await expect(page.getByRole('heading', { name: '飞书机器人', exact: true })).toBeVisible()
  await expect(page.getByLabel('App ID', { exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: '运行设置', exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '新建任务', exact: true })).toHaveCount(0)
  await page.reload()
  await expect(page.getByRole('heading', { name: '渠道', exact: true })).toBeVisible()
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.getByRole('tab', { name: '飞书', exact: true })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})

test('settings shows sampling and lets users back up and review screenshot cleanup', async ({
  page,
}) => {
  await backend(page)
  let screenshotCount = 2
  const cutoff = '2026-11-19T08:00:00+00:00'
  const elapsed = { count: 2, last_ms: 760, average_ms: 751, max_ms: 760 }
  await page.route('**/api/settings/sampling', (route) =>
    route.fulfill({
      json: {
        rounds: { ...elapsed, last_ms: 1160 },
        captures: 2,
        timeouts: 1,
        windows: [{ ...elapsed, terminal_id: terminal.terminal_id, timeouts: 1 }],
      },
    }),
  )
  await page.route('**/api/settings/storage', (route) =>
    route.fulfill({
      json: {
        database_bytes: 8192,
        wal_bytes: 4096,
        shm_bytes: 0,
        reusable_bytes: 0,
        task_count: 2,
        instruction_bytes: 512,
        result_text_bytes: 1024,
        result_summary_bytes: 512,
        screenshot_count: screenshotCount,
        screenshot_bytes: screenshotCount * 1024,
      },
    }),
  )
  await page.route('**/api/settings/storage/screenshots*', (route) => {
    if (route.request().method() === 'POST') {
      expect(route.request().postDataJSON()).toEqual({ cutoff })
      screenshotCount--
      return route.fulfill({ json: { count: 1, bytes: 1024 } })
    }
    expect(new URL(route.request().url()).searchParams.get('retention_days')).toBe('45')
    return route.fulfill({ json: { cutoff, count: 1, bytes: 1024 } })
  })
  await page.route('**/api/settings/storage/backup', (route) =>
    route.fulfill({
      body: 'fixture backup',
      contentType: 'application/vnd.sqlite3',
    }),
  )

  await login(page)
  await page.getByRole('button', { name: '设置', exact: true }).click()
  const sampling = page.getByRole('region', { name: '终端采样' })
  await expect(sampling.getByText('50.0%（1/2）', { exact: true })).toBeVisible()
  await sampling.getByText('分终端耗时').click()
  await expect(sampling.getByText('Login API · Codex · 2 次')).toBeVisible()

  const sqlite = page.getByRole('region', { name: 'SQLite 数据管理' })
  await expect(sqlite.getByText('PNG 截图（2 张）')).toBeVisible()
  const download = page.waitForEvent('download')
  await sqlite.getByRole('button', { name: '下载数据库备份' }).click()
  expect((await download).suggestedFilename()).toMatch(/^termlooper-.+-utc\.db$/)
  await sqlite.getByLabel('截图保留天数（1～3650）').fill('45')
  await expect(sqlite.getByRole('button', { name: '确认删除截图' })).toHaveCount(0)
  await sqlite.getByRole('button', { name: '预览清理' }).click()
  await expect(sqlite.getByText('预计清理 1 张截图，释放 1 KiB。')).toBeVisible()
  await sqlite.getByRole('button', { name: '确认删除截图' }).click()
  await expect(sqlite.getByText('已清理 1 张截图，共 1 KiB。')).toBeVisible()
  await expect(sqlite.getByText('PNG 截图（1 张）')).toBeVisible()
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})

test('new message channels preserve drafts, save secrets and show binding commands', async ({
  page,
}) => {
  await backend(page)
  const changes: Record<string, unknown>[] = []
  const config = {
    enabled: false,
    app_id: '',
    agent_id: '',
    bridge_url: 'http://127.0.0.1:3000',
    bridge_port: 10086,
    allowed_users: [],
    allowed_chats: [],
    configured: false,
    app_secret_configured: false,
    access_token_configured: false,
    verification_token_configured: false,
    encrypt_key_configured: false,
  }
  const settings = Object.fromEntries(
    ['dingtalk', 'qq', 'wechat', 'wecom'].map((id) => [id, { ...config }]),
  )
  await page.route('**/api/channels/**', async (route) => {
    const channel = new URL(route.request().url()).pathname.split('/')[3]!
    if (route.request().method() === 'PATCH') {
      const body = route.request().postDataJSON()
      changes.push(body)
      Object.assign(settings[channel]!, body, { app_secret_configured: true })
      return route.fulfill({ json: { settings, status: {} } })
    }
    if (route.request().url().endsWith('/pairing'))
      return route.fulfill({ json: { command: '绑定 ABCDEF123456' } })
    return route.fulfill({
      json: { settings: settings[channel], status: { state: 'disabled', paired_count: 0 } },
    })
  })
  await login(page)
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  for (const name of ['钉钉', 'QQ', '个人微信', '企业微信']) {
    await page.getByRole('tab', { name, exact: true }).click()
    await expect(page.getByRole('heading', { name: `${name}接入配置` })).toBeVisible()
  }
  await page.getByRole('tab', { name: '钉钉', exact: true }).click()
  await page.getByLabel('Client ID / AppKey').fill('draft-app')
  await page.getByLabel('Client Secret / AppSecret', { exact: true }).fill('write-only-secret')
  await page.getByRole('tab', { name: 'QQ', exact: true }).click()
  await page.getByRole('tab', { name: '钉钉', exact: true }).click()
  await expect(page.getByLabel('Client ID / AppKey')).toHaveValue('draft-app')
  await page.getByText('启用渠道', { exact: true }).click()
  await page.getByRole('button', { name: '保存渠道配置', exact: true }).click()
  await expect(page.getByText('渠道配置已保存。', { exact: true })).toBeVisible()
  expect(changes[0]).toMatchObject({
    enabled: true,
    app_id: 'draft-app',
    app_secret: 'write-only-secret',
  })
  await expect(page.getByLabel('Client Secret / AppSecret', { exact: true })).toHaveValue('')
  await page.getByRole('button', { name: '生成绑定码', exact: true }).click()
  await expect(page.getByLabel('绑定命令', { exact: true })).toHaveValue('绑定 ABCDEF123456')
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})

test('legacy Feishu bookmark opens channels after authentication', async ({ page }) => {
  await backend(page)
  await page.goto('/#feishu-configuration')
  await page.getByLabel('访问令牌').fill('browser-test-token')
  await page.getByRole('button', { name: '进入控制台' }).click()
  await expect(page.getByRole('heading', { name: '渠道', exact: true })).toBeVisible()
  await expect(page.getByLabel('App ID', { exact: true })).toBeVisible()
  await expect(page).toHaveURL(/#channels$/)
})

test('channels retain active task and offline write restrictions', async ({ page }) => {
  const api = await backend(page)
  await login(page)
  api.tasks.push({
    task_id: 'active',
    status: 'RUNNING',
    terminal_id: 'terminal-codex',
    reserved: 1,
  })
  await page.waitForResponse((response) => response.url().endsWith('/api/tasks?limit=1000'))
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await expect(page.getByRole('button', { name: '保存飞书配置', exact: true })).toBeDisabled()
  await page.getByText('共用快捷命令', { exact: true }).click()
  await selectShortcutCategory(page)
  await page.getByLabel('快捷项 1 名称', { exact: true }).fill('任务中编辑')
  await page.getByRole('button', { name: '保存共用快捷命令', exact: true }).click()
  await expect(page.getByText('共用快捷命令已保存', { exact: false })).toBeVisible()
  expect(api.changes[0]).toMatchObject({
    shortcut_catalogs: { codex: { native: [{ label: '任务中编辑', instruction: '/compact' }] } },
  })
  expect(api.tasks[0].status).toBe('RUNNING')
  api.tasks.splice(0)
  await page.waitForResponse((response) => response.url().endsWith('/api/settings'))
  await page.getByRole('button', { name: '机器人管理', exact: true }).click()
  await expect(page.getByRole('button', { name: '保存飞书配置', exact: true })).toBeEnabled({
    timeout: 12000,
  })
  api.goOffline()
  await expect(page.getByRole('button', { name: '保存飞书配置', exact: true })).toBeDisabled({
    timeout: 12000,
  })
  await page.getByRole('button', { name: '共用快捷命令', exact: true }).click()
  await expect(page.getByLabel('快捷项 1 名称', { exact: true })).toBeDisabled()
  await expect(page.getByRole('button', { name: '保存共用快捷命令', exact: true })).toBeDisabled()
  expect(api.changes).toHaveLength(1)
})

test('configure Feishu task reception, keep secrets blank and build terminal message', async ({
  page,
}) => {
  const api = await backend(page)
  await login(page)
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await page.getByLabel('App ID', { exact: true }).fill('cli_test')
  await page.getByLabel('Verification Token', { exact: true }).fill('browser-verify-secret')
  await page.getByLabel('Encrypt Key', { exact: true }).fill('browser-encrypt-secret')
  await expect(page.getByLabel('授权用户 open_id')).toBeHidden()
  await page.getByText('授权名单与回调说明', { exact: true }).click()
  await page.getByLabel('授权用户 open_id').fill('ou_alice\nou_bob')
  await page.getByLabel('授权群 chat_id').fill('oc_team')
  await page.getByLabel('项目群绑定管理员 open_id').fill('ou_alice,ou_alice\nou_admin')
  await page.getByLabel('公网 HTTPS 回调地址').fill('https://agent.example.com/feishu/events')
  await page.getByRole('button', { name: '保存飞书配置', exact: true }).click()
  await expect(page.getByText('飞书配置已保存并生效', { exact: true })).toBeVisible()
  expect(api.changes[0]).toMatchObject({
    app_id: 'cli_test',
    verification_token: 'browser-verify-secret',
    encrypt_key: 'browser-encrypt-secret',
    allowed_users: ['ou_alice', 'ou_bob'],
    allowed_chats: ['oc_team'],
    project_group_admins: ['ou_alice', 'ou_admin'],
  })
  await expect(page.getByLabel('Verification Token', { exact: true })).toHaveValue('')
  await expect(page.getByLabel('Verification Token', { exact: true })).toHaveAttribute(
    'placeholder',
    '已配置，留空保持不变',
  )
  await page.getByText('按模板直接发送任务', { exact: true }).first().click()
  await expect(page.locator('.feishu-command')).toContainText('Terminal：terminal-codex')
  await expect(page.locator('.feishu-command')).toContainText('Agent：codex')
  await page.getByText('接入指引', { exact: true }).click()
  await expect(page.getByText('im.message.receive_v1', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '保存飞书配置', exact: true }).click()
  await expect.poll(() => api.changes.length).toBe(2)
  expect(api.changes[1]).not.toHaveProperty('verification_token')
  expect(api.changes[1]).not.toHaveProperty('encrypt_key')
  await page.getByText('清空 Encrypt Key', { exact: true }).click()
  await expect(page.getByRole('checkbox', { name: '清空 Encrypt Key', exact: true })).toBeChecked()
  await page.getByRole('button', { name: '保存飞书配置', exact: true }).click()
  await expect.poll(() => api.changes.length).toBe(3)
  expect(api.changes[2]).toHaveProperty('encrypt_key', '')
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  )
})

test('notification draft without App ID is not marked configured', async ({ page }) => {
  await backend(page, { notificationDraft: true })
  await login(page)
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await expect(page.locator('.feishu-bot-list')).toContainText('待配置')
})

test('select long connection and save without webhook credentials', async ({ page }) => {
  const api = await backend(page)
  await login(page)
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await page.getByRole('combobox', { name: '接收方式' }).press('Enter')
  await page.getByRole('option', { name: '长连接（无需公网回调）' }).click()
  await expect(page.getByLabel('公网 HTTPS 回调地址')).toHaveCount(0)
  await expect(page.getByLabel('Verification Token', { exact: true })).toHaveCount(0)
  await page.getByLabel('App ID', { exact: true }).fill('cli_test')
  await page.getByLabel('App Secret', { exact: true }).fill('fixture-secret')
  await page.getByText('授权名单与回调说明', { exact: true }).click()
  await page.getByLabel('授权用户 open_id').fill('ou_test')
  await page.getByRole('button', { name: '保存飞书配置' }).click()
  await expect(page.getByText('已连接飞书', { exact: true })).toBeVisible()
  expect(api.changes[0]).toMatchObject({
    event_transport: 'websocket',
    app_id: 'cli_test',
    app_secret: 'fixture-secret',
    allowed_users: ['ou_test'],
  })
  expect(api.changes[0]).not.toHaveProperty('verification_token')
  expect(api.changes[0]).not.toHaveProperty('encrypt_key')
  await expect(page.getByLabel('App Secret', { exact: true })).toHaveValue('')
  await page.getByRole('button', { name: '生成绑定码' }).click()
  await expect(page.getByText('绑定 0123456789AB', { exact: true })).toBeVisible()
  const command = page.getByText('绑定 0123456789AB', { exact: true })
  await command.hover()
  // Two polling cycles must not clear the code while the user copies it.
  await page.waitForResponse((response) => response.url().endsWith('/api/status'))
  await page.waitForResponse((response) => response.url().endsWith('/api/status'))
  await expect(command).toBeVisible()
  await page.evaluate(() => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: async (value: string) => sessionStorage.setItem('copied-pairing', value),
      },
    })
  })
  await page.getByRole('button', { name: '复制绑定命令' }).click()
  expect(await page.evaluate(() => sessionStorage.getItem('copied-pairing'))).toBe(
    '绑定 0123456789AB',
  )
  await expect(page.getByRole('button', { name: '已复制绑定命令' })).toBeVisible()
})

async function selectShortcutCategory(page: Page, category = '原生命令') {
  await page
    .locator('.el-select')
    .filter({ has: page.getByRole('combobox', { name: '快捷项分类' }) })
    .click()
  await page.getByRole('option', { name: category, exact: true }).click()
}

test('Feishu favorites reference existing commands and category order survives reload', async ({
  page,
}) => {
  const api = await backend(page)
  await login(page)
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await page.getByRole('button', { name: '共用快捷命令', exact: true }).click()
  await expect(page.getByRole('heading', { name: '飞书任务配置' })).toBeHidden()
  await expect(page.getByRole('checkbox', { name: '运行测试' })).toBeChecked()
  await expect(page.getByRole('button', { name: '添加快捷项' })).toBeHidden()
  await page.getByRole('checkbox', { name: 'git status 查看状态' }).check()
  await page.getByRole('button', { name: '下移分类' }).click()
  await page.getByRole('button', { name: '保存共用快捷命令' }).click()
  await expect(page.getByText('共用快捷命令已保存')).toBeVisible()
  expect(api.changes[0]).toMatchObject({
    shortcut_catalogs: {
      codex: {
        category_order: ['native', 'favorites', 'tasks', 'git'],
        favorites: ['tasks-0', 'git-0'],
      },
      claude: { category_order: ['favorites', 'native', 'tasks', 'git'], favorites: ['tasks-0'] },
    },
  })
  await page.reload()
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await page.getByRole('button', { name: '共用快捷命令', exact: true }).click()
  await expect(page.getByRole('checkbox', { name: 'git status 查看状态' })).toBeChecked()
  await selectShortcutCategory(page, 'Git')
  await page.getByRole('button', { name: '删除此快捷项' }).click()
  await page.getByRole('button', { name: '保存共用快捷命令' }).click()
  await expect(page.getByText('共用快捷命令已保存')).toBeVisible()
  expect(api.changes[1]).toMatchObject({ shortcut_catalogs: { codex: { favorites: ['tasks-0'] } } })
})

test('edit every Feishu shortcut category for both agents and persist drafts', async ({ page }) => {
  const api = await backend(page)
  await login(page)
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await page.getByText('共用快捷命令', { exact: true }).click()
  for (const agent of ['Codex', 'Claude']) {
    await page
      .locator('.el-select')
      .filter({ has: page.getByRole('combobox', { name: '快捷项 Agent' }) })
      .click()
    await page.getByRole('option', { name: agent, exact: true }).click()
    for (const category of ['原生命令', '常用任务', 'Git']) {
      await page
        .locator('.el-select')
        .filter({ has: page.getByRole('combobox', { name: '快捷项分类' }) })
        .click()
      await page.getByRole('option', { name: category, exact: true }).click()
      await page.getByLabel('快捷项 1 名称', { exact: true }).fill(`${agent}${category}`)
      await page
        .getByLabel('快捷项 1 内容', { exact: true })
        .fill(`${agent} 已修改的${category}内容`)
    }
  }
  await page.waitForResponse((response) => response.url().endsWith('/api/settings'))
  await expect(page.getByLabel('快捷项 1 名称', { exact: true })).toHaveValue('ClaudeGit')
  await page.getByRole('button', { name: '保存共用快捷命令' }).click()
  await expect(page.getByText('共用快捷命令已保存', { exact: false })).toBeVisible()
  const saved = api.changes[0].shortcut_catalogs as Record<string, Record<string, unknown[]>>
  for (const agent of ['codex', 'claude']) {
    for (const [key, label] of [
      ['native', '原生命令'],
      ['tasks', '常用任务'],
      ['git', 'Git'],
    ]) {
      const name = agent === 'codex' ? 'Codex' : 'Claude'
      expect(saved[agent][key]).toMatchObject([
        { label: `${name}${label}`, instruction: `${name} 已修改的${label}内容` },
      ])
    }
  }
  await page.reload()
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await page.getByText('共用快捷命令', { exact: true }).click()
  await selectShortcutCategory(page)
  await expect(page.getByLabel('快捷项 1 名称', { exact: true })).toHaveValue('Codex原生命令')
})

test('empty shortcut group stays empty after save and allows adding a new command', async ({
  page,
}) => {
  const api = await backend(page)
  await login(page)
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await page.getByText('共用快捷命令', { exact: true }).click()
  await selectShortcutCategory(page)
  await page.getByRole('button', { name: '删除此快捷项', exact: true }).click()
  await expect(page.getByLabel('快捷项 1 名称', { exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: '保存共用快捷命令' }).click()
  await expect(page.getByText('共用快捷命令已保存', { exact: false })).toBeVisible()
  expect(api.changes[0]).toMatchObject({ shortcut_catalogs: { codex: { native: [] } } })
  await page.getByRole('button', { name: '添加快捷项', exact: true }).click()
  await page.getByLabel('快捷项 1 名称', { exact: true }).fill('自定义状态')
  await page.getByLabel('快捷项 1 内容', { exact: true }).fill('/status')
  await page.getByRole('button', { name: '保存共用快捷命令' }).click()
  await expect(page.getByText('共用快捷命令已保存', { exact: false })).toBeVisible()
  expect(api.changes[1]).toMatchObject({
    shortcut_catalogs: { codex: { native: [{ label: '自定义状态', instruction: '/status' }] } },
  })
})

test('failed shortcut save preserves the edited draft', async ({ page }) => {
  await backend(page)
  await login(page)
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await page.getByText('共用快捷命令', { exact: true }).click()
  await selectShortcutCategory(page)
  await page.getByLabel('快捷项 1 名称', { exact: true }).fill('待保存的名称')
  await page.getByLabel('快捷项 1 内容', { exact: true }).fill('/compact 保留错误')
  await page.route('**/api/settings/feishu/shared', (route) =>
    route.fulfill({ status: 422, json: { detail: '配置验证未通过' } }),
  )
  await page.getByRole('button', { name: '保存共用快捷命令' }).click()
  await expect(page.getByText('配置验证未通过', { exact: true })).toBeVisible()
  await expect(page.getByLabel('快捷项 1 名称', { exact: true })).toHaveValue('待保存的名称')
  await expect(page.getByLabel('快捷项 1 内容', { exact: true })).toHaveValue('/compact 保留错误')
})

test('one Feishu bot manages project group bindings', async ({ page }) => {
  await backend(page)
  const feishu = { ...preferences.feishu, app_id: 'cli_groups', app_secret_configured: true }
  await page.route('**/api/settings', (route) =>
    route.fulfill({ json: { ...preferences, feishu } }),
  )
  const projects = [
    {
      machine_id: 'dev-a',
      machine_name: '开发机 A',
      project_id: 'project-a',
      project_name: '项目 A',
      online: true,
      supported: true,
    },
  ]
  let groups: Record<string, unknown>[] = []
  await page.route('**/api/settings/feishu/bots/default/project-groups**', (route) => {
    const request = route.request()
    if (request.method() === 'GET') return route.fulfill({ json: { groups, projects } })
    const chat_id = new URL(request.url()).pathname.split('/').at(-1)
    groups = request.method() === 'PUT' ? [{ ...request.postDataJSON(), chat_id }] : []
    return route.fulfill({ json: { chat_id } })
  })
  await login(page)
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await page.getByRole('button', { name: '项目群', exact: true }).click()
  await page.getByRole('button', { name: '绑定群聊', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '绑定项目群' })
  await dialog.getByLabel('飞书群聊 ID').fill('oc_project_a')
  await dialog.getByRole('combobox').click()
  await page.getByRole('option', { name: '开发机 A · 项目 A' }).click()
  await dialog.getByLabel('操作者 Open ID').fill('ou_owner\nou_other')
  await dialog.getByRole('button', { name: '保存绑定' }).click()
  const list = page.getByRole('list', { name: '已绑定项目群' })
  await expect(list).toContainText('oc_project_a · 2 位操作者')
  expect(groups).toEqual([
    {
      chat_id: 'oc_project_a',
      machine_id: 'dev-a',
      project_id: 'project-a',
      operators: ['ou_owner', 'ou_other'],
    },
  ])
  await list.getByRole('button', { name: '解绑' }).click()
  await page
    .getByRole('dialog', { name: '解除项目群绑定' })
    .getByRole('button', { name: '确定' })
    .click()
  await expect(page.getByText('此机器人暂无已绑定项目群。')).toBeVisible()
  expect(groups).toEqual([])
})

test('multiple Feishu bots preserve independent drafts and manage a second bot', async ({
  page,
}, testInfo) => {
  await backend(page)
  let bots = [
    { ...preferences.feishu, bot_id: 'default', name: '默认机器人', enabled: true },
    {
      ...preferences.feishu,
      bot_id: 'bot-two',
      name: '研发机器人',
      enabled: true,
      event_transport: 'websocket',
      app_id: 'cli_two',
      app_secret_configured: true,
    },
  ]
  const writes: { path: string; body: Record<string, unknown> }[] = []
  const result = () => ({ ...preferences, feishu: bots[0], feishu_bots: bots })
  await page.route('**/api/settings', (route) => route.fulfill({ json: result() }))
  await page.route('**/api/settings/feishu/**', (route) => {
    const path = new URL(route.request().url()).pathname
    const method = route.request().method()
    const body = route.request().postData() ? route.request().postDataJSON() : {}
    writes.push({ path, body })
    if (path.endsWith('/pairing'))
      return route.fulfill({ json: { command: `绑定 ${path.split('/')[5]}` } })
    if (path.endsWith('/shared')) bots.forEach((bot) => Object.assign(bot, body))
    else if (method === 'POST')
      bots.push({ ...preferences.feishu, bot_id: 'bot-three', name: body.name, enabled: true })
    else {
      const id = path.split('/')[5]
      if (method === 'DELETE') bots = bots.filter((bot) => bot.bot_id !== id)
      else
        Object.assign(
          bots.find((bot) => bot.bot_id === id)!,
          body,
        )
    }
    return route.fulfill({ status: method === 'POST' ? 201 : 200, json: result() })
  })
  await login(page)
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await expect(page.getByRole('heading', { name: '飞书机器人', exact: true })).toBeVisible()
  await page.getByLabel('App ID', { exact: true }).fill('cli_unsaved')
  await page.getByRole('button', { name: '配置 研发机器人', exact: true }).click()
  await page.getByRole('button', { name: '生成绑定码', exact: true }).click()
  await expect(page.getByText('绑定 bot-two', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '配置 默认机器人', exact: true }).click()
  await page.waitForResponse((response) => response.url().endsWith('/api/settings'))
  await expect(page.getByLabel('App ID', { exact: true })).toHaveValue('cli_unsaved')
  await page.getByRole('button', { name: '添加机器人', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '添加飞书机器人', exact: true })
  await dialog.getByLabel('机器人名称', { exact: true }).fill('测试机器人')
  await dialog.getByRole('button', { name: '添加', exact: true }).click()
  await expect(dialog).toBeHidden()
  await expect(page.getByLabel('机器人名称', { exact: true })).toHaveValue('测试机器人')
  await page.getByLabel('机器人名称', { exact: true }).fill('自动化机器人')
  await page.getByRole('button', { name: '保存飞书配置', exact: true }).click()
  await expect(page.getByRole('button', { name: '配置 自动化机器人', exact: true })).toBeVisible()
  expect(writes.find((write) => write.path.endsWith('/bot-three'))?.body).not.toHaveProperty(
    'shortcut_catalogs',
  )
  await page.getByRole('button', { name: '停用 自动化机器人', exact: true }).click()
  await expect(page.getByRole('button', { name: '启用 自动化机器人', exact: true })).toBeVisible()
  await page.getByRole('button', { name: '启用 自动化机器人', exact: true }).click()
  await page.getByText('共用快捷命令', { exact: true }).click()
  await selectShortcutCategory(page)
  await page.getByLabel('快捷项 1 名称', { exact: true }).fill('共同命令')
  await page.getByRole('button', { name: '保存共用快捷命令', exact: true }).click()
  await expect(page.getByText('共用快捷命令已保存')).toBeVisible()
  expect(writes.find((write) => write.path.endsWith('/shared'))?.body).toMatchObject({
    shortcut_catalogs: { codex: { native: [{ label: '共同命令', instruction: '/compact' }] } },
  })
  await page.getByRole('button', { name: '机器人管理', exact: true }).click()
  await page.getByRole('button', { name: '删除 自动化机器人', exact: true }).click()
  await page.getByRole('button', { name: '确定', exact: true }).click()
  await expect(page.getByRole('button', { name: '配置 自动化机器人', exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '删除 默认机器人', exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: '配置 默认机器人', exact: true }).click()
  await expect(page.getByLabel('App ID', { exact: true })).toHaveValue('cli_unsaved')
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  expect(
    await page
      .locator('[id]')
      .evaluateAll(
        (elements) => new Set(elements.map((element) => element.id)).size === elements.length,
      ),
  ).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('feishu-bots-mobile.png'), fullPage: true })
})

test('webhook bot can generate a private-chat pairing command after credentials are saved', async ({
  page,
}) => {
  await backend(page, { notificationDraft: true })
  await login(page)
  await page.getByRole('button', { name: '渠道', exact: true }).click()
  await expect(page.getByRole('button', { name: '生成绑定码', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '生成绑定码', exact: true })).toBeDisabled()
  await page.getByLabel('App ID', { exact: true }).fill('cli_webhook')
  await page.getByRole('button', { name: '保存飞书配置', exact: true }).click()
  await page.getByRole('button', { name: '生成绑定码', exact: true }).click()
  await expect(page.getByText('绑定 0123456789AB', { exact: true })).toBeVisible()
})

test('TermLooper branding defaults to cyan, follows system on request, and saves a shared palette', async ({
  page,
}) => {
  const api = await backend(page)
  api.tasks.push({
    task_id: 'theme-layout-task',
    terminal_id: 'terminal-codex',
    agent: 'codex',
    instruction: '已完成的主题配色验收任务',
    status: 'COMPLETED',
    reserved: 0,
    created_at: '2026-11-13T18:00:00+08:00',
    duration_seconds: 60,
  })
  await page.emulateMedia({ colorScheme: 'dark' })
  await page.goto('/')
  const picker = page.getByRole('combobox', { name: '界面配色' })
  await expect(picker.locator('option')).toHaveText([
    '深空青',
    '跟随系统',
    '钛白',
    '终端绿',
    '电路蓝',
    '霓虹紫',
    '琥珀屏',
  ])
  await expect(picker).toHaveValue('termlooper')
  await expect(page).toHaveTitle('TermLooper · 本地控制台')
  const logo = page.getByRole('img', { name: 'TermLooper Logo' })
  await expect(logo).toBeVisible()
  await expect(logo).toHaveJSProperty(
    'currentSrc',
    new URL('/assets/termlooper-logo.svg', page.url()).href,
  )
  await expect(logo).toHaveCSS('filter', 'brightness(0) invert(1)')
  await expect(page.locator('link[rel="icon"]')).toHaveAttribute('href', '/favicon.svg')
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'termlooper')
  await picker.selectOption('system')
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
  await page.emulateMedia({ colorScheme: 'light' })
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light')
  await expect(logo).toHaveCSS('filter', 'none')
  await page.getByLabel('访问令牌').fill('browser-test-token')
  await page.getByRole('button', { name: '进入控制台' }).click()
  await expect(page.getByRole('heading', { name: '工作台总览' })).toBeVisible()
  await page.setViewportSize({ width: 900, height: 1000 })
  await expect(logo).toHaveJSProperty(
    'currentSrc',
    new URL('/assets/termlooper-symbol.svg', page.url()).href,
  )
  await page.setViewportSize({ width: 1440, height: 1000 })
  await page.getByRole('combobox', { name: '界面配色' }).selectOption('blue')
  await expect(page.getByRole('combobox', { name: '界面配色' })).toBeEnabled()
  await page.evaluate(() => localStorage.removeItem('terminal-agent-theme'))
  await page.reload()
  await expect(page.getByRole('combobox', { name: '界面配色' })).toHaveValue('blue')
  for (const theme of ['termlooper', 'blue', 'purple', 'sand', 'dark', 'light']) {
    await page.getByRole('combobox', { name: '界面配色' }).selectOption(theme)
    await expect(page.locator('html')).toHaveAttribute('data-theme', theme)
    const colors = await page.evaluate(() => ({
      text: getComputedStyle(document.body).color,
      background: getComputedStyle(document.documentElement).backgroundColor,
      panel: getComputedStyle(document.querySelector('.topbar')!).backgroundColor,
    }))
    const contrast = await page.locator('.page-actions .el-button--primary').evaluate((button) => {
      const color = getComputedStyle(button)
      function luminance(value: string) {
        const values = value
          .match(/[\d.]+/g)!
          .slice(0, 3)
          .map(Number)
          .map((c) => {
            c /= 255
            return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4
          })
        return values[0] * 0.2126 + values[1] * 0.7152 + values[2] * 0.0722
      }
      const a = luminance(color.color),
        b = luminance(color.backgroundColor)
      return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05)
    })
    expect(contrast).toBeGreaterThanOrEqual(4.5)
    const success = await page.locator('.live-connection .live-dot').evaluate((node) =>
      getComputedStyle(node)
        .backgroundColor.match(/[\d.]+/g)!
        .slice(0, 3)
        .map(Number),
    )
    expect(success[1]).toBeGreaterThan(success[0])
    expect(success[1]).toBeGreaterThan(success[2])
    await page.screenshot({ path: test.info().outputPath(`theme-${theme}.png`) })
    expect(colors.text).not.toBe(colors.background)
    expect(colors.panel).not.toBe('rgba(0, 0, 0, 0)')
  }
  await page.setViewportSize({ width: 390, height: 844 })
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth))
    .toBeLessThanOrEqual(390)
  await page.getByRole('combobox', { name: '界面配色' }).selectOption('system')
  await page.emulateMedia({ colorScheme: 'dark' })
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
})

test('failed shared appearance save restores the previously selected theme', async ({ page }) => {
  await backend(page)
  await page.goto('/')
  await page.getByLabel('访问令牌').fill('browser-test-token')
  await page.getByRole('button', { name: '进入控制台' }).click()
  await expect(page.getByRole('heading', { name: '工作台总览' })).toBeVisible()
  await page.route('**/api/appearance', (route) =>
    route.request().method() === 'PATCH'
      ? route.fulfill({ status: 500, json: { detail: 'save failed' } })
      : route.fulfill({ json: { theme: 'termlooper' } }),
  )
  await page.getByRole('combobox', { name: '界面配色' }).selectOption('purple')
  await expect(page.getByText('配色保存失败，请检查服务连接后重试')).toBeVisible()
  await expect(page.getByRole('combobox', { name: '界面配色' })).toHaveValue('termlooper')
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'termlooper')
})

test('theme remains usable without local storage and on narrow screens', async ({ page }) => {
  await page.addInitScript(() => {
    Storage.prototype.getItem = () => {
      throw new Error('storage denied')
    }
    Storage.prototype.setItem = () => {
      throw new Error('storage denied')
    }
  })
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/')
  await page.getByRole('combobox', { name: '界面配色' }).selectOption('dark')
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
})

test('autonomous plan shows dependencies and command evidence', async ({ page }) => {
  const state = await backend(page)
  state.projects.push({ project_id: 'verify', name: '验收项目', directory: 'C:/verify' })
  await page.route('**/api/projects/verify/roadmap', (route) =>
    route.fulfill({ json: { exists: false, steps: [] } }),
  )
  await page.route('**/api/projects/verify/autonomous-runs', (route) =>
    route.fulfill({
      json: [
        {
          run_id: 'run-review',
          agent: 'claude',
          status: 'FAILED',
          dependencies: [{ run_id: 'run-impl', status: 'COMPLETED' }],
          steps: [{ title: '检查接口', step_no: 0, status: 'RUNNING' }],
          attempts: [{ task_id: 'task-1', step_no: 0, verdict: 'FAIL', evidence: '#1 exit 5' }],
        },
      ],
    }),
  )
  await login(page)
  await page.getByRole('button', { name: '自动开发', exact: true }).click()
  await page.locator('.autonomous-form .el-select').first().click()
  await page.getByRole('option', { name: '验收项目' }).click()
  const report = page.locator('.autonomous-run-card')
  await expect(report).toContainText('run-impl')
  await report.locator('summary').click()
  await expect(report.getByText('#1 exit 5')).toBeVisible()
  const delivery = '**/api/autonomous-runs/run-review/delivery'
  await page.route(delivery, (route) =>
    route.fulfill({
      json: {
        run_id: 'run-review',
        requirement: '导出用户订单',
        minimum_level: 5,
        status: 'FAILED',
        versions: [
          {
            step_no: 0,
            title: '检查接口',
            instruction: '验收订单接口',
            status: 'RUNNING',
            attempts: [
              {
                task_id: 'task-1',
                verdict: 'FAIL',
                minimum_level: 5,
                evidence: '审查退回',
                git: {
                  branch: 'feature',
                  base: 'abcd',
                  head: 'cdef',
                  files: ['orders.py'],
                  commits: ['cdef'],
                  file_count: 1,
                },
                checks: [{ number: 1, level: 4, exit_code: 0, seconds: 0.2 }],
                review: { verdict: 'FAIL', opinion: '缺少空订单用例', task_id: 'review-1' },
              },
            ],
          },
        ],
      },
    }),
  )
  await page.route(`${delivery}/task-1/diff`, (route) =>
    route.fulfill({ json: { text: '+new content' } }),
  )
  await report.getByRole('button', { name: '交付报告' }).click({ timeout: 4000 })
  const dialog = page.getByRole('dialog', { name: '版本交付报告' })
  await expect(dialog).toContainText('导出用户订单')
  await expect(dialog).toContainText('缺少空订单用例')
  await dialog.getByRole('button', { name: '查看差异' }).click()
  await expect(dialog).toContainText('+new content')
  const download = page.waitForEvent('download')
  await dialog.getByRole('button', { name: '导出 JSON' }).click()
  expect((await download).suggestedFilename()).toBe('run-review-delivery.json')
})

test('autonomous plan schedules roadmap and allows pause while waiting', async ({ page }) => {
  const state = await backend(page)
  state.projects.push({ project_id: 'night', name: '隔夜项目', directory: 'C:/night' })
  await page.route('**/api/terminals', (route) =>
    route.fulfill({ json: [{ ...terminal, project_id: 'night' }] }),
  )
  const path = '**/api/projects/night'
  const steps = [{ title: 'V1', instruction: '测试', step_no: 0, status: 'PENDING' }]
  await page.route(`${path}/roadmap`, (route) => route.fulfill({ json: { exists: true, steps } }))
  await page.route(`${path}/autonomous-runs`, (route) =>
    route.fulfill({
      json: [
        { run_id: 'night-run', agent: 'codex', status: 'WAITING_MANUAL', waiting_task: 1, steps },
      ],
    }),
  )
  let submitted: { scheduled_at: string; max_run_minutes: number } | undefined
  await page.route(`${path}/autonomous-runs/from-roadmap`, (route) => {
    submitted = route.request().postDataJSON()
    return route.fulfill({ json: {} })
  })
  await login(page)
  await page.getByRole('button', { name: '自动开发', exact: true }).click()
  await page.locator('.autonomous-form .el-select').first().click()
  await page.getByRole('option', { name: '隔夜项目' }).click()
  await expect(page.getByRole('button', { name: '暂停后续版本' })).toBeVisible()
  await page.getByLabel('定时启动').fill('2099-01-01T22:00')
  await page.getByLabel('派发时长').fill('480')
  await page.getByRole('button', { name: '定时导入计划' }).click()
  await expect.poll(() => submitted?.max_run_minutes).toBe(480)
  expect(submitted?.scheduled_at).toBe(
    await page.evaluate(() => new Date('2099-01-01T22:00').toISOString()),
  )
})

test('roadmap draft waits for editing and explicit confirmation', async ({ page }) => {
  const state = await backend(page)
  state.projects.push({ project_id: 'draft', name: '订单服务', directory: 'C:/orders' })
  await page.route('**/api/terminals', (route) =>
    route.fulfill({ json: [{ ...terminal, project_id: 'draft' }] }),
  )
  const path = '**/api/projects/draft'
  const plan = {
    plan_id: 'd1',
    agent: 'codex',
    terminal_id: terminal.terminal_id,
    project_id: 'draft',
    requirement: '导出订单',
  }
  const step = { scope: '实现导出', risk: '中', acceptance: '格式正确', tests: '空文件' }
  const draft = {
    ...plan,
    status: 'AWAITING_CONFIRMATION',
    draft_steps: [
      { ...step, key: 'V1', title: '查询', requires: [] },
      { ...step, key: 'V2', title: '导出', requires: ['V1'] },
    ],
  }
  await page.route(`${path}/roadmap`, (route) =>
    route.fulfill({ json: { exists: false, steps: [] } }),
  )
  await page.route(`${path}/autonomous-runs`, (route) => route.fulfill({ json: [] }))
  let requested = ''
  await page.route(`${path}/roadmap/draft`, (route) => {
    if (route.request().method() === 'GET')
      return route.fulfill({ body: 'null', contentType: 'application/json' })
    requested = route.request().postDataJSON().requirement
    return route.fulfill({ json: { ...plan, status: 'DRAFTING' } })
  })
  await page.route('**/api/roadmap-plans/d1', (route) => route.fulfill({ json: draft }))
  let submitted: { steps: { title: string }[]; max_run_minutes: number } | undefined
  await page.route('**/api/roadmap-plans/d1/confirm', (route) => {
    submitted = route.request().postDataJSON()
    return route.fulfill({ json: { ...plan, status: 'RUNNING' } })
  })
  await login(page)
  await page.getByRole('button', { name: '自动开发', exact: true }).click()
  await page.locator('.autonomous-form .el-select').first().click()
  await page.getByRole('option', { name: '订单服务' }).click()
  await page.getByPlaceholder('描述要实现的需求').fill('导出订单', { timeout: 5000 })
  await page.getByRole('button', { name: '生成规划草案' }).click()
  const editor = page.locator('.draft-editor')
  await expect(editor).toBeVisible()
  expect(requested).toBe('导出订单')
  const confirm = editor.getByRole('button', { name: '确认并启动' })
  await editor.getByRole('button', { name: '下移' }).first().click()
  await expect(confirm).toBeDisabled()
  await editor.getByRole('button', { name: '上移' }).last().click()
  await editor.getByRole('button', { name: '插入版本' }).first().click()
  await expect(editor.getByPlaceholder('版本标题')).toHaveCount(3)
  await editor.getByRole('button', { name: '删除' }).nth(1).click()
  await editor.getByPlaceholder('版本标题').first().fill('按客户查询')
  await page.getByLabel('派发时长').fill('60')
  expect(submitted).toBeUndefined()
  await confirm.click()
  await expect.poll(() => submitted?.steps[0]?.title).toBe('按客户查询')
  expect(submitted?.max_run_minutes).toBe(60)
  await expect(editor).toHaveCount(0)
})

test('role template can be created and applied without changing the agent', async ({ page }) => {
  await backend(page, { terminalDraft: true })
  await page.route('**/api/agent-roles', (route) => {
    if (route.request().method() === 'GET') return route.fulfill({ json: [] })
    return route.fulfill({
      json: {
        ...route.request().postDataJSON(),
        role_id: 'role-123456abcdef',
        revision: 1,
        prefix: '【角色：测试工程师】\n范围：tests',
      },
    })
  })
  await login(page)
  await page.getByRole('button', { name: '发送任务', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '新建任务', exact: true })
  await dialog.getByRole('button', { name: '选择角色' }).click({ timeout: 3000 })
  const roles = page.getByRole('dialog', { name: 'Agent 角色模板' })
  await roles.getByRole('button', { name: '新增角色' }).click()
  await roles.getByLabel('角色名称').fill('测试工程师')
  await roles.getByLabel('工作范围').fill('tests')
  await roles.getByLabel('角色职责').fill('编写回归测试')
  await roles.getByLabel('提示词').fill('先确认复现条件')
  await roles.getByRole('button', { name: '保存并使用' }).click()
  await expect(dialog).toContainText('范围：tests')
  await dialog.getByLabel('任务内容').fill('覆盖注册流程')
  const submitted = page.waitForRequest(
    (r) => r.url().endsWith('/api/tasks') && r.method() === 'POST',
  )
  await dialog.getByRole('button', { name: '提交任务' }).click()
  expect((await submitted).postDataJSON()).toMatchObject({
    agent: 'codex',
    instruction: '覆盖注册流程',
    role: { role_id: 'role-123456abcdef', revision: 1 },
  })
})

test('plan graph selects upstream delivery and submits a guarded downstream', async ({ page }) => {
  const state = await backend(page)
  state.projects.push({ project_id: 'dag', name: '协作项目', directory: 'C:/work' })
  await page.route('**/api/terminals', (route) =>
    route.fulfill({ json: [{ ...terminal, project_id: 'dag' }] }),
  )
  const runs = ['接口', '后端', '前端', '集成'].map((title, i) => ({
    run_id: `run-${i}`,
    agent: 'codex',
    status: 'COMPLETED',
    steps: [{ title, step_no: 0, status: 'COMPLETED', instruction: '验证' }],
    dependencies: (i === 0 ? [] : i === 3 ? [1, 2] : [0]).map((n) => ({
      run_id: `run-${n}`,
      status: 'COMPLETED',
      branch: `work/${n}`,
      head: 'a'.repeat(40),
      verdict: 'PASS',
    })),
  }))
  let submitted: unknown
  await page.route('**/api/projects/dag/autonomous-runs', (route) => {
    if (route.request().method() === 'POST') submitted = route.request().postDataJSON()
    return route.fulfill({ json: runs })
  })
  await login(page)
  await page.getByRole('button', { name: '自动开发', exact: true }).click()
  await page.locator('.autonomous-form .el-select').first().click()
  await page.getByRole('option', { name: '协作项目' }).click()
  const graph = page.getByRole('region', { name: '计划依赖图' })
  await graph.getByRole('button', { name: /接口/ }).click({ timeout: 3500 })
  await expect(graph).toContainText('下游 3')
  await graph.getByRole('button', { name: /集成/ }).click()
  await expect(graph).toContainText('上游 3')
  await expect(graph).toContainText('work/1')
  await graph.getByRole('button', { name: '设为前置' }).click()
  await page.getByText('全部前置验收通过', { exact: true }).first().click()
  await page.getByRole('option', { name: '工作区已包含前置提交' }).click()
  const steps = page.locator('.autonomous-step-editor')
  await steps.last().getByText('删除').click()
  await steps.locator('input').fill('回归')
  await steps.locator('textarea').fill('验证所有接口')
  await page.getByRole('button', { name: '启动手动计划', exact: true }).click()
  await expect
    .poll(() => submitted)
    .toMatchObject({ depends_on: ['run-3'], dependency_gate: 'included' })
})

test('fleet placement requires explicit scope and pins recommended terminal', async ({ page }) => {
  await backend(page, { fleet: true })
  const machine = {
    machine_id: 'second',
    name: '开发机 B',
    local: false,
    online: true,
    projects: [{ project_id: 'orders', name: '订单' }],
    terminals: [
      { project_id: 'orders', terminal_id: 't1', agent: 'codex', ready: true, name: '终端 B' },
    ],
  }
  let submission: unknown
  await page.route('**/api/fleet/**', (route) => {
    const url = new URL(route.request().url()).pathname
    if (url.endsWith('/machines')) return route.fulfill({ json: [machine] })
    if (url.endsWith('/recommendations')) {
      expect(route.request().postDataJSON().projects).toEqual([
        { machine_id: 'second', project_id: 'orders', priority: 10 },
      ])
      return route.fulfill({
        json: [
          {
            ...machine.terminals[0],
            machine_id: 'second',
            machine_name: machine.name,
            project_name: '订单',
            target_stamp: 'a'.repeat(64),
            active: 0,
            cpu: 32,
            memory: 18,
          },
        ],
      })
    }
    if (route.request().method() === 'POST') {
      submission = route.request().postDataJSON()
      return route.fulfill({ status: 409, json: { detail: '推荐目标已变化' } })
    }
    return route.fulfill({ json: { tasks: [], total: 0 } })
  })
  await login(page)
  await page.getByRole('button', { name: '多机管理' }).click()
  await page.getByText('智能匹配空闲终端').click({ timeout: 3500 })
  const match = page.getByRole('button', { name: '匹配终端' })
  await expect(match).toBeDisabled()
  await page.getByText('开发机 B · 订单').click()
  await match.click()
  await page.getByRole('button', { name: /采用推荐/ }).click()
  await page.getByRole('textbox', { name: '任务内容' }).fill('检查订单')
  await page.getByRole('button', { name: '提交任务' }).click()
  await expect
    .poll(() => submission)
    .toMatchObject({ terminal_id: 't1', target_stamp: 'a'.repeat(64) })
  await expect(page.getByText('推荐目标已变化')).toBeVisible()
})

test('integration preview waits for separate explicit approval', async ({ page }) => {
  const state = await backend(page)
  state.projects.push({ project_id: 'team', name: '联调', directory: 'C:/work' })
  const root = '**/api/projects/team'
  const runs = ['服务', '页面'].map((title, i) => ({
    run_id: `run-${i}`,
    minimum_level: 2,
    status: 'COMPLETED',
    agent: 'codex',
    steps: [{ title, step_no: 0, status: 'COMPLETED' }],
  }))
  const plan = {
    sources: runs.map((r, i) => ({
      run_id: r.run_id,
      branch: `feature/${i}`,
      head: 'a'.repeat(40),
      minimum_level: 2,
    })),
    target: 'master',
    target_sha: 'b'.repeat(40),
    token: 'c'.repeat(64),
    overlap: ['shared.ts'],
    overlap_count: 1,
    check_count: 1,
  }
  let prepared = false,
    confirmed = false
  const batch = {
    ...plan,
    request_id: 'test',
    status: 'ready',
    result_sha: 'd'.repeat(40),
    detail: 'tests: exit 0',
  }
  await page.route(`${root}/autonomous-runs`, (r) => r.fulfill({ json: runs }))
  await page.route(`${root}/integrations/preview`, (r) => r.fulfill({ json: plan }))
  await page.route(`${root}/integrations`, (r) => {
    if (r.request().method() === 'GET') return r.fulfill({ json: [] })
    expect(r.request().postDataJSON().token).toBe(plan.token)
    prepared = true
    return r.fulfill({ json: batch })
  })
  await page.route(`${root}/integrations/test/confirm`, (r) => {
    expect(r.request().postDataJSON()).toEqual({
      target_sha: plan.target_sha,
      result_sha: batch.result_sha,
    })
    confirmed = true
    return r.fulfill({ json: { ...batch, status: 'merged' } })
  })
  await login(page)
  await page.getByRole('button', { name: '自动开发', exact: true }).click()
  await page.locator('.autonomous-form .el-select').first().click()
  await page.getByRole('option', { name: '联调' }).click()
  await page.getByRole('button', { name: '多分支集成' }).click({ timeout: 4000 })
  const dialog = page.getByRole('dialog', { name: '多分支集成' })
  await dialog.getByRole('checkbox').first().check()
  await dialog.getByRole('checkbox').last().check()
  await dialog.getByRole('button', { name: '预览集成' }).click()
  await expect(dialog).toContainText('shared.ts')
  expect(prepared).toBe(false)
  await dialog.getByRole('button', { name: '试合并并检查' }).click()
  await expect(dialog).toContainText('tests: exit 0')
  await dialog.getByRole('button', { name: '确认合入' }).click()
  expect(confirmed).toBe(false)
  await page.getByRole('button', { name: '更新主分支' }).click()
  await expect(dialog).toContainText('已合入')
  expect(confirmed).toBe(true)
})

test('first run binds the test task to the opened project and agent', async ({ page }) => {
  const api = await backend(page)
  await login(page)
  const guide = page.getByRole('region', { name: '首次使用引导' })
  await expect(guide).toContainText('Windows Terminal 已就绪')
  await guide.getByRole('button', { name: '添加开发项目' }).click()
  const dialog = page.getByRole('dialog', { name: '新建项目' })
  await dialog.getByLabel('项目名称').fill('引导项目')
  await dialog.getByLabel('项目目录').fill('D:\\work\\example')
  await dialog.getByRole('button', { name: '保存项目' }).click()
  await guide.getByRole('button', { name: '启动 Codex' }).click()
  await expect.poll(() => api.launches.length).toBe(1)
  expect(api.launches[0].agent).toBe('codex')
  const send = guide.getByRole('button', { name: '发送测试任务' })
  await expect(send).toBeDisabled()
  api.changeAgent('claude')
  api.completeLaunch()
  await expect(guide).toContainText('终端 1', { timeout: 12000 })
  await expect(send).toBeDisabled()
  api.changeAgent('codex')
  await expect(send).toBeEnabled({ timeout: 12000 })
  await send.click()
  await expect.poll(() => api.tasks.length).toBe(1)
  expect(api.tasks[0].terminal_id).toBe('terminal-codex')
  await expect(guide.getByRole('button', { name: '查看测试结果' })).toBeVisible()
})

test('workbench links a paused run and a ready merge to their project', async ({ page }) => {
  const api = await backend(page)
  api.projects.push(
    { project_id: 'p1', name: '甲', directory: 'D:/one' },
    { project_id: 'p2', name: '乙', directory: 'D:/two' },
  )
  await page.route('**/api/workbench', (route) =>
    route.fulfill({
      json: {
        runs: [
          { run_id: 'r', project_id: 'p2', agent: 'codex', status: 'PAUSED', done: 1, total: 3 },
        ],
        merges: [{ id: 'm', project_id: 'p2', status: 'ready', title: '合入功能' }],
        machines: [],
        remote: [],
      },
    }),
  )
  await login(page)
  const board = page.getByRole('region', { name: '项目与待办' })
  await expect(board).toContainText('1 / 3')
  await board.getByRole('button', { name: /计划暂停/ }).click()
  await expect(page.locator('.el-select').first()).toContainText('乙')
  await page.getByRole('button', { name: '工作台总览' }).click()
  await board.getByRole('button', { name: /可验收/ }).click()
  await expect(page).toHaveURL(/mergeProject=p2&merge=m#terminals/)
})

test('installed desktop options preserve each other and report missing Terminal', async ({
  page,
}) => {
  await backend(page)
  const desktop = {
    installed: true,
    terminal: false,
    startup: false,
    updates: false,
    version: '0.5.4',
    update: 'v0.5.5',
  }
  await page.route('**/api/settings', (route) =>
    route.fulfill({ json: { ...preferences, desktop } }),
  )
  await page.route('**/api/settings/desktop', (route) => {
    expect(route.request().method()).toBe('PATCH')
    Object.assign(desktop, route.request().postDataJSON())
    return route.fulfill({ json: desktop })
  })
  await login(page)
  await expect(page.getByRole('region', { name: '首次使用引导' })).toContainText('启用 wt.exe')
  await page.getByRole('button', { name: '设置', exact: true }).click()
  const switches = page.locator('.desktop-preferences .el-switch')
  await switches.first().click()
  await expect(switches.first()).toHaveClass(/is-checked/)
  await switches.last().click()
  await expect(page.getByText(/新版本 v0.5.5/)).toBeVisible()
  expect(desktop).toMatchObject({ startup: true, updates: true })
})

test('team member login only requests scoped data and pins knowledge', async ({ page }) => {
  const paths: string[] = []
  let sent
  await page.route('**/api/**', async (route) => {
    const path = new URL(route.request().url()).pathname
    paths.push(path)
    if (path === '/api/team/me')
      return route.fulfill({
        json: {
          name: 'Lin',
          role: 'developer',
          project_id: 'demo',
          project_name: '成员项目',
          terminal_id: 'term1',
          agent: 'codex',
        },
      })
    if (path === '/api/team/knowledge')
      return route.fulfill({
        json: [
          {
            note_id: 'note1',
            revision: 3,
            title: '检查约定',
            content: 'run tests',
            source: 'README',
          },
        ],
      })
    if (path === '/api/team/metrics')
      return route.fulfill({ json: { completion_rate: 0.75, independent_rate: null } })
    if (path === '/api/team/tasks' && route.request().method() === 'POST') {
      sent = route.request().postDataJSON()
      return route.fulfill({ json: { task_id: 'job1' } })
    }
    return route.fulfill({ json: [] })
  })
  await page.goto('/')
  await page.getByLabel('访问令牌').fill('tlm_test')
  await page.getByRole('button', { name: '进入控制台' }).click()
  await expect(page.getByRole('heading', { name: '成员项目' })).toBeVisible({ timeout: 4000 })
  await expect(page.getByText('75%')).toBeVisible()
  await page.getByRole('button', { name: '附加到任务' }).click()
  await page.getByPlaceholder('单行任务正文').fill('run')
  await page.getByRole('button', { name: '派发任务' }).click()
  await expect
    .poll(() => sent)
    .toEqual({ instruction: 'run', knowledge: { note_id: 'note1', revision: 3 } })
  expect(paths.filter((p) => !p.startsWith('/api/team/') && p != '/api/appearance')).toEqual([])
  await page.setViewportSize({ width: 390, height: 800 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
  await page.getByRole('button', { name: '退出登录' }).click()
  await expect(page.getByLabel('访问令牌')).toBeVisible()
})

test('team admin grants observer access and sees one-time token', async ({ page }) => {
  const state = await backend(page)
  state.projects.push({ project_id: 'demo', name: 'Demo', directory: 'C:/demo' })
  let body
  await page.route('**/api/team/**', (route) => {
    if (route.request().method() === 'POST') {
      body = route.request().postDataJSON()
      return route.fulfill({ json: { token: 'tlm_once' } })
    }
    return route.fulfill({ json: [] })
  })
  await login(page)
  await page.getByRole('button', { name: '团队协作' }).click({ timeout: 3000 })
  await page.getByPlaceholder('成员名称').fill('Ada')
  await page.getByRole('button', { name: '生成令牌' }).click()
  await expect(page.getByText('tlm_once')).toBeVisible()
  expect(body).toMatchObject({ project_id: 'demo', role: 'observer', name: 'Ada' })
  await page.getByRole('button', { name: '已保存' }).click()
  await expect(page.getByText('tlm_once')).toHaveCount(0)
})
