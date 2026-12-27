export type TaskAgent = 'codex' | 'claude' | 'deepseek'
export type Agent = TaskAgent | 'shell' | 'unknown'
export type TaskStatus =
  | 'RECEIVED'
  | 'QUEUED'
  | 'LOCATING'
  | 'STARTING_AGENT'
  | 'READY'
  | 'SENDING'
  | 'RUNNING'
  | 'WAITING_APPROVAL'
  | 'WAITING_RECOVERY'
  | 'RECOVERING'
  | 'COMPLETED'
  | 'COMMAND_SENT'
  | 'FAILED'
  | 'TIMEOUT'
  | 'NEEDS_MANUAL_CHECK'
  | 'CANCELLED'
export interface Terminal {
  terminal_id: string
  hwnd: number
  pid: number
  title: string
  process_name: string
  visible: number
  present: number
  agent: Agent
  screen_state: string
  confidence: number
  reason: string
  updated_at: string
  last_seen: string
  current_task_id: string | null
  project_id: string | null
  display_name: string | null
  machine_id: string | null
}
export interface Project {
  project_id: string
  name: string
  directory: string
  sort_order: number
  created_at: string
  updated_at: string
  machine_id: string | null
}
export interface ProjectSuggestion {
  terminal_id: string
  terminal_name: string
  project_id: string
  project_name: string
  directory: string
}
export interface ProjectSuggestionResult {
  checked: number
  unmatched: number
  unreadable: number
  suggestions: ProjectSuggestion[]
}
export interface InstalledAgent {
  agent: TaskAgent
  name: string
  installed: boolean
  executable: string | null
  command: string
}
export interface HookHistoryEvent {
  id: number
  event_id: string
  project_id: string
  terminal_id: string
  terminal_name: string
  task_id: string
  agent: 'codex' | 'claude'
  session_id: string
  event: 'started' | 'resumed' | 'waiting_approval' | 'completed' | 'failed' | 'interrupted'
  occurred_at: number
  received_at: number
}
export interface HookRegistration {
  registration_id: string
  project_id: string
  agent: 'codex' | 'claude'
  session_id: string
  process_id: number
  terminal_id: string | null
  status: 'pending' | 'active' | 'stale'
  reason: string
  created_at: string
  updated_at: string
}
export interface ProjectAgentStatus {
  project_id: string
  hook: { enabled: boolean; auto_registration?: boolean; config_path?: string; fallback: 'keyword' }
  counts: Record<
    | 'ready'
    | 'running'
    | 'waiting_approval'
    | 'waiting_recovery'
    | 'recovering'
    | 'completed'
    | 'failed'
    | 'unknown'
    | 'offline',
    number
  >
  terminals: Terminal[]
}
export interface TerminalLaunch {
  request_id: string
  project_id: string
  agent?: TaskAgent | null
  display_name: string
  status: 'pending' | 'opened' | 'unassociated' | 'failed'
  terminal_id: string | null
  created_at: string
  error: string
}
export interface Task {
  task_id: string
  terminal_id: string
  project_id?: string | null
  project_name?: string
  agent: TaskAgent
  instruction: string
  status: TaskStatus
  reserved: number
  created_at: string
  updated_at: string
  sent_at: string | null
  started_at: string | null
  completed_at: string | null
  duration_seconds: number | null
  time_basis: string | null
  timeout_seconds: number | null
  recovery_started_at?: number | null
  recovery_next_at?: number | null
  recovery_attempts?: number
  summary: string
  result_summary: string
  result_text?: {
    text: string
    source: 'terminal_diff' | 'legacy_summary'
    truncated: boolean | null
  } | null
  result_display?: {
    language: 'text' | 'json'
    formatted: string | null
    preview: string
  }
  completion_source?: 'hook' | 'keyword' | 'manual' | ''
  screenshot_status: 'not_captured' | 'captured' | 'failed' | 'pruned'
  screenshot_at: string | null
  screenshot_error: string
  error: string
  source: 'manual' | 'team' | 'task_pool' | 'autonomous' | 'roadmap'
  pool_id: string | null
  pool_title: string | null
  pool_project_id: string | null
  pool_project_name: string | null
  pool_snapshot?: { instruction: string; title: string; project_name: string; at: string } | null
}
export interface AutonomousStep {
  check_status?: string | null
  run_id: string
  step_no: number
  title: string
  instruction: string
  status: 'PENDING' | 'RUNNING' | 'COMPLETED'
  task_id: string | null
  result_summary: string
  updated_at: string
}
export interface AutonomousRun {
  minimum_level?: number | null
  run_id: string
  project_id: string
  terminal_id: string
  agent: TaskAgent
  status: 'RUNNING' | 'PAUSED' | 'WAITING_MANUAL' | 'FAILED' | 'COMPLETED' | 'CANCELLED'
  scheduled_at?: number | null
  dispatch_until?: number | null
  waiting_task?: number
  current_step: number
  last_error: string
  created_at: string
  updated_at: string
  steps: AutonomousStep[]
  attempts?: { task_id: string; step_no: number; verdict: string; evidence: string }[]
  dependency_gate?: 'pass' | 'commit' | 'included'
  dependencies?: {
    run_id: string
    status: AutonomousRun['status'] | 'MISSING'
    branch?: string
    head?: string
    verdict?: string
  }[]
}
export interface RoadmapStep {
  title: string
  instruction: string
  status: 'PENDING' | 'IN_PROGRESS' | 'COMPLETED' | 'SKIPPED'
}
export interface RoadmapSnapshot {
  path: string
  exists: boolean
  updated_at: string | null
  steps: RoadmapStep[]
}
export interface RoadmapPlan {
  plan_id: string
  project_id: string
  terminal_id: string
  agent: TaskAgent
  task_id: string
  version_count: number
  timeout_seconds: number | null
  status:
    'PLANNING' | 'RUNNING' | 'PAUSED' | 'WAITING_MANUAL' | 'FAILED' | 'COMPLETED' | 'CANCELLED'
  run_id: string | null
  last_error: string
  created_at: string
  updated_at: string
  task?: Task
  run?: AutonomousRun | null
}
export interface TaskPoolItem {
  pool_id: string
  title: string
  instruction: string
  project_id: string | null
  project_name: string
  created_at: string
  updated_at: string
}
export interface Machine {
  machine_id: string
  name: string
  endpoint: string
  role: 'gateway' | 'node'
  status: string
  last_seen: string
  created_at: string
  updated_at: string
}
export interface FleetProject {
  project_id: string
  name: string
}
export interface FleetTerminal {
  terminal_id: string
  project_id: string
  name: string
  agent: Agent
  ready: boolean
}
export interface FleetMachine {
  machine_id: string
  name: string
  online: boolean
  local: boolean
  last_seen: string | null
  can_stop: boolean
  projects: FleetProject[]
  terminals: FleetTerminal[]
}
export interface FleetTask {
  task_id: string
  machine_id: string
  machine_name: string
  project_name: string
  terminal_name: string
  instruction: string
  agent: TaskAgent
  status: TaskStatus | 'PENDING' | 'REJECTED'
  source: 'feishu' | 'web' | 'fleet_autonomous' | 'node'
  created_at: number
  started_at?: number | null
  completed_at?: number | null
}
export interface TaskTimeRange {
  start: number
  end: number
}
export interface FleetTaskDetail extends FleetTask {
  terminal_id: string
  result: string
  sent: number
  finished: number
  stopping: number
  has_screenshot: number
}
export interface History {
  id: number
  task_id: string
  status: TaskStatus
  at: string
  reason: string
}
export interface Audit {
  id: number
  at: string
  action: string
  detail: string
}
export interface RuntimeStatus {
  fleet_gateway?: boolean
  machine?: Machine
  machines?: Machine[]
  channels?: Partial<
    Record<import('./channelTypes').MessageChannelId, import('./channelTypes').MessageChannelStatus>
  >
  feishu_connection?: {
    state: string
    last_event: string
    paired_count?: number
    reply_failed?: boolean
  }
  feishu_connections?: (NonNullable<RuntimeStatus['feishu_connection']> & {
    bot_id: string
    name: string
    enabled: boolean
  })[]
  last_tick_at: string | null
  last_error: string
  notifications_configured: boolean
  notifications: { pending: number; retrying: number | null }
}
export interface EditableSettings {
  auto_recovery: boolean
  recovery_min_minutes: number
  recovery_max_minutes: number
  recovery_max_wait_hours: number
  poll_seconds: number
  stable_samples: number
  uia_timeout_seconds: number
  timeout_seconds: number
  startup_seconds: number
  unknown_seconds: number
  codex_command: string
  claude_command: string
  deepseek_command: string
  detector_rules: Record<string, string>
}
export type ShortcutAgent = 'codex' | 'claude'
export type ShortcutSource = 'native' | 'tasks' | 'git'
export type ShortcutCategory = 'favorites' | ShortcutSource
export interface Shortcut {
  id: string
  label: string
  instruction: string
}
export type ShortcutCatalogs = Record<
  ShortcutAgent,
  Record<ShortcutSource, Shortcut[]> & { favorites: string[]; category_order: ShortcutCategory[] }
