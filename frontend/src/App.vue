<script setup lang="ts">
import { onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import TaskCenter from './components/TaskCenter.vue'
import { useSessionStore } from './stores/session'
import { useTaskStore } from './stores/tasks'

const session = useSessionStore()
const tasks = useTaskStore()
const route = useRoute()
const router = useRouter()

onMounted(async () => {
  if (!session.ready) await session.restore()
  if (session.user) tasks.connect()
})
async function logout() {
  try { await session.logout() } catch { /* 本地状态仍会清理 */ } finally { tasks.disconnect(); router.push('/login') }
}
</script>

<template>
  <div class="app-shell" :class="{ 'is-login': route.path === '/login' }">
    <header v-if="route.path !== '/login'" class="topbar">
      <button class="brand" @click="router.push('/')" aria-label="返回作品首页">
        <span class="brand-mark">H3</span>
        <span><b>H3 Studio</b><small>AI 视频创作工作台</small></span>
      </button>
      <nav class="topnav" aria-label="主导航">
        <RouterLink to="/">作品</RouterLink>
        <RouterLink to="/settings">配置</RouterLink>
      </nav>
      <div class="top-actions">
        <button class="engine-pill" @click="tasks.drawerOpen = true">
          <span :class="['live-dot', { active: tasks.active.length }]" />
          {{ tasks.active.length ? `${tasks.active.length} 个任务处理中` : '任务中心' }}
        </button>
        <span class="user-name">{{ session.user?.display_name || session.user?.username }}</span>
        <button class="icon-btn" title="退出登录" @click="logout">↗</button>
      </div>
    </header>
    <main class="app-main"><RouterView /></main>
    <TaskCenter v-if="route.path !== '/login'" />
  </div>
</template>

