# Windows Terminal AI Agent Manager

依据 [需求文档](docs/Windows_Terminal_AI_Agent_Requirements.md) 实现的 Windows 本地 MVP。直接发现和操作已有 Windows Terminal 窗口，支持 Codex CLI / Claude Code、SQLite 状态历史、飞书事件入口与通知、本地 Web 控制台和管理 API。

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

### 托盘常驻启动

安装完成并配置好 `config.local.toml` 后，双击项目根目录的 `start.bat` 即可启动托盘。脚本固定使用项目 `.venv`，自动切换到项目目录，并检查依赖和配置；不依赖系统的 Python 文件关联。原 `start-tray.pyw` 入口也保留。命令行用法：

```powershell
.\start.bat          # 默认：无控制台托盘常驻
.\start.bat console  # 前台服务，显示日志，Ctrl+C 停止
.\start.bat check    # 仅检查环境和配置，不启动服务
```

服务已经运行时使用默认托盘模式；`console` 模式适合首次启动和排查错误，同一端口不可重复启动服务。若托盘已存在但服务离线，从托盘菜单选择「重试连接/启动服务」。也可直接运行：

```powershell
.venv\Scripts\pythonw.exe -m terminal_agent tray --config config.local.toml
# 安装后还提供无控制台入口：terminal-agent-tray --config config.local.toml
```

托盘菜单可「打开管理界面」、查看运行状态、重试连接/启动服务、打开日志目录或退出；双击图标也会打开默认浏览器中的 Web 管理界面，关闭浏览器后托盘与服务继续运行。Web 登录仍使用原 API token，浏览器地址不携带令牌。

托盘从配置文件所在目录读写相对数据库和日志。若服务已运行，托盘只连接它，退出菜单显示「退出托盘（服务继续运行）」；若服务由托盘启动，退出前会提醒并确认停止管理服务，等待正在处理的操作清理完毕，终端窗口及其进程继续运行。重复启动不会创建第二个托盘或自动化服务。认证失败、地址被其他服务占用或连接异常会显示状态，可检查配置和日志后重试。

托盘运行在当前用户的交互桌面；本次不自动注册开机自启。已有命令行 `serve` 和 `diagnose` 用法保留。

打开 <http://127.0.0.1:8765/>，输入 API token 进入中文控制台。可查看工作台总览、终端状态、任务记录与详情，创建任务、取消跟踪、确认释放窗口，以及保存运行设置。令牌仅存于当前标签页的 `sessionStorage`，退出登录时清除。未知、占用、置信度不足或采样过期的终端禁止提交任务；连接中断时保留上次同步数据并禁用写操作。

检测到任务完成（例如新增 `Worked for …` 且连续确认输入区空闲）后，自动截取对应 Terminal 窗口。在任务详情的「完成时的终端截图」查看，点击图片放大，或下载 PNG；文字摘要折叠为补充。截图仅包含完成时窗口可见区域，不拼接滚动历史。旧任务不会补拍；窗口最小化、隐藏或采集失败时会显示未保存提示，已确认的完成状态不受影响。

在“终端管理”找到显示“空闲就绪”或“Shell 就绪”的窗口，点击“发送任务”，填写正文并提交。卡片会直接解释阻止发送的原因：多个标签页时，在 Windows Terminal 中右键目标标签页，选择“移动到新窗口”，确保新窗口只有一个标签页、一个窗格；已有未发送文字时先清空。窗口读取默认限时 10 秒，持续超时时可在「设置 → 运行设置」调整「窗口读取超时」（最多 30 秒），保存后无需重启。

<http://127.0.0.1:8765/docs> 仍提供 API 文档，点击 **Authorize** 使用同一个 token。`/health` 只报告 HTTP 服务存活，调度与通知状态见已鉴权的 `/api/status`。

