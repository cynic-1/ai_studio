import { defineStore } from 'pinia'
import { api, post } from '../api'
import type { StudioTask } from '../types'

const terminal = new Set(['succeeded', 'failed', 'cancelled'])

export const useTaskStore = defineStore('tasks', {
  state: () => ({
    tasks: new Map<string, StudioTask>(),
    connected: false,
    drawerOpen: false,
    timer: 0 as number,
    stream: null as EventSource | null,
  }),
  getters: {
    ordered: state => [...state.tasks.values()].sort((a, b) => b.created_at - a.created_at),
    active(): StudioTask[] { return this.ordered.filter(x => !terminal.has(x.status)) },
  },
  actions: {
    merge(task: StudioTask) {
      const previous = this.tasks.get(task.id)
      if (!previous) {
        this.tasks.set(task.id, task)
        return
      }

      // SSE and the 8-second polling fallback are concurrent. A reconnect can
      // also replay an older event, so arrival order is not state order. Never
      // let an older snapshot move a completed task back to “processing”.
      const incomingUpdatedAt = Number(task.updated_at) || 0
      const previousUpdatedAt = Number(previous.updated_at) || 0
      if (incomingUpdatedAt < previousUpdatedAt) return
      if (incomingUpdatedAt === previousUpdatedAt &&
          terminal.has(previous.status) && !terminal.has(task.status)) return
      this.tasks.set(task.id, task)
    },
    async refresh() {
      const data = await api<{tasks: StudioTask[]}>('/api/v2/tasks?limit=500')
      // Merge instead of replacing the Map: a response may have started before
      // a task completed, but arrive after its terminal SSE event.
      data.tasks.forEach(task => this.merge(task))
    },
    connect() {
      this.disconnect()
      this.refresh().catch(() => undefined)
      this.stream = new EventSource('/api/v2/events', { withCredentials: true })
      const onTask = (event: MessageEvent) => this.merge(JSON.parse(event.data))
      ;['task.created', 'task.updated', 'task.recovered'].forEach(name => this.stream!.addEventListener(name, onTask as EventListener))
      this.stream.onopen = () => { this.connected = true }
      this.stream.onerror = () => { this.connected = false }
      this.timer = window.setInterval(() => this.refresh().catch(() => undefined), 8000)
    },
    disconnect() {
      if (this.stream) { this.stream.close(); this.stream = null }
      if (this.timer) { window.clearInterval(this.timer); this.timer = 0 }
      this.connected = false
    },
    async cancel(id: string) { this.merge(await post<StudioTask>(`/api/v2/tasks/${id}/cancel`)) },
    async retry(id: string) { this.merge(await post<StudioTask>(`/api/v2/tasks/${id}/retry`)) },
  },
})

