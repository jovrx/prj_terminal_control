# Feishu Settings Implementation Plan

**Goal:** 在设置页配置飞书接收任务并立即生效。
**Architecture:** Vue 表单、鉴权 PATCH、SQLite DPAPI 加密、现有接收/通知对象同步切换。
**Tech Stack:** Python/FastAPI/SQLite/pywin32、Vue/Element Plus。
**Spec:** `docs/superpowers/specs/2026-11-11-feishu-settings-design.md`

原地维护现有未提交工作，不创建 worktree、不自动提交；按用户请求在本轮完成实现和验证。

- [x] 后端回归先失败：鉴权、密钥不回显、加密重启恢复、热更新事件接收、名单拒绝、清空与校验无泄漏。
- [x] `feishu_settings.py` 实现模型/安全输出/DPAPI；`storage.py` 独立记录；`api.py` 同步切换配置与 worker。
- [x] 浏览器回归先失败：填写保存、密钥清空/保留、回调说明、真实终端消息模板。
- [x] 新增 `FeishuSettings.vue`，设置页接入终端列表；状态与编辑字段完整映射，避免轮询覆盖未保存表单。
- [x] 全套 pytest、浏览器测试、格式/类型/构建；更新文档；无活动任务后更新服务并只读验证。

重点检查：保存失败不改变现有凭证；无授权名单不接任务；错误无密钥；事件不混用新旧配置；旧应用 token 不复用；不把本机配置齐全标成外部已连通。
