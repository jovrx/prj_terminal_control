<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { ElButton, ElInput } from 'element-plus'
import { message } from '../domain'
import type { RequestApi, Terminal } from '../types'

interface Durations {
  count: number
  last_ms: number | null
  average_ms: number | null
  max_ms: number | null
}
interface Sampling {
  rounds: Durations
  captures: number
  timeouts: number
  windows: (Durations & { terminal_id: string; timeouts: number })[]
}
interface Usage {
  database_bytes: number
  wal_bytes: number
  shm_bytes: number
  reusable_bytes: number
  task_count: number
  instruction_bytes: number
  result_text_bytes: number
  result_summary_bytes: number
  screenshot_count: number
  screenshot_bytes: number
}
interface ScreenshotSize {
  count: number
  bytes: number
}

const props = defineProps<{ request: RequestApi; online: boolean; terminals: Terminal[] }>()
const sampling = ref<Sampling | null>(null)
const samplingBusy = ref(false)
const samplingError = ref('')
const usage = ref<Usage | null>(null)
const storageBusy = ref(false)
const storageError = ref('')
const retention = ref('30')
const retentionValid = computed(
  () =>
    /^\d+$/.test(retention.value) &&
    Number(retention.value) >= 1 &&
    Number(retention.value) <= 3650,
)
const preview = ref<(ScreenshotSize & { cutoff: string }) | null>(null)
const removed = ref<ScreenshotSize | null>(null)
const storagePath = '/api/settings/storage'
const screenshotPath = `${storagePath}/screenshots`

watch(retention, () => {
  preview.value = null
})

async function loadSampling() {
  samplingBusy.value = true
  samplingError.value = ''
  try {
    sampling.value = await props.request<Sampling>('/api/settings/sampling')
  } catch (err) {
    samplingError.value = message(err)
  } finally {
    samplingBusy.value = false
  }
}

async function storageAction(action: () => Promise<void>) {
  storageBusy.value = true
  storageError.value = ''
  try {
    await action()
  } catch (err) {
    storageError.value = message(err)
  } finally {
    storageBusy.value = false
  }
}

async function loadStorage() {
  usage.value = await props.request<Usage>(storagePath)
}

function previewCleanup() {
  preview.value = null
  removed.value = null
  return storageAction(async () => {
    preview.value = await props.request(
      `${screenshotPath}?retention_days=${Number(retention.value)}`,
    )
  })
}

function cleanScreenshots() {
  const reviewed = preview.value
  if (!reviewed?.count) return
  preview.value = null
  return storageAction(async () => {
    removed.value = await props.request(screenshotPath, {
      method: 'POST',
      body: JSON.stringify({ cutoff: reviewed.cutoff }),
      timeoutMs: 120000,
    })
    await loadStorage()
  })
}

function downloadBackup() {
  return storageAction(async () => {
    const blob = await props.request<Blob>(
      `${storagePath}/backup`,
      {
        method: 'POST',
        timeoutMs: 180000,
      },
      'blob',
    )
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `termlooper-${new Date().toISOString().slice(0, 19).replaceAll(':', '-')}-utc.db`
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 30000)
  })
}

function formatBytes(bytes: number) {
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  const index = Math.min(
    Math.floor(Math.log(Math.max(1, bytes)) / Math.log(1024)),
    units.length - 1,
  )
  return `${new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 }).format(bytes / 1024 ** index)} ${units[index]}`
}

function time(value: number | null) {
  return value === null ? '—' : `${value} ms`
}

function timeoutRate(timeouts: number, count: number) {
  return count ? `${((timeouts / count) * 100).toFixed(1)}%（${timeouts}/${count}）` : '—'
}

function terminalName(id: string) {
  const terminal = props.terminals.find((row) => row.terminal_id === id)
  return terminal?.display_name || terminal?.title || id
}

onMounted(() => {
  void loadSampling()
  void storageAction(loadStorage)
})
</script>