当前工作目录保存 `data/terminal-agent.db` 和滚动日志 `logs/terminal-agent.log`。`.env` 不会自动加载；用 PowerShell 环境变量或你自己的密钥加载器设置。环境变量优先于 TOML。同一个 Windows 会话只允许一个自动化控制器。

「设置」管理检测间隔、完成确认次数、窗口读取超时、任务超时、启动命令和识别规则；「渠道 → 飞书」集中管理多个机器人、连接状态、私聊绑定及共用快捷命令。渠道页可通过 `/#channels` 直接打开，原飞书锚点 `/#feishu-configuration` 继续兼容。设置保存在 SQLite，保存后生效并在重启后优先于启动配置；存在活动任务时拒绝修改。飞书配置由 Windows DPAPI 按当前用户加密，接口只返回密钥是否已配置。监听地址与本地 API 鉴权仍通过启动配置管理。

检测默认间隔 2 秒、完成需连续 2 次稳定采样；建议间隔设为 1～2 秒，窗口读取超时保留 10 秒。实际周期至少为配置间隔，也受窗口读取和发送耗时影响。后台优先读取活动任务窗口，读完立即更新该任务，每轮最多再读取一个其他窗口并轮换；无活动任务时读取全部窗口。完成检测之后还需保存截图、上传并投递飞书，因此配置为 2 秒不代表 2 秒内必定收到结果。调度会动态读取已保存的间隔，并将本轮处理时间计入周期。

## 按项目管理终端

在「终端管理」点击「新建项目」，填写名称和本机已存在的绝对目录。项目按目录唯一区分，配置保存后在树的顶层显示；各终端显示在所属项目下面。支持搜索项目名称、目录、终端名称和 Agent。

选择项目后点击「新建终端」，每次都会打开一个独立的 Windows Terminal 窗口，初始工作目录为该项目目录，Shell 为 PowerShell。识别到 Shell 就绪后，仍通过「发送任务」选择 Codex 或 Claude，沿用现有启动、发送、状态检测、占用释放和截图流程。需要本机已安装 Windows Terminal，且 `wt.exe` 可用。

已有窗口出现在「未分组终端」。选择终端，通过「终端所属项目」调整归属；调整归属不改变其当前工作目录。「配置项目」可修改名称和目录，新目录只用于以后新建的终端。项目仍有打开或被任务预留的窗口、或等待关联的新窗口时不能删除配置。

新建请求会去重；创建后等待窗口发现与采样。如果提示「窗口可能已打开，尚未关联」，先检查新窗口和未分组列表，可手动归属；系统不会自动再次开窗。五分钟内会继续尝试关联，重启服务也不会重放创建请求。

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
| `GET /api/settings` / `PATCH /api/settings` | 查看非敏感配置、保存运行设置白名单 |
| `PATCH /api/settings/feishu` | 保存飞书配置并立即生效；省略密钥保留，空字符串显式清空 |
| `POST /api/settings/feishu/bots` | 添加机器人，返回完整非敏感配置 |
| `PATCH /api/settings/feishu/bots/{bot_id}` / `DELETE /api/settings/feishu/bots/{bot_id}` | 修改、启停或删除附加机器人；默认机器人可停用 |
| `POST /api/settings/feishu/bots/{bot_id}/pairing` / `DELETE /api/settings/feishu/bots/{bot_id}/pairing` | 生成该机器人的一次性私聊绑定命令或撤销绑定 |
| `PATCH /api/settings/feishu/shared` | 保存所有机器人共用的快捷命令 |
| `GET /api/terminals?include_closed=true` | 终端、识别置信度、当前任务 |
| `GET /api/projects` / `POST /api/projects` | 列出或新建项目（名称、绝对目录） |
| `PATCH /api/projects/{project_id}` / `DELETE /api/projects/{project_id}` | 修改或删除项目配置 |
| `POST /api/projects/{project_id}/terminals` | 新建独立窗口，正文需含唯一 `request_id`，可选 `display_name` |
| `GET /api/terminal-launches` / `GET /api/terminal-launches/{request_id}` | 查询窗口创建与关联状态 |
| `PATCH /api/terminals/{terminal_id}/project` | 设置归属，`project_id: null` 表示未分组 |
| `POST /api/terminals/refresh` | 重新枚举，不输入 |
| `POST /api/tasks` | 创建任务，必须指定终端；占用返回 409 |
| `GET /api/tasks?status=RUNNING&terminal_id=...&limit=100` | 筛选任务 |
| `GET /api/tasks/{task_id}` | 指令、状态、时间、耗时与摘要 |
| `GET /api/tasks/{task_id}/history` | 每次状态变化及原因 |
| `POST /api/tasks/{task_id}/cancel` | 停止跟踪，**不**向 Agent 发送中断 |
| `POST /api/tasks/{task_id}/release` | 停止跟踪后，人工确认实际空闲并释放预留 |
| `GET /api/logs?task_id=...&terminal_id=...&since=2026-11-10T00:00:00%2B08:00` | 审计日志；时间使用带时区 ISO 8601 |
| `GET /api/tasks/{task_id}/screenshot` | 完成截图 PNG，使用相同 Bearer 鉴权；无截图时返回 404 |
| `POST /feishu/events` | 飞书事件专用入口，使用独立的平台鉴权 |

