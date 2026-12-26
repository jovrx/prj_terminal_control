<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Check, Copy, Save } from 'lucide-vue-next'
import {
  ElButton,
  ElCheckbox,
  ElCollapse,
  ElCollapseItem,
  ElForm,
  ElFormItem,
  ElInput,
  ElMessageBox,
  ElOption,
  ElSelect,
} from 'element-plus'
import type { Preferences, RequestApi, RuntimeStatus, Terminal } from '../types'
import { isTaskAgent, message } from '../domain'
import StatusBadge from './StatusBadge.vue'

const props = defineProps<{
  data: Preferences['feishu']
  botId: string
  botName: string
  enabled: boolean
  online: boolean
  hasActiveTasks: boolean
  request: RequestApi
  terminals: Terminal[]
  port: number
  connection?: RuntimeStatus['feishu_connection']
}>()
const emit = defineEmits<{ saved: [data: Preferences] }>()
const endpoint = computed(() => `/api/settings/feishu/bots/${encodeURIComponent(props.botId)}`)
const callbackPath = computed(() =>
  props.botId === 'default' ? '/feishu/events' : `/feishu/bots/${props.botId}/events`,
)
const status = ref(props.data)
watch(
  () => props.data,
  (value) => {
    status.value = value
  },
)
const form = ref({
  name: props.botName,
  event_transport: props.data.event_transport || 'webhook',
  app_id: props.data.app_id,
  event_callback_url: props.data.event_callback_url || '',
  allowed_users: (props.data.allowed_users || []).join('\n'),
  allowed_chats: (props.data.allowed_chats || []).join('\n'),
  project_group_admins: (props.data.project_group_admins || []).join('\n'),
  receive_id: props.data.receive_id,
  receive_id_type: props.data.receive_id_type || 'chat_id',
})
const secretFields = ref([
  { key: 'verification_token', label: 'Verification Token', flag: 'verification_token_configured' },
  { key: 'encrypt_key', label: 'Encrypt Key', flag: 'encrypt_key_configured' },
  { key: 'app_secret', label: 'App Secret', flag: 'app_secret_configured' },
  { key: 'webhook_url', label: '群机器人 Webhook', flag: 'webhook_configured' },
  { key: 'webhook_secret', label: 'Webhook 签名密钥', flag: 'webhook_secret_configured' },
] as const)
const websocket = computed(() => form.value.event_transport === 'websocket')
const credentialFields = computed(() =>
  websocket.value ? secretFields.value.slice(2, 3) : secretFields.value.slice(0, 3),
)
const connectionLabel = computed(
  () =>
    ({
      missing_credentials: '请填写 App ID 和 App Secret',
      initializing: '正在加载飞书 SDK…',
      connecting: '正在连接飞书…',
      connected: '已连接飞书',
      auth_error: '飞书拒绝连接，请核对应用凭证和长连接设置',
      disconnected: '连接中断，正在自动重试',
    })[props.connection?.state || ''] || '保存后启动长连接',
)
const eventLabel = computed(
  () =>
    ({
      accepted: '最近消息：已接收任务',
      duplicate: '最近消息：重复任务已忽略',
      handled: '最近消息：已处理对话指令',
      pairing_rejected: '最近消息：绑定码无效或已过期，请重新生成并复制完整命令',
      pairing_required: '最近消息：此私聊尚未绑定，已回复绑定方法',
      unauthorized: '最近消息：发送用户或会话未获授权',
      invalid: '最近消息：任务格式无效',
      target_unavailable: '最近消息：目标终端不存在或已被预留',
      storage_error: '最近消息：暂未保存，请查看任务记录',
    })[props.connection?.last_event || ''] || '',
)
type SecretKey = (typeof secretFields.value)[number]['key']
const secrets = ref<Record<SecretKey, string>>({
  verification_token: '',
  encrypt_key: '',
  app_secret: '',
  webhook_url: '',
  webhook_secret: '',
})
const clear = ref<Record<SecretKey, boolean>>({
  verification_token: false,
  encrypt_key: false,
  app_secret: false,
  webhook_url: false,
  webhook_secret: false,
})
const busy = ref(false),
  error = ref(''),
  success = ref(false),
  copied = ref(false)
