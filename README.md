# TermLooper

中文 | [English](README.en.md)

在 Windows 上管理 Codex CLI / Claude Code 的本地终端控制器。通过 Web 控制台、系统托盘或聊天机器人，把任务发送到已有的 Windows Terminal 窗口，跟踪执行状态并接收结果。

## 主要功能

- 按项目管理终端，创建窗口并启动 Codex、Claude Code 或 DeepSeek Harness。
- 后台发送任务，跟踪状态、历史记录与完成截图。
- 支持飞书、钉钉、QQ、个人微信和企业微信渠道。
- Web 与飞书共享任务池，支持项目局部 Agent Hook 和临时请求错误自动恢复。
- 提供本地管理 API，任务与配置保存在 SQLite。

## 快速开始

需要 Windows、Python 3.12+、Windows Terminal，以及可在目标 Shell 中运行的 `codex` 或 `claude`。服务必须运行在当前登录用户的交互桌面中；每个受管窗口仅支持一个标签页、一个窗格。

在项目根目录的 PowerShell 中运行（已有 `config.local.toml` 时跳过复制）：

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
Copy-Item config.example.toml config.local.toml

# 生成当前会话的 API token；请保存该值，用于 Web 登录。
$env:TERMINAL_AGENT_API_TOKEN = .venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(32))"
$env:TERMINAL_AGENT_API_TOKEN

.\start.bat check
.\start.bat console
```

打开 <http://127.0.0.1:8765/>，输入上述 token 登录中文控制台。API 文档位于 <http://127.0.0.1:8765/docs>，使用同一个 token 鉴权。

托盘常驻运行使用 `.\start.bat`，也可双击 `start.bat`。启动器会重启使用本项目配置的旧服务。环境变量仅对当前 PowerShell 及其子进程生效；以后从资源管理器启动时，需要预先为启动环境配置相同的 token。`.env` 不会自动加载。

## 基本使用

1. 在「终端管理」登记项目目录，选择已有窗口或新建终端。
2. 等待终端显示「空闲就绪」或「Shell 就绪」，点击「发送任务」。
3. 在任务详情查看状态、历史与完成截图；需要更直接的生命周期事件时，为项目启用 Hook。
4. 在「渠道」配置机器人并完成私聊绑定，即可远程查看终端、发送任务和接收结果。各渠道的凭证、权限及桥接要求见[使用指南](docs/USAGE.md)。

发送期间可以继续使用其他应用；请避免同时编辑目标终端。未知、占用或识别不可靠的窗口会拒绝输入。取消跟踪不会中断 Agent，释放占用前请确认终端实际空闲。任务「完成」表示检测到 Agent 回到稳定输入状态，代码质量仍需自行验收。

运行数据默认位于 `data/terminal-agent.db`，日志位于 `logs/terminal-agent.log`。数据库包含任务正文与截图；备份时请一并考虑。

## 一个飞书机器人管理多台机器

网关主机运行默认飞书机器人，同时可以管理自己的终端。其他 Windows 机器运行 TermLooper 执行节点，主动连接网关。每台机器在自己的 Web 控制台登记项目目录并分配终端。

在网关主机的 `config.local.toml` 顶层为本机设置唯一的 `machine_id` 和显示用的 `machine_name`，将 `[fleet]` 的 `role` 设为 `"gateway"`。启动环境中的 `TERMINAL_AGENT_NODE_TOKENS` 是节点 ID 到令牌的 JSON 映射。例如 PowerShell 中可配置：

```powershell
$termlooperNodeToken = .venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(32))"
$env:TERMINAL_AGENT_NODE_TOKENS = @{ "dev-b" = $termlooperNodeToken } | ConvertTo-Json -Compress
```

在每台执行机器上设置自己的 `machine_id`，例如 `dev-b`。将 `[fleet]` 的 `role` 设为 `"node"`，把 `gateway_url` 设为可访问的 `wss://网关域名`，并在启动环境中设置对应的 `TERMINAL_AGENT_NODE_TOKEN`。每台节点使用各自的令牌，并在当前登录用户的交互桌面运行。飞书凭证配置在网关主机，执行节点可设置 `[feishu]` 的 `enabled = false`。

