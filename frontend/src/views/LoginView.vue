<script setup lang="ts">
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { errorMessage } from '../api'
import { useSessionStore } from '../stores/session'

const username = ref('')
const password = ref('')
const error = ref('')
const busy = ref(false)
const session = useSessionStore()
const router = useRouter()

// App.vue owns the task-stream lifecycle through its session watcher, so this
// form must not open a second connection of its own.
async function submit() {
  if (busy.value) return
  if (!username.value.trim() || !password.value) { error.value = '请输入用户名和密码'; return }
  error.value = ''; busy.value = true
  try { await session.login(username.value, password.value); router.push('/') }
  catch (e) { error.value = errorMessage(e) || '登录失败，请重试' }
  finally { busy.value = false }
}
</script>

<template>
  <div class="login-page">
    <div class="login-visual">
      <div class="grain" />
      <div class="login-copy">
        <span class="eyebrow">LOCAL AI FILM STUDIO</span>
        <h1>从一个念头，<br><em>到一支完整影片。</em></h1>
        <p>创意、角色、分镜、生成与成片，都在同一个项目里。</p>
        <div class="workflow-line"><span>创意</span><i /><span>素材</span><i /><span>镜头</span><i /><span>成片</span></div>
      </div>
    </div>
    <form class="login-panel" @submit.prevent="submit">
      <div class="login-logo">H3</div>
      <span class="eyebrow">WELCOME BACK</span>
      <h2>进入视频工作台</h2>
      <p>登录后继续你的作品与后台任务。</p>
      <label>用户名<input v-model="username" autocomplete="username" autofocus required :disabled="busy" placeholder="请输入用户名"></label>
      <label>密码<input v-model="password" type="password" autocomplete="current-password" required :disabled="busy" placeholder="请输入密码"></label>
      <div v-if="error" class="inline-error" role="alert" aria-live="assertive">{{ error }}</div>
      <button class="primary wide" :disabled="busy">{{ busy ? '正在登录…' : '进入工作台' }}</button>
    </form>
  </div>
</template>

