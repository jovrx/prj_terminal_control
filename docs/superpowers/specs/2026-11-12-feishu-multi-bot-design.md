# 多飞书机器人

后台「消息通道 → 飞书」提供紧凑的机器人列表，显示名称、启用状态、连接状态和配置入口；每次仅展开一个机器人配置。支持添加、重命名、启用、停用和删除附加机器人。现有配置自动保留为不可删除的默认机器人，可停用。

所有机器人运行相同的卡片、项目创建、目录选择、终端管理及任务操作。快捷命令只配置一次，所有机器人立即共用。凭证、白名单、私聊绑定、连接状态独立；任务响应通过发起操作的机器人返回，不群发。全局旧通知仅由默认机器人发送。仍遵守共享终端的任务占用保护。

## 数据与接口

- `Settings.feishu` 保留默认配置；配置新增 `name`、`enabled`，附加机器人保存于 `Settings.feishu_bots`，每项具有稳定的 `bot_id`。
- 配置持久化为 DPAPI 加密的版本化集合，兼容旧单机器人密文；响应不回显密钥，留空保留，显式清空删除。
- `Preferences.feishu` 保留；新增 `feishu_bots` 数组包含默认机器人（`bot_id: default`）和附加机器人，每项为完整 public_feishu 数据加 bot_id/name/enabled。
- POST `/api/settings/feishu/bots`；PATCH/DELETE `/api/settings/feishu/bots/{bot_id}`；POST/DELETE `/api/settings/feishu/bots/{bot_id}/pairing`。
- PATCH `/api/settings/feishu/shared` 只接受 quick_tasks、shortcut_catalogs。配置写入接口返回完整 Preferences；创建返回 201。POST pairing 返回 `{command}`，沿用原绑定命令响应。
- 旧配置、绑定、状态接口保留兼容。`RuntimeStatus.feishu_connections` 数组各项为 bot_id/name/enabled/state/last_event/paired_count/reply_failed。
- 默认回调仍为 `/feishu/events`；附加机器人 `/feishu/bots/{bot_id}/events`。停用机器人不消费事件、无网络发送；删除或更换凭证使旧排队回复失效。
- 非空 App ID 必须唯一；活动任务期间禁止配置写入。删除机器人撤销其绑定及未发送操作。

## 界面

顶部简短说明共用功能。列表选中后编辑，凭证与连接为核心内容，进阶设置和接入指引折叠；共用快捷命令单独折叠，避免重复多份。轮询不覆盖未保存输入。兼容 390px 窄屏。
