# Windows Terminal AI Agent Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan task-by-task. Track verification below.

**Goal:** 交付需求文档第一版的窗口发现、保守任务闭环、飞书集成和本地 API。

**Architecture:** 端口隔离 Windows 输入与 UIA，SQLite 原子预留和事件去重。单个调度循环逐任务推进，通知 outbox 独立处理，不因网络错误阻塞终端监控。

**Tech Stack:** Python 3.12+, FastAPI, SQLite, pywin32, pywinauto, psutil, httpx, cryptography, pytest, ruff.

**Spec:** `docs/Windows_Terminal_AI_Agent_Requirements.md` 与 `docs/superpowers/specs/2026-11-10-terminal-agent-design.md`。

## Global Constraints

Windows；一个 Agent 对应一个独立 WT 窗口；只支持 Codex/Claude；低置信度不输入；不自动批准权限；不以静止判断成功；时区时间戳；重启不得重发。

## Review Focus

- HWND 复用、共享进程、多 Tab/Pane、UIA 读失败时不输入。
- 历史输出中的批准/错误词句不能直接当成当前交互状态。
- 等待审批、未知、超时和重启后不能让下一任务误入忙碌窗口。
- 飞书签名、事件与消息双重去重、空 allowlist、通知失败隔离。
- 焦点/剪贴板异常后的不确定发送不能重试正文。

## Tasks

- [x] 1. 模型、配置与持久化：先测任务历史、原子预留、事件去重和重启恢复，再实现；`python -m pytest tests/test_storage.py`。
- [x] 2. 识别与原生端口：先测身份/提示符/批准/未知与窗口复核，再实现；`python -m pytest tests/test_detector.py tests/test_windows.py`。
- [x] 3. 调度监控：先测中文多行发送、启动、执行后稳定完成、审批、超时、未知、关闭和预留释放，再实现；`python -m pytest tests/test_service.py`。
- [x] 4. 飞书与 API：先测签名/ACL/解析/去重/outbox/接口鉴权，再实现；`python -m pytest tests/test_feishu.py tests/test_api.py`。
- [x] 5. 文档与验收：配置模板、安装运行、飞书配置与安全边界、真实环境验收说明；全量 pytest、ruff、编译与原生只读诊断。

## Execution notes

- 使用用户指定的现有需求作为开发授权；不重复请求设计确认。空仓库在当前工作目录开发，无隔离并行修改需求，不创建 worktree。
- 各模块接口通过测试锁定；不提交或对外发布，保留工作区供用户审阅。
- Task 1–4：测试先运行出现缺失模块/行为失败，再实现为通过。SQLite 并发、事件原子去重、重启保留预留、真实 ASGI 路由均通过测试。
- Final review：独立 reviewer 确认三个 P1 问题（末尾提示符掩盖新错误、同 HWND 内覆盖层抢焦点、同 WT 进程内 HWND 重用）。已分别以新错误/历史错误、粘贴后对话框禁止 Enter、原生隐藏窗口属性生命周期及存储身份测试完成 RED→GREEN 修正。
- 补充验证：Agent 退出到 Shell、枚举失败时转待检查、Unicode 伪造事件、本地结果摘要不进入通知；均测试通过。
- 测试与验证结果见 `docs/ACCEPTANCE.md`；真实终端输入与飞书平台联调需按该清单现场验证，不以模拟测试冒充完成实机验收。