>

export interface Preferences {
  desktop?: {
    terminal: boolean
    installed: boolean
    version?: string
    startup?: boolean
    updates?: boolean
    update?: string
  }
  appearance?: { theme: string }
  agents?: InstalledAgent[]
  feishu_bots?: FeishuBot[]
  editable: EditableSettings
  service: {
    host: string
    port: number
    poll_seconds: number
    stable_samples: number
    minimum_confidence: number
    uia_timeout_seconds: number
  }
  feishu: {
    event_transport?: 'webhook' | 'websocket'
    app_id: string
    event_callback_url: string
    allowed_users: string[]
    allowed_chats: string[]
    project_group_admins?: string[]
    app_secret_configured: boolean
    verification_token_configured: boolean
    encrypt_key_configured: boolean
    webhook_configured: boolean
    webhook_secret_configured: boolean
    receive_id: string
    receive_id_type: string
    allowed_user_count: number
    allowed_chat_count: number
    events_configured: boolean
    quick_tasks?: { label: string; instruction: string }[]
    shortcut_catalogs: ShortcutCatalogs
  }
}
export interface TaskInput {
  terminal_id: string
  agent: TaskAgent
  instruction: string
  timeout_seconds: number
  pool_id?: string
}
export type RequestApi = <T>(
  path: string,
  options?: RequestInit & { timeoutMs?: number },
  responseType?: 'json' | 'blob',
) => Promise<T>

export type FeishuBot = Preferences['feishu'] & { bot_id: string; name: string; enabled: boolean }

export interface AgentRole {
  role_id: string
  revision: number
  name: string
  scope: string
  responsibilities: string
  prompt: string
  prefix: string
}

export interface Placement extends FleetTerminal {
  role_match: boolean
  target_stamp: string
  machine_id: string
  machine_name: string
  project_name: string
  active: number
  cpu: number
  memory: number
}

export interface TeamIdentity {
  name: string
  project_id: string
  project_name: string
  role: 'developer' | 'observer'
  terminal_id: string | null
  agent: string | null
  machine_id: string
}