const pairCommand = ref('')
const pairCopied = ref(false)
const pairingBusy = ref(false)
const pairingError = ref('')
watch(
  [() => props.data.app_id, () => props.data.event_transport, () => props.connection?.paired_count],
  () => {
    pairCommand.value = ''
    pairCopied.value = false
  },
)
async function createPairing() {
  pairingBusy.value = true
  pairingError.value = ''
  try {
    const result = await props.request<{ command: string }>(`${endpoint.value}/pairing`, {
      method: 'POST',
    })
    pairCommand.value = result.command
    pairCopied.value = false
  } catch (err) {
    pairingError.value = message(err)
  } finally {
    pairingBusy.value = false
  }
}
async function copyPairing() {
  try {
    await navigator.clipboard.writeText(pairCommand.value)
    pairCopied.value = true
    pairingError.value = ''
  } catch {
    pairingError.value = '无法复制，请选中下方完整绑定命令手动复制。'
  }
}
async function revokePairing() {
  try {
    await ElMessageBox.confirm('撤销后，已绑定的私聊需要重新绑定。', '撤销飞书私聊绑定')
  } catch {
    return
  }
  pairingBusy.value = true
  pairingError.value = ''
  try {
    const result = await props.request<Preferences>(`${endpoint.value}/pairing`, {
      method: 'DELETE',
    })
    pairCommand.value = ''
    emit('saved', result)
  } catch (err) {
    pairingError.value = message(err)
  } finally {
    pairingBusy.value = false
  }
}
const choices = computed(() => props.terminals.filter((t) => t.present && isTaskAgent(t.agent)))
const selectedId = ref('')
const selected = computed(
  () => choices.value.find((t) => t.terminal_id === selectedId.value) || choices.value[0],
)
const command = computed(
  () =>
    `任务：请填写需要执行的任务\nAgent：${selected.value?.agent || 'codex'}\nTerminal：${selected.value?.terminal_id || 'terminal-实际ID'}`,
)
function ids(value: string) {
  return [...new Set(value.split(/[\s,，;；]+/).filter(Boolean))]
}
async function save() {
  if (busy.value || !props.online || props.hasActiveTasks) return
  busy.value = true
  error.value = ''
  success.value = false
  const values: Record<string, unknown> = {
    ...form.value,
    allowed_users: ids(form.value.allowed_users),
    allowed_chats: ids(form.value.allowed_chats),
    project_group_admins: ids(form.value.project_group_admins),
  }
  for (const field of secretFields.value) {
    if (clear.value[field.key]) values[field.key] = ''
    else if (secrets.value[field.key].trim()) values[field.key] = secrets.value[field.key].trim()
  }
  try {
    const result = await props.request<Preferences>(endpoint.value, {
      method: 'PATCH',
      body: JSON.stringify(values),
    })
    const saved = result.feishu_bots?.find((bot) => bot.bot_id === props.botId) || result.feishu
    status.value = saved
    Object.assign(form.value, {
      name: result.feishu_bots?.find((bot) => bot.bot_id === props.botId)?.name || form.value.name,
      event_transport: saved.event_transport || 'webhook',
      app_id: saved.app_id,
      event_callback_url: saved.event_callback_url,
      allowed_users: saved.allowed_users.join('\n'),
      allowed_chats: saved.allowed_chats.join('\n'),
      project_group_admins: (saved.project_group_admins || []).join('\n'),
      receive_id: saved.receive_id,
      receive_id_type: saved.receive_id_type,
    })
    for (const field of secretFields.value) {
      secrets.value[field.key] = ''
      clear.value[field.key] = false
    }
    success.value = true
    pairCommand.value = ''
    emit('saved', result)
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
async function copyCommand() {
  try {
    await navigator.clipboard.writeText(command.value)
    copied.value = true
  } catch {
    error.value = '无法复制，请选中下方任务消息手动复制。'
  }
}
</script>

<template>
  <section :id="`feishu-configuration-${botId}`" class="panel settings-panel feishu-config-panel">
    <div class="panel-heading">
      <span class="feishu-icon">↗</span>
      <div>
        <h3>飞书任务配置</h3>
        <p>在飞书向机器人发送消息，由本机分发到指定终端。</p>
      </div>
      <StatusBadge
        :label="
          status.events_configured || connection?.paired_count ? '本机配置就绪' : '待完善配置'
        "
        :tone="status.events_configured || connection?.paired_count ? 'green' : 'neutral'"
      />
    </div>
    <details class="feishu-details">
      <summary>接入指引</summary>
      <div class="feishu-setup-guide">
        <h4>1. 在飞书开放平台准备应用</h4>
        <ol>
          <li>创建企业自建应用并启用机器人；申请接收私聊消息或群内 @ 机器人消息权限。</li>
          <li v-if="websocket">
            在「凭证与基础信息」获取 App ID 和 App
            Secret，填入下方并保存。显示「已连接飞书」后，在「事件与回调」选择「使用长连接接收事件」，订阅
            <code>im.message.receive_v1</code>。
          </li>
          <li v-if="websocket">
            在「回调配置」选择「使用长连接接收回调」，添加「卡片回传交互」
            <code>card.action.trigger</code>。按钮和任务表单需要此回调，只有消息事件无法响应点击。
          </li>
          <li v-if="websocket">
            申请「以应用的身份发消息」和「获取与上传图片或文件资源」权限，用于发送卡片和终端截图。
          </li>
          <li>
            在机器人自定义菜单添加「终端」（<code>terminal_console</code>）、
            「绑定项目」（<code>terminal_bind</code>）、「解绑项目」（<code>terminal_unbind</code>）和
            「并行开发」（<code>terminal_parallel</code>）， 类型均选「事件」，并订阅
            <code>application.bot.menu_v6</code>。
            保存并发布后可在聊天底部操作：绑定时选择项目；项目下仅一个可见终端时直接进入，多个时选择进入。
            首次仍需完成下方私聊授权；解绑项目保留授权和已提交任务。已有菜单事件 Key 可继续使用。
            并行开发默认 Codex，也可选择 Claude Code 或 DeepSeek Harness。Worktree 位于主仓库的
            .worktrees/ 目录。
          </li>
          <li v-if="!websocket">
            在「事件与回调 → 加密策略」获取 Verification Token 和 Encrypt Key，填入下方并保存。
          </li>
          <li v-if="!websocket">
            选择「将事件发送至开发者服务器」，填入你的公网 HTTPS 回调地址，订阅
            <code>im.message.receive_v1</code>。
          </li>
          <li>
            发布应用版本，将机器人加入目标群；授权用户的 open_id 可通过开放平台 API
            调试台/通讯录查询获得，群 ID 使用 chat_id。
          </li>
        </ol>
        <a href="https://open.feishu.cn/app" target="_blank" rel="noopener noreferrer"
          >打开飞书开放平台 ↗</a
        >
      </div>
    </details>
    <ElForm
      label-position="top"
      @submit.prevent="save"
      :disabled="busy || !online || hasActiveTasks"
      autocomplete="off"
    >
      <ElFormItem label="机器人名称" :for="`feishu-${botId}-name`"
        ><ElInput :id="`feishu-${botId}-name`" v-model="form.name" maxlength="80"
      /></ElFormItem>
      <ElFormItem label="接收方式" for="feishu-transport">
        <ElSelect id="feishu-transport" v-model="form.event_transport" aria-label="接收方式">
          <ElOption label="长连接（无需公网回调）" value="websocket" />
          <ElOption label="公网 HTTPS 回调" value="webhook" />
        </ElSelect>
      </ElFormItem>
      <div v-if="websocket" class="inline-notice">
        {{ status.event_transport === 'websocket' ? connectionLabel : '保存后启动长连接' }}
        <span v-if="eventLabel && status.event_transport === 'websocket'"> · {{ eventLabel }}</span>
        <span
          v-if="
            status.event_transport === 'websocket' &&
            !status.allowed_user_count &&
            !connection?.paired_count
          "
        >
          · 请在下方生成绑定码，授权飞书私聊
        </span>
      </div>
      <div class="form-two-col">
        <ElFormItem label="App ID" for="feishu-app-id"
          ><ElInput id="feishu-app-id" v-model="form.app_id" placeholder="cli_…" maxlength="200"
        /></ElFormItem>
        <ElFormItem v-if="!websocket" label="公网 HTTPS 回调地址" for="feishu-callback">
          <ElInput
            id="feishu-callback"
            v-model="form.event_callback_url"
            :placeholder="`https://你的域名${callbackPath}`"
            maxlength="2048"
          />
        </ElFormItem>
      </div>
      <div class="form-two-col">
        <ElFormItem
          v-for="field in credentialFields"
          :key="field.key"
          :label="field.label"
          :for="`feishu-${field.key}`"
        >
          <ElInput
            :id="`feishu-${field.key}`"
            v-model="secrets[field.key]"
            type="password"
            show-password
            autocomplete="new-password"
            :disabled="clear[field.key]"
            :placeholder="status[field.flag] ? '已配置，留空保持不变' : '尚未配置'"
            maxlength="2048"
          />
          <ElCheckbox v-model="clear[field.key]">清空 {{ field.label }}</ElCheckbox>
        </ElFormItem>
      </div>
      <details class="feishu-details">
        <summary>授权名单与回调说明</summary>
        <div class="form-two-col">
          <ElFormItem label="授权用户 open_id" for="feishu-users">
            <ElInput
              id="feishu-users"
              v-model="form.allowed_users"
              type="textarea"
              :rows="3"
              placeholder="ou_…，每行一个或用逗号分隔"
            />
            <span class="field-help">私聊可通过下方绑定码授权，无需手填；其他会话使用此名单。</span>
          </ElFormItem>
          <ElFormItem label="授权群 chat_id" for="feishu-chats">
            <ElInput
              id="feishu-chats"
              v-model="form.allowed_chats"
              type="textarea"
              :rows="3"
              placeholder="oc_…，每行一个或用逗号分隔"
            />
            <span class="field-help">可选。填写后，发送人和群聊须同时满足授权名单。</span>
          </ElFormItem>
          <ElFormItem label="项目群绑定管理员 open_id" for="feishu-project-group-admins">
            <ElInput
              id="feishu-project-group-admins"
              v-model="form.project_group_admins"
              type="textarea"
              :rows="3"
              placeholder="ou_…，每行一个或用逗号分隔"
            />
            <span class="field-help">名单内的成员可在飞书群里首次绑定执行项目。</span>
          </ElFormItem>
        </div>
        <p v-if="!websocket" class="inline-notice">
          将公网 HTTPS 地址的 POST {{ callbackPath }} 转发到本机 http://127.0.0.1:{{ port
          }}{{
            callbackPath
          }}。保存地址不会自动创建域名或隧道；本机配置就绪后，仍需在飞书完成回调校验。仅转发事件路径。
        </p>
      </details>
      <ElCollapse v-if="botId === 'default'" class="advanced-settings"
        ><ElCollapseItem title="可选：全局任务状态通知（仅默认机器人）" name="notifications">
          <p class="muted">
            全局旧任务通知仅由默认机器人发送。可配置接收目标或群机器人 Webhook；Webhook
            优先生效。启用后会处理积压状态通知；私聊卡片任务会单独向所属会话返回结果截图。
          </p>
          <div class="form-two-col">
            <ElFormItem
              v-for="field in secretFields.slice(3)"
              :key="field.key"
              :label="field.label"
              :for="`feishu-${field.key}`"
            >
              <ElInput
                :id="`feishu-${field.key}`"
                v-model="secrets[field.key]"
                type="password"
                show-password
                autocomplete="new-password"
                :disabled="clear[field.key]"
                :placeholder="status[field.flag] ? '已配置，留空保持不变' : '尚未配置'"
                maxlength="2048"
              />
              <ElCheckbox v-model="clear[field.key]">清空 {{ field.label }}</ElCheckbox>
            </ElFormItem>
            <ElFormItem label="通知接收目标 ID" for="feishu-receive-id"
              ><ElInput id="feishu-receive-id" v-model="form.receive_id" placeholder="oc_… 或 ou_…"
            /></ElFormItem>
            <ElFormItem label="通知目标类型" for="feishu-receive-type">
              <ElSelect id="feishu-receive-type" v-model="form.receive_id_type"
                ><ElOption label="群聊 chat_id" value="chat_id" /><ElOption
                  label="用户 open_id"
                  value="open_id" /><ElOption label="用户 user_id" value="user_id" /><ElOption
                  label="用户 union_id"
                  value="union_id"
              /></ElSelect>
            </ElFormItem>
          </div> </ElCollapseItem
      ></ElCollapse>
      <p v-if="hasActiveTasks" class="inline-notice">
        存在活动任务，请等待完成或取消跟踪后再修改飞书配置。
      </p>
      <p v-if="error" class="form-error" role="alert">{{ error }}</p>
      <p v-if="success" class="save-success" role="status">
        <Check :size="16" />飞书配置已保存并生效
      </p>
      <div class="settings-save">
        <ElButton
          native-type="submit"
          type="primary"
          :loading="busy"
          :disabled="!online || hasActiveTasks"
          ><Save :size="16" />保存飞书配置</ElButton
        ><span>凭证在本机加密保存，留空保留原值；保存后无需重启。</span>
      </div>
    </ElForm>
    <div class="feishu-message-builder">
      <h4 class="feishu-step">3. 绑定飞书私聊</h4>
      <p class="field-help">
        保存 App ID 和 App Secret
        后，生成一次性绑定码，复制完整命令并私聊发送给机器人。两种接收方式均可绑定；绑定码 10
        分钟内有效，授权只对该机器人和私聊生效。
      </p>
      <div class="settings-save">
        <ElButton
          :loading="pairingBusy"
          :disabled="
            !online || hasActiveTasks || !enabled || !status.app_secret_configured || !status.app_id
          "
          @click="createPairing"
          >生成绑定码</ElButton
        >
        <ElButton
          v-if="connection?.paired_count"
          :loading="pairingBusy"
          :disabled="!online || hasActiveTasks"
          @click="revokePairing"
          >撤销全部私聊绑定</ElButton
        >
        <span>已绑定 {{ connection?.paired_count || 0 }} 个私聊</span>
      </div>
      <div v-if="pairCommand">
        <pre class="instruction-text feishu-command" tabindex="0">{{ pairCommand }}</pre>
        <ElButton @click="copyPairing"
          ><Copy :size="15" />{{ pairCopied ? '已复制绑定命令' : '复制绑定命令' }}</ElButton
        >
        <p class="field-help">命令会保留在此处，直到重新生成、绑定成功或修改配置。</p>
      </div>
      <p v-if="pairingError" class="form-error" role="alert">{{ pairingError }}</p>
      <p v-if="connection?.reply_failed" class="form-error" role="alert">
        飞书回复失败，请检查应用是否已发布并拥有「以应用的身份发消息」权限。
      </p>
      <p class="field-help">
        绑定后点击机器人菜单「终端控制台」，或发送一次「终端」，之后在卡片上点击选择终端、填写任务、查询状态和截图。
        任务完成后自动返回结果卡片和截图。原有「选择 1」「任务：你的要求」文字指令继续可用。
      </p>
    </div>
    <details class="feishu-details">
      <summary>按模板直接发送任务</summary>
      <div class="feishu-message-builder">
        <h4 class="feishu-step">按模板直接发送任务</h4>
        <p class="field-help">
          在已授权会话中向机器人发送下方消息（群内请 @ 机器人）。将第一行替换为实际任务；Terminal ID
          来自当前已识别的终端。
        </p>
        <label for="feishu-terminal" class="field-label">选择目标终端</label>
        <ElSelect
          id="feishu-terminal"
          v-model="selectedId"
          :placeholder="selected?.title || '尚无已识别终端'"
          aria-label="飞书任务目标终端"
          @change="copied = false"
        >
          <ElOption
            v-for="terminal in choices"
            :key="terminal.terminal_id"
            :value="terminal.terminal_id"
            :label="`${terminal.title} · ${terminal.terminal_id}`"
          />
        </ElSelect>
        <pre class="instruction-text feishu-command">{{ command }}</pre>
        <ElButton :disabled="!selected" @click="copyCommand"
          ><Copy :size="15" />{{ copied ? '已复制任务消息' : '复制任务消息' }}</ElButton
        >
        <p class="field-help">
          发送成功后，在「任务记录」查看执行状态和完成截图。终端需保持可识别、空闲且未被其他任务预留。
        </p>
      </div>
    </details>
  </section>
</template>
