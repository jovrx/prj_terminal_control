<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  ElButton,
  ElCheckbox,
  ElForm,
  ElFormItem,
  ElInput,
  ElInputNumber,
  ElMessageBox,
} from 'element-plus'
import type { ChannelContext } from '../channels'
import type {
  MessageChannelId,
  MessageChannelSettings,
  MessageChannelStatus,
  MessageChannelsResponse,
} from '../channelTypes'
import { message } from '../domain'
import StatusBadge from './StatusBadge.vue'

const props = defineProps<ChannelContext & { channel: MessageChannelId; name: string }>()
const emit = defineEmits<{ saved: [] }>()
const config = ref<MessageChannelSettings | null>(null)
const loadedStatus = ref<MessageChannelStatus | null>(null)
const form = reactive({
  enabled: false,
  app_id: '',
  agent_id: '',
  bridge_url: 'http://127.0.0.1:3000',
  bridge_port: 10086,
})
const secrets = reactive({
  app_secret: '',
  access_token: '',
  verification_token: '',
  encrypt_key: '',
})
type Secret = keyof typeof secrets
const clear = reactive<Record<Secret, boolean>>({
  app_secret: false,
  access_token: false,
  verification_token: false,
  encrypt_key: false,
})
const users = ref(''),
  chats = ref(''),
  busy = ref(false),
  error = ref(''),
  notice = ref(''),
  command = ref('')
