<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  ElButton,
  ElDialog,
  ElForm,
  ElFormItem,
  ElInput,
  ElMessageBox,
  ElOption,
  ElSelect,
} from 'element-plus'
import type { ChannelContext } from '../channels'
import type { FeishuBot, Preferences } from '../types'
import { message } from '../domain'
import FeishuProjectGroups from './FeishuProjectGroups.vue'
import FeishuSettings from './FeishuSettings.vue'
import FeishuSharedSettings from './FeishuSharedSettings.vue'
import StatusBadge from './StatusBadge.vue'

const props = defineProps<ChannelContext>()
const emit = defineEmits<{ saved: [] }>()
const current = ref(props.data)
watch(
  () => props.data,
  (value) => {
    current.value = value
  },
)
const bots = computed<FeishuBot[]>(
  () =>
    current.value.feishu_bots || [
      { ...current.value.feishu, bot_id: 'default', name: '默认机器人', enabled: true },
    ],
)
const selectedId = ref('default')
const section = ref<'bots' | 'groups' | 'shortcuts'>('bots')
const selected = computed(
  () => bots.value.find((bot) => bot.bot_id === selectedId.value) || bots.value[0]!,
)
const connection = computed(
  () =>
    props.runtime?.feishu_connections?.find((bot) => bot.bot_id === selected.value.bot_id) ||
    (selected.value.bot_id === 'default' ? props.runtime?.feishu_connection : undefined),
)
const locked = computed(() => !props.online || props.hasActiveTasks || busy.value)
const busy = ref(false),
  error = ref(''),
  adding = ref(false),
  newName = ref('')
