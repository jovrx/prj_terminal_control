<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import {
  ElButton,
  ElDialog,
  ElForm,
  ElFormItem,
  ElInput,
  ElMessage,
  ElMessageBox,
  ElOption,
  ElSelect,
} from 'element-plus'
import { message } from '../domain'
import type { RequestApi } from '../types'

interface Target {
  machine_id: string
  project_id: string
}
interface Group extends Target {
  chat_id: string
  operators: string[]
}
interface Project extends Target {
  machine_name: string
  project_name: string
  online: boolean
  supported: boolean
}

const props = defineProps<{
  botId: string
  configured: boolean
  online: boolean
  request: RequestApi
}>()
const endpoint = `/api/settings/feishu/bots/${encodeURIComponent(props.botId)}/project-groups`
const data = ref<{ groups: Group[]; projects: Project[] }>({ groups: [], projects: [] })
const loading = ref(false)
const saving = ref(false)
const opened = ref(false)
const editing = ref<Group | null>(null)
const error = ref('')
const formError = ref('')
const form = reactive({ chatId: '', project: '', operators: '' })
const operators = computed(() => [...new Set(form.operators.split(/[\s,，]+/).filter(Boolean))])
const canSave = computed(
  () =>
    props.online &&
    props.configured &&
    /^oc_[\w-]{1,197}$/.test(form.chatId.trim()) &&
    form.project &&
    operators.value.length > 0 &&
    operators.value.length <= 100 &&
    operators.value.every((id) => /^ou_[\w-]{1,197}$/.test(id)),
)

function projectKey(target: Target) {
  return JSON.stringify([target.machine_id, target.project_id])
}
function projectName(target: Target) {
  const project = data.value.projects.find((item) => projectKey(item) === projectKey(target))
  return project
    ? `${project.machine_name} · ${project.project_name}`
    : `${target.machine_id} · ${target.project_id}`
}
const hasCurrentProject = computed(() => {
  const current = editing.value
  return current && data.value.projects.some((item) => projectKey(item) === projectKey(current))
})

async function load() {
  if (!props.online || loading.value) return
  loading.value = true
  error.value = ''
  try {
    data.value = await props.request<typeof data.value>(endpoint)
  } catch (err) {
    error.value = message(err)
  } finally {
    loading.value = false
  }
}
watch(() => props.online, load, { immediate: true })

function edit(group: Group | null) {
  editing.value = group
  form.chatId = group?.chat_id || ''
  form.project = group ? projectKey(group) : ''
  form.operators = group?.operators.join('\n') || ''
  formError.value = ''
  opened.value = true
}
function route(chatId: string) {
  return `${endpoint}/${encodeURIComponent(chatId)}`
}
async function save() {
  if (!canSave.value || saving.value) return
  const chatId = form.chatId.trim()
  if (!editing.value && data.value.groups.some((group) => group.chat_id === chatId)) {
    formError.value = '此群已绑定，请编辑已有绑定。'
    return
  }
  saving.value = true
  formError.value = ''
  const [machine_id, project_id] = JSON.parse(form.project) as [string, string]
  try {
    await props.request(route(chatId), {
      method: 'PUT',
      body: JSON.stringify({ machine_id, project_id, operators: operators.value }),
    })
    opened.value = false
    ElMessage.success('项目群绑定已保存')
    await load()
  } catch (err) {
    formError.value = message(err)
  } finally {
    saving.value = false
  }
}
async function remove(group: Group) {
  try {
    await ElMessageBox.confirm('解除绑定后，此群的卡片将失效，后续版本停止派发。', '解除项目群绑定')
  } catch {
    return
  }
  saving.value = true
  error.value = ''
  try {
    await props.request(route(group.chat_id), { method: 'DELETE' })
    ElMessage.success('项目群已解绑')
    await load()
  } catch (err) {
    error.value = message(err)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <section class="panel feishu-roster" aria-label="项目群绑定">
    <div class="panel-heading">
      <h3>项目群绑定</h3>
      <div>
        <ElButton :disabled="!online || saving" :loading="loading" @click="load"> 刷新 </ElButton>
        <ElButton
          type="primary"
          :disabled="!online || !configured || saving || loading"
          @click="edit(null)"
        >
          绑定群聊
        </ElButton>
      </div>
    </div>
    <p class="field-help">
      将同一个应用机器人加到各项目群。绑定后，授权成员在群中发送「@机器人 终端」即可打开操作卡片。
    </p>
    <p v-if="!configured" class="inline-notice">请先启用应用机器人并配置应用凭证。</p>
    <p v-if="error" class="form-error" role="alert">{{ error }}</p>
    <ul v-if="data.groups.length" class="feishu-bot-list" aria-label="已绑定项目群">
      <li v-for="group in data.groups" :key="group.chat_id">
        <div class="feishu-bot-name">
          <strong>{{ projectName(group) }}</strong>
          <span class="muted">{{ group.chat_id }} · {{ group.operators.length }} 位操作者</span>
        </div>
        <div class="feishu-bot-actions">
          <ElButton :disabled="!online || !configured || saving" @click="edit(group)">
            编辑
          </ElButton>
          <ElButton text type="danger" :disabled="!online || saving" @click="remove(group)">
            解绑
          </ElButton>
        </div>
      </li>
    </ul>
    <p v-else-if="!loading && !error" class="muted">此机器人暂无已绑定项目群。</p>

    <ElDialog
      v-model="opened"
      :title="editing ? '编辑项目群' : '绑定项目群'"
      width="min(540px, calc(100vw - 32px))"
      :close-on-click-modal="false"
      :close-on-press-escape="!saving"
      :show-close="!saving"
    >
      <ElForm label-position="top" :disabled="saving" @submit.prevent="save">
        <ElFormItem label="飞书群聊 ID" for="feishu-project-group-chat">
          <ElInput
            id="feishu-project-group-chat"
            v-model="form.chatId"
            placeholder="oc_…"
            maxlength="200"
            :disabled="!!editing"
          />
        </ElFormItem>
        <ElFormItem label="执行项目" for="feishu-project-group-target">
          <ElSelect
            id="feishu-project-group-target"
            v-model="form.project"
            placeholder="选择机器和项目"
            filterable
          >
            <ElOption
              v-if="editing && !hasCurrentProject"
              :value="projectKey(editing)"
              :label="`${projectName(editing)} · 未连接`"
            />
            <ElOption
              v-for="project in data.projects"
              :key="projectKey(project)"
              :value="projectKey(project)"
              :label="`${projectName(project)}${!project.online ? ' · 离线' : !project.supported ? ' · 需更新节点' : ''}`"
              :disabled="
                (!project.online || !project.supported) &&
                (!editing || projectKey(editing) !== projectKey(project))
              "
            />
          </ElSelect>
        </ElFormItem>
        <ElFormItem label="操作者 Open ID" for="feishu-project-group-operators">
          <ElInput
            id="feishu-project-group-operators"
            v-model="form.operators"
            type="textarea"
            :rows="4"
            placeholder="ou_…，每行一位"
          />
          <span class="field-help">只有名单中的成员可以下发任务或启动自动开发。</span>
        </ElFormItem>
        <p v-if="formError" class="form-error" role="alert">{{ formError }}</p>
        <div class="dialog-actions">
          <ElButton :disabled="saving" @click="opened = false">取消</ElButton>
          <ElButton native-type="submit" type="primary" :loading="saving" :disabled="!canSave">
            保存绑定
          </ElButton>
        </div>
      </ElForm>
    </ElDialog>
  </section>
</template>
