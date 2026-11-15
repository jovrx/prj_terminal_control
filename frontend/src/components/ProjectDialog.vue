<script setup lang="ts">
import { reactive, ref, watch } from 'vue'
import { ElButton, ElDialog, ElForm, ElFormItem, ElInput, ElInputNumber } from 'element-plus'
import { message } from '../domain'
import type { Project, RequestApi } from '../types'

const props = defineProps<{
  open: boolean
  project: Project | null
  online: boolean
  request: RequestApi
}>()
const emit = defineEmits<{ close: []; saved: [project: Project] }>()
const form = reactive({ name: '', directory: '', sort_order: 0 })
const busy = ref(false),
  error = ref('')
watch(
  () => props.open,
  (open) => {
    if (!open) return
    form.name = props.project?.name || ''
    form.directory = props.project?.directory || ''
    form.sort_order = props.project?.sort_order ?? 0
    error.value = ''
  },
)
async function save() {
  if (busy.value || !props.online || !form.directory.trim()) return
  busy.value = true
  error.value = ''
  try {
    const project = await props.request<Project>(
      props.project ? `/api/projects/${props.project.project_id}` : '/api/projects',
      {
        method: props.project ? 'PATCH' : 'POST',
        body: JSON.stringify({
          name: form.name.trim(),
          directory: form.directory,
          sort_order: form.sort_order,
        }),
      },
    )
    emit('saved', project)
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
</script>
<template>
  <ElDialog
    :model-value="open"
    :title="project ? '配置项目' : '新建项目'"
    width="520px"
    :close-on-click-modal="false"
    :show-close="!busy"
    :close-on-press-escape="!busy"
    @close="emit('close')"
  >
    <ElForm label-position="top" @submit.prevent="save">
      <ElFormItem label="项目名称"
        ><ElInput
          v-model="form.name"
          aria-label="项目名称"
          maxlength="100"
          :placeholder="project ? '项目名称' : '留空使用目录名称'"
      /></ElFormItem>
      <ElFormItem label="项目目录" required
        ><ElInput
          v-model="form.directory"
          aria-label="项目目录"
          placeholder="例如 D:\work\my-project"
          maxlength="4096"
      /></ElFormItem>
      <p class="project-form-hint">填写本机已存在的绝对目录。新建终端将在此目录启动。</p>
      <p v-if="project" class="project-form-hint">修改目录只影响以后新建的终端。</p>
      <ElFormItem label="项目排序值">
        <ElInputNumber
          v-model="form.sort_order"
          aria-label="项目排序值"
          :min="-2147483648"
          :max="2147483647"
          :precision="0"
        />
        <span class="field-help">数值越小越靠前；相同值按创建顺序。Web 与飞书同步生效。</span>
      </ElFormItem>
      <p v-if="error" class="project-error" role="alert">{{ error }}</p>
    </ElForm>
    <template #footer
      ><ElButton :disabled="busy" @click="emit('close')">取消</ElButton
      ><ElButton
        type="primary"
        :loading="busy"
        :disabled="!online || !form.directory.trim() || (!!project && !form.name.trim())"
        @click="save"
        >保存项目</ElButton
      ></template
    >
  </ElDialog>
</template>
