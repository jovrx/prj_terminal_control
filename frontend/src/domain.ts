import type { Task, TaskStatus, Terminal } from './types'

export const stopped = new Set<TaskStatus>([
  'COMMAND_SENT',
  'COMPLETED',
  'FAILED',
  'TIMEOUT',
  'NEEDS_MANUAL_CHECK',
  'CANCELLED',
])
export const attention = new Set<TaskStatus>([
  'WAITING_APPROVAL',
  'NEEDS_MANUAL_CHECK',
  'FAILED',
  'TIMEOUT',
])
export const statusNames: Record<TaskStatus, string> = {
  RECEIVED: '已接收',
  QUEUED: '排队中',
  LOCATING: '定位窗口',
  STARTING_AGENT: '启动 Agent',
  READY: '准备就绪',
  SENDING: '正在发送',
  RUNNING: '执行中',
  WAITING_APPROVAL: '等待审批',
  WAITING_RECOVERY: '等待自动恢复',
  RECOVERING: '正在验证恢复',
  COMPLETED: '已完成',
  COMMAND_SENT: '命令已发送',
  FAILED: '执行失败',
  TIMEOUT: '已超时',
  NEEDS_MANUAL_CHECK: '待人工检查',
  CANCELLED: '已取消',
}
export function statusTone(status: TaskStatus): string {
  if (status === 'COMPLETED') return 'green'
  if (['FAILED', 'TIMEOUT'].includes(status)) return 'red'
  if (['WAITING_APPROVAL', 'NEEDS_MANUAL_CHECK', 'WAITING_RECOVERY', 'RECOVERING'].includes(status))
    return 'amber'
  if (status === 'CANCELLED') return 'neutral'
  return 'blue'
}
export const agentNames = {
  codex: 'Codex',
  claude: 'Claude Code',
  deepseek: 'DeepSeek Harness',
  shell: 'Shell',
  unknown: '未知 Agent',
}
export const taskAgents = ['codex', 'claude', 'deepseek'] as const
export function isTaskAgent(agent: Terminal['agent'] | undefined): agent is Task['agent'] {
  return taskAgents.some((supported) => supported === agent)
}
export function terminalState(terminal: Terminal, tasks: Task[], minimumConfidence = 0.9) {
  if (terminal.current_task_id) {
    const task = tasks.find((t) => t.task_id === terminal.current_task_id)
    if (task)
      return {
        name: stopped.has(task.status) ? '预留待释放' : statusNames[task.status],
        tone: stopped.has(task.status) ? 'amber' : statusTone(task.status),
      }
    return { name: '窗口已占用', tone: 'blue' }
  }
  if (!freshObservation(terminal)) return { name: '采样已过期', tone: 'amber' }
  if (terminal.screen_state === 'approval') return { name: '等待人工确认', tone: 'amber' }
  if (terminal.screen_state === 'busy') return { name: '执行中', tone: 'blue' }
  if (terminal.screen_state === 'error') return { name: '异常', tone: 'red' }
  if (canSend(terminal, minimumConfidence))
    return { name: terminal.agent === 'shell' ? 'Shell 就绪' : '空闲就绪', tone: 'green' }
  return { name: '无法可靠识别', tone: 'amber' }
}
export function freshObservation(terminal: Terminal): boolean {
  const age = Date.now() - Date.parse(terminal.updated_at)
  return Number.isFinite(age) && age >= -5000 && age < 45000
}
export function terminalReason(reason: string): string {
  const tabs = reason.match(/^multiple terminal tabs detected: (\d+)$/)
  if (tabs) return `检测到 ${tabs[1]} 个标签页，请将目标标签页移到独立窗口。`
  const panes = reason.match(/^multiple terminal panes detected: (\d+)$/)
  if (panes) return `检测到 ${panes[1]} 个分屏，请使用只有一个窗格的独立窗口。`
  const timeout = reason.match(/^UIA capture timed out after ([\d.]+)s$/)
  if (timeout) return `窗口读取超时（${timeout[1]} 秒），请稍后重试；持续超时可增加采集超时配置。`
  const reasons: Record<string, string> = {
    'UIA terminal text unavailable':
      '无法读取终端内容，请保持窗口可见，并确认服务与终端的运行权限一致。',
    'UIA probe failed': '窗口采集失败，请保持终端窗口可见后重试。',
    'terminal tab count unavailable': '无法确认标签页数量，请保持目标窗口可见后重试。',
    'terminal pane count unavailable': '未找到可读取的终端窗格，请检查目标窗口。',
    'terminal input overlay visible': '终端中有搜索框、菜单或对话框，请先关闭这些浮层。',
    'no readable terminal text': '终端没有可读取的文字，请确认窗口中已启动 Shell 或 Agent。',
    'agent identity not established from UIA':
      '未识别到 Agent 身份，请让 CLI 的输入区和状态栏保持可见。',
    'no current interactive state recognized':
      '已识别 Agent，但尚未确认输入区空闲，请等待执行结束并清空未发送文字。',
    'Codex input is not empty or cursor unavailable':
      'Codex 输入区已有文字或无法确认光标，请清空未发送内容并取消文本选择。',
    'verified agent input draft': '发送前会清空终端中未发送的文字。',
    'approval/login interaction visible': 'Agent 正等待授权或登录，请到实际终端处理后再试。',
    'current error marker': '终端出现错误，请到实际窗口检查。',
  }
  return reasons[reason] || '请检查窗口中 Agent 的状态。识别明确后才能发送任务。'
}
export function canSend(terminal: Terminal, minimumConfidence = 0.9): boolean {
  return (
    !!terminal.present &&
    !!terminal.visible &&
    !terminal.current_task_id &&
    freshObservation(terminal) &&
    terminal.confidence >= minimumConfidence &&
    (terminal.screen_state === 'ready' || terminal.reason === 'verified agent input draft') &&
    terminal.agent !== 'unknown'
  )
}
export function formatTime(value: string | null | undefined): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return '—'
  return new Intl.DateTimeFormat('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  }).format(date)
}
export function elapsed(task: Task): string {
  const seconds =
    task.duration_seconds ??
    (task.sent_at ? Math.max(0, (Date.now() - Date.parse(task.sent_at)) / 1000) : null)
  if (seconds == null) return '—'
  if (seconds < 60) return `${Math.floor(seconds)} 秒`
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分 ${Math.floor(seconds % 60)} 秒`
  return `${Math.floor(seconds / 3600)} 小时 ${Math.floor(seconds / 60) % 60} 分`
}
export function message(error: unknown): string {
  return error instanceof Error ? error.message : '操作未完成，请重试'
}
