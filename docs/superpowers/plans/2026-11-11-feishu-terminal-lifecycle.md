# Feishu terminal lifecycle plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans; implement inline and one fresh final reviewer.

**Goal:** 明显区分飞书项目分组，支持选项目新建与二次确认关闭终端。
**Architecture:** 新增 feishu_terminal_controls.py 隔离生命周期卡片/回调/异步投递，复用创建记录与 Manager，Store 关闭请求表提供幂等性及任务保护，WindowsBackend 正常窗口关闭。
**Tech Stack:** Python, SQLite, Feishu Card 2.0, Windows UIA/WM_CLOSE.
**Spec:** docs/superpowers/specs/2026-11-11-feishu-terminal-lifecycle-design.md

## Global constraints

- base2570b52，复用项目内 worktree，新功能分支；保留主目录已有快捷配置修改。
- 创建项目或未分组；项目目录由服务器决定，未分组为服务工作目录。
- 关闭需警示与二次确认、绑定/身份检查、持久去重，禁止强杀或输入终端命令。
- 回调只排队，120秒过期，任务/截图/关闭排他，单tab/pane保护。

## Review focus

- 多次点击、重启及请求结果不明不能重复启动/关闭。
- 旧库launch迁移不丢数据，未分组可创建并归属NULL。
- 用户确认的是哪个实际窗口，复用/切换pane后必须拒绝。
- 关闭后任务保护须持续到确认窗口消失，不能在系统弹窗仍打开时发送。
- 绑定撤销、目录变化、分页选项篡改及排队过期不触碰窗口。

### Task 1: Native lifecycle and storage

Files: storage.py/service.py/windows.py; new tests/test_terminal_lifecycle.py.
Interfaces: Manager.create_terminal(None,...), Manager.close_terminal(terminal_id,request_id,identity), Store claim/finish_close and guard; backend.close_terminal(window).

- [x] 写失败测试：nullable launch旧库迁移、未分组目录和关联、重复关闭/重启、预留任务/任务提交保护、窗口替换、原生多pane及WM_CLOSE。
- [x] 实现最小持久化/Manager/native关闭，运行专项测试、Ruff。

### Task 2: Feishu lifecycle and group styling

Files: new feishu_terminal_controls.py, feishu_cards.py, api.py, new tests/test_feishu_terminal_controls.py.
Interfaces: controls.handle(settings,header,event,context,token,operation,form_action) -> response or None; controls.deliver(settings,payload,notifier,manager).

- [x] 写失败测试：分组色块/分隔、新建表单项目目录与未分组/空项目、重复确认、关闭确认/取消/过期/撤销、固定窗口身份与状态反馈。
- [x] 实现生命周期卡片和异步分发并接入现有工作线程。
- [x] 全量后端回归、编译/Ruff，独立审查并修复实质问题；专用空Shell实机验收。
- [x] 更新文档，备份并按基线同步主目录，空闲重启、检查原任务/配置/飞书连接。