释放请求体为 `{"confirmed_idle":true,"reason":"已在本机确认 Agent 空闲"}`。成功完成自动释放；等待审批仍继续监控；未知、失败、超时、取消和重启恢复会保留预留，避免向实际仍忙碌的 Agent 注入下一条任务。对仍在跟踪的任务，先取消再释放。输入异常可能已经粘贴了部分内容，程序不会自动重试。

## 飞书配置

接收任务需要飞书**自建应用机器人**及事件订阅；自定义群机器人 Webhook 只用于发送通知。

**多个机器人：** 在「渠道 → 飞书」点击「添加机器人」，为每个应用配置名称、App ID 和凭证。列表显示各机器人的启用与连接状态，点击配置只展开当前一份表单；接入指引、进阶选项与共用快捷命令按需展开。现有单机器人配置自动成为「默认机器人」，原凭证和私聊绑定保留。每个应用使用不同 App ID，并分别完成飞书开放平台的权限、事件订阅和发布。

所有机器人提供相同的卡片、项目新建与目录选择、终端和任务操作，使用同一批项目和终端。「共用快捷命令」保存一次后，各机器人重新打开卡片即可使用。白名单和私聊绑定按机器人独立管理；任务结果返回发起操作的机器人及会话。原全局状态通知仅使用默认机器人发送，避免重复通知。停用后该机器人停止接收和发送，重新启用可恢复连接；删除附加机器人会撤销其私聊绑定。

长连接模式每个机器人独立连接，无需额外公网地址；使用 HTTPS 回调时，默认机器人仍用 `/feishu/events`，附加机器人使用 `/feishu/bots/{bot_id}/events`，将各自地址配置到对应的飞书应用。

HTTPS 模式也支持私聊绑定和交互卡片：除消息事件外，在飞书「回调配置」将 `card.action.trigger` 发往对应机器人的同一事件地址；可选订阅 `application.bot.menu_v6` 使用自定义菜单。两种模式均需 App Secret、发送消息和上传图片权限，才能回复卡片及截图。

**飞书私聊操作：** 长连接模式只需填写 App ID 和 App Secret。应用发布后需订阅 `im.message.receive_v1`，并拥有接收私聊消息及「以应用的身份发消息」权限。在「渠道 → 飞书 → 飞书任务配置」点击「生成绑定码」，将完整的 `绑定 <一次性码>` 私聊发送给机器人。绑定码 10 分钟内有效；授权限定在发出绑定消息的用户和私聊，可在本地撤销。无需手工查填 `open_id`。

