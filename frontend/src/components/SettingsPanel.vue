<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import { Check, ExternalLink, Save, SlidersHorizontal } from 'lucide-vue-next'
import {
  ElButton,
  ElCollapse,
  ElCollapseItem,
  ElForm,
  ElFormItem,
  ElInput,
  ElSelect,
  ElOption,
  ElSwitch,
} from 'element-plus'
import { message } from '../domain'
import type { InstalledAgent, Preferences, RequestApi, Terminal } from '../types'
import MaintenancePanel from './MaintenancePanel.vue'

const props = defineProps<{
  data: Preferences
  online: boolean
  hasActiveTasks: boolean
  request: RequestApi
  terminals: Terminal[]
}>()
const emit = defineEmits<{ saved: [] }>()
const desktopBusy = ref(false)
async function desktopOption(key: 'startup' | 'updates', value: boolean) {
  const state = props.data.desktop
  if (!state?.installed || desktopBusy.value) return
  desktopBusy.value = true
  error.value = ''
  try {
    await props.request('/api/settings/desktop', {
      method: 'PATCH',
      body: JSON.stringify({ startup: state.startup, updates: state.updates, [key]: value }),
    })
    emit('saved')
  } catch (e) {
    error.value = message(e)
  } finally {
    desktopBusy.value = false
  }
}
const form = reactive({ ...props.data.editable })
const detected = ref<InstalledAgent[] | null>(null)
const agents = computed(() => detected.value ?? props.data.agents ?? [])
const selectedAgent = ref('')
const detecting = ref(false)
const selected = computed(() => agents.value.find((item) => item.agent === selectedAgent.value))
async function detect() {
  detecting.value = true
  try {
    detected.value = await props.request<InstalledAgent[]>('/api/agents')
  } catch (err) {
    error.value = message(err)
  } finally {
    detecting.value = false
  }
}
function useDetected() {
  if (!selected.value?.installed) return
  form[`${selected.value.agent}_command`] = selected.value.command
}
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
        recovery_min_minutes: Number(form.recovery_min_minutes),
        recovery_max_minutes: Number(form.recovery_max_minutes),
        recovery_max_wait_hours: Number(form.recovery_max_wait_hours),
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
      <div v-if="data.desktop?.installed" class="desktop-preferences">
        <strong>Windows 安装版 · {{ data.desktop.version }}</strong>
        <ElSwitch
          :model-value="data.desktop.startup"
          :disabled="!online || desktopBusy"
          active-text="登录 Windows 后启动托盘"
          @change="desktopOption('startup', !!$event)"
        />
        <ElSwitch
          :model-value="data.desktop.updates"
          :disabled="!online || desktopBusy"
          active-text="启动时检查 GitHub Releases（不自动安装）"
          @change="desktopOption('updates', !!$event)"
        />
        <span v-if="data.desktop.updates"
          >{{
            !data.desktop.update
              ? '检查中…'
              : data.desktop.update === 'current'
                ? '没有新版本'
                : data.desktop.update === 'unavailable'
                  ? '更新检查不可用'
                  : `新版本 ${data.desktop.update}`
          }}
          ·
          <a
            href="https://github.com/jovrx/prj_terminal_control/releases"
            target="_blank"
            rel="noopener noreferrer"
            >版本页面</a
          ></span
        >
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
        <ElFormItem label="临时请求错误自动恢复">
          <ElSwitch v-model="form.auto_recovery" aria-label="临时请求错误自动恢复" />
          <span class="field-help"
            >所有终端共用额度，按中断顺序轮换，每次仅尝试一个终端。取消任务跟踪可停止该任务的自动恢复。</span
          >
        </ElFormItem>
        <div class="form-two-col">
          <ElFormItem label="最小尝试间隔（分钟）">
            <ElInput
              v-model="form.recovery_min_minutes"
              type="number"
              min="1"
              max="1440"
              aria-label="最小尝试间隔（分钟）"
            />
          </ElFormItem>
          <ElFormItem label="最大尝试间隔（分钟）">
            <ElInput
              v-model="form.recovery_max_minutes"
              type="number"
              min="1"
              max="1440"
              aria-label="最大尝试间隔（分钟）"
            />
          </ElFormItem>
        </div>
        <ElFormItem label="最长自动等待（小时）">
          <ElInput
            v-model="form.recovery_max_wait_hours"
            type="number"
            min="1"
            max="168"
            aria-label="最长自动等待（小时）"
          />
          <span class="field-help"
            >默认间隔 10→15→20→30 分钟，此后每 30 分钟尝试。默认最多等待 24
            小时，中断和确认恢复时推送飞书通知。</span
          >
        </ElFormItem>
        <div class="form-divider"></div>
        <ElFormItem label="本机已安装的 Agent">
          <div class="agent-discovery-controls">
            <ElSelect
              v-model="selectedAgent"
              aria-label="检测到的 Agent"
              placeholder="选择本机 Agent"
            >
              <ElOption
                v-for="item in agents"
                :key="item.agent"
                :value="item.agent"
                :label="item.installed ? item.name : `${item.name}（未检测到）`"
                :disabled="!item.installed"
              />
            </ElSelect>
            <ElButton :loading="detecting" :disabled="!online" @click="detect">重新检测</ElButton>
            <ElButton
              :disabled="!selected?.installed || hasActiveTasks || !online"
              @click="useDetected"
              >使用检测命令</ElButton
            >
          </div>
          <span class="field-help"
            >自动检测 Codex、Claude Code 和 DeepSeek Harness。选中后可填入启动命令并保存。</span
          >
          <span v-if="selected?.executable" class="field-help">{{ selected.executable }}</span>
        </ElFormItem>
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
        <ElFormItem label="DeepSeek Harness 启动器" for="deepseek-command">
          <ElInput id="deepseek-command" v-model="form.deepseek_command" class="mono-input" />
          <span class="field-help">填写 dsh 或指定启动器的绝对路径。</span>
        </ElFormItem>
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
      <MaintenancePanel :request="request" :online="online" :terminals="terminals" />
    </div>
  </div>
</template>

<style scoped>
.desktop-preferences {
  display: grid;
  gap: 6px;
  margin-bottom: 20px;
  font-size: 13px;
}
</style>
