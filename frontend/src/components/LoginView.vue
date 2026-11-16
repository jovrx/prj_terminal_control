<script setup lang="ts">
import { ref } from 'vue'
import ThemePicker from './ThemePicker.vue'
import { ArrowRight, Check, Command, KeyRound, LockKeyhole, TerminalSquare } from 'lucide-vue-next'
import { ElButton, ElInput } from 'element-plus'
defineProps<{ loading: boolean; error: string }>()
const emit = defineEmits<{ login: [token: string] }>()
const value = ref('')
</script>
<template>
  <div class="login-shell">
    <section class="login-story">
      <div class="brand">
        <img class="brand-icon" src="/assets/termlooper-logo.png" alt="TermLooper Logo" />
        <span>Term<span class="brand-light">Looper</span></span>
      </div>
      <div class="story-body">
        <span class="eyebrow light"><span class="live-dot"></span> YOUR LOCAL AGENT WORKSPACE</span>
        <h1>让每个 Agent，<br /><span>各就其位。</span></h1>
        <p>一个工作台，掌握所有终端。<br />从任务下发到执行结果，让每一步都清晰可见。</p>
        <div class="story-art" aria-hidden="true">
          <div class="art-window">
            <div class="art-bar">
              <i></i><i></i><i></i><span>agent workspace</span><Command :size="13" />
            </div>
            <div class="art-content">
              <div class="art-prompt">❯ <span class="art-line w70"></span></div>
              <div class="art-line w90"></div>
              <div class="art-line w55"></div>
              <div class="art-result"><Check :size="15" /><span class="art-line w70"></span></div>
            </div>
          </div>
          <span class="art-mini"
            ><TerminalSquare :size="18" /> Codex <span class="tiny-divider"></span> Claude
            Code</span
          >
        </div>
      </div>
      <div class="story-bottom"><LockKeyhole :size="14" /> 本地运行 · 数据留在你的电脑</div>
    </section>
    <section class="login-form-region">
      <div class="login-theme"><ThemePicker /></div>
      <div class="login-form">
        <span class="form-kicker">欢迎回来</span>
        <h2>连接你的工作台</h2>
        <p class="muted">使用本地访问令牌，进入 Agent 管理控制台。</p>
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
        <div class="token-help">
          <LockKeyhole :size="17" />
          <div>
            <strong>在哪里找到令牌？</strong>
            <p>
              打开项目中的 <code>config.local.toml</code>，<br />复制 <code>api_token</code> 的值。
            </p>
          </div>
        </div>
        <p class="login-note">令牌只保存在当前标签页，退出登录后即清除。</p>
      </div>
      <span class="login-version">TermLooper <span>v0.1.0</span></span>
    </section>
  </div>
</template>