function saved(data: Preferences) {
  current.value = data
  emit('saved')
}
function state(bot: FeishuBot) {
  if (!bot.enabled) return '已停用'
  const value =
    props.runtime?.feishu_connections?.find((item) => item.bot_id === bot.bot_id)?.state ||
    (bot.bot_id === 'default' ? props.runtime?.feishu_connection?.state : '')
  return (
    {
      connected: '已连接',
      connecting: '连接中',
      initializing: '初始化中',
      auth_error: '凭证错误',
      disconnected: '连接中断',
      missing_credentials: '待配置',
    }[value || ''] || (bot.events_configured ? '已配置' : '待配置')
  )
}
async function add() {
  if (locked.value || !newName.value.trim()) return
  busy.value = true
  error.value = ''
  try {
    const before = new Set(bots.value.map((bot) => bot.bot_id))
    const result = await props.request<Preferences>('/api/settings/feishu/bots', {
      method: 'POST',
      body: JSON.stringify({ name: newName.value.trim() }),
    })
    saved(result)
    selectedId.value =
      result.feishu_bots?.find((bot) => !before.has(bot.bot_id))?.bot_id || 'default'
    adding.value = false
    newName.value = ''
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
async function toggle(bot: FeishuBot) {
  if (locked.value) return
  busy.value = true
  error.value = ''
  try {
    saved(
      await props.request<Preferences>(
        `/api/settings/feishu/bots/${encodeURIComponent(bot.bot_id)}`,
        { method: 'PATCH', body: JSON.stringify({ enabled: !bot.enabled }) },
      ),
    )
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
async function remove(bot: FeishuBot) {
  if (locked.value || bot.bot_id === 'default') return
  try {
    await ElMessageBox.confirm(`删除「${bot.name}」并撤销其私聊绑定？`, '删除飞书机器人')
  } catch {
    return
  }
  busy.value = true
  error.value = ''
  try {
    saved(
      await props.request<Preferences>(
        `/api/settings/feishu/bots/${encodeURIComponent(bot.bot_id)}`,
        { method: 'DELETE' },
      ),
    )
    if (selectedId.value === bot.bot_id) selectedId.value = 'default'
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
</script>
<template>
  <div class="channel-detail">
    <div class="feishu-sections" role="group" aria-label="飞书设置">
      <button
        type="button"
        :aria-pressed="section === 'bots'"
        aria-controls="feishu-bots-panel"
        @click="section = 'bots'"
      >
        机器人管理
      </button>
      <button
        type="button"
        :aria-pressed="section === 'groups'"
        aria-controls="feishu-groups-panel"
        @click="section = 'groups'"
      >
        项目群
      </button>
      <button
        type="button"
        :aria-pressed="section === 'shortcuts'"
        aria-controls="feishu-shortcuts-panel"
        @click="section = 'shortcuts'"
      >
        共用快捷命令
      </button>
    </div>
    <div v-show="section === 'bots'" id="feishu-bots-panel" class="feishu-bot-workspace">
      <section class="panel feishu-roster">
        <div class="panel-heading">
          <div>
            <h3>飞书机器人</h3>
          </div>
          <ElButton :disabled="locked" @click="adding = true">添加机器人</ElButton>
        </div>
        <ul class="feishu-bot-list" aria-label="飞书机器人列表">
          <li
            v-for="bot in bots"
            :key="bot.bot_id"
            :class="{ selected: selected.bot_id === bot.bot_id }"
          >
            <div class="feishu-bot-name">
              <strong>{{ bot.name }}</strong
              ><span v-if="bot.bot_id === 'default'" class="muted">默认</span>
            </div>
            <StatusBadge
              :label="state(bot)"
              :tone="!bot.enabled ? 'neutral' : state(bot) === '已连接' ? 'green' : 'neutral'"
            />
            <div class="feishu-bot-actions">
              <ElButton
                :aria-label="`配置 ${bot.name}`"
                :aria-pressed="selected.bot_id === bot.bot_id"
                @click="selectedId = bot.bot_id"
                >配置</ElButton
              ><ElButton
                :disabled="locked"
                :aria-label="`${bot.enabled ? '停用' : '启用'} ${bot.name}`"
                @click="toggle(bot)"
                >{{ bot.enabled ? '停用' : '启用' }}</ElButton
              ><ElButton
                v-if="bot.bot_id !== 'default'"
                :disabled="locked"
                :aria-label="`删除 ${bot.name}`"
                text
                type="danger"
                @click="remove(bot)"
                >删除</ElButton
              >
            </div>
          </li>
        </ul>
        <p v-if="hasActiveTasks" class="inline-notice">
          存在活动任务，机器人连接配置暂不可修改；共用快捷命令仍可编辑和保存。
        </p>
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
      </section>
      <KeepAlive
        ><FeishuSettings
          :key="selected.bot_id"
          :data="selected"
          :bot-id="selected.bot_id"
          :bot-name="selected.name"
          :enabled="selected.enabled"
          :online="online"
          :has-active-tasks="hasActiveTasks"
          :request="request"
          :terminals="terminals"
          :port="data.service.port"
          :connection="connection"
          @saved="saved"
      /></KeepAlive>
    </div>
    <div v-if="section === 'groups'" id="feishu-groups-panel" class="channel-detail">
      <ElSelect v-model="selectedId" aria-label="项目群使用的机器人">
        <ElOption v-for="bot in bots" :key="bot.bot_id" :label="bot.name" :value="bot.bot_id" />
      </ElSelect>
      <FeishuProjectGroups
        :key="selected.bot_id"
        :bot-id="selected.bot_id"
        :configured="selected.enabled && !!selected.app_id && selected.app_secret_configured"
        :online="online"
        :request="request"
      />
    </div>
    <FeishuSharedSettings
      v-show="section === 'shortcuts'"
      id="feishu-shortcuts-panel"
      :data="current.feishu"
      :online="online"
      :request="request"
      @saved="saved"
    />
    <ElDialog
      destroy-on-close
      v-model="adding"
      title="添加飞书机器人"
      width="420px"
      :close-on-click-modal="false"
      ><ElForm label-position="top" :disabled="busy" @submit.prevent="add"
        ><ElFormItem label="机器人名称" for="new-feishu-bot-name"
          ><ElInput id="new-feishu-bot-name" v-model="newName" maxlength="80" autofocus
        /></ElFormItem>
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
        <div class="dialog-actions">
          <ElButton @click="adding = false">取消</ElButton
          ><ElButton
            native-type="submit"
            type="primary"
            :loading="busy"
            :disabled="locked || !newName.trim()"
            >添加</ElButton
          >
        </div></ElForm
      ></ElDialog
    >
  </div>
</template>
