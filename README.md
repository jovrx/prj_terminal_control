# Windows Terminal AI Agent Manager

依据 [需求文档](docs/Windows_Terminal_AI_Agent_Requirements.md) 实现的 Windows 本地 MVP。直接发现和操作已有 Windows Terminal 窗口，支持 Codex CLI / Claude Code、SQLite 状态历史、飞书事件入口与通知、本地管理 API。

## 安装与启动

需要 Windows、Python 3.12+、Windows Terminal，以及在目标 Shell 中可以正常运行的 `codex` / `claude`。管理服务必须运行在当前登录用户的交互桌面中，不能作为 Session 0 Windows 服务使用。每个目标窗口仅一个 Tab、一个 Pane。

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
Copy-Item config.example.toml config.local.toml

# 当前 PowerShell 会话中生成本地 API 密钥；其他调用端使用同一个值。
$env:TERMINAL_AGENT_API_TOKEN = .venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(32))"

# 只读诊断：不切换焦点、不读取剪贴板、不输入、不发送通知。
.venv\Scripts\python -m terminal_agent diagnose --config config.local.toml

.venv\Scripts\python -m terminal_agent serve --config config.local.toml
```

打开 <http://127.0.0.1:8765/docs>，点击 **Authorize** 输入 API token，即可查看终端、任务、时间、状态历史和日志，也可以创建任务。服务使用 `/api/*` 提供基础管理能力，不额外引入前端构建工具。`/health` 只报告 HTTP 服务存活，调度与通知状态见已鉴权的 `/api/status`。

当前工作目录保存 `data/terminal-agent.db` 和滚动日志 `logs/terminal-agent.log`。`.env` 不会自动加载；用 PowerShell 环境变量或你自己的密钥加载器设置。环境变量优先于 TOML。同一个 Windows 会话只允许一个自动化控制器。

## 本地任务

```powershell
$api = 'http://127.0.0.1:8765'
$headers = @{ Authorization = "Bearer $env:TERMINAL_AGENT_API_TOKEN" }
$terminals = Invoke-RestMethod "$api/api/terminals" -Headers $headers
$terminals | Format-Table terminal_id,title,agent,screen_state,confidence,current_task_id

# 明确选择目标；请按上面的列表替换真实 ID。
$body = @{
    agent = 'codex'
    terminal_id = 'terminal-替换为实际ID'
    instruction = "修复用户登录问题`n增加对应测试并说明结果"
    timeout_seconds = 1800
} | ConvertTo-Json
$task = Invoke-RestMethod "$api/api/tasks" -Method Post -Headers $headers `
    -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body))
Invoke-RestMethod "$api/api/tasks/$($task.task_id)" -Headers $headers
Invoke-RestMethod "$api/api/tasks/$($task.task_id)/history" -Headers $headers
```

| 接口 | 用途 |
| --- | --- |
| `GET /api/status` | 调度最后采样、错误、通知积压 |
| `GET /api/terminals?include_closed=true` | 终端、识别置信度、当前任务 |
| `POST /api/terminals/refresh` | 重新枚举，不输入 |
| `POST /api/tasks` | 创建任务，必须指定终端；占用返回 409 |
| `GET /api/tasks?status=RUNNING&terminal_id=...&limit=100` | 筛选任务 |
| `GET /api/tasks/{task_id}` | 指令、状态、时间、耗时与摘要 |
| `GET /api/tasks/{task_id}/history` | 每次状态变化及原因 |
| `POST /api/tasks/{task_id}/cancel` | 停止跟踪，**不**向 Agent 发送中断 |
| `POST /api/tasks/{task_id}/release` | 停止跟踪后，人工确认实际空闲并释放预留 |
| `GET /api/logs?task_id=...&terminal_id=...&since=2026-11-10T00:00:00%2B08:00` | 审计日志；时间使用带时区 ISO 8601 |
| `POST /feishu/events` | 飞书事件专用入口，使用独立的平台鉴权 |

释放请求体为 `{"confirmed_idle":true,"reason":"已在本机确认 Agent 空闲"}`。成功完成自动释放；等待审批仍继续监控；未知、失败、超时、取消和重启恢复会保留预留，避免向实际仍忙碌的 Agent 注入下一条任务。对仍在跟踪的任务，先取消再释放。输入异常可能已经粘贴了部分内容，程序不会自动重试。

## 飞书配置

接收任务需要飞书**自建应用机器人**及事件订阅；自定义群机器人 Webhook 只用于发送通知。

1. 在飞书开放平台创建应用并启用机器人，为应用申请接收所需私聊/群聊消息事件的权限，发布应用并加入目标群。按实际业务选择群内 @ 机器人消息权限或群内全部消息权限，订阅 `im.message.receive_v1`（事件结构 2.0）。
2. 在事件订阅中设置 Verification Token 和 Encrypt Key，将对应值及 App ID 放进环境变量。
3. 在 `config.local.toml` 配置 `feishu.allowed_users`（发送人的 `open_id`），建议同时设置 `allowed_chats`（`chat_id`）。用户名单为空时拒绝所有任务；同时配置群名单时，用户与群都必须满足。
4. 配置你自己的 HTTPS 反向代理/隧道，**仅**转发 `POST /feishu/events` 到本地服务，保留请求原始字节和 `X-Lark-*` 请求头。不要公开 `/api/*`。将外部 HTTPS 地址填写为飞书事件请求地址。服务支持签名验证、加密事件、URL verification challenge，要求 token 与签名均有效，时间戳默认允许 300 秒误差，电脑需要准确对时。
5. 选择以下任一种通知方式：群机器人 Webhook；或者应用消息 API（App ID / App Secret、发送消息权限和 `receive_id`）。两条链路独立，收消息无需配置通知方式，通知也可以单独使用。

```powershell
$env:FEISHU_APP_ID = 'cli_实际应用ID'
$env:FEISHU_VERIFICATION_TOKEN = '实际VerificationToken'
$env:FEISHU_ENCRYPT_KEY = '实际EncryptKey'

# 通知方案一：自定义群机器人；如机器人启用签名校验，同时设置 secret。
$env:FEISHU_WEBHOOK_URL = 'https://open.feishu.cn/open-apis/bot/v2/hook/实际token'
$env:FEISHU_WEBHOOK_SECRET = '实际签名密钥'

# 通知方案二：移除 Webhook 配置，设置以下变量和 TOML 中的 receive_id。
# $env:FEISHU_APP_SECRET = '实际应用密钥'
```

在授权会话中发送：

```text
任务：修复用户登录模块的 Bug
增加回归测试
Agent：claude
Terminal：terminal-实际ID
```

也可发送 JSON 文本：`{"agent":"codex","terminal_id":"terminal-实际ID","instruction":"任务内容"}`。任务正文的后续行会保留，`Agent`、`Terminal` 字段不能重复。终端 ID 从本地 API 获取，窗口标题变化不改变 ID；窗口关闭后再发现会获得新 ID。仅接收用户发出的文本消息，忽略机器人和附件事件。

事件 ID 与消息 ID 在同一 SQLite 事务中和任务一起落库，重复投递不会重复输入。任务状态及通知 outbox 同事务写入，通知失败指数退避，重启后继续重试。应用 API 使用稳定的消息 UUID 降低重复发送；Webhook 网络响应丢失时可能重复通知。通知未配置时，积压消息保留，后续配置后会发送历史状态。

通知包括任务 ID、Agent、Terminal、状态、发送/开始/完成时间、耗时与状态摘要。默认不发送任务指令、终端输出或截图；成功任务另在本地保存任务期间新增输出的末尾摘要（最多 20 行、2000 字符，`result_summary`），只通过已鉴权的任务 API 查看，不进入飞书通知。成功表示检测到执行过程后回到稳定输入状态，不能代表代码质量或业务验收通过。

## 识别与运行边界

- 使用 HWND、WT 进程名、进程创建时间和窗口生命周期标记联合核对身份；窗口标题只展示，不授权输入。不把共享 PID 的进程树强行分配给某个窗口。首次发现时为 HWND 注册一个属性 nonce，窗口销毁时由 Windows 移除，避免同一 WT 进程内复用 HWND 时继承旧任务；标记在控制器重启后仍可读取。
- UIA 只读当前窗口的 `TermControl`，子进程限时采集，服务可处理 UIA 异常。多个 Tab / Pane、无可读内容或缺少 Agent 身份证据时显示未知，不操作。当前实现没有 OCR 回退。
- 默认支持 Codex 的 `OpenAI Codex` / `Codex CLI` / 版本标识与空 `›` 提示符、Claude 的 `Claude Code` 与空 `❯`，以及 PowerShell/CMD 的路径提示符。终端主题、CLI 版本或滚动导致身份标识不可见时可能无法识别；在真实环境验证后用 `[detector_rules]` 覆盖规则，**不要**把未知默认当成 Shell。Shell 提示符仅允许输入配置的单行启动命令。
- 发送前要求连续一致的就绪采样，激活后再次读取并比较完整采样、核对前台窗口及实际获得键盘焦点的 TermControl，再粘贴 Unicode 文本。Enter 前再次核对焦点和搜索框/粘贴对话框等覆盖层，焦点变化则中止。整个输入过程串行，尽量还原剪贴板；禁止自动批准 Agent 权限提示。
- 完成需要发送后观察到执行指示，随后输出变化且连续两次出现稳定空提示符。任务期间新增的错误标记会阻止成功判定并保留预留，任务之前的历史错误不影响新任务。只看到未变化的提示符或执行太快没有捕获运行信号时，转待检查，不报告成功。检测规则是保守启发式，不能证明进程到会话的完整映射。
- 时间戳保存本机时区 ISO 8601。开始时间优先采用首次观察到执行的时间；未观察到时使用发送时间并标记 `time_basis=sent_at`。总耗时从发送时间算起，运行期超时基于单调时钟；重启后活动任务全部转待检查，不重发。
- 操作期间保持交互桌面解锁，避免同时使用键盘切换 Tab/焦点；系统权限级别不一致、RDP 断开、WT 自定义粘贴快捷键或多行粘贴弹窗均需实机验收。Windows 前台输入无法消除用户同时操作造成的所有竞态。
- 密钥从环境读取；如果放入本地 TOML，应通过 Windows ACL 限制文件访问。SQLite 保存任务原文，也需要合适的本机访问权限。日志不保存终端输出，截图不落盘，因此暂无截图保留配置。

## 开发与验收

```powershell
.venv\Scripts\python -m pytest -q
.venv\Scripts\python -m ruff check src tests
.venv\Scripts\python -m ruff format --check src tests
.venv\Scripts\python -m compileall -q src
.venv\Scripts\python scripts/smoke_server.py
```

自动化测试使用真实 SQLite、调度器、事件解析器和 ASGI API；仅在 Windows 输入与 HTTP 网络边界使用可控后端，不触碰用户窗口、不向外发消息。实机验收与已验证范围见 [验收清单](docs/ACCEPTANCE.md)。
