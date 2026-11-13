<script setup lang="ts">
import { onMounted } from 'vue'
import { Palette } from 'lucide-vue-next'
import { refreshTheme, setTheme, theme, themes, type Theme } from '../theme'
onMounted(refreshTheme)
</script>
<template>
  <label class="theme-picker">
    <Palette :size="15" aria-hidden="true" />
    <select
      aria-label="界面配色"
      :value="theme"
      @change="setTheme(($event.target as HTMLSelectElement).value as Theme)"
    >
      <option v-for="item in themes" :key="item.value" :value="item.value">{{ item.label }}</option>
    </select>
  </label>
</template>
