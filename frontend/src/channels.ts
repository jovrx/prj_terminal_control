import type { Component } from 'vue'
import type { Preferences, RequestApi, RuntimeStatus, Terminal } from './types'
import FeishuChannel from './components/FeishuChannel.vue'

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
}

export const channelDefinitions: readonly ChannelDefinition[] = [
  {
    id: 'feishu',
    name: '飞书',
    description: '通过飞书机器人接收任务、操作终端并获取执行结果。',
    component: FeishuChannel,
  },
]