const locked = computed(() => !props.online || props.hasActiveTasks || busy.value || !config.value)
const status = computed(() => props.runtime?.channels?.[props.channel] || loadedStatus.value)
const stateLabel = computed(
  () =>
    ({
      disabled: '已停用',
      initializing: '初始化中',
      connecting: '连接中',
      connected: '已连接',
      disconnected: '连接中断',
      missing_dependency: '缺少桥接依赖',
      waiting_callback: '等待企业微信回调',
    })[status.value?.state || ''] || '待配置',
)
const fields = computed<{ key: Secret; label: string }[]>(() => {
  if (props.channel === 'dingtalk')
    return [{ key: 'app_secret', label: 'Client Secret / AppSecret' }]
  if (props.channel === 'qq')
    return [{ key: 'access_token', label: 'OneBot Access Token / Secret' }]
  if (props.channel === 'wecom')
    return [
      { key: 'app_secret', label: '应用 Secret' },
      { key: 'verification_token', label: '回调 Token' },
      { key: 'encrypt_key', label: 'EncodingAESKey' },
    ]
  return []
})
function apply(value: MessageChannelSettings) {
  config.value = value
  for (const key of ['enabled', 'app_id', 'agent_id', 'bridge_url', 'bridge_port'] as const)
    Object.assign(form, { [key]: value[key] })
  users.value = value.allowed_users.join('\n')
  chats.value = value.allowed_chats.join('\n')
  for (const key of Object.keys(secrets) as Secret[]) {
    secrets[key] = ''
    clear[key] = false
  }
}
async function load() {
  busy.value = true
  error.value = ''
  try {
    const result = await props.request<{
      settings: MessageChannelSettings
      status: MessageChannelStatus
    }>(`/api/channels/${props.channel}`)
    apply(result.settings)
    loadedStatus.value = result.status
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
onMounted(load)
function ids(value: string) {
  return value.split(/[\s,，]+/).filter(Boolean)
}
async function save() {
  if (locked.value) return
  busy.value = true
  error.value = notice.value = ''
  const body: Record<string, unknown> = {
    ...form,
    allowed_users: ids(users.value),
    allowed_chats: ids(chats.value),
  }
  for (const { key } of fields.value) {
    if (clear[key]) body[key] = ''
    else if (secrets[key].trim()) body[key] = secrets[key].trim()
  }
  try {
    const result = await props.request<MessageChannelsResponse>(`/api/channels/${props.channel}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    })
    apply(result.settings[props.channel])
    loadedStatus.value = result.status[props.channel] || null
    command.value = ''
    notice.value = '渠道配置已保存。'
    emit('saved')
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
async function pair() {
  if (locked.value || !config.value?.enabled) return
  busy.value = true
  error.value = ''
  try {
    command.value = (
      await props.request<{ command: string }>(`/api/channels/${props.channel}/pairing`, {
        method: 'POST',
      })
    ).command
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
async function revoke() {
  if (locked.value) return
  try {
    await ElMessageBox.confirm(`撤销${props.name}的全部私聊绑定和待回传消息？`, '撤销渠道绑定')
  } catch {
    return
  }
  busy.value = true
  try {
    const result = await props.request<MessageChannelsResponse>(
      `/api/channels/${props.channel}/pairing`,
      { method: 'DELETE' },
    )
    loadedStatus.value = result.status[props.channel] || null
    command.value = ''
    notice.value = '全部私聊绑定已撤销。'
    emit('saved')
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
async function copy() {
  try {
    await navigator.clipboard.writeText(command.value)
    notice.value = '绑定命令已复制。'
  } catch {
    error.value = '复制失败，请选中绑定命令手动复制。'
  }
}
</script>

<template>
  <div class="channel-detail message-channel">
    <section class="panel">
      <div class="panel-heading">
        <div>
          <h3>{{ name }}接入配置</h3>
          <p>接收任务、操作终端，并将执行结果回传到原会话。</p>
        </div>
        <StatusBadge
          :label="stateLabel"
          :tone="status?.state === 'connected' ? 'green' : 'neutral'"
        />
      </div>
      <p v-if="error" class="form-error" role="alert">{{ error }}</p>
      <p v-if="notice" class="inline-notice" role="status">{{ notice }}</p>
      <p v-if="!online" class="inline-notice">服务离线，恢复连接后可修改配置。</p>
      <p v-if="hasActiveTasks" class="inline-notice">
        存在活动任务，请等待完成或取消跟踪后再修改渠道配置。
      </p>
      <ElButton v-if="!config && !busy" @click="load">重新加载配置</ElButton>
      <ElForm v-if="config" label-position="top" :disabled="locked" @submit.prevent="save">
        <ElFormItem><ElCheckbox v-model="form.enabled">启用渠道</ElCheckbox></ElFormItem>
        <ElFormItem v-if="channel === 'dingtalk'" label="Client ID / AppKey">
          <ElInput v-model="form.app_id" autocomplete="off" />
        </ElFormItem>
        <ElFormItem v-if="channel === 'wecom'" label="Corp ID"
          ><ElInput v-model="form.app_id"
        /></ElFormItem>
        <ElFormItem v-if="channel === 'wecom'" label="Agent ID"
          ><ElInput v-model="form.agent_id"
        /></ElFormItem>
        <ElFormItem v-if="channel === 'qq'" label="机器人 QQ 号（可选，用于校验消息来源）"
          ><ElInput v-model="form.app_id"
        /></ElFormItem>
        <ElFormItem v-if="channel === 'qq'" label="OneBot HTTP 地址"
          ><ElInput v-model="form.bridge_url"
        /></ElFormItem>
        <ElFormItem v-if="channel === 'wechat'" label="WeChatFerry 本机 RPC 端口">
          <ElInputNumber v-model="form.bridge_port" :min="1024" :max="65534" />
        </ElFormItem>
        <ElFormItem v-if="channel === 'wechat'" label="机器人微信 ID（可选，用于校验登录账号）">
          <ElInput v-model="form.app_id" />
        </ElFormItem>
        <ElFormItem v-for="field in fields" :key="field.key" :label="field.label">
          <div class="message-secret-field">
            <ElInput
              v-model="secrets[field.key]"
              type="password"
              show-password
              autocomplete="new-password"
              :disabled="clear[field.key]"
              :placeholder="config[`${field.key}_configured`] ? '已配置，留空保留原值' : '尚未配置'"
            />
            <ElCheckbox v-model="clear[field.key]" :aria-label="`清空 ${field.label}`"
              >清空已存密钥</ElCheckbox
            >
          </div>
        </ElFormItem>
        <ElFormItem label="授权用户 ID（可选，每行一个）"
          ><ElInput v-model="users" type="textarea" :rows="2"
        /></ElFormItem>
        <ElFormItem v-if="channel !== 'wecom'" label="授权群 ID（可选，每行一个）"
          ><ElInput v-model="chats" type="textarea" :rows="2"
        /></ElFormItem>
        <p class="muted">
          私聊推荐通过下方绑定码授权。群聊仅允许授权用户操作，可填写授权群 ID
          限定群范围。密钥留空保留，勾选清空才删除。
        </p>
        <ElButton type="primary" native-type="submit" :loading="busy" :disabled="locked"
          >保存渠道配置</ElButton
        >
      </ElForm>
    </section>
    <section class="panel">
      <div class="panel-heading">
        <div>
          <h3>私聊绑定与连接状态</h3>
          <p>
            已绑定 {{ status?.paired_count || 0 }} 个私聊，待回传
            {{ status?.pending_replies || 0 }} 条消息。
          </p>
        </div>
      </div>
      <p v-if="status?.reply_failed" class="form-error" role="alert">
        最近一次回传失败，将自动重试。请检查平台凭证、应用权限或桥接连接。
      </p>
      <p v-if="status?.last_event" class="muted">最近接收：{{ status.last_event }}</p>
      <div class="message-channel-actions">
        <ElButton :disabled="locked || !config?.enabled" @click="pair">生成绑定码</ElButton>
        <ElButton :disabled="locked" @click="revoke">撤销全部私聊绑定</ElButton>
      </div>
      <div v-if="command" class="message-pairing">
        <p>10 分钟内将完整命令私聊发送给机器人，成功后绑定码立即失效。</p>
        <ElInput :model-value="command" aria-label="绑定命令" readonly />
        <ElButton @click="copy">复制绑定命令</ElButton>
      </div>
    </section>
    <section class="panel message-channel-guide">
      <h3>接入步骤</h3>
      <ol v-if="channel === 'dingtalk'">
        <li>在钉钉开放平台创建企业内部应用并添加机器人，接收模式选择 Stream。</li>
        <li>
          开通机器人发送单聊、群聊消息及媒体上传权限，填写 Client ID 和 Client Secret，发布应用。
        </li>
        <li>
          保存并启用渠道，看到「已连接」后私聊发送绑定命令。群聊需将机器人加入群并配置授权用户。
        </li>
      </ol>
      <ol v-else-if="channel === 'qq'">
        <li>在本机运行 NapCat 等兼容 OneBot v11 的 QQ 桥接，登录机器人 QQ。</li>
        <li>
          开启正向 HTTP 服务，消息格式设为数组。将 Access Token 与事件签名 Secret
          设置为相同密钥，填写上方地址和密钥。
        </li>
        <li>
          开启 HTTP 事件上报，地址填写
          <code>http://127.0.0.1:{{ data.service.port }}/channels/qq/events</code
          >。启用后私聊发送绑定命令。
        </li>
      </ol>
      <ol v-else-if="channel === 'wechat'">
        <li>安装个人微信可选依赖：<code>pip install -e ".[wechat]"</code>。</li>
        <li>
          按 WeChatFerry 文档准备其支持版本的 Windows 微信客户端，启动本机 RPC
          桥接并扫码登录。该桥接与新版微信的兼容性取决于 WeChatFerry。
        </li>
        <li>
          填写 RPC 端口（默认
          10086，同时使用下一端口收消息），保存并启用。此服务仅连接已有桥接，连接成功后用另一个微信账号私聊发送绑定命令。
        </li>
      </ol>
      <ol v-else>
        <li>
          创建企业微信自建应用，填写 Corp ID、Agent ID 和应用
          Secret，将发送消息的成员加入应用可见范围。
        </li>
        <li>
          配置「接收消息」：将可从公网访问的 HTTPS 地址转发至本机
          <code>/channels/wecom/events</code>，将回调 Token 和 EncodingAESKey 填入上方。
        </li>
        <li>
          启用「接收消息」后保存平台回调配置；配置企业可信
          IP，然后在应用会话发送绑定命令。此页面不会自动建立公网隧道。
        </li>
      </ol>
      <details>
        <summary>可用控制命令</summary>
        <p>
          终端 → 选择 1 → 任务：你的要求。发送「状态」查看最近任务，完成后自动回传结果和可用截图。
        </p>
        <p>
          支持「截图」「刷新」「上」「下」「ESC」「置顶」「回车」「关闭终端」「取消跟踪」「强制释放」。需要确认的操作会返回一次性确认码。
        </p>
        <p>
          发送「项目」查看项目 ID；使用「新建终端 项目ID codex或claude或deepseek或shell
          [名称]」「重命名 名称」「分配项目 项目ID」管理终端。
        </p>
      </details>
    </section>
  </div>
</template>

<style scoped>
.message-secret-field {
  width: 100%;
}
.message-channel-actions,
.message-pairing {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
}
.message-pairing {
  margin-top: 18px;
}
.message-pairing p {
  flex-basis: 100%;
}
.message-channel-guide {
  line-height: 1.8;
  overflow-wrap: anywhere;
}
.message-channel-guide li {
  margin: 10px 0;
}
.message-channel-guide code {
  white-space: normal;
  overflow-wrap: anywhere;
}
.message-channel :deep(.el-form) {
  max-width: 760px;
}
</style>