绑定后，发送 `终端` 查看窗口名称、Agent 类型和可用状态；发送 `选择 1` 选中列表中的窗口；发送 `任务：检查单元测试` 提交，发送 `状态` 查看该会话最近提交的任务。选择在服务重启后需重新进行。群聊或其他未绑定会话使用原有授权名单。

**推荐：长连接，无需公网回调。** 在控制台「渠道 → 飞书 → 飞书任务配置」将接收方式改为「长连接（无需公网回调）」，填写 App ID 和 App Secret 后保存。看到「已连接飞书」后，在飞书开放平台的「事件与回调」选择「使用长连接接收事件」，订阅 `im.message.receive_v1` 并发布应用。无需 Verification Token、Encrypt Key 或公网域名。连接状态及最近消息处理结果可在渠道页查看。长连接也可用启动配置 `event_transport = "websocket"` 及 `FEISHU_APP_SECRET` 启用。

**备选：公网 HTTPS 回调。** 以下步骤适用于选择「公网 HTTPS 回调」的部署。

推荐通过控制台「渠道 → 飞书 → 飞书任务配置」完成配置：填写 App ID、Verification Token、Encrypt Key、授权用户 open_id，按需限制授权群 chat_id，然后保存。密钥留空保持原值，勾选清空才删除；保存后无需重启。可选通知项支持 App Secret / 接收目标或群机器人 Webhook。页面提供开放平台操作步骤、公网回调地址记录和按当前 Terminal 生成的任务消息，可直接复制到飞书并替换任务正文。

接收方式为 HTTP 事件订阅：需要自行准备可访问本机的公网 HTTPS 回调，只转发 `POST /feishu/events`。页面保存地址不会创建公网隧道，也不代表已通过飞书回调校验。接收消息无需 App Secret；它用于可选的应用状态通知。授权用户 ID 以 `ou_` 开头，授权群 ID 以 `oc_` 开头。飞书应用需开通相应消息权限并发布；群内发送消息时 @ 机器人。

界面保存后会持久化当前整套飞书配置，优先于 TOML 和环境变量。加密记录绑定保存时的 Windows 用户，换用户启动或迁移数据库时不能直接解密。也可在首次界面保存前使用以下启动配置方式。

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

通知包括任务 ID、Agent、Terminal、状态、发送/开始/完成时间、耗时与状态摘要。传统通知不发送任务指令、终端输出或截图；成功任务另在本地保存完成截图和任务期间新增输出的末尾摘要（最多 20 行、2000 字符，`result_summary`）。通过下述私聊卡片提交的任务会向所属私聊发送完成截图。成功表示检测到执行证据后回到稳定输入状态，不能代表代码质量或业务验收通过。

## 飞书点击操作

复用已保存的 App ID、App Secret 和私聊绑定。在飞书开放平台完成以下一次性设置：

1. 「事件与回调 → 事件配置」使用长连接，订阅 `im.message.receive_v1`。
2. 「事件与回调 → 回调配置」同样选择使用长连接接收回调，添加「卡片回传交互」`card.action.trigger`。只订阅消息事件不能响应卡片按钮。
3. 机器人具备「以应用的身份发消息」权限（`im:message:send_as_bot`），截图还需「获取与上传图片或文件资源」（`im:resource`，或 `im:resource:upload`）。保存并发布应用权限/功能变更。
4. 可选：在机器人自定义菜单添加「终端控制台」，类型选择「事件」，事件 Key 填 `terminal_console`，并订阅菜单事件 `application.bot.menu_v6`。当前任务菜单可使用 `terminal_tasks`。

绑定后点击「终端控制台」，或发送一次 `终端` / `控制台`，机器人返回 Card 2.0 操作界面。终端列表按项目分组，默认显示项目名、终端名、Agent 和状态，完整目录收在「项目目录」中。点击「选择此终端」后优先显示任务输入与发送按钮；「快捷命令与任务」「终端管理」和详情默认折叠，展开不触发服务端刷新。查看状态会保留正在编辑的正文，快捷分类切换后保持快捷区展开。结果卡片突出状态和耗时，常用截图、新任务和状态入口直接可见；完整任务编号、窗口标题和项目配置目录在详情中核对。目录为项目配置目录，历史任务显示终端当前归属。按钮每行最多两个，并填满所在列，避免窄屏挤压文字。

