<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { useTaskStore } from '../stores/tasks'
import type { StudioTask } from '../types'

const store = useTaskStore()
const router = useRouter()
const labels: Record<string, string> = {
  queued: '等待开始', preparing: '正在准备', needs_input: '等待确认', waiting_engine: '等待视频引擎',
  running: 'AI 处理中', postprocessing: '正在合成', paused: '已暂停', succeeded: '已完成',
  failed: '需要处理', cancel_requested: '正在停止', cancelled: '已取消',
}
const visible = computed(() => store.ordered.slice(0, 30))
function percent(task: StudioTask) {
  if (!task.progress.determinate) return null
  return Math.round(((task.progress.current || 0) / (task.progress.total || 1)) * 100)
}
</script>

<template>
  <Transition name="drawer">
    <aside v-if="store.drawerOpen" class="task-drawer" aria-label="AI 任务中心">
      <header class="drawer-head">
        <div><span class="eyebrow">BACKGROUND WORK</span><h2>AI 任务中心</h2></div>
        <div class="drawer-head-actions">
          <button class="icon-btn" title="刷新任务状态" @click="store.refresh()">↻</button>
          <button class="icon-btn" @click="store.drawerOpen = false">×</button>
        </div>
      </header>
      <p class="drawer-intro">任务会在后台继续。这里显示的是视频引擎的真实阶段，不会用虚假百分比填充等待时间。</p>
      <div v-if="!visible.length" class="empty compact"><span>◌</span><b>当前没有任务</b><small>开始创作后，处理进度会出现在这里。</small></div>
      <article v-for="task in visible" :key="task.id" class="task-card" :class="task.status">
        <div class="task-top">
          <span class="status-chip">{{ labels[task.status] || task.status }}</span>
          <time>{{ new Date(task.created_at * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}) }}</time>
        </div>
        <b>{{ task.operation.replace('.', ' · ') }}</b>
        <p>{{ task.message }}</p>
        <div v-if="percent(task) !== null" class="progress"><i :style="{width: `${percent(task)}%`}" /></div>
        <small v-if="task.safe_to_leave && !['succeeded','failed','cancelled'].includes(task.status)">可以离开此页，后台会继续</small>
        <details v-if="task.error?.summary" class="error-detail">
          <summary>{{ task.error.summary }}</summary>
          <pre>{{ task.error.detail }}</pre>
          <ul><li v-for="action in task.error.suggested_actions" :key="action">{{ action }}</li></ul>
        </details>
        <div class="task-actions">
          <button class="text-btn" @click="router.push(`/projects/${task.project_id}`); store.drawerOpen=false">查看项目</button>
          <button v-if="task.can_retry" class="text-btn" @click="store.retry(task.id)">重试</button>
          <button v-if="task.can_cancel" class="text-btn danger" @click="store.cancel(task.id)">停止</button>
        </div>
      </article>
    </aside>
  </Transition>
  <button v-if="store.active.length && !store.drawerOpen" class="floating-task" @click="store.drawerOpen = true">
    <span class="spinner" /> {{ store.active[0].message }}
  </button>
  <div v-if="store.drawerOpen" class="drawer-scrim" @click="store.drawerOpen = false" />
</template>