<template>
  <section class="panel service-info maintenance-panel" aria-label="终端采样">
    <h3>终端采样</h3>
    <p class="field-help">
      统计本次运行最近 60 轮定时扫描和 500 次窗口读取。定时扫描最多同时读取 3 个窗口。
    </p>
    <dl v-if="sampling">
      <dt>整轮最近 / 平均 / 最长</dt>
      <dd>
        {{ time(sampling.rounds.last_ms) }} / {{ time(sampling.rounds.average_ms) }} /
        {{ time(sampling.rounds.max_ms) }}
      </dd>
      <dt>窗口读取超时率</dt>
      <dd>{{ timeoutRate(sampling.timeouts, sampling.captures) }}</dd>
    </dl>
    <details v-if="sampling?.windows.length">
      <summary>分终端耗时</summary>
      <dl>
        <template v-for="window in sampling.windows" :key="window.terminal_id">
          <dt :title="window.terminal_id">
            {{ terminalName(window.terminal_id) }} · {{ window.count }} 次
          </dt>
          <dd>
            {{ time(window.last_ms) }} / {{ time(window.average_ms) }} / {{ time(window.max_ms) }}
            <br />超时 {{ timeoutRate(window.timeouts, window.count) }}
          </dd>
        </template>
      </dl>
    </details>
    <p v-if="samplingError" class="form-error" role="alert">{{ samplingError }}</p>
    <ElButton :loading="samplingBusy" :disabled="!online" @click="loadSampling">刷新采样</ElButton>
  </section>

  <section class="panel service-info maintenance-panel" aria-label="SQLite 数据管理">
    <h3>SQLite 数据管理</h3>
    <dl v-if="usage">
      <dt>数据库与辅助文件</dt>
      <dd>{{ formatBytes(usage.database_bytes + usage.wal_bytes + usage.shm_bytes) }}</dd>
      <dt>库内可复用空间</dt>
      <dd>{{ formatBytes(usage.reusable_bytes) }}</dd>
      <dt>任务指令（{{ usage.task_count }} 项）</dt>
      <dd>{{ formatBytes(usage.instruction_bytes) }}</dd>
      <dt>任务结果正文</dt>
      <dd>{{ formatBytes(usage.result_text_bytes) }}</dd>
      <dt>任务结果摘要</dt>
      <dd>{{ formatBytes(usage.result_summary_bytes) }}</dd>
      <dt>PNG 截图（{{ usage.screenshot_count }} 张）</dt>
      <dd>{{ formatBytes(usage.screenshot_bytes) }}</dd>
    </dl>
    <div class="maintenance-actions">
      <ElButton :disabled="!online || storageBusy" @click="storageAction(loadStorage)"
        >刷新占用</ElButton
      >
      <ElButton :disabled="!online || storageBusy" @click="downloadBackup">下载数据库备份</ElButton>
    </div>
    <p class="field-help">备份包含任务与服务配置，请妥善保存。</p>
    <div class="form-divider"></div>
    <label for="screenshot-retention">截图保留天数（1～3650）</label>
    <div class="maintenance-actions">
      <ElInput
        id="screenshot-retention"
        v-model="retention"
        type="number"
        min="1"
        max="3650"
        step="1"
        :disabled="storageBusy"
      />
      <ElButton :disabled="!online || storageBusy || !retentionValid" @click="previewCleanup"
        >预览清理</ElButton
      >
    </div>
    <p class="field-help">清理后可继续查看任务正文与摘要。释放的空间留给 SQLite 复用。</p>
    <template v-if="preview">
      <p role="status">
        预计清理 {{ preview.count }} 张截图，释放 {{ formatBytes(preview.bytes) }}。
      </p>
      <ElButton
        v-if="preview.count"
        type="danger"
        :disabled="!online || storageBusy"
        @click="cleanScreenshots"
        >确认删除截图</ElButton
      >
    </template>
    <p v-if="storageBusy" class="field-help" role="status">处理中…</p>
    <p v-if="removed" role="status">
      已清理 {{ removed.count }} 张截图，共 {{ formatBytes(removed.bytes) }}。
    </p>
    <p v-if="storageError" class="form-error" role="alert">{{ storageError }}</p>
  </section>
</template>
