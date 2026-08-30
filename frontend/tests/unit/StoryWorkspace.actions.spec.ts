import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import StoryWorkspace from '../../src/components/StoryWorkspace.vue'
import type { Project } from '../../src/types'

/**
 * Runtime cover for the destructive-batch guards and the unsaved-work guard.
 *
 * 重新生成全部 / 重新规划分镜 / 顶部批量生成 all submit with force:true and
 * overwrite finished work; one stray click must not burn a GPU batch. And the
 * structured editor shows an explicit 「未保存」 badge, so closing must confirm.
 * The non-destructive paths (生成剩余图片, first-time 规划分镜, clean Esc close)
 * must stay one-click — a dialog there would train users to click through it.
 */

const taskPosts: any[] = []
let wrapper: any = null

function storyProject(): Project {
  return {
    id: 'project_story', name: '雨夜', kind: 'story', status: 'needs_assets',
    legacy_id: 'drama_test',
    config: {}, document: {},
    story: {
      meta: { resolution: [1152, 640], steps: 12 },
      bible: {
        summary: '梗概',
        characters: [
          { id: 'char_a', name: '甲', appearance: '黄色雨衣',
            asset: { file: 'a.png', local: 'a.png', version: 1, status: 'ready' } },
          // 无图角色：让「生成剩余图片」保持可点，用于验证它不弹确认。
          { id: 'char_b', name: '乙', appearance: '店员制服' },
        ],
        locations: [], props: [],
      },
      script: {},
      shots: [{
        id: 'shot_001', index: 1, status: 'done', duration: 6, action: '甲推门进来',
        anchor_keyframe: { local: 'k.png', status: 'ready', qa: { status: 'passed' } },
      }],
    },
    assets: [], timeline: null, tasks: [],
  } as any
}

async function mountStage(label: string) {
  wrapper = mount(StoryWorkspace, { props: { project: storyProject(), activeTask: null } })
  await flushPromises()
  const nav = wrapper.findAll('.stage-nav button').find((b: any) => b.text().includes(label))
  expect(nav, `stage nav must expose ${label}`).toBeTruthy()
  await nav!.trigger('click')
  await flushPromises()
  return wrapper
}

function sectionButton(wrapper: any, text: string) {
  const button = wrapper.findAll('.section-actions button')
    .find((b: any) => b.text().includes(text))
  expect(button, `section button ${text} must exist`).toBeTruthy()
  return button
}

beforeEach(() => {
  setActivePinia(createPinia())
  taskPosts.length = 0
  global.fetch = vi.fn(async (url: string, init: any = {}) => {
    if (String(init.method || 'GET') === 'POST' && url.includes('/tasks')) {
      taskPosts.push(JSON.parse(init.body))
    }
    const body = url.includes('/providers') ? { providers: [] } : {}
    return new Response(JSON.stringify(body), {
      status: 200, headers: { 'content-type': 'application/json' },
    })
  }) as any
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  vi.restoreAllMocks()
})

describe('世界阶段：force 批量需确认，增量批量不打扰', () => {
  it('「重新生成全部」取消时不提交任何任务', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const view = await mountStage('世界')
    await view.find('button.generate-all-btn').trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalled()
    expect(taskPosts).toHaveLength(0)
  })

  it('确认后按原参数提交 force 批量', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const view = await mountStage('世界')
    await view.find('button.generate-all-btn').trigger('click')
    await flushPromises()
    expect(taskPosts).toHaveLength(1)
    expect(taskPosts[0]).toMatchObject({
      operation: 'asset.generate', inputs: { kind: 'all', force: true },
    })
  })

  it('「生成剩余图片」（force:false）仍是点击即提交', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const view = await mountStage('世界')
    await sectionButton(view, '生成剩余图片').trigger('click')
    await flushPromises()
    expect(confirm).not.toHaveBeenCalled()
    expect(taskPosts[0]).toMatchObject({ inputs: { kind: 'all', force: false } })
  })
})

describe('分镜阶段：重建镜头表需确认', () => {
  it('已有分镜时「重新规划分镜」取消即放弃', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(false)
    const view = await mountStage('分镜')
    await sectionButton(view, '重新规划分镜').trigger('click')
    await flushPromises()
    expect(taskPosts).toHaveLength(0)
  })

  it('确认后提交 shots.plan', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const view = await mountStage('分镜')
    await sectionButton(view, '重新规划分镜').trigger('click')
    await flushPromises()
    expect(taskPosts[0]).toMatchObject({ operation: 'shots.plan' })
  })

  it('存在已完成镜头时，「生成正式版」取消即放弃；确认后提交 final', async () => {
    const view = await mountStage('分镜')
    const finalButton = view.findAll('button').find((b: any) => b.text().includes('生成正式版'))
    expect(finalButton).toBeTruthy()
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    await finalButton!.trigger('click')
    await flushPromises()
    expect(taskPosts).toHaveLength(0)
    confirm.mockReturnValue(true)
    await finalButton!.trigger('click')
    await flushPromises()
    expect(taskPosts[0]).toMatchObject({
      operation: 'shots.generate', inputs: { force: true, quality: 'final' },
    })
  })

  it('镜头状态徽标使用中文而不是原始枚举值', async () => {
    const view = await mountStage('分镜')
    const chip = view.find('.shot-review-card .status-chip')
    expect(chip.text()).toBe('已完成')
    expect(chip.text()).not.toBe('done')
  })
})

describe('镜头编辑器：未保存的结构化修改不能被静默丢弃', () => {
  async function openEditorWithDirtyStructured() {
    const view = await mountStage('分镜')
    const editButton = view.findAll('.shot-review-card')
      .at(0)!.findAll('button').find((b: any) => b.text().includes('编辑分镜'))
    await editButton!.trigger('click')
    await flushPromises()
    await view.findAll('.editor-tabs button')
      .find((b: any) => b.text().includes('结构化'))!
      .trigger('click')
    await view.find('.structured-grid textarea').setValue('改到一半的导演说明')
    await flushPromises()
    return view
  }

  it('弄脏后按 Esc，取消确认则编辑器保持打开', async () => {
    const view = await openEditorWithDirtyStructured()
    vi.spyOn(window, 'confirm').mockReturnValue(false)
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await flushPromises()
    expect(view.find('.shot-editor').exists()).toBe(true)
  })

  it('确认丢弃后关闭', async () => {
    const view = await openEditorWithDirtyStructured()
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await flushPromises()
    expect(view.find('.shot-editor').exists()).toBe(false)
  })

  it('没有未保存修改时 Esc 直接关闭，不打扰', async () => {
    const view = await mountStage('分镜')
    const editButton = view.findAll('.shot-review-card')
      .at(0)!.findAll('button').find((b: any) => b.text().includes('编辑分镜'))
    await editButton!.trigger('click')
    await flushPromises()
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await flushPromises()
    expect(confirm).not.toHaveBeenCalled()
    expect(view.find('.shot-editor').exists()).toBe(false)
  })

  it('分镜卡片不再出现与「编辑分镜」重复的「重新生成」按钮', async () => {
    const view = await mountStage('分镜')
    const buttons = view.findAll('.shot-review-card').at(0)!.findAll('.shot-actions button')
    expect(buttons.length).toBe(2) // 查看请求 + 编辑分镜
    expect(view.findAll('.shot-review-card .regen-btn').length).toBe(0)
  })
})
