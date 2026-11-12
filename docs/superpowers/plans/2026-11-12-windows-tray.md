# Windows resident tray implementation plan

> **For agentic workers:** superpowers:executing-plans inline, one fresh whole-feature review.

**Goal:** Windows 托盘常驻，菜单打开现有 Web 管理，支持无控制台启动。
**Architecture:** TrayController owns or attaches Uvicorn; native Win32 tray adapts callbacks; .pyw and GUI entrypoint use same configuration.
**Tech Stack:** Python / Win32 pywin32 / existing FastAPI+Uvicorn / Pillow icon.
**Spec:** docs/superpowers/specs/2026-11-12-windows-tray-design.md

## Global constraints

- Baseb93d490 reuse .worktrees/project-terminals on feat/windows-tray, main clean.
- No API token in URL/log/status, no duplicate automation instance, no input to existing terminals.
- Existing service attach-only; no external stop. Owned service stops gracefully after user confirmation.
- No automatic startup registry changes; native icon on interactive desktop.

## Review focus

- Auth failure/occupied port/slow service must not initialize a second controller/database.
- Repeated startup/retry/exit races never create duplicate servers or orphan owned workers.
- Service exit cleanup waits in-flight operations; external service survives tray close.
- Config-relative paths stable under double-click, IPv6/localhost URLs and pythonw sys.stderr None.
- UI stays responsive, Explorer restart restores icon, missing/invalid configuration visible without console.

### Task1: Service ownership and entrypoints

Files: new tray.py, __main__.py; tests/test_tray.py.
Interfaces: TrayController(settings, server_factory), connect(), snapshot(), request_close(); main(config_path=None).
- [x] Write RED behavior tests for attach/refusal/owned lifecycle/retry, URL/path/config and CLI dispatch.
- [x] Implement controller and no-console logging; focused tests GREEN.

### Task2: Win32 icon and launchers

Files: new tray_windows.py/assets/tray.ico, start-tray.pyw, pyproject.toml; tests/test_tray.py.
- [x] RED native menu routing/singleton/Explorer recreation and async close tests, implement hidden window + icon/menu.
- [x] Full regression, fresh review/fix pass, owned service integration and native attached-service acceptance (367 tests; native pythonw and wheel verified).
- [x] README/acceptance docs, wheel resources, commit and baseline-safe main sync, start resident attached tray and verify existing history/connection preserved (11 files synced; 28 tasks/configuration preserved; service identity unchanged; Feishu connected).
