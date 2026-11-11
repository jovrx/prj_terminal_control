# Multi-screen screenshot implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans; implement inline, test first and request one fresh final review.

**Goal:** 保留单屏截图，在飞书卡片增加最近三屏真实拼接长图，滚动结束回到底部。
**Architecture:** 独立 UIA 视口适配器与拼接模块，WindowsBackend 辅助进程边界，Manager 并发保护，复用飞书上传/私聊卡片。
**Tech Stack:** Python, pywinauto UIA, Pillow, SQLite, existing Feishu cards.
**Spec:** docs/superpowers/specs/2026-11-11-multiscreen-screenshot-design.md

## Global constraints

- 默认完成截图和查看截图保持一屏。
- 手动获取当前终端最近三屏，去掉重叠，从上到下排列，最终回到底部并核验。
- 不发送键盘或终端命令，身份变化拒绝操作，故障仍尝试恢复。
- 复用项目内现有隔离 worktree，不修改或丢弃当前项目已有项目终端功能。

## Review focus

- UIA 行高、缩放及半行边界导致接缝重复或漏行。
- 异常/超时必须有独立恢复路径，恢复失败不能被掩盖。
- 已绑定私聊撤销、重复回调、任务占用与滚动之间的竞态。
- 不足三屏、替代屏幕无历史、历史输出变化必须如实处理。
- 过大图片限制与飞书图片上传边界。

### Task 1: Native capture and restoration

Files: new scrollshot.py, scrollshot_probe.py, tests/test_scrollshot.py; modify windows.py, service.py.
Interfaces: capture_history(viewport, pages=3) → CaptureResult(png, pages); WindowsBackend.history_screenshot(window), Manager.history_screenshot(terminal_id, agent).

- [x] Write failing tests using synthetic row images and viewport positions for three screens, short history, early stop, exceptions, restoration, output/size changes, PNG limits.
- [x] Implement bounded capture, pixel-row overlap removal and guaranteed finally restore; add UIA adapter that reads actual visible ranges and scrolls by visual rows.
- [x] Write failing native-boundary timeout/identity and Manager exclusion tests, implement isolated helper plus independent restore helper.
- [x] Run focused tests, then full pytest/Ruff/compileall.

### Task 2: Feishu button and delivery

Files: feishu_cards.py, api.py, tests/test_feishu_cards.py.
Interfaces: callback operation history_screenshot, queued payload history_screenshot=context + request_id + queued_at; FeishuCards.deliver_history_screenshot(settings,payload,notifier,manager).

- [x] Write failing tests for workspace/result buttons, async callback, authorization, duplicate event, live current-window semantics, failures and revocation.
- [x] Add button and manager-based async delivery, show actual page count/current-history scope and explicit restoration errors.
- [x] Preserve existing screenshot behavior and full card layout tests; run full tests.

### Task 3: Acceptance and delivery

- [x] Document user flow and actual verified limits; request fresh read-only code review, fix substantive findings with regressions.
- [x] Verify with a dedicated owned history window, capture and independently confirm bottom restored; never scroll user windows or send test Feishu messages.
- [x] Sync only new feature files into original checkout after checking baseline bytes; reload exact idle service preserving database and tasks; verify live APIs and original task records.