快捷区分为「原生命令 / 常用任务 / Git」，默认展示当前 Codex 或 Claude 的原生命令。网页「渠道 → 飞书 → 飞书任务配置 → 卡片快捷命令」可按 Agent、分类修改所有快捷项的名称与内容，也可添加或删除；每组最多 12 项，名称最多 40 字、内容最多 1000 字。旧常用任务自动带入完整默认列表，首次保存后以编辑列表为准，删除的项目不会自动补回；配置加密保存并在重启后保留，飞书重新打开卡片后生效。

分类下拉选好后点「应用分类」，保留已编辑正文；常用项点击即预填，更多项选好后点「填入所选命令」。预填后可再次编辑，最后点「发送命令」或「发送任务」才会输入终端。实际发送 `/clear` 或 `/new` 时仍需确认清空上下文，与快捷项名称、分类无关。默认常用任务包含继续、审查代码和运行测试，默认 Git 包含 status、diff、log、branch 的只读任务模板，由当前 Agent 执行。已打开卡片在刷新和分类切换时保留当时的快捷项，避免配置修改后旧按钮发送不同内容。

`/compact`、`/status`、`/diff`、`/help`、`/model`、`/clear` 等非生成式原生命令仅报告「命令已发送」，表示输入已送达，不表示命令执行成功。点「查看截图」核对终端响应；打开的菜单需在终端完成选择。发送后等待重新识别终端再接受下一条。Codex `/review` 仍按普通任务跟踪。刷新状态、切换分类和预填产生的历史表单共享一次提交身份，防止旧表单重复执行；下一条从结果卡片的「新建任务」或重新选择终端开始。

点击「查看截图」异步获取经过窗口身份验证的目标截图；任务结果卡片中的截图使用已保存的完成画面。卡片任务完成后自动发送结果卡片和截图，发送失败会重试，服务重启后继续。传统本地任务和未关联私聊的历史任务不会广播到飞书。

需要更多上下文时，重新打开终端操作卡片，点击「多屏截图（最近3屏）」。它从当前终端底部向上截取最多三屏，去掉重叠后拼成长图发回私聊，结束后回到底部；历史不足三屏时显示实际屏数。长图是当前窗口历史，可能包含此前任务的内容，不自动判断结果范围，也不替换已保存的完成截图。仅支持空闲、未被任务占用且未最小化的单标签页、单窗格 Windows Terminal；截图期间内容或尺寸变化会停止，无法确认恢复时会提示手动回到底部。默认自动截图与「查看截图」仍为一屏。 Codex 的全屏/备用缓冲区不向 Windows 暴露历史画面，多屏操作在这种情况下只能取得一屏，会明确提示原因。默认 Codex 启动命令采用 `codex --no-alt-screen` 保留终端滚动历史；已有配置可在后台启动命令中加入该参数，对之后新建的 Codex 终端生效，不会补回现有全屏会话未保留的历史。

在终端操作或任务结果卡片点击「分配项目」，可将现有终端分配到已配置项目或移回未分组；项目较多时可翻页，也包含还没有终端的项目。保存后按新项目归组，不修改现有 Shell 工作目录、不启动窗口、不影响当前任务。卡片过期、窗口身份或原归属已变化时需重新打开。

飞书终端列表、折叠的「终端管理」和新建终端表单中均提供「新建项目」。点击后会在私聊发送目录选择卡片，浏览的是**运行管理服务的托管机器**的目录，可选择子目录、返回上级、分页、切换磁盘，也可输入已有绝对路径后点击「跳转目录」。浏览时保留项目名称；选定目录后点「创建项目」，名称留空使用目录名。项目只登记已有目录，不创建文件夹或自动启动终端；成功后点击「新建终端」会默认选中新项目。

