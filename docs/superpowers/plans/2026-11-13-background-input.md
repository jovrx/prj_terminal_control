# Background input implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans inline, task by task.

**Goal:** Existing Windows Terminal sessions receive commands and tasks without foreground activation.

**Architecture:** A bounded child helper discovers a console by its owner HWND, validates window/process lifetime and current UIA, writes native Unicode console records, then checks again before submitting. The parent keeps its task guard and input lock.

**Tech Stack:** Python 3.12, pywin32, ctypes, psutil, existing UIA helpers and pytest.

**Spec:** docs/superpowers/specs/2026-11-13-background-input-design.md

## Global constraints

- Preserve existing sessions; no foreground activation, clipboard access, or automatic fallback/retry.
- Keep window lifetime/PID creation checks, single-pane/readable/overlay guards, and task reservation behavior.
- Do not send test input to user sessions or test messages to Feishu.
- Work in .worktrees/background-input, carrying the previous uncommitted fixes unchanged.

## Review focus

- Shared WT PID must not select another window's console: native ownership and uniqueness tests.
- Supplementary Unicode must survive: adjacent UTF-16 record tests and real composer smoke.
- Multiline text must not execute each line: Shift+Enter record tests and real composer smoke.
- Failed/partial paste must never receive Enter: write failure, mode change, overlay and timeout tests.
- A frontend/root privilege mismatch must fail before input: no exact attached console tests.

### Task 1: Native console helper

Files: create src/terminal_agent/console_input_probe.py and tests/test_console_input.py.

- [x] Write and run failing tests for Unicode records, multiline separators, unsupported controls, ownership discovery and guarded write/submit behavior.
- [x] Implement ConsoleApi, input_records(text), discover_console(window, api), and inject(window, text, expected_digest, settle, backend, api).
- [x] Run targeted tests; exercise a disposable native console and test Codex window.

### Task 2: Default backend routing

Files: modify src/terminal_agent/windows.py and tests/test_windows.py; preserve legacy foreground tests explicitly.

- [x] Write and run failing tests proving default send accepts background safe screens and never activates or touches clipboard; rejects unsafe/different text, partial/failed helper and timeout without retry.
- [x] Route send through the helper using stdin JSON, bounded timeouts, sanitized diagnostics and the existing input lock. Keep foreground code explicitly named send_foreground with no automatic calls.
- [x] Run input, service and full regression suites; real local command smoke verifies submit and unchanged foreground/clipboard.

### Task 3: Review and apply

Files: README.md and docs/ACCEPTANCE.md.

- [x] Document behavior and concrete unsupported inputs; obtain read-only independent review and resolve findings.
- [x] Run pytest, Ruff and diff whitespace checks.
- [ ] Synchronize only changed files after checking main-workspace baseline hashes. Back up DB; with no active managed task, gracefully reload service; confirm task states and both Feishu connections.

Implementation commits are deferred so carried user changes remain unstaged and separable. This is an agent workflow decision, not a new permission gate.
