# Feishu Agent launch implementation plan

> **For agentic workers:** Use superpowers:executing-plans inline, with one fresh whole-branch reviewer.

**Goal:** 新建终端选择 Agent，先进入项目目录再执行后台命令。
**Architecture:** Form -> durable launch snapshot -> native encoded PowerShell startup; existing no-agent creation remains Shell.
**Tech Stack:** Python / SQLite / Feishu Card 2.0 / PowerShell / Windows Terminal.
**Spec:** docs/superpowers/specs/2026-11-11-feishu-launch-agent-design.md

## Global constraints

- Reuse .worktrees/project-terminals, base942d608, preserve main dirty changes.
- Agent type only codex / claude / None, commands resolved server-side from current Settings.
- Never send input to existing terminals; first cwd succeeds then command; never repeat a reserved launch.

## Review focus

- Directory contains Chinese, apostrophes, semicolons or PowerShell metacharacters: literal cwd, one window.
- Stale forms, forged agent/command values, config changed while queued: validate type and use backend config.
- Repeat/restart with changed command or different agent: no duplicate; mismatch rejected.
- Legacy launch migration: all rows and nullable project behavior retained.
- Command failing or cwd disappearing: no false Agent-ready claim, no fallback execution in wrong directory.

### Task 1: Durable native Agent startup

Files: projects.py, storage.py, service.py, windows.py, api.py; tests/test_agent_launch.py.
Interfaces: TerminalLaunchRequest.agent, Manager.create_terminal(..., agent=None), Store.reserve_launch(..., agent=None, startup_command=''), WindowsBackend.launch_terminal(directory, marker, command=None).
- [x] Write and observe failing tests for configured command snapshots, idempotency/restart/type mismatch, old schema, API validation and actual encoded PowerShell cwd/order/metacharacters.
- [x] Implement minimal changes; focused tests and Ruff pass.

### Task 2: Feishu selection and delivery

Files: feishu_terminal_controls.py; tests/test_feishu_terminal_controls.py.
- [x] Write RED then implement select options, validated queued type, configured command resolution, status labels, old-form fallback and forged input refusal.
- [x] Full pytest, Ruff/compile/diff; fresh final review and fixes; owned native acceptance.
- [x] Document, commit, baseline-safe backup/sync, idle reload, verify historical data and Feishu connection.
