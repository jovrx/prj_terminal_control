<script setup lang="ts">
import { ref } from 'vue'
import ThemePicker from './ThemePicker.vue'
import { ArrowRight, KeyRound, LockKeyhole } from 'lucide-vue-next'
import { ElButton, ElInput } from 'element-plus'
defineProps<{ loading: boolean; error: string }>()
const emit = defineEmits<{ login: [token: string] }>()
const value = ref('')
</script>
<template>
  <div class="login-shell">
    <div class="login-theme"><ThemePicker /></div>
    <main class="login-form panel">
      <div class="brand">
        <img class="brand-logo" src="/assets/termlooper-logo.svg" alt="TermLooper Logo" />
      </div>
      <h1>连接本地工作台</h1>
      <p class="muted">输入管理员或项目成员令牌，进入对应工作空间。</p>
      <form @submit.prevent="emit('login', value)">
        <label for="access-token">访问令牌</label>
        <ElInput
          id="access-token"
          v-model="value"
          type="password"
          show-password
          autocomplete="off"
          placeholder="粘贴你的 API Token"
          size="large"
          :prefix-icon="KeyRound"
        />
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
        <ElButton
          type="primary"
          size="large"
          native-type="submit"
          :loading="loading"
          class="login-submit"
          >进入控制台 <ArrowRight :size="17"
        /></ElButton>
      </form>
      <p class="token-help">
        打开 <code>config.local.toml</code>，复制 <code>api_token</code> 的值。安装版请在
        %LOCALAPPDATA%\TermLooper 下查看 current.txt 对应的 releases 版本目录内的 profile 文件夹。
      </p>
      <p class="login-note"><LockKeyhole :size="14" />令牌仅保存在当前标签页，退出登录后即清除。</p>
    </main>
  </div>
</template>