目录初始值为此飞书应用、用户和私聊上次**成功创建项目所使用的完整目录**，保存到托管机器的 SQLite，重启后保留；浏览、取消或创建失败不改变它。首次使用默认服务工作目录，上次目录不存在或不可用时回退并提示。目录路径受飞书输入框限制，最多1000字符。目录读取与创建在后台处理，完成后在此私聊发送新卡片，避免慢目录阻塞回调。重复点击同一流程只创建一次，目录已配置项目时提示冲突；取消后同流程旧卡片与排队请求失效。

飞书终端列表使用简洁项目标题分组。列表直接提供「新建终端」，操作和结果卡片中的新建、切换、分配项目、多屏截图、关闭与强制释放入口集中在「终端管理」中；关闭保护及恢复入口保持直接可见，关闭和强制释放仍需二次确认。点击「新建终端」，可选择已配置项目（含没有终端的项目），或选择「未分组」，并填写可选名称；Agent 类型可选 Codex、Claude 或「仅打开终端」，默认 Codex。选项目后自动使用项目工作目录，未分组使用表单显示的服务工作目录，打开独立 PowerShell 窗口并先切换工作目录，再执行后台「设置」中的 Codex / Claude 启动命令；仅打开终端时不启动 Agent。创建后点击「刷新终端」查看关联和识别结果；重复提交同一表单不会重复开窗口。窗口打开不代表 Agent 已就绪，启动失败时可在电脑检查命令输出；后续任务沿用现有操作。

在终端操作或任务结果卡片点击「关闭终端」，先核对项目、窗口名称与终端 ID，阅读会话及运行进程可能中断的提醒，再点「确认关闭终端」；也可取消。仅关闭实际窗口，不删除项目、文件或历史记录。仍有任务占用时须先处理任务。关闭采用正常 Windows 关闭请求；只支持单标签、单窗格且无弹窗的窗口，系统若另外要求确认需在电脑处理。结果未确认时不会自动重试，也会阻止发送任务；若已在电脑取消关闭提示并决定保留窗口，等待至少30秒，刷新操作卡片后点击「解除关闭保护」，确认后重新检查空闲状态再恢复使用。

窗口被任务占用时，操作卡片和对应任务状态卡片提供「强制释放占用」。核对任务 ID 后点击，再点「确认强制释放」；后台会停止该任务的跟踪并解除预留，不会中断终端执行、发送按键或重发任务。已停止的任务保留原状态。释放后终端仍须识别为空闲才能发送新任务。确认只针对卡片中的具体任务，旧卡片不会释放后来创建的任务；其他私聊所属任务不能从此会话释放。旧卡片没有入口时，点击「查看状态」或发送 `终端` 重新打开。

卡片十分钟有效；过期后点击菜单或重新发送 `终端` 打开。每次提交绑定确切终端 ID 和 Agent，重复点击同一提交卡片只创建一个任务；窗口关闭、Agent 变化、已预留、非空闲或采样过期时拒绝提交。转发卡片不能授予他人操作权限。撤销私聊绑定后旧卡片和结果投递失效。卡片 2.0 需要较新的飞书客户端；文字指令仍可使用。

## 识别与运行边界

