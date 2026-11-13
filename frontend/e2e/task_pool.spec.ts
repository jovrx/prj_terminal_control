import { expect, test, type Page } from '@playwright/test'

async function poolBackend(page: Page, project = false) {
  const terminal = {
    terminal_id: 'terminal-1',
    hwnd: 1,
    pid: 2,
    title: 'Codex',
    process_name: 'WindowsTerminal.exe',
    visible: 1,
    present: 1,
    agent: 'codex',
    screen_state: 'ready',
    confidence: 1,
    reason: 'ready',
    updated_at: new Date().toISOString(),
    last_seen: new Date().toISOString(),
    current_task_id: null,
    project_id: project ? 'project-1' : null,
    display_name: '终端 1',
  }
  const pool: Record<string, any>[] = []
  const tasks: Record<string, any>[] = []
  const submissions: Record<string, any>[] = []
  let conflict = false
  const projects = [
    { project_id: 'project-1', name: '项目 A', directory: 'C:/alpha' },
    { project_id: 'project-2', name: '项目 B', directory: 'C:/beta' },
  ]
  await page.route('**/api/**', async (route) => {
    if (route.request().headers().authorization !== 'Bearer browser-test-token')
      return route.fulfill({ status: 401, json: { detail: 'unauthorized' } })
    const path = new URL(route.request().url()).pathname
    if (path === '/api/terminals') return route.fulfill({ json: [terminal] })
    if (path === '/api/tasks' && route.request().method() === 'POST') {
      const body = route.request().postDataJSON()
      submissions.push(body)
      if (conflict)
        return route.fulfill({ status: 409, json: { detail: '终端占用，请刷新后重试' } })
      const item = pool.find((item) => item.pool_id === body.pool_id)
      const task = {
        ...body,
        source: item ? 'task_pool' : 'manual',
        pool_title: item?.title,
        pool_project_name: item?.project_name,
        pool_snapshot: item ? { ...item } : null,
        status: 'RECEIVED',
        reserved: 1,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        summary: '',
        result_summary: '',
        error: '',
        sent_at: null,
        started_at: null,
        completed_at: null,
        duration_seconds: null,
        time_basis: null,
        screenshot_status: 'not_captured',
        screenshot_at: null,
        screenshot_error: '',
      }
      tasks.push(task)
      if (item) pool.splice(pool.indexOf(item), 1)
      return route.fulfill({ status: 201, json: task })
    }
    if (path === '/api/tasks') return route.fulfill({ json: tasks })
    if (path.endsWith('/history'))
      return route.fulfill({
        json: [
          {
            id: 1,
            task_id: tasks[0]?.task_id,
            status: 'RECEIVED',
            at: new Date().toISOString(),
            reason: 'task accepted',
          },
        ],
      })
    if (path.startsWith('/api/tasks/')) return route.fulfill({ json: tasks[0] })
    if (path === '/api/logs') return route.fulfill({ json: [] })
    if (path === '/api/projects') return route.fulfill({ json: projects })
    if (path === '/api/terminal-launches') return route.fulfill({ json: [] })
    if (path === '/api/status')
      return route.fulfill({
        json: {
          last_tick_at: new Date().toISOString(),
          last_error: '',
          notifications_configured: false,
          notifications: { pending: 0, retrying: null },
        },
      })
    if (path === '/api/settings')
      return route.fulfill({
        json: {
          editable: {
            poll_seconds: 2,
            stable_samples: 2,
            uia_timeout_seconds: 5,
            timeout_seconds: 1800,
            startup_seconds: 30,
            unknown_seconds: 30,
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
            allowed_users: [],
            allowed_chats: [],
            shortcut_catalogs: { codex: {}, claude: {} },
          },
        },
      })
    if (path === '/api/task-pool') {
      if (route.request().method() === 'POST') {
        const body = route.request().postDataJSON()
        const item = {
          ...body,
          pool_id: `pool-${pool.length + 1}`,
          project_name: projects.find((p) => p.project_id === body.project_id)?.name || '未分组',
          created_at: new Date().toISOString(),
          updated_at: new Date().toISOString(),
        }
        pool.push(item)
        return route.fulfill({ status: 201, json: item })
      }
      return route.fulfill({ json: pool })
    }
    if (path.startsWith('/api/task-pool/')) {
      const item = pool.find((item) => item.pool_id === path.split('/')[3])!
      if (route.request().method() === 'DELETE') {
        pool.splice(pool.indexOf(item), 1)
        return route.fulfill({ json: { deleted: true } })
      }
      Object.assign(item, route.request().postDataJSON())
      item.project_name = projects.find((p) => p.project_id === item.project_id)?.name || '未分组'
      return route.fulfill({ json: item })
    }
    return route.fulfill({ status: 404, json: { detail: 'not found' } })
  })
  return {
    pool,
    tasks,
    submissions,
    setConflict: (value: boolean) => {
      conflict = value
    },
  }
}

async function login(page: Page) {
  await page.goto('/')
  await page.getByLabel('访问令牌').fill('browser-test-token')
  await page.getByRole('button', { name: '进入控制台' }).click()
}

