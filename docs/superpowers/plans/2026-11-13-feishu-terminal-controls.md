# 飞书终端控制与占用截图 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 为飞书终端卡片增加真实的上/下/Esc 按键和窗口置顶切换，并允许活动任务占用的终端执行多屏历史截图。

**Architecture:** 在现有后台控制台输入边界中增加受限虚拟键注入，继续校验窗口身份、唯一控制台和输入模式。终端管理动作通过飞书卡片入队，由 outbox worker 调用 Manager；置顶状态读取真实 HWND 样式。多屏截图仅放宽任务状态门槛，保留窗口和截图期间并发保护。

**Tech Stack:** Python 3.12+, FastAPI, SQLite, PyWin32/ctypes, pytest, ruff, Pillow。

**Spec:** `docs/superpowers/specs/2026-11-13-feishu-terminal-controls-design.md`

## Global Constraints

- 按键只允许上、下、Esc 三种虚拟键，不激活前台窗口、不使用剪贴板、不创建任务。
- 所有动作必须重新核对目标窗口 HWND/PID/创建时间/窗口 token 和唯一控制台。
- 多屏截图最多三屏，内容或尺寸变化时停止拼接并尝试回到底部。
- 截图期间继续阻止发送任务和关闭窗口；任务状态和已保存的一屏截图不被修改。
- 不新增运行时依赖；Windows 原生行为通过现有 ctypes/PyWin32 边界实现。

## Review Focus

- 虚拟键请求包含未允许的键或空动作：拒绝且不写入控制台（Task 1）。
- 按键前后窗口身份、控制台归属或输入模式变化：中止，不报告成功（Task 1）。
- 置顶操作针对已替换 HWND：拒绝切换；重复切换反映真实 TOPMOST 状态（Task 2）。
- 活动任务/执行中/审批中的终端截图：允许进入截图，但变化时安全失败并恢复底部（Task 3）。
- 旧卡片、未授权私聊、重复事件：不执行按键、置顶或截图（Task 4）。

### Task 1: 后台真实虚拟按键

**Files:**
- Modify: `src/terminal_agent/console_input_probe.py`
- Modify: `src/terminal_agent/windows.py`
- Test: `tests/test_console_input.py`
- Test: `tests/test_windows.py`

**Interfaces:**
- `WindowsBackend.send_key(window: RawWindow, key: str) -> None` validates `key in {"up", "down", "esc"}` and invokes the isolated console probe.
- `console_input_probe.inject_key(window, key, expected_digest, backend, api) -> None` writes key-down/key-up `KEY_EVENT_RECORD`s to the verified console input queue.
- `ConsoleApi.write` continues accepting `KeyInput` records; add a key mapping with virtual-key codes `VK_UP=0x26`, `VK_DOWN=0x28`, `VK_ESCAPE=0x1B` and no Unicode character.

- [ ] **Step 1: Write failing tests** for key mapping, rejecting unsupported keys, and refusing injection when the screen digest or target identity changes.
- [ ] **Step 2: Run focused tests** with `pytest tests/test_console_input.py tests/test_windows.py -q`; verify the new tests fail before implementation.
- [ ] **Step 3: Implement the isolated key injection** with the same target discovery, attach/detach, console mode, and post-write identity checks as text input; key actions do not require foreground activation or clipboard access.
- [ ] **Step 4: Implement `WindowsBackend.send_key`** with exact key validation and a short subprocess boundary, returning only after the helper confirms both key records were written.
- [ ] **Step 5: Run focused tests** and confirm all pass.

### Task 2: 窗口置顶 Manager 与原生边界

**Files:**
- Modify: `src/terminal_agent/windows.py`
- Modify: `src/terminal_agent/service.py`
- Modify: `src/terminal_agent/feishu_cards.py`
- Test: `tests/test_windows.py`
- Test: `tests/test_service.py`
- Test: `tests/test_feishu_cards.py`

**Interfaces:**
- `WindowsBackend.is_topmost(window: RawWindow) -> bool` reads `GWL_EXSTYLE` and `WS_EX_TOPMOST` after identity validation.
- `WindowsBackend.set_topmost(window: RawWindow, enabled: bool) -> bool` applies `HWND_TOPMOST` or `HWND_NOTOPMOST` with `SetWindowPos`, revalidates, and returns the observed state.
- `Manager.set_topmost(terminal_id: str, enabled: bool) -> bool` resolves the current terminal under manager/store locks, rejects missing/invisible/closing targets, and delegates to the backend.

- [ ] **Step 1: Add failing native boundary tests** for read/toggle behavior, identity rejection, and observed state after `SetWindowPos`.
- [ ] **Step 2: Add failing Manager tests** for missing/closing targets and successful delegation.
- [ ] **Step 3: Implement native TOPMOST read/toggle** using `GetWindowLongPtrW` and `SetWindowPos` with `SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE`.
- [ ] **Step 4: Implement `Manager.set_topmost`** and return the backend's observed state.
- [ ] **Step 5: Extend card controls** with a real-time button labeled `置顶窗口` or `取消置顶`, queued through a new `topmost` payload; worker rechecks authorization and sends a refreshed workspace/result card with the observed state.
- [ ] **Step 6: Run focused tests** for Windows, Manager, and Feishu card controls.

### Task 3: 允许活动任务进行多屏截图

**Files:**
- Modify: `src/terminal_agent/service.py`
- Modify: `src/terminal_agent/feishu_cards.py` (only user-facing error/help copy if needed)
- Test: `tests/test_service.py`
- Test: `tests/test_feishu_cards.py`

**Interfaces:**
- Keep `Manager.history_screenshot(terminal_id: str, agent: str)` unchanged for callers; remove only the checks that reject `current_task_id`, `BUSY`, `APPROVAL`, and non-READY state.

- [ ] **Step 1: Add failing Manager tests** proving a reserved/busy terminal reaches `backend.history_screenshot`, while missing, invisible, stale, wrong-agent, multi-pane, and closed targets remain rejected.
- [ ] **Step 2: Run the focused service tests** and verify the new occupied-terminal case fails.
- [ ] **Step 3: Relax the state gate** while retaining present/visible/closing, agent match, fresh sample, and capture lock checks; capture the live screen before scrolling only to verify identity and single-pane safety.
- [ ] **Step 4: Add/adjust card-level coverage** for an occupied result/workspace requesting multi-screen capture and preserving the existing result screenshot.
- [ ] **Step 5: Run focused service and Feishu card tests** and confirm pass.

### Task 4: 集成回归与文档

**Files:**
- Modify: `README.md`
- Modify: `docs/superpowers/specs/2026-11-13-feishu-terminal-controls-design.md` if implementation details require clarification
- Test: `tests/test_feishu_cards.py`, `tests/test_feishu_terminal_controls.py`

- [ ] **Step 1: Add integration tests** for button labels, queued action payloads, authorization, duplicate event idempotency, and refreshed card state.
- [ ] **Step 2: Update README** to document the three key buttons, TOPMOST toggle, and that multi-screen capture is available while a task is running but may stop on changing content.
- [ ] **Step 3: Run the full verification suite:**
  - `\.venv\Scripts\python -m pytest -q`
  - `\.venv\Scripts\python -m ruff check src tests`
  - `\.venv\Scripts\python -m ruff format --check src tests`
  - `\.venv\Scripts\python -m compileall -q src`
- [ ] **Step 4: Review the diff** for credential leakage, accidental foreground activation, and unchanged task/close protections.
