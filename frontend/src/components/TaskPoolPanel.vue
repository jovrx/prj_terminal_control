<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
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
import { Pencil, Plus, Trash2 } from 'lucide-vue-next'
import { message } from '../domain'
import type { Project, RequestApi, TaskPoolItem } from '../types'

const props = defineProps<{
  items: TaskPoolItem[]
  projects: Project[]
  online: boolean
  request: RequestApi
}>()
const emit = defineEmits<{ changed: [] }>()
const editing = ref<TaskPoolItem | null>(null)
const open = ref(false)
const busy = ref(false)
const error = ref('')
const form = reactive({ title: '', instruction: '', project_id: '' })
const groups = computed(() => {
  const grouped = new Map<string, { name: string; items: TaskPoolItem[] }>()
  for (const item of props.items) {
    const key = item.project_id || ''
    const group = grouped.get(key) || {
      name: item.project_id ? item.project_name : '未分组',
      items: [],
    }
    group.items.push(item)
    grouped.set(key, group)
  }
  return [...grouped.values()]
})
function start(item?: TaskPoolItem) {
  editing.value = item || null
  form.title = item?.title || ''
  form.instruction = item?.instruction || ''
  form.project_id = item?.project_id || ''
  error.value = ''
  open.value = true
}
async function save() {
  if (busy.value || !props.online || !form.title.trim() || !form.instruction.trim()) return
  busy.value = true
  error.value = ''
  try {
    await props.request<TaskPoolItem>(
      editing.value ? `/api/task-pool/${editing.value.pool_id}` : '/api/task-pool',
      {
        method: editing.value ? 'PATCH' : 'POST',
        body: JSON.stringify({
          title: form.title.trim(),
          instruction: form.instruction,
          project_id: form.project_id || null,
        }),
      },
    )
    open.value = false
    emit('changed')
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
async function remove(item: TaskPoolItem) {
  try {
    await ElMessageBox.confirm(
      `确认删除“${item.title}”吗？删除后只能从任务历史查看消费记录。`,
      '删除任务池模板',
      {
        confirmButtonText: '删除',
        cancelButtonText: '取消',
        type: 'warning',
      },
    )
  } catch {
    return
  }
  try {
    await props.request(`/api/task-pool/${item.pool_id}`, { method: 'DELETE' })
    emit('changed')
  } catch (err) {
    error.value = message(err)
  }
}
</script>
<template>
  <section class="panel task-pool-panel">
    <div class="panel-heading task-pool-heading">
      <div>
        <h3>任务模板</h3>
        <p>模板被成功提交后会从任务池移除，历史快照会永久保留。</p>
      </div>
      <ElButton type="primary" :disabled="!online" @click="start()"
        ><Plus :size="15" />新增模板</ElButton
      >
    </div>
    <div v-if="!items.length" class="empty-state small">
      <h3>任务池还是空的</h3>
      <p>新增一个可重复使用的任务模板。</p>
    </div>
    <div v-for="group in groups" :key="group.name" class="task-pool-group">
      <div class="task-pool-group-title">
        <strong>{{ group.name }}</strong
        ><span>{{ group.items.length }} 个模板</span>
      </div>
      <article v-for="item in group.items" :key="item.pool_id" class="task-pool-item">
        <div class="task-pool-item-copy">
          <h4>{{ item.title }}</h4>
          <p>{{ item.instruction }}</p>
          <small>{{ item.project_name }}</small>
        </div>
        <div class="task-pool-item-actions">
          <ElButton text aria-label="编辑模板" @click="start(item)"><Pencil :size="15" /></ElButton
          ><ElButton text type="danger" aria-label="删除模板" @click="remove(item)"
            ><Trash2 :size="15"
          /></ElButton>
        </div>
      </article>
    </div>
    <p v-if="error && !open" class="form-error" role="alert">{{ error }}</p>
  </section>
  <ElDialog
    v-model="open"
    :title="editing ? '编辑任务池模板' : '新增任务池模板'"
    width="560px"
    :close-on-click-modal="false"
  >
    <ElForm label-position="top" @submit.prevent="save">
      <ElFormItem label="模板标题" required
        ><ElInput v-model="form.title" aria-label="模板标题" maxlength="120" show-word-limit
      /></ElFormItem>
      <ElFormItem label="归属项目"
        ><ElSelect v-model="form.project_id" aria-label="归属项目" clearable placeholder="未分组"
          ><ElOption label="未分组" value="" /><ElOption
            v-for="project in projects"
            :key="project.project_id"
            :label="project.name"
            :value="project.project_id" /></ElSelect
      ></ElFormItem>
      <ElFormItem label="任务正文" required
        ><ElInput
          v-model="form.instruction"
          aria-label="任务正文"
          type="textarea"
          :rows="8"
          maxlength="1000"
          show-word-limit
      /></ElFormItem>
      <p v-if="error" class="form-error" role="alert">{{ error }}</p>
    </ElForm>
    <template #footer
      ><ElButton :disabled="busy" @click="open = false">取消</ElButton
      ><ElButton
        type="primary"
        :loading="busy"
        :disabled="!online || !form.title.trim() || !form.instruction.trim()"
        @click="save"
        >保存模板</ElButton
      ></template
    >
  </ElDialog>
</template>
