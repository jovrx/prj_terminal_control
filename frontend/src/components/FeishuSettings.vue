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
import type {
  Preferences,
  RequestApi,
  RuntimeStatus,
  ShortcutAgent,
  ShortcutCatalogs,
  ShortcutCategory,
  Terminal,
} from '../types'
import { message } from '../domain'
import StatusBadge from './StatusBadge.vue'

const props = defineProps<{
  data: Preferences['feishu']
  online: boolean
  hasActiveTasks: boolean
  request: RequestApi
  terminals: Terminal[]
  port: number
  connection?: RuntimeStatus['feishu_connection']
}>()
const emit = defineEmits<{ saved: [] }>()
function copyShortcuts(data: Preferences['feishu']): ShortcutCatalogs {
  return JSON.parse(JSON.stringify(data.shortcut_catalogs))
}
const status = ref(props.data)
watch(
  () => props.data,
  (value) => {
    status.value = value
  },
)
const form = ref({
  event_transport: props.data.event_transport || 'webhook',
  app_id: props.data.app_id,
  event_callback_url: props.data.event_callback_url || '',
  allowed_users: (props.data.allowed_users || []).join('\n'),
  allowed_chats: (props.data.allowed_chats || []).join('\n'),
  receive_id: props.data.receive_id,
  receive_id_type: props.data.receive_id_type || 'chat_id',
  shortcut_catalogs: copyShortcuts(props.data),
})
const shortcutAgent = ref<ShortcutAgent>('codex')
const shortcutCategory = ref<ShortcutCategory>('native')
const shortcutItems = computed(
  () => form.value.shortcut_catalogs[shortcutAgent.value][shortcutCategory.value],
)
const secretFields = ref([
  { key: 'verification_token', label: 'Verification Token', flag: 'verification_token_configured' },
  { key: 'encrypt_key', label: 'Encrypt Key', flag: 'encrypt_key_configured' },
  { key: 'app_secret', label: 'App Secret', flag: 'app_secret_configured' },
  { key: 'webhook_url', label: '群机器人 Webhook', flag: 'webhook_configured' },
  { key: 'webhook_secret', label: 'Webhook 签名密钥', flag: 'webhook_secret_configured' },
] as const)
const websocket = computed(() => form.value.event_transport === 'websocket')
const credentialFields = computed(() =>
  websocket.value ? secretFields.value.slice(2, 3) : secretFields.value.slice(0, 2),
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
    const result = await props.request<{ command: string }>('/api/settings/feishu/pairing', {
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
    await props.request('/api/settings/feishu/pairing', { method: 'DELETE' })
    pairCommand.value = ''
    emit('saved')
  } catch (err) {
    pairingError.value = message(err)
  } finally {
    pairingBusy.value = false
  }
}
const choices = computed(() =>
  props.terminals.filter((t) => t.present && ['codex', 'claude'].includes(t.agent)),
)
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
  }
  for (const field of secretFields.value) {
    if (clear.value[field.key]) values[field.key] = ''
    else if (secrets.value[field.key].trim()) values[field.key] = secrets.value[field.key].trim()
  }
  try {
    const result = await props.request<Preferences>('/api/settings/feishu', {
      method: 'PATCH',
      body: JSON.stringify(values),
    })
    status.value = result.feishu
    Object.assign(form.value, {
      event_transport: result.feishu.event_transport || 'webhook',
      app_id: result.feishu.app_id,
      event_callback_url: result.feishu.event_callback_url,
      allowed_users: result.feishu.allowed_users.join('\n'),
      allowed_chats: result.feishu.allowed_chats.join('\n'),
      receive_id: result.feishu.receive_id,
      receive_id_type: result.feishu.receive_id_type,
      shortcut_catalogs: copyShortcuts(result.feishu),
    })
    for (const field of secretFields.value) {
      secrets.value[field.key] = ''
      clear.value[field.key] = false
    }
    success.value = true
    pairCommand.value = ''
    emit('saved')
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
  <section id="feishu-configuration" class="panel settings-panel feishu-config-panel">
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
        <li v-if="websocket">
          可选：在机器人自定义菜单添加「终端控制台」，类型选「事件」，事件 Key 填
          <code>terminal_console</code>，并订阅 <code>application.bot.menu_v6</code>。
          保存并发布应用后可直接点击菜单打开；也可私聊发送一次「终端」打开卡片。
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
    <ElForm
      label-position="top"
      @submit.prevent="save"
      :disabled="busy || !online || hasActiveTasks"
      autocomplete="off"
    >
      <h4 class="feishu-step">2. 填写接收凭证与授权名单</h4>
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
            placeholder="https://你的域名/feishu/events"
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
      <div class="form-two-col">
        <ElFormItem label="授权用户 open_id" for="feishu-users">
          <ElInput
            id="feishu-users"
            v-model="form.allowed_users"
            type="textarea"
            :rows="3"
            placeholder="ou_…，每行一个或用逗号分隔"
          />
          <span class="field-help"
            >长连接可通过下方私聊绑定授权，无需手填；其他会话使用此名单。</span
          >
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
      </div>
      <p v-if="!websocket" class="inline-notice">
        将公网 HTTPS 地址的 POST /feishu/events 转发到本机 http://127.0.0.1:{{
          port
        }}/feishu/events。保存地址不会自动创建域名或隧道；本机配置就绪后，仍需在飞书完成回调校验。仅转发事件路径。
      </p>
      <div class="feishu-message-builder">
        <h4>卡片快捷命令</h4>
        <p class="field-help">
          Codex、Claude 的原生命令、常用任务和 Git 快捷项均可改名、修改内容、添加或删除，
          每个分类最多 12 项。保存后，在飞书重新打开终端卡片生效。
          点击只预填，确认后再发送；实际发送 /clear 或 /new 时会额外确认。
        </p>
        <div class="form-two-col">
          <ElFormItem label="快捷项 Agent" for="feishu-shortcut-agent">
            <ElSelect id="feishu-shortcut-agent" v-model="shortcutAgent" aria-label="快捷项 Agent">
              <ElOption label="Codex" value="codex" />
              <ElOption label="Claude" value="claude" />
            </ElSelect>
          </ElFormItem>
          <ElFormItem label="快捷项分类" for="feishu-shortcut-category">
            <ElSelect
              id="feishu-shortcut-category"
              v-model="shortcutCategory"
              aria-label="快捷项分类"
            >
              <ElOption label="原生命令" value="native" />
              <ElOption label="常用任务" value="tasks" />
              <ElOption label="Git" value="git" />
            </ElSelect>
          </ElFormItem>
        </div>
        <div
          v-for="(task, index) in shortcutItems"
          :key="`${shortcutAgent}-${shortcutCategory}-${index}`"
          class="form-two-col"
        >
          <ElFormItem :label="`快捷项 ${index + 1} 名称`" :for="`shortcut-label-${index}`">
            <ElInput :id="`shortcut-label-${index}`" v-model="task.label" maxlength="40" />
          </ElFormItem>
          <ElFormItem :label="`快捷项 ${index + 1} 内容`" :for="`shortcut-content-${index}`">
            <ElInput
              :id="`shortcut-content-${index}`"
              v-model="task.instruction"
              type="textarea"
              :rows="2"
              maxlength="1000"
            />
            <ElButton text @click="shortcutItems.splice(index, 1)">删除此快捷项</ElButton>
          </ElFormItem>
        </div>
        <ElButton
          :disabled="shortcutItems.length >= 12"
          @click="shortcutItems.push({ label: '', instruction: '' })"
          >添加快捷项</ElButton
        >
      </div>
      <ElCollapse class="advanced-settings"
        ><ElCollapseItem title="可选：任务状态通知" name="notifications">
          <p class="muted">
            需要状态通知时，可配置 App Secret 和接收目标（长连接复用上方的 App
            Secret），或配置群机器人 Webhook；Webhook
            优先生效。启用后会处理积压状态通知；私聊卡片任务会单独向所属会话返回结果截图。
          </p>
          <div class="form-two-col">
            <ElFormItem
              v-for="field in secretFields.slice(websocket ? 3 : 2)"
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
    <div v-if="status.event_transport === 'websocket'" class="feishu-message-builder">
      <h4 class="feishu-step">3. 绑定飞书私聊</h4>
      <p class="field-help">
        生成一次性绑定码，复制完整命令并私聊发送给机器人。绑定码 10 分钟内有效；授权只对该私聊生效。
      </p>
      <div class="settings-save">
        <ElButton
          :loading="pairingBusy"
          :disabled="!online || !status.app_secret_configured || !status.app_id"
          @click="createPairing"
          >生成绑定码</ElButton
        >
        <ElButton
          v-if="connection?.paired_count"
          :loading="pairingBusy"
          :disabled="!online"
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
  </section>
</template>
