export type MessageChannelId = 'dingtalk' | 'qq' | 'wechat' | 'wecom'
export interface MessageChannelSettings {
  enabled: boolean
  app_id: string
  agent_id: string
  bridge_url: string
  bridge_port: number
  allowed_users: string[]
  allowed_chats: string[]
  configured: boolean
  app_secret_configured: boolean
  access_token_configured: boolean
  verification_token_configured: boolean
  encrypt_key_configured: boolean
}
export interface MessageChannelStatus {
  state: string
  paired_count: number
  reply_failed?: boolean
  pending_replies?: number
  last_event?: string
}
export interface MessageChannelsResponse {
  settings: Record<MessageChannelId, MessageChannelSettings>
  status: Partial<Record<MessageChannelId, MessageChannelStatus>>
}
