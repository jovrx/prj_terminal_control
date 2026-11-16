<script setup lang="ts">
import { onMounted } from 'vue'
import { Palette } from 'lucide-vue-next'
import { ElMessage } from 'element-plus'
import type { RequestApi } from '../types'
import { refreshTheme, setTheme, theme, themes, themeSaving, type Theme } from '../theme'
const props = defineProps<{ request?: RequestApi }>()
const change = (event: Event) => {
  void setTheme((event.target as HTMLSelectElement).value as Theme, props.request).catch(() => {
    ElMessage.error('配色保存失败，请检查服务连接后重试')
  })
}
onMounted(refreshTheme)
</script>
<template>
  <label class="theme-picker">
    <Palette :size="15" aria-hidden="true" />
    <select aria-label="界面配色" :value="theme" :disabled="themeSaving" @change="change">
      <option v-for="item in themes" :key="item.value" :value="item.value">{{ item.label }}</option>
    </select>
  </label>
</template>
