# Project Terminals Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** 按项目目录组织终端树，并在项目下创建独立命令窗口，复用现有任务逻辑。

**Architecture:** SQLite 保存项目和窗口归属，单独的创建记录提供幂等性及延迟关联；WindowsBackend 只负责启动原生窗口。Vue 项目树选择现有终端，继续使用现有任务组件。

**Tech Stack:** Python 3.12+, FastAPI, SQLite, Windows Terminal, Vue 3, TypeScript, Element Plus, Playwright.

**Spec:** docs/superpowers/specs/2026-11-11-project-terminals-design.md（用户已确认）

## Global Constraints

- 每个终端为独立 Windows Terminal 窗口，一个 Tab / Pane。
- 项目由规范化绝对目录唯一区分；旧窗口未分组。
- 现有 terminal_id、窗口身份、任务发送和截图逻辑兼容。
- 自动化验证使用模拟原生边界，不操作用户窗口。
- 使用项目内 .worktrees/project-terminals 隔离实施；用户已授权实施，不重复请求流程审批。

## Review Focus

- 含中文、空格、分号的目录作为单个参数传递。
- 共享 WT PID、同时打开其他窗口时不能归错项目。
- HTTP 响应丢失及服务重启不能重复打开窗口。
- 短暂漏枚举后找回相同生命周期，HWND 复用不能继承身份。
- 创建中/未关联项目不能被删除，且已有窗口不随目录配置改变。

### Task 1: Project persistence and APIs

**Files:** create src/terminal_agent/projects.py and tests/test_projects.py; modify storage.py, api.py.

**Interfaces:** ProjectRequest(name, directory), ProjectPatch(name?, directory?), TerminalProjectRequest(project_id?); Store.list_projects(), get_project(id), create_project(name, directory, key), update_project(id, changes), delete_project(id), assign_project(terminal_id, project_id).

- [x] Write tests for directory canonicalization and uniqueness, legacy schema migration, project CRUD, deletion guards, authentication, invalid directory and assignment; verify they fail.
- [x] Implement validated models and path normalization in projects.py; Store migration and transactional project operations; protected API routes.
- [x] Run `.venv/Scripts/python -m pytest tests/test_projects.py tests/test_storage.py tests/test_api.py -q`; expect pass.

### Task 2: Native launch and reliable association

**Files:** modify projects.py, storage.py, windows.py, service.py, api.py; create tests/test_project_launches.py.

**Interfaces:** WindowsBackend.launch_terminal(directory, marker); Manager.create_terminal(project_id, request_id, display_name=None); Store.get_launch(request_id), list_launches(), reserve_launch(...), fail_launch(...), sync_windows(...) associates matching launch marker.

- [x] Write tests for subprocess argument boundaries, create request deduplication, pending startup and late association, failure without retry, restart recovery, multiple launch markers, closed/omitted/reused HWND; verify failure.
- [x] Persist launch records before calling native boundary. Return launch state immediately; normal window enumeration associates marked windows. Pending discovery times out to unassociated while retaining a bounded reconciliation period. No background thread replays starts.
- [x] Preserve positive-token identities across temporary absence while retaining legacy zero-token closed-window behavior. Bind launch association atomically to full window identity; reject ambiguous matches.
- [x] Run `.venv/Scripts/python -m pytest tests/test_project_launches.py tests/test_projects.py tests/test_windows.py tests/test_service.py tests/test_storage.py -q`; expect pass.

### Task 3: Project tree and configuration UI

**Files:** create frontend/src/components/ProjectTerminals.vue and ProjectDialog.vue; modify App.vue, useConsole.ts, types.ts, TerminalCard.vue, style.css, frontend/e2e/console.spec.ts.

**Interfaces:** Project and TerminalLaunch TypeScript models mirror API fields; useConsole exposes projects and launches. ProjectTerminals receives projects, launches, terminals, tasks, online, request and emits refresh/create/inspect. ProjectDialog saves project through request.

- [x] Add browser tests for create/edit/empty projects, tree selection, new window launch states, assignment, search, and original send-task flow; run and observe failure.
- [x] Replace terminal management grid with responsive tree/detail view, keep task components and overview compatible. Fetch projects and launches with existing polling; session clearing removes both. Preserve launch request ID across uncertain response and poll results.
- [x] Run `npm run build`, `npm test`, `npm run format:check`; expect pass after formatting.

### Task 4: Documentation, validation and review

**Files:** README.md, docs/ACCEPTANCE.md, approved spec and this plan; built src/terminal_agent/web artifacts.

- [x] Update docs with project configuration, window creation, initial directory semantics and ungrouped assignment. Record actual validation scope.
- [x] Run full pytest, ruff check/format, compileall, smoke_server, frontend build/browser/format checks; expect pass.
- [x] Request fresh whole-change review; address substantive findings with regression tests. Verify final diff and leave implementation available in main workspace.

## Execution decisions

Native execution in this session; approval already supplied by user. No further process confirmation needed. Track progress in the plan-specific ignored ledger. Commit only the completed feature for local integration; no push or publication.
