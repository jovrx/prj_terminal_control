# Feishu projects and editable shortcuts implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans; implement inline with one fresh whole-feature review.

**Goal:** 飞书卡片显示项目；所有分类快捷项名称和正文可配置保存。
**Architecture:** 扩展现有配置/加密存储和目录生成器，卡片复用项目展示函数，本地设置页编辑完整两组 Agent 目录。
**Tech Stack:** Python/Pydantic/SQLite, Vue/Element Plus, Playwright.
**Spec:** docs/superpowers/specs/2026-11-11-feishu-project-shortcuts-design.md

## Global constraints

- 不发送真实飞书测试消息，不向用户终端发送命令；保持现有任务/截图流程。
- 复用项目内既有 worktree；base 0c90290，主目录保持可运行。
- 每 Agent 三组，每组最多12项，名称40字，正文1000字。旧配置自动显示完整默认项；保存后允许空组。
- 新卡片固定配置快照；下拉采用索引，旧卡片兼容；实际正文决定清空确认与任务类型。

## Review focus

- 编辑后改名、删除、空组不能复活默认项。
- 配置变化后旧卡片不能用新正文替换用户原先看到的项目。
- 分组后翻页的目标、编号和私聊绑定不能串位。
- /clear 改名及 /new 放在任意分类仍须确认。
- 前端轮询不能覆盖未保存编辑，错误保存不能清空草稿。

### Task 1: Configuration, catalog and project cards

Files: config.py, feishu_settings.py, command_catalog.py, feishu_cards.py; tests/test_feishu_settings.py, test_command_shortcuts.py, test_feishu_cards.py.
Interfaces: FeishuSettings.shortcut_catalogs optional complete agent catalogs, public_feishu exposes effective editable catalogs; shortcut_catalog(agent,quick_tasks,configured=None) returns decorated copies; FeishuCards project text helper.

- [x] Add failing configuration persistence/migration/validation tests, implement bounded complete schema and effective catalogs.
- [x] Add failing snapshot, edited labels/content, long-more and reset tests, implement configured generation and pinned callback catalog.
- [x] Add failing project list/workspace/result/unassigned/grouped pagination tests and implement shared project display across target cards.
- [x] Run focused backend tests, Ruff, compileall.

### Task 2: Settings editor and acceptance

Files: frontend/src/components/FeishuSettings.vue, types.ts, frontend/e2e/console.spec.ts; README and docs/ACCEPTANCE.md; generated web assets.
Interfaces: complete shortcut_catalogs payload for Codex/Claude and native/tasks/git.

- [x] Add failing browser tests editing all categories and both agents, retaining drafts across polling, deleting/adding and saving/reopening.
- [x] Implement Agent/category selector plus editable name/content lists, persist returned catalog without poll overwrite.
- [x] Run browser suite, TypeScript/Vite, Prettier and full backend suite.
- [x] Request fresh review; fix substantive findings with regressions. Document final behavior.
- [x] Sync baseline-checked feature into main checkout, backup and reload idle exact service, verify existing tasks/bindings and live API, preserve user changes.
