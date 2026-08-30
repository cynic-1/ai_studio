<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { errorMessage } from '../api'
import { useTaskStore } from '../stores/tasks'
import { taskOperationLabel } from '../labels'
import type { StudioTask } from '../types'

const store = useTaskStore()
const router = useRouter()
const actionError = ref('')
const busyIds = ref<Set<string>>(new Set())
const labels: Record<string, string> = {
  queued: '等待开始', preparing: '正在准备', needs_input: '等待确认', waiting_engine: '等待视频引擎',
  running: 'AI 处理中', postprocessing: '正在合成', paused: '已暂停', succeeded: '已完成',
  failed: '需要处理', cancel_requested: '正在停止', cancelled: '已取消',
}
const TERMINAL = ['succeeded', 'failed', 'cancelled']
const visible = computed(() => store.ordered.slice(0, 30).map(task => ({
  task,
  pct: percent(task),
  time: timeLabel(task),
  operation: operationLabel(task),
  live: !TERMINAL.includes(task.status),
})))
function percent(task: StudioTask): number | null {
  // progress may be absent on a task snapshot produced by an older worker.
  const progress = task.progress
  if (!progress || !progress.determinate) return null
  const total = Number(progress.total)
  const current = Number(progress.current)
  if (!Number.isFinite(total) || total <= 0) return null
  return Math.max(0, Math.min(100, Math.round(((Number.isFinite(current) ? current : 0) / total) * 100)))
}
function timeLabel(task: StudioTask) {
  const seconds = Number(task.created_at)
  if (!Number.isFinite(seconds) || seconds <= 0) return ''
  return new Date(seconds * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
}
function operationLabel(task: StudioTask) {
  return taskOperationLabel(String(task.operation || ''))
}
async function manualRefresh() {
  actionError.value = ''
  try { await store.refresh() }
  catch (e) { actionError.value = errorMessage(e) || '刷新任务状态失败' }
}
async function run(id: string, kind: 'cancel' | 'retry') {
  if (busyIds.value.has(id)) return
  busyIds.value = new Set(busyIds.value).add(id)
  actionError.value = ''
  try { await store[kind](id) }
  catch (e) { actionError.value = errorMessage(e) || `${kind === 'cancel' ? '停止' : '重试'}任务失败` }
  finally {
    const next = new Set(busyIds.value); next.delete(id); busyIds.value = next
  }
}
</script>

<template>
  <Transition name="drawer">
    <aside v-if="store.drawerOpen" class="task-drawer" aria-label="AI 任务中心">
      <header class="drawer-head">
        <div><span class="eyebrow">BACKGROUND WORK</span><h2>AI 任务中心</h2></div>
        <div class="drawer-head-actions">
          <button class="icon-btn" title="刷新任务状态" @click="manualRefresh()">↻</button>
          <button class="icon-btn" @click="store.drawerOpen = false">×</button>
        </div>
      </header>
      <p class="drawer-intro">任务会在后台继续。这里显示的是视频引擎的真实阶段，不会用虚假百分比填充等待时间。</p>
      <p v-if="actionError" class="inline-error" role="alert">{{ actionError }}</p>
      <div v-if="!visible.length" class="empty compact"><span>◌</span><b>当前没有任务</b><small>开始创作后，处理进度会出现在这里。</small></div>
      <article v-for="row in visible" :key="row.task.id" class="task-card" :class="row.task.status">
        <div class="task-top">
          <span class="status-chip">{{ labels[row.task.status] || row.task.status }}</span>
          <time>{{ row.time }}</time>
        </div>
        <b>{{ row.operation }}</b>
        <p>{{ row.task.message }}</p>
        <div v-if="row.pct !== null" class="progress" role="progressbar" :aria-valuenow="row.pct" aria-valuemin="0" aria-valuemax="100"><i :style="{width: `${row.pct}%`}" /></div>
        <small v-if="row.task.safe_to_leave && row.live">可以离开此页，后台会继续</small>
        <details v-if="row.task.error?.summary" class="error-detail">
          <summary>{{ row.task.error.summary }}</summary>
          <pre>{{ row.task.error.detail }}</pre>
          <ul><li v-for="(action, i) in row.task.error.suggested_actions" :key="`${row.task.id}-${i}`">{{ action }}</li></ul>
        </details>
        <div class="task-actions">
          <button class="text-btn" @click="router.push(`/projects/${row.task.project_id}`); store.drawerOpen=false">查看项目</button>
          <button v-if="row.task.can_retry" class="text-btn" :disabled="busyIds.has(row.task.id)" @click="run(row.task.id, 'retry')">重试</button>
          <button v-if="row.task.can_cancel" class="text-btn danger" :disabled="busyIds.has(row.task.id)" @click="run(row.task.id, 'cancel')">停止</button>
        </div>
      </article>
    </aside>
  </Transition>
  <button v-if="store.active.length && !store.drawerOpen" class="floating-task" @click="store.drawerOpen = true">
    <span class="spinner" /> {{ store.active[0].message }}
  </button>
  <div v-if="store.drawerOpen" class="drawer-scrim" @click="store.drawerOpen = false" />
</template>