- 使用 HWND、WT 进程名、进程创建时间和窗口生命周期标记联合核对身份；窗口标题只展示，不授权输入。不把共享 PID 的进程树强行分配给某个窗口。首次发现时为 HWND 注册一个属性 nonce，窗口销毁时由 Windows 移除，避免同一 WT 进程内复用 HWND 时继承旧任务；标记在控制器重启后仍可读取。
- UIA 只读当前窗口的 `TermControl`，子进程限时采集，服务可处理 UIA 异常。多个 Tab / Pane、无可读内容或缺少 Agent 身份证据时显示未知，不操作。当前实现没有 OCR 回退。
- 默认支持 Codex 的 `OpenAI Codex` / `Codex CLI` / 版本标识与空 `›` 提示符、Claude 的 `Claude Code` 与空 `❯`，以及 PowerShell/CMD 的路径提示符。当前 Codex 界面的 `Ask Codex to do anything` 占位提示通过模型状态栏、快捷键栏及 UIA 插入光标位置共同确认空闲；已有输入、选中文字或缺失光标信息时拒绝发送，执行/授权提示优先。其他主题、CLI 版本或滚动导致身份标识不可见时可能无法识别；在真实环境验证后用 `[detector_rules]` 覆盖规则，**不要**把未知默认当成 Shell。Shell 提示符仅允许输入配置的单行启动命令。
- 发送前要求连续一致的就绪采样，激活后再次读取并比较完整采样、核对前台窗口及实际获得键盘焦点的 TermControl，再粘贴 Unicode 文本。Enter 前再次核对焦点和搜索框/粘贴对话框等覆盖层，焦点变化则中止。整个输入过程串行，尽量还原剪贴板；禁止自动批准 Agent 权限提示。
- 完成要求输出变化且连续两次确认稳定空提示符，并具有本次任务的执行证据：观察到执行指示，或对 Codex 观察到发送后新增的 `Worked for 2s` / `Worked for 1m 15s • 01:05` 结束行。新增结束行允许执行很快、漏采运行状态的任务直接完成，保存摘要并自动释放窗口；不会虚构“执行中”采样，开始时间仍采用发送时间。旧标识、重绘旧行、任务正文回显和普通句子中的引用不会触发完成；历史完成分隔行之前的忙碌/审批文字不再影响当前就绪判断。新错误和当前审批仍阻止成功。没有执行证据或结束行时转待检查。检测规则是界面启发式，不能证明代码质量或业务验收通过。
- 时间戳保存本机时区 ISO 8601。开始时间优先采用首次观察到执行的时间；未观察到时使用发送时间并标记 `time_basis=sent_at`。总耗时从发送时间算起，运行期超时基于单调时钟；重启后活动任务全部转待检查，不重发。
- 操作期间保持交互桌面解锁，避免同时使用键盘切换 Tab/焦点；系统权限级别不一致、RDP 断开、WT 自定义粘贴快捷键或多行粘贴弹窗均需实机验收。Windows 前台输入无法消除用户同时操作造成的所有竞态。
- 密钥从环境读取；如果放入本地 TOML，应通过 Windows ACL 限制文件访问。SQLite 保存任务原文、结果摘要和完成截图 PNG，也需要合适的本机访问权限。截图与完成状态在同一事务保存；目前无自动清理策略，备份及容量管理需包含数据库。日志不保存终端输出或截图。

## 开发与验收

前端使用 Vue 3、TypeScript、Element Plus。运行已构建的 Python 包无需 Node；从源码开发或更新界面时需要 Node.js 22.12+：

```powershell
cd frontend
npm ci
npm run build
# 可选：启动带 API 代理的开发界面（后端需另行运行）
npm run dev
```

构建产物写入 `src/terminal_agent/web`，由 FastAPI 同源托管并随 Python wheel 打包。浏览器测试使用本机 Microsoft Edge 和模拟 API，不会向真实终端发送任务：

```powershell
cd frontend
npm test
npm run format:check
```

后端检查在项目根目录运行：

```powershell
.venv\Scripts\python -m pytest -q
.venv\Scripts\python -m ruff check src tests
.venv\Scripts\python -m ruff format --check src tests
.venv\Scripts\python -m compileall -q src
.venv\Scripts\python scripts/smoke_server.py
```

自动化测试使用真实 SQLite、调度器、事件解析器和 ASGI API；仅在 Windows 输入与 HTTP 网络边界使用可控后端，不触碰用户窗口、不向外发消息。实机验收与已验证范围见 [验收清单](docs/ACCEPTANCE.md)。
