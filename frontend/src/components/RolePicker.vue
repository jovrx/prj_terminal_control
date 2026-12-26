<script setup lang="ts">
import { ref } from 'vue'
import { ElButton, ElDialog, ElInput, ElMessageBox } from 'element-plus'
import { message } from '../domain'
import type { RequestApi, AgentRole } from '../types'

const props = defineProps<{ request: RequestApi; disabled?: boolean }>()
const selected = defineModel<AgentRole | null>({ required: true })
const opened = ref(false)
const busy = ref(false)
const error = ref('')
const roles = ref<AgentRole[]>([])
const draft = ref<Omit<AgentRole, 'prefix'> | null>(null)
const path = '/api/agent-roles'

async function perform(action: () => Promise<void>) {
  if (busy.value) return
  error.value = ''
  busy.value = true
  try {
    await action()
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
function back() {
  draft.value = null
  error.value = ''
}
function open() {
  draft.value = null
  roles.value = []
  opened.value = true
  void perform(async () => {
    roles.value = await props.request<AgentRole[]>(path)
  })
}
function edit(role?: AgentRole) {
  error.value = ''
  const {
    role_id = '',
    revision = 0,
    name = '',
    scope = '',
    responsibilities = '',
    prompt = '',
  } = role || {}
  draft.value = { role_id, revision, name, scope, responsibilities, prompt }
}
function choose(role: AgentRole) {
  selected.value = role
  opened.value = false
}
function save() {
  if (!draft.value) return
  const { role_id, revision, ...fields } = draft.value
  void perform(async () =>
    choose(
      await props.request<AgentRole>(role_id ? `${path}/${role_id}` : path, {
        method: role_id ? 'PUT' : 'POST',
        body: JSON.stringify(role_id ? { ...fields, revision } : fields),
      }),
    ),
  )
}
async function remove(role: AgentRole) {
  try {
    await ElMessageBox.confirm(`删除「${role.name}」？已创建的任务和计划不受影响。`, '删除角色')
  } catch {
    return
  }
  await perform(async () => {
    await props.request(`${path}/${role.role_id}?revision=${role.revision}`, { method: 'DELETE' })
    if (selected.value?.role_id === role.role_id) selected.value = null
    roles.value = roles.value.filter((item) => item.role_id !== role.role_id)
  })
}
</script>
<template>
  <div class="role-picker">
    <div class="row">
      <span>{{ selected?.name || 'Agent 角色（可选）' }}</span>
      <ElButton size="small" :disabled="disabled" @click="open">{{
        selected ? '更换角色' : '选择角色'
      }}</ElButton>
      <ElButton v-if="selected" text size="small" :disabled="disabled" @click="selected = null"
        >移除</ElButton
      >
    </div>
    <small v-if="selected">{{ selected.prefix }}</small>
    <ElDialog
      v-model="opened"
      append-to-body
      title="Agent 角色模板"
      width="min(560px,94vw)"
      :close-on-click-modal="false"
      :close-on-press-escape="!busy"
      :show-close="!busy"
    >
      <p>模板在本机项目间共享。角色只为任务添加文字说明，不限制文件权限，也不切换模型。</p>
      <div v-if="draft" class="role-fields">
        <label
          >角色名称<ElInput
            v-model="draft.name"
            aria-label="角色名称"
            maxlength="40"
            placeholder="例如：后端工程师"
        /></label>
        <label
          >工作范围<ElInput
            v-model="draft.scope"
            aria-label="工作范围"
            maxlength="120"
            placeholder="例如：仅修改 src/api 和 tests"
        /></label>
        <label
          >角色职责<ElInput
            v-model="draft.responsibilities"
            aria-label="角色职责"
            maxlength="120"
            placeholder="负责接口实现与兼容性测试"
        /></label>
        <label
          >提示词<ElInput
            v-model="draft.prompt"
            aria-label="提示词"
            type="textarea"
            :rows="4"
            maxlength="300"
            show-word-limit
        /></label>
      </div>
      <template v-else>
        <p v-if="!busy && !roles.length && !error">暂无角色，可新增后在多次任务中使用。</p>
        <article v-for="role in roles" :key="role.role_id">
          <div class="row">
            <strong>{{ role.name }}</strong>
            <ElButton size="small" :disabled="busy" @click="edit(role)">编辑</ElButton>
            <ElButton size="small" type="danger" text :disabled="busy" @click="remove(role)"
              >删除</ElButton
            >
            <ElButton size="small" type="primary" :disabled="busy" @click="choose(role)"
              >使用</ElButton
            >
          </div>
          <small
            >职责：{{ role.responsibilities }}<br />范围：{{ role.scope }}<br />提示：{{
              role.prompt
            }}</small
          >
        </article>
      </template>
      <p v-if="error" role="alert" class="form-error">{{ error }}</p>
      <template #footer>
        <template v-if="draft">
          <ElButton
            :disabled="busy"
            @click="back"
            >返回</ElButton
          >
          <ElButton
            type="primary"
            :loading="busy"
            :disabled="
              ![draft.name, draft.scope, draft.responsibilities, draft.prompt].every((v) =>
                v.trim(),
              )
            "
            @click="save"
            >保存并使用</ElButton
          >
        </template>
        <ElButton v-else type="primary" :disabled="busy" @click="edit()">新增角色</ElButton>
      </template>
    </ElDialog>
  </div>
</template>
<style scoped>
.role-picker {
  margin: 12px 0;
  font-size: 14px;
}
.row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.row > :first-child {
  margin-right: auto;
  overflow-wrap: anywhere;
}
.role-fields,
article {
  display: grid;
  gap: 12px;
  padding-top: 14px;
}
article {
  border-top: 1px solid var(--border);
  margin-top: 14px;
}
small {
  display: block;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  color: var(--text-secondary);
  line-height: 1.55;
  margin-top: 6px;
}
</style>
