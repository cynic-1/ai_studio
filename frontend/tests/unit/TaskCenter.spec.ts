import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import TaskCenter from '../../src/components/TaskCenter.vue'
import { useTaskStore } from '../../src/stores/tasks'
import type { StudioTask } from '../../src/types'

function task(overrides: Partial<StudioTask>): StudioTask {
  return {
    id: 'task_1', project_id: 'project_1', operation: 'video.generate', status: 'running',
    stage: 'running', message: 'AI 处理中',
    progress: { determinate: false, current: null, total: null },
    result: {}, error: {}, created_at: 1_700_000_000, updated_at: 1_700_000_000,
    can_cancel: true, can_retry: false, safe_to_leave: true,
    ...overrides,
  }
}

const router = createRouter({
  history: createMemoryHistory(),
  routes: [{ path: '/', component: { template: '<div/>' } },
            { path: '/projects/:id', component: { template: '<div/>' } }],
})

function render() {
  return mount(TaskCenter, { global: { plugins: [router] } })
}

beforeEach(async () => {
  setActivePinia(createPinia())
  global.fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ tasks: [] }),
    { status: 200, headers: { 'content-type': 'application/json' } })) as any
  await router.push('/')
  await router.isReady()
})

describe('TaskCenter progress', () => {
  it('clamps a nonsensical progress ratio into 0–100%', () => {
    const store = useTaskStore()
    store.drawerOpen = true
    store.merge(task({ progress: { determinate: true, current: 42, total: 10 } }))
    const wrapper = render()
    const bar = wrapper.find('.progress i')
    expect(bar.exists()).toBe(true)
    expect(bar.attributes('style')).toContain('width: 100%')
    expect(wrapper.find('.progress').attributes('aria-valuenow')).toBe('100')
  })

  it('hides the bar instead of dividing by a zero total', () => {
    const store = useTaskStore()
    store.drawerOpen = true
    store.merge(task({ progress: { determinate: true, current: 3, total: 0 } }))
    expect(render().find('.progress').exists()).toBe(false)
  })

  it('tolerates a task snapshot with no progress object at all', () => {
    const store = useTaskStore()
    store.drawerOpen = true
    store.merge({ ...task({}), progress: undefined } as any)
    const wrapper = render()
    expect(wrapper.find('.progress').exists()).toBe(false)
    expect(wrapper.find('.task-card').exists()).toBe(true)
  })

  it('renders an empty time for a non-numeric created_at rather than Invalid Date', () => {
    const store = useTaskStore()
    store.drawerOpen = true
    store.merge(task({ created_at: 'not-a-number' as any }))
    expect(render().find('.task-top time').text()).toBe('')
  })

  it('maps every known operation to a Chinese label', () => {
    const store = useTaskStore()
    store.drawerOpen = true
    store.merge(task({ operation: 'shot.keyframe.generate' }))
    expect(render().find('.task-card b').text()).toBe('生成高清锚点')
  })

  it('falls back to a dotted-but-readable label for an unknown operation', () => {
    const store = useTaskStore()
    store.drawerOpen = true
    store.merge(task({ operation: 'mystery.thing' }))
    expect(render().find('.task-card b').text()).toBe('mystery · thing')
  })
})
