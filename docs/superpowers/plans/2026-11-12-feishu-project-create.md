# Feishu Project Creation Implementation Plan

> **For agentic workers:** Execute inline with superpowers:executing-plans and one independent final review.

**Goal:** 飞书内选择托管机器目录、新建项目并持久化上次使用目录。
**Architecture:** FeishuProjectControls 负责卡片、回调和 worker；Store 原子保存项目、流程去重和会话目录偏好；复用既有项目与终端流程。
**Tech Stack:** Python 3.12、SQLite、Card 2.0、pytest。
**Spec:** docs/superpowers/specs/2026-11-12-feishu-project-create-design.md

## Global Constraints

- 不创建磁盘目录、不自动开终端、不改变已有任务、绑定或配置。
- 文件系统访问在回复 worker；回调只校验上下文和短选项。
- 目录与名称复用 ProjectRequest / normalize_directory。
- 记住成功创建项目的完整目录，按 app/user/chat 隔离并跨重启保存。
- 旧流程、重复事件和网络重试不重复创建，取消与撤权使排队请求失效。

## Review Focus

- 子目录多页、空目录、文件与权限错误、磁盘根及失效默认路径。
- 中文、空格、长路径及伪造选项，不把路径拼入 shell 命令。
- 浏览保留项目名，创建使用表单显示的当前路径。
- 事务前再次核对绑定，创建与记忆与去重同事务提交。
- 成功、失败与重复点击后的提示和后续新建终端入口。

### Task 1: Storage and complete Feishu flow

**Files:** 新增 src/terminal_agent/feishu_projects.py、tests/test_feishu_projects.py；修改 storage.py、feishu_cards.py、feishu_terminal_controls.py、api.py 与 README。
**Interfaces:** FeishuProjectControls.handle(settings, header, event, context, token, operation) / deliver(settings, payload, notifier)；Store.last_feishu_project_directory(app_id, user_id, chat_id) / create_feishu_project(app_id, user_id, chat_id, submission, name, directory, directory_key)。

- [x] 写端到端临时目录/数据库行为测试，确认缺少新建项目入口而失败。
- [x] 实现存储迁移、原子记忆和去重，以及后台目录浏览、表单与项目创建。
- [x] 验证分页、跨磁盘/路径跳转、草稿、不可访问目录、默认回退、重启、取消、撤权和重复点击。
- [x] 全套 pytest、Ruff、JSON结构和独立审查。
- [x] 文档、备份、增量同步主目录并核对运行时是否生效。

针对性测试22项通过，包括真实应用回复 worker 接线（临时数据库、模拟外部网络边界）、事务写失败整体回滚、已删除项目与跨会话去重拒绝。独立审查在21项时重跑全部通过，未发现实质问题。额外核对官方 input 文档后补上1000字符平台限制，回归先以4096参数失败，再修正控件与服务端验证后通过。

JSON检查：一个根级表单、交互 name 唯一、表单按钮统一 submit、折叠不内嵌表单、操作最多两列、分页卡片小于30KB。真实客户端渲染与投递未验证，没有向真实飞书发测试内容。

最终全套390项通过、两条既有第三方warning，Ruff check/format、diff --check通过。测试进程显式将本worktree的src置前；托盘单实例mutex仅在测试进程中替换为随机名，避免实际托盘影响既有清理用例，产品代码未改动。常规pytest先前387通过/1项该既有mutex冲突，补充接线与平台约束测试后完整重跑为390通过。

真实库只读快照升级验证通过：构造新版Store后原有所有表的行保持逐行一致，新增目录偏好和创建去重表；未写真实数据库，临时快照已删除。

运行时：本机服务HTTP200，飞书长连接connected，仍有1个RUNNING任务；服务由托盘进程承载，本次不重启运行进程。代码同步后需在空闲时重新启动托盘/管理服务，再发送“终端”打开新卡片。

同步完成：本次9个文件已同步到主目录，README仅插入两个功能段落，保留启动脚本与渠道文档修改；四个已有源文件与四个新文件核对一致。备份 .superpowers/feishu-project-create-backup-20261112-131913，未更改运行进程、真实配置或数据库。主目录Ruff与diff检查通过。