test('task pool creates, edits, consumes editable body and keeps task history at 390px', async ({
  page,
}) => {
  const api = await poolBackend(page)
  await login(page)
  await page.getByRole('button', { name: '任务池', exact: true }).click()
  await page.getByRole('button', { name: '新增模板', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '新增任务池模板', exact: true })
  await dialog.getByLabel('模板标题').fill('测试模板')
  await dialog.getByLabel('任务正文').fill('原始正文')
  await dialog.getByRole('button', { name: '保存模板', exact: true }).click()
  await expect(page.getByText('测试模板', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '新建任务', exact: true }).click()
  const taskDialog = page.getByRole('dialog', { name: '新建任务', exact: true })
  await expect(taskDialog.getByText('未分组 · 测试模板', { exact: true })).toBeVisible()
  await expect(taskDialog.getByLabel('任务内容')).toHaveValue('原始正文')
  await taskDialog.getByLabel('任务内容').fill('修改后的正文')
  await taskDialog.getByRole('button', { name: '提交任务', exact: true }).click()
  await expect(page.getByRole('dialog', { name: '任务详情' })).toBeVisible()
  expect(api.submissions[0]).toMatchObject({ pool_id: 'pool-1', instruction: '修改后的正文' })
  expect(api.pool).toHaveLength(0)
  const drawer = page.getByRole('dialog', { name: '任务详情' })
  await expect(drawer.getByText('来源：任务池 · 测试模板 · 项目快照：未分组')).toBeVisible()
  await expect(drawer.locator('.instruction-text').first()).toHaveText('修改后的正文')
  await drawer.getByRole('tab', { name: /状态历史/ }).click()
  await expect(drawer.getByText('task accepted')).toBeVisible()
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
})

test('task pool project choices, cancel, conflict and manual input survive polling', async ({
  page,
}) => {
  const api = await poolBackend(page, true)
  api.pool.push(
    {
      pool_id: 'free',
      title: '通用任务',
      instruction: 'ungrouped',
      project_id: null,
      project_name: '未分组',
      created_at: '2026-01-01',
    },
    {
      pool_id: 'project',
      title: '项目任务',
      instruction: 'project body',
      project_id: 'project-1',
      project_name: '项目 A',
      created_at: '2026-01-02',
    },
    {
      pool_id: 'other',
      title: '其他任务',
      instruction: 'hidden',
      project_id: 'project-2',
      project_name: '项目 B',
      created_at: '2026-01-03',
    },
  )
  await login(page)
  await page.getByRole('button', { name: '新建任务', exact: true }).click()
  let dialog = page.getByRole('dialog', { name: '新建任务', exact: true })
  await expect(dialog.getByLabel('任务内容')).toHaveValue('project body')
  await dialog.locator('.el-select').last().click()
  await expect(page.getByRole('option', { name: '项目 B · 其他任务' })).toHaveCount(0)
  await page.getByRole('option', { name: '未分组 · 通用任务' }).click()
  await expect(dialog.getByLabel('任务内容')).toHaveValue('ungrouped')
  await dialog.getByRole('button', { name: '取消', exact: true }).click()
  expect(api.pool).toHaveLength(3)
  await page.getByRole('button', { name: '新建任务', exact: true }).click()
  dialog = page.getByRole('dialog', { name: '新建任务', exact: true })
  api.setConflict(true)
  await dialog.getByRole('button', { name: '提交任务' }).click()
  await expect(dialog.getByText('终端占用，请刷新后重试')).toBeVisible()
  expect(api.pool).toHaveLength(3)
  const firstId = api.submissions[0].task_id
  await dialog.locator('.el-select').last().click()
  await page.getByRole('option', { name: '手动输入任务', exact: true }).click()
  await dialog.getByLabel('任务内容').fill('手动草稿')
  // Polling must never silently reselect a pool item or replace an edited manual draft.
  await expect
    .poll(() => page.evaluate(() => document.querySelectorAll('.last-sync').length))
    .toBe(1)
  await page.waitForTimeout(3200)
  await expect(dialog.getByLabel('任务内容')).toHaveValue('手动草稿')
  api.setConflict(false)
  await dialog.getByRole('button', { name: '提交任务' }).click()
  await expect.poll(() => api.tasks.length).toBe(1)
  expect(api.submissions[1].task_id).toBe(firstId)
  expect(api.submissions[1]).not.toHaveProperty('pool_id')
  expect(api.pool).toHaveLength(3)
})

test('task pool management edit delete and 1000-character boundary', async ({ page }) => {
  const api = await poolBackend(page)
  api.pool.push({
    pool_id: 'edit',
    title: '待编辑模板',
    instruction: 'body',
    project_id: null,
    project_name: '未分组',
    created_at: '2026-01-01',
  })
  await login(page)
  await page.getByRole('button', { name: '任务池', exact: true }).click()
  await page.getByRole('button', { name: '编辑模板', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '编辑任务池模板' })
  await dialog.getByLabel('模板标题').fill('已修改模板')
  await dialog.getByLabel('任务正文').fill('中'.repeat(1001))
  await expect(dialog.getByLabel('任务正文')).toHaveValue('中'.repeat(1000))
  await dialog.getByRole('button', { name: '保存模板' }).click()
  await expect(page.getByRole('heading', { name: '已修改模板' })).toBeVisible()
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
  await page.getByRole('button', { name: '删除模板', exact: true }).click()
  await page.getByRole('button', { name: '删除', exact: true }).click()
  await expect(page.getByText('任务池还是空的')).toBeVisible()
  expect(api.pool).toHaveLength(0)
})
