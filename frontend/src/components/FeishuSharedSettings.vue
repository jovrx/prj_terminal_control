<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElButton, ElForm, ElFormItem, ElInput, ElSelect, ElOption } from 'element-plus'
import type {
  Preferences,
  RequestApi,
  ShortcutAgent,
  ShortcutCategory,
  ShortcutCatalogs,
} from '../types'
import { message } from '../domain'
const props = defineProps<{
  data: Preferences['feishu']
  online: boolean
  request: RequestApi
}>()
const emit = defineEmits<{ saved: [data: Preferences] }>()
const form = ref({
  shortcut_catalogs: JSON.parse(JSON.stringify(props.data.shortcut_catalogs)) as ShortcutCatalogs,
})
const shortcutAgent = ref<ShortcutAgent>('codex')
const shortcutCategory = ref<ShortcutCategory>('native')
const shortcutItems = computed(
  () => form.value.shortcut_catalogs[shortcutAgent.value][shortcutCategory.value],
)
const busy = ref(false),
  error = ref(''),
  success = ref(false)
const locked = computed(() => busy.value || !props.online)
async function save() {
  if (locked.value) return
  busy.value = true
  error.value = ''
  success.value = false
  try {
    const result = await props.request<Preferences>('/api/settings/feishu/shared', {
      method: 'PATCH',
      body: JSON.stringify(form.value),
    })
    form.value.shortcut_catalogs = JSON.parse(JSON.stringify(result.feishu.shortcut_catalogs))
    success.value = true
    emit('saved', result)
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
</script>
<template>
  <section class="panel shared-feishu-panel">
    <details class="feishu-details">
      <summary>共用快捷命令</summary>
      <p class="field-help">所有机器人共用一份命令。保存后重新打开飞书卡片即可使用。</p>
      <ElForm label-position="top" :disabled="locked" @submit.prevent="save">
        <div class="feishu-message-builder">
          <h4>卡片快捷命令</h4>
          <p class="field-help">
            Codex、Claude 的原生命令、常用任务和 Git 快捷项均可改名、修改内容、添加或删除，
            每个分类最多 12 项。保存后，在飞书重新打开终端卡片生效。
            点击只预填，确认后再发送；实际发送 /clear 或 /new 时会额外确认。
          </p>
          <div class="form-two-col">
            <ElFormItem label="快捷项 Agent" for="feishu-shortcut-agent">
              <ElSelect
                id="feishu-shortcut-agent"
                v-model="shortcutAgent"
                :disabled="locked"
                aria-label="快捷项 Agent"
              >
                <ElOption label="Codex" value="codex" />
                <ElOption label="Claude" value="claude" />
              </ElSelect>
            </ElFormItem>
            <ElFormItem label="快捷项分类" for="feishu-shortcut-category">
              <ElSelect
                id="feishu-shortcut-category"
                v-model="shortcutCategory"
                :disabled="locked"
                aria-label="快捷项分类"
              >
                <ElOption label="原生命令" value="native" />
                <ElOption label="常用任务" value="tasks" />
                <ElOption label="Git" value="git" />
              </ElSelect>
            </ElFormItem>
          </div>
          <div
            v-for="(task, index) in shortcutItems"
            :key="`${shortcutAgent}-${shortcutCategory}-${index}`"
            class="form-two-col"
          >
            <ElFormItem :label="`快捷项 ${index + 1} 名称`" :for="`shortcut-label-${index}`">
              <ElInput
                :id="`shortcut-label-${index}`"
                v-model="task.label"
                :disabled="locked"
                maxlength="40"
              />
            </ElFormItem>
            <ElFormItem :label="`快捷项 ${index + 1} 内容`" :for="`shortcut-content-${index}`">
              <ElInput
                :id="`shortcut-content-${index}`"
                v-model="task.instruction"
                :disabled="locked"
                type="textarea"
                :rows="2"
                maxlength="1000"
              />
              <ElButton text :disabled="locked" @click="shortcutItems.splice(index, 1)"
                >删除此快捷项</ElButton
              >
            </ElFormItem>
          </div>
          <ElButton
            :disabled="locked || shortcutItems.length >= 12"
            @click="shortcutItems.push({ label: '', instruction: '' })"
            >添加快捷项</ElButton
          >
        </div>
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
        <p v-if="success" class="save-success" role="status">共用快捷命令已保存</p>
        <ElButton native-type="submit" type="primary" :loading="busy" :disabled="locked"
          >保存共用快捷命令</ElButton
        ></ElForm
      >
    </details>
  </section>
</template>
