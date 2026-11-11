# Local Web Console Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans. Implementation stays in the current workspace; the existing backend is uncommitted and this UI builds on it.

**Goal:** 将已确认的四页面中文管理界面集成到当前运行的本地服务。

**Architecture:** Vue 3 SPA，Element Plus 表单/抽屉，typed fetch 客户端，FastAPI 同源静态资源和 API，SQLite 保存设置覆盖项。

**Tech Stack:** Vue 3, TypeScript, Vite, Element Plus, Lucide icons, Playwright, FastAPI, SQLite.

**Spec:** `docs/superpowers/specs/2026-11-10-web-console-design.md`。

## Global Constraints

不改变安全输入原则；不暴露凭证；未知和过期状态不能发任务；用户已有后台运行在 8765，完成后更新该服务；真实浏览器验证不得创建会向已有终端输入的测试任务。

## Review Focus

- 401/断线后 UI 不显示错误的空闲状态、不保留前一登录用户的任务详情。
- 已有 Agent 匹配、Shell 启动和占用状态不能被任务表单绕过。
- 设置不返回密钥，未知字段拒绝，重启持久化。
- 取消不声称终止 Agent，释放包含人工确认。
- 静态页面不吞掉 API 404，Python wheel 包含全部构建资源。

## Tasks

- [x] 1. 后台：先测 GET/PATCH 设置和根页面，再实现白名单校验、SQLite 覆盖项、同源静态托管；pytest。
- [x] 2. 前端：建立 Vite/TS、API 类型与客户端、四页面、表单和详情；Playwright 先写行为场景并观察缺失界面失败，再实现。
- [x] 3. 验证：类型检查、构建、浏览器桌面/窄屏操作、完整 Python 测试和代码审查，修复实际问题。
- [x] 4. 交付：更新安装说明、构建资源打包；检查现有服务无活动任务后重启，验证根页面和真实读取接口。

2026-11-11 验证：pytest 93 通过，Playwright 9 通过；窄屏顶部栏调整后定向浏览器回归通过。生产构建、格式检查、wheel 静态资源和真实服务读取验证通过。审查发现的采样过期、置信度门槛和同一窗口 Agent 变化均有先失败后通过的浏览器回归。保留原生输入与飞书实机验收边界，见 `docs/ACCEPTANCE.md`。
