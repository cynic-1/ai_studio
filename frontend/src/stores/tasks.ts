import { defineStore } from 'pinia'
import { markRaw } from 'vue'
import { api, errorMessage, post } from '../api'
import type { StudioTask } from '../types'

const terminal = new Set(['succeeded', 'failed', 'cancelled'])

/** The list endpoint caps at 500; keeping more in memory buys nothing. */
const MAX_TRACKED = 500
/** Give up on a wedged event stream after this many consecutive failures and
 *  fall back to polling, instead of retrying forever and flooding the console. */
const MAX_STREAM_FAILURES = 5

function isTerminal(task: StudioTask): boolean {
  return terminal.has(task.status)
}

export const useTaskStore = defineStore('tasks', {
  state: () => ({
    tasks: new Map<string, StudioTask>(),
    connected: false,
    drawerOpen: false,
    timer: 0 as number,
    stream: null as EventSource | null,
    streamFailures: 0,
    refreshing: null as Promise<void> | null,
  }),
  getters: {
    ordered: state => [...state.tasks.values()].sort((a, b) => Number(b.created_at) - Number(a.created_at)),
    active(): StudioTask[] { return this.ordered.filter(x => !isTerminal(x)) },
  },
  actions: {
    merge(task: StudioTask) {
      if (!task?.id) return
      const previous = this.tasks.get(task.id)
      if (!previous) {
        this.tasks.set(task.id, task)
        this.prune()
        return
      }

      // SSE and the 8-second polling fallback are concurrent. A reconnect can
      // also replay an older event, so arrival order is not state order. Never
      // let an older snapshot move a completed task back to “processing”.
      const incomingUpdatedAt = Number(task.updated_at) || 0
      const previousUpdatedAt = Number(previous.updated_at) || 0
      if (incomingUpdatedAt < previousUpdatedAt) return
      if (incomingUpdatedAt === previousUpdatedAt &&
          isTerminal(previous) && !isTerminal(task)) return
      this.tasks.set(task.id, task)
    },
    /** Drop the oldest finished tasks so a long-lived tab cannot grow forever. */
    prune() {
      if (this.tasks.size <= MAX_TRACKED) return
      const droppable = this.ordered.filter(isTerminal)
      for (const task of droppable.slice(MAX_TRACKED - 100)) this.tasks.delete(task.id)
    },
    /** Concurrent callers share one request (poll loop + waitForTask + manual ↻). */
    async refresh(): Promise<void> {
      if (this.refreshing) return this.refreshing
      this.refreshing = (async () => {
        const data = await api<{tasks: StudioTask[]}>('/api/v2/tasks?limit=500')
        // Merge instead of replacing the Map: a response may have started before
        // a task completed, but arrive after its terminal SSE event.
        ;(data.tasks || []).forEach(task => this.merge(task))
      })()
      try { await this.refreshing } finally { this.refreshing = null }
    },
    async poll(taskId: string): Promise<StudioTask | undefined> {
      try {
        this.merge(await api<StudioTask>(`/api/v2/tasks/${taskId}`))
      } catch { /* transient; the next tick or the SSE stream will land it */ }
      return this.tasks.get(taskId)
    },
    connect() {
      this.disconnect()
      this.refresh().catch(() => undefined)
      this.openStream()
      this.timer = window.setInterval(() => this.refresh().catch(() => undefined), 8000)
    },
    openStream() {
      const stream = markRaw(new EventSource('/api/v2/events', { withCredentials: true }))
      this.stream = stream
      const onTask = (event: MessageEvent) => {
        this.streamFailures = 0
        try { this.merge(JSON.parse(event.data)) } catch { /* ignore malformed frame */ }
      }
      ;['task.created', 'task.updated', 'task.recovered'].forEach(name => stream.addEventListener(name, onTask as EventListener))
      stream.onopen = () => { this.connected = true; this.streamFailures = 0 }
      stream.onerror = () => {
        this.connected = false
        this.streamFailures += 1
        if (this.streamFailures >= MAX_STREAM_FAILURES) {
          // EventSource would otherwise keep hammering an endpoint that is down
          // or rejecting us (401 retries forever). Polling stays active.
          stream.close()
          if (this.stream === stream) this.stream = null
        }
      }
    },
    disconnect() {
      if (this.stream) { this.stream.close(); this.stream = null }
      if (this.timer) { window.clearInterval(this.timer); this.timer = 0 }
      this.connected = false
      this.streamFailures = 0
    },
    async cancel(id: string) {
      try { this.merge(await post<StudioTask>(`/api/v2/tasks/${id}/cancel`)) }
      catch (e) { throw new Error(errorMessage(e)) }
    },
    async retry(id: string) {
      try { this.merge(await post<StudioTask>(`/api/v2/tasks/${id}/retry`)) }
      catch (e) { throw new Error(errorMessage(e)) }
    },
  },
})
