<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  Check,
  Clock3,
  FileText,
  History as HistoryIcon,
  ShieldCheck,
  TerminalSquare,
} from 'lucide-vue-next'
import {
  ElButton,
  ElCheckbox,
  ElDialog,
  ElDrawer,
  ElInput,
  ElImage,
  ElMessage,
  ElMessageBox,
  ElSkeleton,
  ElTabPane,
  ElTabs,
  ElTimeline,
  ElTimelineItem,
} from 'element-plus'
import {
  agentNames,
  elapsed,
  formatTime,
  message,
  statusNames,
  statusTone,
  stopped,
} from '../domain'
import type { Audit, History, RequestApi, Task } from '../types'
import StatusBadge from './StatusBadge.vue'

const props = defineProps<{ taskId: string | null; online: boolean; request: RequestApi }>()
const emit = defineEmits<{ close: []; changed: [] }>()
const task = ref<Task | null>(null),
  history = ref<History[]>([]),
  logs = ref<Audit[]>([])
const visibleResultText = computed(
  () => task.value?.result_display?.formatted ?? task.value?.result_text?.text ?? '',
)
async function copyResultText() {
  const saved = task.value?.result_text
  if (!saved) return
  try {
    await navigator.clipboard.writeText(saved.text)
    ElMessage.success('已复制保存的文字')
  } catch {
    ElMessage.error('无法访问剪贴板，可选中文字手动复制。')
  }
}
const loading = ref(false),
  busy = ref(false),
  error = ref(''),
  tab = ref('content')
const releasing = ref(false),
  confirmed = ref(false),
  reason = ref('')
let fetching = false,
  disposed = false
const screenshotUrl = ref(''),
  imageError = ref(''),
  imageLoading = ref(false)
let imageKey = ''
function clearImage() {
  if (screenshotUrl.value) URL.revokeObjectURL(screenshotUrl.value)
  screenshotUrl.value = ''
  imageKey = ''
}
async function loadImage(detail: Task) {
  if (detail.screenshot_status !== 'captured') return
  const key = `${detail.task_id}|${detail.screenshot_at}`
  if (imageKey === key || imageLoading.value) return
  imageLoading.value = true
  imageError.value = ''
  try {
    const image = await props.request<Blob>(
      `/api/tasks/${encodeURIComponent(detail.task_id)}/screenshot`,
      {},
      'blob',
    )
    if (disposed || detail.task_id !== props.taskId) return
    clearImage()
    screenshotUrl.value = URL.createObjectURL(image)
    imageKey = key
  } catch {
    if (!disposed) imageError.value = '截图读取失败，请检查连接后重试。'
  } finally {
    imageLoading.value = false
  }
}
async function load() {
  const id = props.taskId
  if (!id || fetching) return
  fetching = true
  try {
    const [detail, events, audit] = await Promise.all([
      props.request<Task>(`/api/tasks/${encodeURIComponent(id)}`),
      props.request<History[]>(`/api/tasks/${encodeURIComponent(id)}/history`),
      props.request<Audit[]>(`/api/logs?task_id=${encodeURIComponent(id)}`),
    ])
    if (disposed || id !== props.taskId) return
    task.value = detail
    history.value = events
    logs.value = audit
    error.value = ''
    await loadImage(detail)
  } catch (err) {
    if (!disposed && id === props.taskId) error.value = message(err)
  } finally {
    fetching = false
    loading.value = false
  }
}
watch(
  () => props.taskId,
  () => {
    task.value = null
    clearImage()
    imageError.value = ''
    history.value = []
    logs.value = []
    error.value = ''
    tab.value = 'content'
    releasing.value = false
    loading.value = true
    void load()
  },
  { immediate: true },
)
const timer = setInterval(() => {
  if (props.online) void load()
}, 3000)
onBeforeUnmount(() => {
  disposed = true
  clearImage()
  clearInterval(timer)
})