网关 Web 服务继续监听回环地址。跨机器部署时，用支持 WebSocket 的 HTTPS 反向代理将 `/fleet/v1/node` 转发到网关的 `127.0.0.1:8765`，保留 `Authorization`、`X-TermLooper-Node` 请求头和 `X-TermLooper-Task-Controls` 双向报头。节点的 `gateway_url` 填代理地址，协议路径由程序添加。节点主动连接，无需对外开放自己的管理接口。

绑定网关的默认机器人私聊后，发送「多机项目」，依次选择项目和空闲终端，再发送「多机任务：你的要求」。机器人将进度、文本结果和已保存的任务完成截图发回同一私聊。已有固定项目或固定终端的机器人需要先解除固定绑定。普通「终端」入口仍可操作网关本机终端。

发送「多机停止跟踪 任务编号」并点击「确认停止跟踪」。任务编号见提交回执。尚未派发的任务会撤回，已派发的任务由在线执行节点确认停止跟踪。已启动的 Agent 会继续运行，终端占用遵循现有的终端保护规则。网关和执行节点都更新后，远端才支持截图回传和停止跟踪。

在「多机项目」选定执行终端后，点击「自动开发」。可手动填写版本、读取执行节点项目根目录的 `ROADMAP.md`，或让该节点的 Agent 规划后启动。当前版本完成后才派发下一版。发送「多机自动开发」可找回进度卡片，暂停、恢复或取消计划。取消会撤回排队任务，已派发任务会等节点在线后停止跟踪。使用远程路线图功能需要更新网关和执行节点，反向代理需保留 `X-TermLooper-Fleet-Roadmap` 双向报头。

用网关的管理令牌登录 Web 控制台，在「多机管理」查看各机器的连接状态、项目和已分配终端。选择机器、项目和终端即可提交任务。下方任务列表汇总经网关派发的 Web 和飞书任务，可按机器筛选、查看文本结果和已保存在网关的截图，也可从详情发起停止跟踪。节点直接通过本机入口创建的任务仍在各自的本机控制台查看。

网关保存的新截图可在「设置」的数据维护区域预览并按保留天数清理。飞书尚在发送的截图会保留到发送流程结束。Web 控制台使用网关原有的本地地址和授权。

## 连续多版本自动开发

控制台新增「自动开发」页面，适合在仍然保留当前 Windows Terminal 可见交互的情况下，连续执行多个版本。一次填写项目、终端、Agent 和版本列表后，TermLooper 会：

1. 只向当前终端发送一个版本任务；
2. 等待该任务被监控确认完成；
3. 持久化记录完成状态后自动发送下一个版本；
4. 全部版本完成后将计划标记为「已完成」。

计划保存在 SQLite 中，服务重启后仍可从当前版本继续。遇到审批、终端识别异常、恢复请求或失败时会暂停并标记为需要人工处理；可以在页面中暂停后续版本、恢复重试或取消计划。暂停不会强制中断当前 Agent 任务，符合现有任务取消语义。

该功能沿用已有终端控制链路，不使用无界面的 `codex exec`：任务仍然发送到当前可见的 Codex / Claude Code / DeepSeek 终端窗口。每个版本的需求中应写明实现内容、测试和验收标准；系统会自动附加“完成当前版本后不要等待用户，继续由调度器发送下一版本”的连续开发约束。

在「自动开发」页面也可以从项目根目录的 `ROADMAP.md` 导入版本，避免手动逐个添加：

1. 点击「让 Agent 规划并自动启动」，当前可见终端会分析项目并写入 `ROADMAP.md`；
2. 规划任务完成后，服务会自动读取路线图并启动连续开发；
3. 也可以点击「读取 ROADMAP」检查版本列表，再使用「导入并启动」手动触发执行。

