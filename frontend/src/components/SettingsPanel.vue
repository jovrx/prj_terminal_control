<script setup lang="ts">
import { reactive, ref } from 'vue'
import { Check, ExternalLink, LockKeyhole, Save, SlidersHorizontal } from 'lucide-vue-next'
import { ElButton, ElCollapse, ElCollapseItem, ElForm, ElFormItem, ElInput } from 'element-plus'
import { message } from '../domain'
import type { Preferences, RequestApi, RuntimeStatus, Terminal } from '../types'
import FeishuSettings from './FeishuSettings.vue'
import StatusBadge from './StatusBadge.vue'

const props = defineProps<{
  data: Preferences
  online: boolean
  hasActiveTasks: boolean
  request: RequestApi
  terminals: Terminal[]
  connection?: RuntimeStatus['feishu_connection']
}>()
const emit = defineEmits<{ saved: [] }>()
const form = reactive({ ...props.data.editable })
const rules = ref(JSON.stringify(props.data.editable.detector_rules, null, 2))
const busy = ref(false),
  error = ref(''),
  success = ref(false)
async function save() {
  if (!props.online || props.hasActiveTasks || busy.value) return
  error.value = ''
  success.value = false
  let parsed: Record<string, string>
  try {
    parsed = JSON.parse(rules.value)
    if (
      !parsed ||
      Array.isArray(parsed) ||
      typeof parsed !== 'object' ||
      Object.values(parsed).some((value) => typeof value !== 'string')
    )
      throw new Error()
  } catch {
    error.value = '识别规则必须是 JSON 对象，键和值都应为字符串'
    return
  }
  busy.value = true
  try {
    const result = await props.request<Preferences>('/api/settings', {
      method: 'PATCH',
      body: JSON.stringify({
        ...form,
        poll_seconds: Number(form.poll_seconds),
        stable_samples: Number(form.stable_samples),
        uia_timeout_seconds: Number(form.uia_timeout_seconds),
        timeout_seconds: Number(form.timeout_seconds),
        startup_seconds: Number(form.startup_seconds),
        unknown_seconds: Number(form.unknown_seconds),
        detector_rules: parsed,
      }),
    })
    Object.assign(form, result.editable)
    rules.value = JSON.stringify(result.editable.detector_rules, null, 2)
    success.value = true
    emit('saved')
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
</script>
<template>
  <div class="settings-layout">
    <section class="panel settings-panel">
      <div class="panel-heading">
        <span class="section-icon"><SlidersHorizontal :size="18" /></span>
        <div>
          <h3>运行设置</h3>
          <p>保存后立即生效，并在下次启动时保留。</p>
        </div>
      </div>
      <div v-if="hasActiveTasks" class="inline-notice">
        存在活动任务，请等待完成或取消跟踪后再修改设置。
      </div>
      <ElForm label-position="top" @submit.prevent="save"
        ><div class="form-two-col">
          <ElFormItem label="检测间隔（秒）" for="poll-interval"
            ><ElInput
              id="poll-interval"
              v-model="form.poll_seconds"
              type="number"
              min="0.1"
              max="60"
              step="0.1"
            />
            <span class="field-help"
              >建议 1～2 秒。任务窗口优先检测，实际周期也受窗口读取耗时影响。</span
            >
          </ElFormItem>
          <ElFormItem label="完成确认次数" for="stable-samples"
            ><ElInput
              id="stable-samples"
              v-model="form.stable_samples"
              type="number"
              min="2"
              max="10"
              step="1"
            />
            <span class="field-help"
              >连续空闲且输出稳定后确认完成，至少 2 次；次数越多，结果通知越晚。</span
            >
          </ElFormItem>
        </div>
        <ElFormItem label="窗口读取超时（秒）" for="uia-timeout"
          ><ElInput
            id="uia-timeout"
            v-model="form.uia_timeout_seconds"
            type="number"
            min="1"
            max="30"
            step="0.5"
          />
          <span class="field-help"
            >单个窗口读取的最长等待时间，建议保留 10
            秒。保存后生效，无需重启；完成截图上传与飞书网络投递还需额外时间。</span
          >
        </ElFormItem>
        <div class="form-divider"></div>
        <div class="form-two-col">
          <ElFormItem label="默认任务超时（秒）" for="default-timeout"
            ><ElInput
              id="default-timeout"
              v-model="form.timeout_seconds"
              type="number"
              min="1"
              max="86400" /></ElFormItem
          ><ElFormItem label="Agent 启动超时（秒）" for="startup-timeout"
            ><ElInput
              id="startup-timeout"
              v-model="form.startup_seconds"
              type="number"
              min="1"
              max="300"
          /></ElFormItem>
        </div>
        <ElFormItem label="未知状态宽限时间（秒）" for="unknown-timeout"
          ><ElInput
            id="unknown-timeout"
            v-model="form.unknown_seconds"
            type="number"
            min="1"
            max="600"
          /><span class="field-help"
            >超过此时间仍无法可靠判断状态，任务将转为待人工检查。</span
          ></ElFormItem
        >
        <div class="form-divider"></div>
        <ElFormItem label="Codex 启动命令" for="codex-command"
          ><ElInput
            id="codex-command"
            v-model="form.codex_command"
            class="mono-input" /></ElFormItem
        ><ElFormItem label="Claude Code 启动命令" for="claude-command"
          ><ElInput id="claude-command" v-model="form.claude_command" class="mono-input" /><span
            class="field-help"
            >使用目标 Shell 中可执行的单行命令，保留 Agent 自身的权限确认机制。</span
          ></ElFormItem
        >
        <ElCollapse class="advanced-settings"
          ><ElCollapseItem title="高级：Agent 识别规则" name="rules"
            ><p class="muted">
              仅覆盖需要调整的规则。请先使用实际窗口验证，空对象表示采用默认规则。
            </p>
            <ElInput
              v-model="rules"
              type="textarea"
              :rows="7"
              class="mono-input"
              aria-label="Agent 识别规则 JSON" /></ElCollapseItem
        ></ElCollapse>
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
        <p v-if="success" class="save-success" role="status"><Check :size="16" />设置已保存</p>
        <div class="settings-save">
          <ElButton
            native-type="submit"
            type="primary"
            :disabled="!online || hasActiveTasks"
            :loading="busy"
            ><Save :size="16" />保存设置</ElButton
          ><span>设置保存在当前电脑</span>
        </div>
      </ElForm>
    </section>
    <div class="settings-side">
      <section class="panel integration-panel">
        <div class="integration-title">
          <span class="feishu-icon">↗</span>
          <div>
            <h3>飞书集成</h3>
            <p>任务接收与状态通知</p>
          </div>
        </div>
        <div class="integration-row">
          <span>事件接收</span
          ><StatusBadge
            :label="data.feishu.events_configured ? '已配置' : '未配置'"
            :tone="data.feishu.events_configured ? 'green' : 'neutral'"
          />
        </div>
        <div class="integration-row">
          <span>消息通知</span
          ><StatusBadge
            :label="
              data.feishu.webhook_configured ||
              (!!data.feishu.app_id &&
                data.feishu.app_secret_configured &&
                !!data.feishu.receive_id)
                ? '已配置'
                : '未配置'
            "
            :tone="
              data.feishu.webhook_configured ||
              (!!data.feishu.app_id &&
                data.feishu.app_secret_configured &&
                !!data.feishu.receive_id)
                ? 'green'
                : 'neutral'
            "
          />
        </div>
        <div class="integration-row">
          <span>授权用户</span><strong>{{ data.feishu.allowed_user_count }} 人</strong>
        </div>
        <div class="integration-row">
          <span>群聊限制</span
          ><strong>{{
            data.feishu.allowed_chat_count ? `${data.feishu.allowed_chat_count} 个群` : '未限制'
          }}</strong>
        </div>
        <p class="integration-note">
          <LockKeyhole :size="14" />在下方「飞书任务配置」选择接收方式，填写凭证与授权名单。
        </p>
        <a href="#feishu-configuration" class="feishu-config-link">配置飞书任务接收 ↓</a>
      </section>
      <section class="panel service-info">
        <h3>本地服务</h3>
        <dl>
          <dt>监听地址</dt>
          <dd>{{ data.service.host }}:{{ data.service.port }}</dd>
          <dt>采样间隔</dt>
          <dd>{{ data.service.poll_seconds }} 秒</dd>
          <dt>完成确认</dt>
          <dd>{{ data.service.stable_samples }} 次连续采样</dd>
          <dt>最低置信度</dt>
          <dd>{{ Math.round(data.service.minimum_confidence * 100) }}%</dd>
        </dl>
        <a href="/docs" target="_blank" rel="noopener">打开 API 文档 <ExternalLink :size="13" /></a>
      </section>
    </div>
    <FeishuSettings
      :data="data.feishu"
      :online="online"
      :has-active-tasks="hasActiveTasks"
      :request="request"
      :terminals="terminals"
      :port="data.service.port"
      :connection="connection"
      @saved="emit('saved')"
    />
  </div>
</template>
