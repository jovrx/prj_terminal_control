# History Pagination Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 飞书长截图支持每次向前补截三屏，分段发送并累计计数。
**Architecture:** 在采集结果中返回可序列化续截游标，跨辅助进程传递并保存在现有卡片上下文；每段独立校验、恢复、上传。
**Tech Stack:** Python、Pillow、Windows UIA、SQLite、飞书Card 2.0。
**Spec:** docs/superpowers/specs/2026-11-13-history-pagination-design.md

## Global Constraints

- 每次最多三屏；保留30秒采集与10秒独立恢复、像素和上传上限。
- 续截只发新增像素，内容、几何、窗格变化拒绝续截并提供重新开始入口。
- 到顶隐藏按钮；保留绑定、任务路由与过期校验，重复点击同一续截卡片只执行一次。
- 主目录存在其他未提交工作：在项目内隔离工作区带入基线，完成后校验原文件未并发改变再同步本次文件；不提交无关工作。

## Review Focus

- 刚好第三屏到顶时立即隐藏按钮。
- 输出变化、缓冲区裁剪或同HWND替换窗格不能续用旧位置。
- 续截失败、上传失败与独立恢复失败不能谎报成功。
- 相同续截按钮不同事件双击、他人点击、绑定撤销不能泄露或重复采集。
- 第6/9屏仍有逐行连续性，且不会重新上传最初三屏。

### Task 1: 原生续截与跨进程游标

**Files:** src/terminal_agent/scrollshot.py、scrollshot_probe.py、windows.py、service.py；tests/test_scrollshot.py。
**Interfaces:** capture_history(viewport, pages=3, *, cursor=None) -> CaptureResult(png,pages,cursor,reached_top)；Manager.history_screenshot(terminal_id,agent,*,cursor=None)；WindowsBackend.history_screenshot(window,*,cursor=None)。

- [x] 写并运行失败测试：连续三段像素无重漏；短历史与恰好到顶；跨段内容/尺寸变化恢复底部并拒绝；辅助进程传递游标与变化错误。
- [x] 实现游标、精确行定位、有限全文指纹与元数据传递；保留单次采集上限。
- [x] 运行tests/test_scrollshot.py：29项通过。

### Task 2: 飞书续截入口与交付

**Files:** src/terminal_agent/feishu_cards.py；tests/test_feishu_cards.py；README.md。
**Interfaces:** 消费Task 1的cursor/reached_top；卡片上下文新增history_cursor/history_pages，继续使用history_screenshot动作。

- [x] 写并运行失败测试：按钮续截到6/9屏、只上传新增图、到顶隐藏、重复点击幂等、过期/撤销/他人禁止、内容变化重新开始。
- [x] 实现续截卡片、累计数、错误恢复入口；更新使用说明。
- [x] 运行飞书与采集测试，再运行完整pytest和Ruff：555项通过，2条既有依赖警告，Ruff通过。
- [x] 审查本次差异，必要修复并复验；原文件哈希核对后同步主目录。

## Progress

- Ruling: 采用本会话直接实施；用户已明确批准推荐设计并要求修改，不增加执行方式确认。隔离区带入现有修改，完成后只同步本次文件，不提交其他工作。
- Pre-flight: Task 2消费Task 1的可序列化cursor/reached_top；首次调用省略cursor参数，兼容现有一屏与三屏接口。
- Task 1 complete: 8项游标/像素失败回归及2项原生传输失败回归转绿，采集测试29项通过。
- Task 2: 新卡片曾被旧统一kind校验拦截，已限制性放行history_screenshot；全量回归发现一个旧SimpleNamespace测试桩遗漏新字段，改为真实CaptureResult。
- Review fix: 续截失败释放页claim且投递UUID固定，capture/upload/send三种失败回归先红后绿；独立复核无剩余重要问题。目标测试101项通过。
- Native: 专用窗口三段各3屏通过，第三段到顶，三次恢复底部且自建窗口已关闭。
- Runtime ruling: 现有服务有两项RUNNING任务，不重启或中断跟踪；同步代码后在交付中明确需稍后重启生效。

- Task 2 complete: 全量555项通过、Ruff通过，12个本次文件已校验原始哈希后备份并同步主目录。主目录101项目标回归与Ruff复验通过，HTTP200、监控无错误、飞书connected；服务未重启。
- Follow-up: 用户明确要求重启服务。已备份SQLite，通过托盘正常退出重启，确认HTTP200、监控无错误、两个飞书机器人connected；配置、绑定、项目与58条任务保留。重启时1项RUNNING任务按恢复规则转为NEEDS_MANUAL_CHECK，原终端身份保留。
