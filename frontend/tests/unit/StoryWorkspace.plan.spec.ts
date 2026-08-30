import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import StoryWorkspace from '../../src/components/StoryWorkspace.vue'
import type { Project, StudioTask } from '../../src/types'

/**
 * Runtime cover for the SHOTS & CLIPS planning progress surface.
 *
 * Shot planning is one long AI call; the backend now publishes per-chunk counts
 * so the panel can show movement. These tests pin the wiring: the strip appears
 * only for a running `shots.plan`, renders a determinate bar only when the task
 * really carries counts, and clamps the percentage.
 */

function projectFixture(): Project {
  return {
    id: 'project_story', name: '雨夜', kind: 'drama_story', status: 'needs_review',
    config: { creative: { default_resolution: '1152x640', default_duration: 7.3 } },
    document: {
      novel: '原文', bible: { characters: [], locations: [], props: [] },
      shots: [{ id: 'shot_001', index: 0, status: 'pending', duration: 6, action: '甲点头。' }],
    },
    assets: [], timeline: null, tasks: [],
  } as any
}

function taskFixture(overrides: Partial<StudioTask> = {}): StudioTask {
  return {
    id: 'task_plan', project_id: 'project_story', operation: 'shots.plan',
    status: 'running', stage: 'shot_directing',
    message: 'AI 导演进行中：已完成 2/4 个分块（已用 41 秒）',
    progress: { determinate: true, current: 2, total: 4 },
    result: {}, error: {}, created_at: 1, updated_at: 2,
    can_cancel: true, can_retry: false, safe_to_leave: true,
    ...overrides,
  } as any
}

async function mountedShots(activeTask: StudioTask | null) {
  const wrapper = mount(StoryWorkspace, {
    props: { project: projectFixture(), activeTask },
    global: { stubs: { 'router-link': true } } as any,
  })
  // Jump to the SHOTS & CLIPS stage the same way a user does.
  const shotsTab = wrapper.findAll('.stage-nav button')
    .find(button => button.text().includes('分镜'))
  expect(shotsTab, 'stage nav must expose the 分镜 tab').toBeTruthy()
  await shotsTab!.trigger('click')
  return wrapper
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ providers: [] }), {
    status: 200, headers: { 'content-type': 'application/json' },
  })))
})

describe('StoryWorkspace shot-planning progress', () => {
  it('shows the chunk counter and a determinate bar while planning', async () => {
    const wrapper = await mountedShots(taskFixture())
    const strip = wrapper.find('.plan-progress')
    expect(strip.exists()).toBe(true)
    expect(strip.text()).toContain('2/4')
    expect(strip.text()).toContain('41 秒')

    const bar = wrapper.find('[role="progressbar"]')
    expect(bar.exists()).toBe(true)
    expect(bar.attributes('aria-valuenow')).toBe('50')
    expect(wrapper.find('.plan-progress-fill').attributes('style')).toContain('width: 50%')
  })

  it('announces progress to assistive tech', async () => {
    const wrapper = await mountedShots(taskFixture())
    const strip = wrapper.find('.plan-progress')
    expect(strip.attributes('role')).toBe('status')
    expect(strip.attributes('aria-live')).toBe('polite')
  })

  it('still explains an indeterminate phase instead of hiding the status', async () => {
    const wrapper = await mountedShots(taskFixture({
      stage: 'shot_script',
      message: '已加载剧本：12 个剧情节拍，开始 AI 分镜导演',
      progress: { determinate: false, current: null, total: null },
    }))
    expect(wrapper.find('.plan-progress').exists()).toBe(true)
    expect(wrapper.find('.plan-progress').text()).toContain('只调用一次模型')
    // No counts means no bar — never a fake 0% one.
    expect(wrapper.find('[role="progressbar"]').exists()).toBe(false)
  })

  it('clamps a nonsensical ratio rather than overflowing the bar', async () => {
    const wrapper = await mountedShots(taskFixture({
      progress: { determinate: true, current: 9, total: 4 },
    }))
    expect(wrapper.find('[role="progressbar"]').attributes('aria-valuenow')).toBe('100')
  })

  it('treats a missing total as indeterminate instead of dividing by zero', async () => {
    const wrapper = await mountedShots(taskFixture({
      progress: { determinate: false, current: 3, total: 0 },
    }))
    expect(wrapper.find('[role="progressbar"]').exists()).toBe(false)
  })

  it('stays out of the way for other operations and finished tasks', async () => {
    const generating = await mountedShots(taskFixture({ operation: 'shots.generate' }))
    expect(generating.find('.plan-progress').exists()).toBe(false)

    const done = await mountedShots(taskFixture({
      status: 'succeeded', stage: 'complete', progress: { determinate: true, current: 4, total: 4 },
    }))
    expect(done.find('.plan-progress').exists()).toBe(false)

    const idle = await mountedShots(null)
    expect(idle.find('.plan-progress').exists()).toBe(false)
  })

  it('disables the planning button while the task is running', async () => {
    const wrapper = await mountedShots(taskFixture())
    const plan = wrapper.findAll('button')
      .find(button => button.text().includes('规划分镜'))
    expect(plan!.attributes('disabled')).toBeDefined()
  })
})
