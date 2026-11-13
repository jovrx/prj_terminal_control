# Screenshots and themes implementation plan

Goal: 飞书一屏起步连续向上查3页，后台默认跟随系统并可选择配色。
Spec: docs/superpowers/specs/2026-11-13-screenshots-themes-design.md

## Constraints
保留任务完成截图、授权/路由校验与原生恢复机制；不发送真实飞书消息或向用户终端输入。
## Review focus
到顶零新增图、重复点击、已保存结果与当前历史区别、存储不可用、系统模式实时更新、窄屏及控件可读性。

## Task 1: 飞书入口与连续截图
- [x] 添加单屏游标、到顶和截图卡片续查回归，运行确认失败。
- [x] scrollshot.py / scrollshot_probe.py / windows.py 传递pages=1以原子建立单屏游标；到顶不显示续查。
- [x] feishu_cards.py 删除管理区多屏入口，单屏图下生成续查上下文，history worker沿用游标和幂等保护；统一按钮文案。保持回车固定在快捷面板。
- [x] 运行飞书、采集与服务测试，检查实际生成卡片。

## Task 2: 后台主题
- [x] 添加浏览器回归：系统默认/实时变化、手动保存与刷新、存储失败。
- [x] 新增theme.ts和ThemePicker.vue，接入登录页与管理页；共享CSS变量覆盖全页面和Element Plus。
- [x] 浏览器全套、构建、格式检查与视觉检查。

## Task 3: 交付
- [x] 全量pytest、Ruff、差异检查与独立代码审查。
- [x] 更新README与验收记录；校验主目录基线后同步源码与构建资源。无活动任务时备份后正常重启服务。


Review fix: 首次截图必须同次绑定游标，防止其后新增输出导致首次续查漏行；已保存结果的当前历史另起计数。新增失败回归已复现，修复后验证。成功/就绪状态使用独立语义色，不随装饰配色变色；对比度与语义色浏览器回归先失败再修复。

Final checks: pytest 572 passed (2 existing dependency warnings); Edge 34 passed; Vite production build, Ruff and changed-file Prettier passed.

Live verification fix: nonempty task table leaked absolutely positioned hidden header outside its scroll container at 390px. Added position:relative to the scroll container; browser regression RED (555px document) → GREEN (390px).
