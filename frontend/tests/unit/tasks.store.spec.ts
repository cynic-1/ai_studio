import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useTaskStore } from '../../src/stores/tasks'
import type { StudioTask } from '../../src/types'

function task(overrides: Partial<StudioTask> = {}): StudioTask {
  return {
    id: 'task_1', project_id: 'project_1', operation: 'video.generate', status: 'running',
    stage: 'running', message: 'AI 处理中',
    progress: { determinate: false, current: null, total: null },
    result: {}, error: {}, created_at: 1000, updated_at: 1000,
    can_cancel: true, can_retry: false, safe_to_leave: true,
    ...overrides,
  }
}

const fetchMock = vi.fn()

beforeEach(() => {
  setActivePinia(createPinia())
  fetchMock.mockReset()
  global.fetch = fetchMock as any
  class FakeEventSource {
    static instances: FakeEventSource[] = []
    onopen: any = null
    onerror: any = null
    readyState = 1
    closed = false
    constructor() { FakeEventSource.instances.push(this) }
    addEventListener() {}
    close() { this.closed = true }
  }
  ;(global as any).EventSource = FakeEventSource
  FakeEventSource.instances = []
})

describe('task merge ordering', () => {
  it('never lets a stale snapshot resurrect a finished task', () => {
    const store = useTaskStore()
    store.merge(task({ status: 'succeeded', updated_at: 200 }))
    store.merge(task({ status: 'running', updated_at: 100 }))
    expect(store.tasks.get('task_1')!.status).toBe('succeeded')
  })

  it('breaks an updated_at tie in favour of the terminal state', () => {
    const store = useTaskStore()
    store.merge(task({ status: 'failed', updated_at: 200 }))
    store.merge(task({ status: 'running', updated_at: 200 }))
    expect(store.tasks.get('task_1')!.status).toBe('failed')
  })

  it('applies a genuinely newer event', () => {
    const store = useTaskStore()
    store.merge(task({ status: 'succeeded', updated_at: 200 }))
    store.merge(task({ status: 'failed', updated_at: 300, message: '后续失败' }))
    expect(store.tasks.get('task_1')!.status).toBe('failed')
  })

  it('ignores an event with no id instead of poisoning the map', () => {
    const store = useTaskStore()
    store.merge(task({ id: '' }))
    expect(store.tasks.size).toBe(0)
  })
})

describe('refresh', () => {
  it('coalesces concurrent callers into one request', async () => {
    const store = useTaskStore()
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ tasks: [] }),
      { status: 200, headers: { 'content-type': 'application/json' } }))
    await Promise.all([store.refresh(), store.refresh(), store.refresh()])
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('survives a null tasks array from the server', async () => {
    const store = useTaskStore()
    fetchMock.mockResolvedValue(new Response(JSON.stringify({}),
      { status: 200, headers: { 'content-type': 'application/json' } }))
    await expect(store.refresh()).resolves.toBeUndefined()
  })
})

describe('poll', () => {
  it('fetches a single task rather than the 500-row list', async () => {
    const store = useTaskStore()
    fetchMock.mockResolvedValue(new Response(JSON.stringify(task({ status: 'succeeded' })),
      { status: 200, headers: { 'content-type': 'application/json' } }))
    const result = await store.poll('task_1')
    expect(fetchMock.mock.calls[0][0]).toBe('/api/v2/tasks/task_1')
    expect(result?.status).toBe('succeeded')
  })

  it('returns quietly when the poll fails', async () => {
    const store = useTaskStore()
    fetchMock.mockRejectedValue(new Error('offline'))
    await expect(store.poll('task_1')).resolves.toBeUndefined()
  })
})

describe('event stream', () => {
  it('stops retrying a permanently failing stream and keeps polling', () => {
    const store = useTaskStore()
    store.connect()
    const first = (global as any).EventSource.instances.at(-1)
    for (let i = 0; i < 5; i += 1) first.onerror(new Event('error'))
    expect(first.closed).toBe(true)
    expect(store.stream).toBe(null)
    expect(store.timer).not.toBe(0)
    store.disconnect()
  })

  it('disconnect clears the interval and the flag', () => {
    const store = useTaskStore()
    store.connect()
    const timer = store.timer
    expect(timer).not.toBe(0)
    store.disconnect()
    expect(store.timer).toBe(0)
    expect(store.connected).toBe(false)
  })
})

describe('prune', () => {
  it('bounds the map so a long-lived tab cannot grow forever', () => {
    const store = useTaskStore()
    for (let i = 0; i < 620; i += 1) {
      store.merge(task({ id: `task_${i}`, status: 'succeeded', created_at: i, updated_at: i }))
    }
    expect(store.tasks.size).toBeLessThanOrEqual(500)
  })

  it('keeps every non-terminal task regardless of size', () => {
    const store = useTaskStore()
    for (let i = 0; i < 620; i += 1) {
      store.merge(task({ id: `live_${i}`, status: 'running', created_at: i, updated_at: i }))
    }
    expect(store.tasks.size).toBe(620)
    expect(store.active).toHaveLength(620)
  })
})
