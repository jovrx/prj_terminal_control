# Terminal Result Screenshot Implementation Plan

**Goal:** 完成时捕获目标终端，并在现有任务详情展示和下载。

**Architecture:** HWND 窗口采集子进程，SQLite BLOB，Bearer 图片接口，Vue Blob 预览。

**Spec:** `docs/superpowers/specs/2026-11-11-terminal-result-screenshot-design.md`

- [x] 先写完成截图、截图失败、认证读取和页面预览的失败回归。
- [x] 实现窗口专属 PNG 采集、身份核对、限时和资源释放；实机只读验证。
- [x] 实现截图持久化及状态、认证图片接口；完成判定释放前截图。
- [x] 实现认证二进制客户端、详情预览/下载和无图提示；文字摘要折叠为补充。
- [x] 运行 Python 和浏览器测试、构建、文档更新；检查活动任务后更新运行服务并验证。
