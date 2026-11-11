# Feishu project assignment and single-screen diagnosis plan

> **For agentic workers:** superpowers:executing-plans inline, one fresh final review.

**Goal:** 分配现有终端项目，并修正无可滚动历史时的多屏误报。
**Architecture:** TerminalControls归属表单复用Store.assign_project；截图沿用真实视口，按实际pages说明结果。
**Tech Stack:** Python / FeishuCard2 / SQLite / WindowsUIA.
**Spec:** docs/superpowers/specs/2026-11-11-feishu-assign-project-scrollshot-design.md

## Global constraints

- Base4521f0f, reuse .worktrees/project-terminals; preserve main prior dirty files.
- Assignment is metadata only, no cd/input/windowlaunch, task history remains.
- Never invent missing screenshots or claim full TUI history when UIA only exposes viewport.

## Review focus

- Wrong/revoked/expired context must never assign.
- Replaced/closed window or concurrent project change must not overwrite current assignment.
- Forged/off-page/deleted project rejects, old form replays do not overwrite.
- Busy terminal grouping retains tasks and reservations.
- One captured screen distinguished from actual multi-screen success; no false promise of retroactive history.

### Task 1: Project assignment

Files: feishu_terminal_controls.py/feishu_cards.py; tests/test_feishu_terminal_controls.py.
- [x] RED tests for entrypoints, project/ungrouped/pagination, metadata-only behavior and guards/replays.
- [x] Implement pinned paginated form and synchronous metadata assignment; focused tests.

### Task 2: Screenshot diagnosis and verification

Files: feishu_cards.py; tests/test_scrollshot.py/tests/test_feishu_cards.py.
- [x] RED one-screen notice test, implement truthful diagnostic including Codex launch hint.
- [x] Owned native primary-vs-alternate-buffer acceptance; fullsuite/Ruff/compile/diff, final review.
- [x] Resolve user's startup-command preference, document/commit, baseline-safe backup/sync, idle reload and data/connection verification.
