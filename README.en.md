# TermLooper

[中文](README.md) | English

A local Windows terminal controller for Codex CLI and Claude Code. Send tasks to existing Windows Terminal windows, track execution, and receive results through a web console, system tray, or chat bot.

## Features

- Organize terminals by project, open windows, and launch Codex or Claude Code.
- Send tasks in the background and track status, history, and completion screenshots.
- Connect Feishu/Lark, DingTalk, QQ, personal WeChat, and WeCom.
- Share a task pool between the web console and Feishu, with project-local agent hooks and automatic recovery from temporary request errors.
- Access a local management API, with tasks and settings stored in SQLite.

## Quick start

Requires Windows, Python 3.12+, Windows Terminal, and `codex` or `claude` available in the target shell. Run the service in the signed-in user's interactive desktop session. Each managed window must have exactly one tab and one pane.

Run in PowerShell from the project root (skip the copy if `config.local.toml` already exists):

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
Copy-Item config.example.toml config.local.toml

# Generate an API token for this session; save it for web login.
$env:TERMINAL_AGENT_API_TOKEN = .venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(32))"
$env:TERMINAL_AGENT_API_TOKEN

.\start.bat check
.\start.bat console
```

Open <http://127.0.0.1:8765/> and sign in with the token above. The web console currently uses Chinese labels. API documentation is available at <http://127.0.0.1:8765/docs> and uses the same token.

For tray mode, run `.\start.bat` or double-click `start.bat`. The launcher restarts any existing service using this project's configuration. Environment variables apply only to the current PowerShell session and its child processes; configure the same token in the launch environment before starting from File Explorer later. `.env` files are not loaded automatically.

## Basic usage

1. Register a project directory in **终端管理** (Terminal management), then select an existing window or create a terminal.
2. Wait for **空闲就绪** (Agent ready) or **Shell 就绪** (Shell ready), then click **发送任务** (Send task).
3. View status, history, and completion screenshots in task details. Enable project hooks for direct agent lifecycle events.
4. Configure a bot under **渠道** (Channels) and pair your private chat to list terminals, send tasks, and receive results remotely. See the [usage guide](docs/USAGE.md) for channel credentials, permissions, and bridge requirements (Chinese).

You can use other applications while tasks are sent; avoid editing the target terminal at the same time. Input is refused when a window is busy, unknown, or cannot be identified reliably. Canceling tracking leaves the agent running; confirm the terminal is idle before releasing its reservation. A completed task means the agent returned to a stable input state; review and test its work separately.

Runtime data defaults to `data/terminal-agent.db`, with logs in `logs/terminal-agent.log`. The database includes task instructions and screenshots; include it in your backup strategy.

## Development

Backend checks, from the project root:

```powershell
.venv\Scripts\python -m pytest -q
.venv\Scripts\python -m ruff check src tests
```

The frontend uses Vue 3, TypeScript, and Element Plus. Development requires Node.js 22.12+; running the service with existing frontend build assets does not require Node.js.

```powershell
cd frontend
npm ci
npm run dev    # Start the backend separately.
npm run build
npm test
```

## Documentation

- [Full usage guide](docs/USAGE.md) (Chinese): channel setup, project hooks, API, operating limits, and detailed validation commands.
- [Example configuration](config.example.toml)
- [Acceptance checklist](docs/ACCEPTANCE.md) (Chinese)
- [Requirements](docs/Windows_Terminal_AI_Agent_Requirements.md) (Chinese)
