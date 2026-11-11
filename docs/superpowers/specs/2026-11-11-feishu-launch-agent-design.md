# 新建终端选择 Agent

用户要求：飞书新建终端除项目外可选择 Agent，命令使用后台配置；先进入项目工作目录再运行 Agent。

方案：复用已有 codex_command / claude_command 和原生窗口启动边界，在新窗口启动脚本中设置 LiteralPath 后执行配置命令。相比创建后模拟输入，启动脚本不依赖焦点，也不会误触现有窗口；无需新增第二套命令配置。

表单增加 Codex / Claude / 仅打开终端，默认 Codex；旧表单无 Agent 字段仍只打开 Shell。未分组沿用服务目录。后台处理时读取当前配置，首次创建持久化 agent 和 startup_command 快照；重复请求不再次启动，改变 Agent 的重复请求拒绝。配置命令为受信任本机配置，卡片仅传 Agent 类型，不能传任意启动命令。

PowerShell 使用 UTF-16LE EncodedCommand 包装，LiteralPath 转义单引号，Set-Location -ErrorAction Stop 成功后才运行配置命令，兼容中文、空格、分号与引号。保留独立窗口、随机标识、目录变更拒绝、异步鉴权和过期保护。状态卡片显示所选 Agent，窗口创建成功不等同于 Agent 已就绪，后续识别仍用原逻辑。

范围仅为飞书新建流程及共用创建后端；Web 页面布局沿用当前逻辑。测试原生边界、真实 PowerShell 脚本执行顺序、卡片到 Manager 全流程、持久迁移、去重与配置更新。实机仅使用自建临时 Shell 和无害测试命令，不启动付费 Agent 或操作已有窗口。
