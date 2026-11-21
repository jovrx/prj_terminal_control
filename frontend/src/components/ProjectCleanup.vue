<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElButton, ElDialog } from 'element-plus'
import { message } from '../domain'
import type { RequestApi } from '../types'

type Entry = {
  branch: string
  kind: 'branch' | 'development' | 'integration'
  path: string | null
  target: string
  reason: string | null
  revision: string | null
}
type Result = {
  branch: string
  status: 'removed' | 'skipped' | 'partial'
  reason: string | null
}

const props = defineProps<{ projectId: string; request: RequestApi }>()
const emit = defineEmits<{ close: [] }>()
const endpoint = `/api/projects/${encodeURIComponent(props.projectId)}/development/cleanup`
const timeoutMs = 120000
const entries = ref<Entry[]>([])
const selected = ref<string[]>([])
const results = ref<Result[]>([])
const busy = ref(false)
const error = ref('')
const eligible = computed(() => entries.value.filter((entry) => !entry.reason))
const removedCount = computed(
  () => results.value.filter((item) => item.status === 'removed').length,
)
const remaining = computed(() => results.value.filter((item) => item.status !== 'removed'))
const labels = { branch: '旧需求分支', development: '开发工作区', integration: '集成工作区' }

async function preview() {
  entries.value = await props.request<Entry[]>(endpoint, { timeoutMs })
  selected.value = eligible.value.map((entry) => entry.branch)
}

async function load() {
  busy.value = true
  error.value = ''
  selected.value = []
  try {
    await preview()
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}

async function apply() {
  const items = eligible.value
    .filter((entry) => selected.value.includes(entry.branch))
    .map(({ branch, revision }) => ({ branch, revision }))
  if (busy.value || !items.length) return
  busy.value = true
  error.value = ''
  results.value = []
  selected.value = []
  try {
    results.value = await props.request<Result[]>(endpoint, {
      method: 'POST',
      body: JSON.stringify({ items }),
      timeoutMs,
    })
    await preview()
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}

onMounted(load)
</script>

<template>
  <ElDialog
    :model-value="true"
    title="清理预览"
    width="min(680px, calc(100vw - 32px))"
    :show-close="!busy"
    :close-on-click-modal="false"
    :close-on-press-escape="!busy"
    @update:model-value="emit('close')"
  >
    <p v-if="error" class="project-error" role="alert">{{ error }}</p>
    <div v-if="results.length">
      <p role="status">已清理 {{ removedCount }} 项，{{ remaining.length }} 项待处理。</p>
      <ul v-if="remaining.length" class="cleanup-list">
        <li v-for="item in remaining" :key="item.branch">
          <code>{{ item.branch }}</code>
          <span>{{ item.status === 'partial' ? '已移除工作区，分支待清理' : '已跳过' }}</span>
          <small>{{ item.reason }}</small>
        </li>
      </ul>
    </div>
    <p v-if="busy && !entries.length" role="status">正在检查分支和工作区…</p>
    <p v-if="!busy && !error && !entries.length">当前项目暂无可检查的并行开发分支。</p>
    <ul v-if="entries.length" class="cleanup-list" aria-label="清理预览结果">
      <li v-for="entry in entries" :key="entry.branch">
        <label v-if="!entry.reason">
          <input
            v-model="selected"
            type="checkbox"
            :value="entry.branch"
            :disabled="busy || !!error"
          />
          <code>{{ entry.branch }}</code>
        </label>
        <code v-else>{{ entry.branch }}</code>
        <span>{{ labels[entry.kind] }} · {{ entry.target }}</span>
        <small v-if="entry.path">{{ entry.path }}</small>
        <small v-if="entry.reason">{{ entry.reason }}</small>
      </li>
    </ul>
    <template #footer>
      <ElButton :disabled="busy" @click="emit('close')">关闭</ElButton>
      <ElButton :disabled="busy" @click="load">刷新预览</ElButton>
      <ElButton type="danger" :disabled="busy || !!error || !selected.length" @click="apply">
        确认清理 {{ selected.length }} 项
      </ElButton>
    </template>
  </ElDialog>
</template>

<style scoped>
.cleanup-list {
  display: grid;
  gap: 12px;
  max-height: min(48vh, 420px);
  overflow: auto;
  margin: 0;
  padding: 0;
  list-style: none;
}
.cleanup-list li {
  display: grid;
  gap: 4px;
  padding: 8px;
  border: 1px solid var(--el-border-color);
  border-radius: 6px;
  overflow-wrap: anywhere;
}
.cleanup-list label {
  display: flex;
  align-items: baseline;
  gap: 6px;
}
</style>
