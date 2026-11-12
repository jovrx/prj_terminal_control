# Feishu Compact Cards Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement inline; perform one independent final review.

**Goal:** 默认收起低频内容，保留任务输入与常用操作。
**Architecture:** Card 2.0 原生折叠；快捷面板仍在原 task_form 中，管理操作复用既有上下文和回调。
**Tech Stack:** Python、pytest、飞书 Card 2.0。
**Spec:** docs/superpowers/specs/2026-11-12-feishu-card-compact-design.md

## Global Constraints

- 不修改鉴权、去重、窗口身份校验、危险操作确认；不向真实飞书发送测试消息。
- 快捷项只预填；分类和状态刷新保留草稿；表单保持根级。
- 保护提示与原生命令语义保持可见；按钮最多两列。
- 不覆盖其他未提交改动；仅在空闲时考虑运行时更新。

## Review Focus

- 折叠内表单控件仍属于同一根级表单，所有交互控件有 name。
- 分类刷新保留正文，预填不执行，重渲染后去重仍成立。
- 长目录与别名可在详情核对，不把目录当真实窗口 cwd。
- 关闭保护和发送受阻原因不被折叠隐藏。
- 结果颜色准确区分成功、失败、等待，不将原生命令已发送描述为执行成功。

### Task 1: Compact card layout and draft-preserving status

**Files:** src/terminal_agent/feishu_cards.py、src/terminal_agent/feishu_terminal_controls.py；已有飞书卡片测试；README 对应卡片说明。
**Interfaces:** 新增 collapsed(title, elements, expanded=False)，复用所有现有 callback action 和上下文；状态按钮新增表单提交入口，旧 callback 继续支持。

- [x] 运行既有后端测试确认基线。
- [x] 添加状态刷新保留草稿的行为回归，运行确认失败。
- [x] 实现原生折叠、摘要与详情、输入优先及状态草稿保留；更新必要的旧布局断言。
- [x] 运行快捷项、终端管理与卡片回归；直接检查生成的 JSON（根级表单、折叠默认值、可见保护提示、按钮列数）。
- [x] 运行全套 pytest、Ruff 和 diff 检查；独立审查并修复实质问题。
- [x] 同步本次文件至主目录并复核，记录服务是否已加载新代码。

验证记录：草稿回归先失败（刷新后正文为空）再通过。相关四个模块100项通过，独立 reviewer 重跑100项通过并检查旧回调、连续刷新、分类和 JSON；未发现实质问题。全套 pytest 为367通过、1失败，失败为基线同一 test_tray.py::test_native_setup_failure_closes_controller_and_preserves_original_error：实际运行的托盘占用默认单实例 mutex，测试未进入模拟失败路径；仅在测试进程内用随机 mutex 名隔离后，该用例1项通过，未修改托盘代码。Ruff check/format 和 diff 检查通过。

生成 JSON 直接检查：默认操作卡片可见按钮15→3，结果卡片可见3个；三种快捷分类的表单均为根级、交互控件名称唯一、按钮最多两列、折叠不包含表单。审查修正：结果摘要使用任务原 Agent，避免原生命令发送后重新识别中显示为未知。

运行时检查：127.0.0.1:8765拒绝连接；实际托盘仍在，历史数据库有1个SENDING任务。此次只同步代码，不重启托盘、不改变历史任务状态，服务下次启动后加载新代码；真实飞书客户端渲染未验证。

同步完成：9个文件已同步（README仅替换本次两个段落，保留已有渠道修改），六个代码/测试文件与验证副本逐字节一致。主目录 diff --check 通过；备份位于 .superpowers/compact-cards-backup-20261112-103224。前端、配置、绑定与运行进程均未修改。
