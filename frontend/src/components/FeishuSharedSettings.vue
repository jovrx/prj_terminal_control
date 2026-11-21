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
const categories: Record<ShortcutCategory, string> = {
  favorites: '常用命令',
  native: '原生命令',
  tasks: '常用任务',
  git: 'Git',
}
const shortcutAgent = ref<ShortcutAgent>('codex')
const shortcutCategory = ref<ShortcutCategory>('favorites')
const group = computed(() => form.value.shortcut_catalogs[shortcutAgent.value])
const order = computed(() => group.value.category_order)
const position = computed(() => order.value.indexOf(shortcutCategory.value))
const sources = computed(() => order.value.filter((category) => category !== 'favorites'))
const shortcutItems = computed(() =>
  shortcutCategory.value === 'favorites' ? [] : group.value[shortcutCategory.value],
)
const busy = ref(false),
  error = ref(''),
  success = ref(false)
const locked = computed(() => busy.value || !props.online)
function moveCategory(offset: number) {
  const next = position.value + offset
  if (locked.value || next < 0 || next >= order.value.length) return
  order.value.splice(position.value, 1)
  order.value.splice(next, 0, shortcutCategory.value)
  success.value = false
}
function removeShortcut(index: number) {
  const [removed] = shortcutItems.value.splice(index, 1)
  group.value.favorites = group.value.favorites.filter((id) => id !== removed.id)
  success.value = false
}
function addShortcut() {
  const id = crypto.getRandomValues(new Uint32Array(4)).join('-')
  shortcutItems.value.push({ id, label: '', instruction: '' })
  success.value = false
}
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
    <div class="panel-heading">
      <div>
        <h3>卡片快捷命令</h3>
        <p>所有飞书机器人共用此配置，保存后重新打开终端卡片即可使用。</p>
      </div>
    </div>
    <ElForm
      label-position="top"
      :disabled="locked"
      @submit.prevent="save"
      @change="success = false"
    >
      <div class="form-two-col shortcut-filters">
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
            <ElOption
              v-for="category in order"
              :key="category"
              :label="categories[category]"
              :value="category"
            />
          </ElSelect>
        </ElFormItem>
      </div>
      <div class="shortcut-order">
        <p class="field-help">
          分类顺序 · {{ order.map((category) => categories[category]).join(' → ') }}
        </p>
        <div class="shortcut-actions">
          <ElButton :disabled="locked || position === 0" @click="moveCategory(-1)"
            >上移分类</ElButton
          >
          <ElButton :disabled="locked || position === order.length - 1" @click="moveCategory(1)"
            >下移分类</ElButton
          >
        </div>
      </div>
      <div v-if="shortcutCategory === 'favorites'" class="favorite-settings">
        <p class="field-help">
          从下方勾选最多 12 项。卡片通过「常用命令」和「更多命令」按钮切换，按勾选顺序显示（已选
          {{ group.favorites.length }} 项）。
        </p>
        <div class="favorite-groups">
          <fieldset v-for="source in sources" :key="source" :disabled="locked">
            <legend>{{ categories[source] }}</legend>
            <p v-if="!group[source].length" class="field-help">暂无快捷项</p>
            <label v-for="item in group[source]" :key="item.id" class="favorite-option">
              <input
                v-model="group.favorites"
                type="checkbox"
                :value="item.id"
                :disabled="!group.favorites.includes(item.id) && group.favorites.length >= 12"
              />
              <span>{{ item.label || '未命名快捷项' }}</span>
            </label>
          </fieldset>
        </div>
      </div>
      <template v-else>
        <p class="field-help shortcut-help">
          每个分类最多 12 项。卡片中点击快捷项会立即发送，/clear 和 /new 需要确认。
        </p>
        <div
          v-for="(task, index) in shortcutItems"
          :key="`${shortcutAgent}-${task.id}`"
          class="form-two-col shortcut-edit-row"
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
            <ElButton text :disabled="locked" @click="removeShortcut(index)">删除此快捷项</ElButton>
          </ElFormItem>
        </div>
        <ElButton :disabled="locked || shortcutItems.length >= 12" @click="addShortcut"
          >添加快捷项</ElButton
        >
      </template>
      <div class="shortcut-save">
        <ElButton native-type="submit" type="primary" :loading="busy" :disabled="locked"
          >保存共用快捷命令</ElButton
        >
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
        <p v-if="success" class="save-success" role="status">共用快捷命令已保存</p>
      </div>
    </ElForm>
  </section>
</template>
