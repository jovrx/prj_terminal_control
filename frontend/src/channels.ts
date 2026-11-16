import type { Component } from 'vue'
import type { Preferences, RequestApi, RuntimeStatus, Terminal } from './types'
import FeishuChannel from './components/FeishuChannel.vue'
import MessageChannel from './components/MessageChannel.vue'
import type { MessageChannelId } from './channelTypes'

// Each channel adapts shared console data to its own settings and API inside its component.
export interface ChannelContext {
  data: Preferences
  online: boolean
  hasActiveTasks: boolean
  request: RequestApi
  terminals: Terminal[]
  runtime: RuntimeStatus | null
}

interface ChannelDefinition {
  id: string
  name: string
  description: string
  component: Component
  props?: { channel: MessageChannelId; name: string }
}

export const channelDefinitions: readonly ChannelDefinition[] = [
  {
    id: 'feishu',
    name: '飞书',
    description: '通过飞书机器人接收任务、操作终端并获取执行结果。',
    component: FeishuChannel,
  },
  ...(
    [
      ['dingtalk', '钉钉', '通过钉钉 Stream 机器人接收任务、操作终端并回传结果。'],
      ['qq', 'QQ', '通过本机 OneBot QQ 桥接接收任务、操作终端并回传结果。'],
      ['wechat', '个人微信', '通过本机 WeChatFerry 桥接接收任务、操作终端并回传结果。'],
      ['wecom', '企业微信', '通过企业微信自建应用接收任务、操作终端并回传结果。'],
    ] as const
  ).map(([id, name, description]) => ({
    id,
    name,
    description,
    component: MessageChannel,
    props: { channel: id, name },
  })),
]