路线图使用二级标题表示版本，例如 `## V1.1 终端连接优化`。每个版本可写 `状态：待开发`、`状态：开发中` 或 `状态：已完成`，后两者仍会展示但已完成和已跳过的版本不会再次执行。版本正文应包含开发内容、验收标准和测试要求，单个版本正文最多 850 个字符。

飞书私聊发送「终端」并选择已分配到项目的终端后，终端操作卡片会显示「自动开发」。可以从 `ROADMAP.md` 启动、让 Agent 先规划路线图，或在卡片中填写多个版本。计划状态变化会回传到同一私聊，卡片支持刷新、暂停、恢复和取消。遇到审批、终端识别异常或失败时，计划会暂停等待人工处理。

## 并行开发与合并

在飞书项目卡片选择「并行开发」，系统会从最新本地 `master`（不存在时用 `main`）创建需求分支，在主仓库 `.worktrees/` 下建立工作区并打开 Agent 终端。多个终端各用自己的工作区，可以长期保留。Codex 和 Claude Code 会检查 Superpowers 插件。首次使用时，项目需将 `.worktrees/` 加入 `.gitignore` 并提交。

DeepSeek Harness 通过 `dsh headless` 处理每轮任务，终端会复用会话。TermLooper 会从 PATH 或 Windows 安装记录查找启动器，也可在设置中指定绝对路径。请在 DeepSeek Harness 的模型设置中配置凭据，或为 TermLooper 进程设置 `DEEPSEEK_API_KEY`。

1. 在新终端发送需求，开发完成后打开「开发与合并」，点击「提交并申请合并」。这会提交工作区所有未忽略的改动；已经自行提交的代码也可申请合并。
2. 系统在单独的集成工作区把本次提交合入最新本地主分支，并运行检查。检查通过后，由你点击「确认合入」，系统按仓库串行更新主分支。另一个终端无需先拉取或合并主分支；如果确认前主分支有新提交，点击「重新准备合并」，查看新检查结果后再确认。
3. 有冲突时，在卡片显示的集成目录解决冲突、`git add` 并提交，再点击「修复后重新检查」。主分支有未提交改动或受管终端仍被占用时，系统会拒绝合入。
4. 在终端卡片的「终端管理」中打开「需求与会话」，点击「开始新需求」。同一个工作区会从最新本地主分支创建新分支，并排队发送 `/clear` 新建会话。收到飞书的「新会话已就绪」通知后即可发送需求。旧合并申请继续保留，依赖旧需求的开发请等它合入后再开始。

在网页控制台的「终端管理」中选择项目并打开「开发与合并」，可以查看申请的当前阶段和处理提示。展开「操作记录」可查看检查输出和重试记录。飞书排队回执和结果卡片上的「查看合并进度」可直达对应申请。若从其他设备访问，请在 `config.local.toml` 顶层配置该设备可访问的 `console_url`。

默认只运行 Git 差异空白检查。业务检查可在 `config.local.toml` 的顶层配置（放在 `[feishu]` 等分节之前）：

```toml
development_target_branch = "master" # 可省略，自动选择 master/main
development_check_commands = [["python", "-m", "pytest", "-q"]]
development_check_timeout = 300
```

检查命令按参数数组执行，工作目录是集成工作区，使用服务进程的环境；请确保依赖已安装且测试不会留下未忽略的文件。系统保留开发与集成工作区，不自动删除，也不自动执行 `fetch` 或 `push`；远端同步由仓库维护流程处理。

## 开发

后端检查（项目根目录）：

```powershell
.venv\Scripts\python -m pytest -q
.venv\Scripts\python -m ruff check src tests
```

前端使用 Vue 3、TypeScript 和 Element Plus，开发需要 Node.js 22.12+；已有构建产物时运行服务无需 Node.js。

```powershell
cd frontend
npm ci
npm run dev    # 后端需另行启动
npm run build
npm test
```

## 文档

- [完整使用指南](docs/USAGE.md)：渠道接入、项目 Hook、API、运行边界与详细验证命令。
- [配置示例](config.example.toml)
- [验收清单](docs/ACCEPTANCE.md)
- [需求文档](docs/Windows_Terminal_AI_Agent_Requirements.md)