async function cancel() {
  if (!task.value || busy.value || !props.online) return
  try {
    await ElMessageBox.confirm(
      '取消后将停止跟踪此任务，但 Agent 会继续运行，窗口预留会保留。',
      '取消任务跟踪',
      {
        confirmButtonText: '确认取消',
        cancelButtonText: '继续跟踪',
        type: 'warning',
      },
    )
  } catch {
    return
  }
  busy.value = true
  try {
    task.value = await props.request<Task>(
      `/api/tasks/${encodeURIComponent(task.value.task_id)}/cancel`,
      { method: 'POST' },
    )
    emit('changed')
    await load()
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
function openRelease() {
  confirmed.value = false
  reason.value = ''
  releasing.value = true
}
async function release() {
  if (!task.value || !confirmed.value || !reason.value.trim() || !props.online || busy.value) return
  busy.value = true
  try {
    task.value = await props.request<Task>(
      `/api/tasks/${encodeURIComponent(task.value.task_id)}/release`,
      {
        method: 'POST',
        body: JSON.stringify({ confirmed_idle: true, reason: reason.value.trim() }),
      },
    )
    releasing.value = false
    emit('changed')
    await load()
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
</script>
<template>
  <ElDrawer
    :model-value="!!taskId"
    title="任务详情"
    size="640px"
    :close-on-click-modal="!busy"
    @close="emit('close')"
    class="task-drawer"
  >
    <ElSkeleton v-if="loading && !task" :rows="8" animated />
    <p v-if="error" class="form-error" role="alert">{{ error }}</p>
    <template v-if="task"
      ><div class="drawer-status">
        <StatusBadge :label="statusNames[task.status]" :tone="statusTone(task.status)" /><span
          class="reservation-label"
          :class="{ held: task.reserved }"
          >{{ task.reserved ? '窗口预留中' : '已释放' }}</span
        >
      </div>
      <h2 class="drawer-task-title">{{ task.instruction.split('\n')[0] }}</h2>
      <code class="drawer-task-id">{{ task.task_id }}</code>
      <div v-if="task.source === 'task_pool'" class="task-source-snapshot">
        来源：任务池 · {{ task.pool_title }} · 项目快照：{{ task.pool_project_name || '未分组' }}
      </div>
      <div v-else-if="task.source === 'team'" class="task-source-snapshot">来源：团队派发</div>
      <div v-else class="task-source-snapshot">来源：手动输入</div>
      <div class="drawer-target">
        <TerminalSquare :size="17" /><span>{{ agentNames[task.agent] }}</span
        ><code>{{ task.terminal_id }}</code>
      </div>
      <div class="task-time-grid">
        <div>
          <span>创建时间</span><strong>{{ formatTime(task.created_at) }}</strong>
        </div>
        <div>
          <span>发送时间</span><strong>{{ formatTime(task.sent_at) }}</strong>
        </div>
        <div>
          <span>开始时间</span><strong>{{ formatTime(task.started_at) }}</strong>
        </div>
        <div>
          <span>结束跟踪</span><strong>{{ formatTime(task.completed_at) }}</strong>
        </div>
      </div>
      <div class="elapsed-strip">
        <Clock3 :size="16" /><span
          >总耗时 <strong>{{ elapsed(task) }}</strong></span
        ><small>{{
          task.time_basis === 'observed_running'
            ? '开始时间来自执行采样'
            : task.time_basis === 'sent_at'
              ? '开始时间采用发送时间'
              : '尚未发送'
        }}</small>
      </div>
      <div v-if="task.status === 'WAITING_APPROVAL'" class="inline-notice">
        Agent 需要人工确认，请到对应终端处理。控制台会继续监控。
      </div>
      <div
        v-if="task.status === 'WAITING_RECOVERY' || task.status === 'RECOVERING'"
        class="inline-notice"
      >
        {{
          task.status === 'RECOVERING'
            ? '继续指令已发送，正在确认有效执行进展。'
            : '请求中断，已加入共用额度恢复队列。'
        }}
        已尝试 {{ task.recovery_attempts || 0 }} 次。
        <template v-if="task.recovery_next_at != null">
          全队下次尝试：{{
            formatTime(new Date(task.recovery_next_at * 1000).toISOString())
          }}，按中断顺序轮换。
        </template>
        等待期间暂停执行超时计时；取消跟踪可停止自动恢复。
      </div>
      <div v-if="task.status === 'NEEDS_MANUAL_CHECK'" class="inline-notice">
        无法可靠确认执行状态。请检查实际终端，确认空闲后再释放窗口。
      </div>
      <ElTabs v-model="tab" class="detail-tabs"
        ><ElTabPane name="content"
          ><template #label
            ><span class="tab-label"><FileText :size="15" />任务内容</span></template
          >
          <h4 class="detail-label">完整指令</h4>
          <pre class="instruction-text">{{ task.instruction }}</pre>
          <template v-if="task.pool_snapshot">
            <h4 class="detail-label">原模板正文（提交时快照）</h4>
            <pre class="instruction-text pool-original-text">{{
              task.pool_snapshot.instruction
            }}</pre>
          </template>
          <p v-if="task.completion_source" class="detail-reason">
            完成依据：{{
              task.completion_source === 'hook'
                ? '项目 Agent Hook'
                : task.completion_source === 'manual'
                  ? '人工确认'
                  : '终端关键字与状态检测'
            }}
          </p>
          <section v-if="task.result_text">
            <div class="result-text-heading">
              <h4 class="detail-label">
                {{ task.result_text.source === 'legacy_summary' ? '历史文字摘要' : '任务文字结果' }}
                <span v-if="task.result_display?.language === 'json'">（JSON）</span>
              </h4>
              <ElButton text @click="copyResultText">复制文字</ElButton>
            </div>
            <p v-if="task.result_text.source === 'terminal_diff'" class="detail-reason">
              从本轮任务结束时可读取的终端输出中提取。
              <template v-if="task.result_text.truncated"
                >内容过长，已保存最后 12,000 个字符。</template
              >
            </p>
            <template v-if="task.result_display?.preview">
              <pre class="result-text result-preview">{{ task.result_display.preview }}</pre>
              <details class="result-text-details">
                <summary>展开已保存的文字</summary>
                <pre class="result-text">{{ visibleResultText }}</pre>
              </details>
            </template>
            <pre v-else class="result-text">{{ visibleResultText }}</pre>
          </section>
          <p v-else class="detail-reason">
            {{
              task.status === 'COMMAND_SENT'
                ? '原生命令输入已发送。请在对应终端核对反馈；此状态不表示命令执行成功。'
                : stopped.has(task.status)
                  ? '此任务没有已保存的文字结果。'
                  : '任务结束后，可在这里查看已保存的文字结果。'
            }}
          </p>
          <h4 class="detail-label">完成时的终端截图</h4>
          <div v-if="task.screenshot_status === 'captured'" class="result-screenshot">
            <ElSkeleton v-if="imageLoading && !screenshotUrl" :rows="4" animated />
            <template v-if="screenshotUrl">
              <ElImage
                :src="screenshotUrl"
                :preview-src-list="[screenshotUrl]"
                preview-teleported
                fit="contain"
                alt="任务完成时的终端截图"
              />
              <div class="screenshot-actions">
                <span>{{ formatTime(task.screenshot_at) }} · 点击图片放大</span
                ><a :href="screenshotUrl" :download="`terminal-${task.task_id}.png`">下载截图</a>
              </div>
            </template>
            <p v-if="imageError" class="form-error">
              {{ imageError }} <ElButton text @click="loadImage(task)">重新读取</ElButton>
            </p>
          </div>
          <p v-else-if="task.screenshot_status === 'failed'" class="detail-reason">
            终端截图未能保存，请到对应终端查看实际输出。
          </p>
          <p v-else-if="task.screenshot_status === 'pruned'" class="detail-reason">
            此截图已按保留天数清理，任务文字仍可查看。
          </p>
          <p v-else class="detail-reason">
            {{
              stopped.has(task.status)
                ? '此任务未保存完成时的截图。'
                : '任务完成后会自动截取对应终端窗口。'
            }}
          </p>
          <template v-if="task.summary"
            ><h4 class="detail-label">状态说明</h4>
            <p class="detail-reason">{{ task.summary }}</p></template
          ></ElTabPane
        >
        <ElTabPane name="history"
          ><template #label
            ><span class="tab-label"
              ><HistoryIcon :size="15" />状态历史
              <span class="tab-count">{{ history.length }}</span></span
            ></template
          ><ElTimeline class="history-timeline"
            ><ElTimelineItem
              v-for="entry in [...history].reverse()"
              :key="entry.id"
              :timestamp="formatTime(entry.at)"
              placement="top"
              :color="entry.status === 'COMPLETED' ? '#287b57' : '#a7b7b0'"
              ><strong>{{ statusNames[entry.status] }}</strong>
              <p>{{ entry.reason }}</p></ElTimelineItem
            ></ElTimeline
          ></ElTabPane
        >
        <ElTabPane name="logs"
          ><template #label
            ><span class="tab-label"><ShieldCheck :size="15" />操作日志</span></template
          >
          <div v-if="!logs.length" class="empty-inline">暂无操作日志</div>
          <div v-for="entry in logs" :key="entry.id" class="audit-entry">
            <span>{{ formatTime(entry.at) }}</span
            ><strong>{{ entry.action }}</strong>
            <p>{{ entry.detail }}</p>
          </div></ElTabPane
        >
      </ElTabs>
    </template>
    <template #footer
      ><div v-if="task" class="drawer-footer">
        <span>取消跟踪不会中断 Agent</span
        ><ElButton
          v-if="!stopped.has(task.status)"
          :disabled="!online"
          :loading="busy"
          @click="cancel"
          >取消跟踪</ElButton
        ><ElButton
          v-if="stopped.has(task.status) && task.reserved"
          type="primary"
          :disabled="!online"
          :loading="busy"
          @click="openRelease"
          >释放窗口</ElButton
        ><ElButton v-else-if="!task.reserved" disabled><Check :size="15" />已释放</ElButton>
      </div></template
    >
  </ElDrawer>
  <ElDialog
    v-model="releasing"
    title="释放窗口预留"
    width="480px"
    :close-on-click-modal="false"
    :show-close="!busy"
    ><p class="dialog-intro">释放后，新的任务可以使用此窗口。请先在本机检查 Agent 已经空闲。</p>
    <label for="release-reason" class="field-label">检查说明</label
    ><ElInput
      id="release-reason"
      v-model="reason"
      type="textarea"
      :rows="3"
      maxlength="500"
      placeholder="记录你检查到的实际窗口状态"
      :disabled="busy"
    /><ElCheckbox v-model="confirmed" :disabled="busy" class="release-check"
      >我已确认实际终端空闲</ElCheckbox
    ><template #footer
      ><ElButton :disabled="busy" @click="releasing = false">返回</ElButton
      ><ElButton
        type="primary"
        :disabled="!confirmed || !reason.trim() || !online"
        :loading="busy"
        @click="release"
        >确认释放</ElButton
      ></template
    ></ElDialog
  >
</template>
